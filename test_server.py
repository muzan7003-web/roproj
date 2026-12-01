import base64
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from unittest.mock import patch

import server
from server import RequestError, validate_app_state, validate_report


def valid_state():
    return {
        "activeTab": "spot",
        "activeUlb": "bmc",
        "verifiedPoints": 240,
        "pendingPoints": 20,
        "wards": {},
        "dogs": [],
        "sosList": [],
        "spotLogs": [],
    }


def valid_report():
    photo = base64.b64encode(b"\xff\xd8\xffcamera-photo").decode("ascii")
    return {
        "description": "Dog near the park",
        "ward": "Ward 1",
        "animalType": "Dog",
        "symptom": "Normal",
        "photoData": f"data:image/jpeg;base64,{photo}",
        "embedding": [0.5] * 192,
        "latitude": 20.2961,
        "longitude": 85.8245,
        "accuracyMeters": 8.5,
        "capturedAt": "2025-01-02T03:04:05.000Z",
    }


class ValidateAppStateTests(unittest.TestCase):
    def test_accepts_valid_state_without_mutating_it(self):
        state = valid_state()

        self.assertIs(validate_app_state(state), state)

    def test_rejects_unknown_navigation_targets(self):
        state = valid_state()
        state["activeTab"] = "admin"

        with self.assertRaises(RequestError):
            validate_app_state(state)

    def test_rejects_negative_or_non_integer_points(self):
        for points in (-1, 1.5, True):
            with self.subTest(points=points):
                state = valid_state()
                state["verifiedPoints"] = points
                with self.assertRaises(RequestError):
                    validate_app_state(state)

    def test_rejects_oversized_collections(self):
        state = valid_state()
        state["dogs"] = [{}] * 5001

        with self.assertRaises(RequestError):
            validate_app_state(state)


class ReportTests(unittest.TestCase):
    def test_rejects_image_type_and_timezone_mismatches(self):
        report = valid_report()
        report["photoData"] = report["photoData"].replace("image/jpeg", "image/png")
        with self.assertRaises(RequestError):
            validate_report(report)

        report = valid_report()
        report["capturedAt"] = "2025-01-02T03:04:05"
        with self.assertRaises(RequestError):
            validate_report(report)

    def test_rejects_malformed_report_fields_and_partial_gps(self):
        invalid_reports = []
        for field, invalid_value in (("animalType", []), ("symptom", {}), ("longitude", None)):
            report = valid_report()
            report[field] = invalid_value
            invalid_reports.append((field, report))
        report = valid_report()
        report["latitude"] = None
        invalid_reports.append(("partial GPS", report))
        report = valid_report()
        report.update(latitude=None, longitude=None, accuracyMeters=8.5)
        invalid_reports.append(("accuracy without coordinates", report))

        for case, report in invalid_reports:
            with self.subTest(case=case), self.assertRaises(RequestError):
                validate_report(report)

    def test_persists_report_photo_location_and_manual_animal_link(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.multiple(
                server,
                STATE_DIR=root,
                DATABASE_FILE=root / "app.db",
                PHOTOS_DIR=root / "photos",
            ):
                first = server.create_report(valid_report())
                first_photo = root / "photos" / first["imageUrl"].rsplit("/", 1)[1]
                self.assertTrue(first["isNewAnimal"])
                self.assertEqual(first_photo.read_bytes(), b"\xff\xd8\xffcamera-photo")

                linked_payload = valid_report()
                linked_payload["existingAnimalId"] = first["animalId"]
                second = server.create_report(linked_payload)

                self.assertFalse(second["isNewAnimal"])
                self.assertEqual(second["animalId"], first["animalId"])
                self.assertEqual(len(server.list_sightings()), 2)
                self.assertEqual(server.find_similar_animals([0.5] * 192)[0]["animalId"], first["animalId"])

    def test_scopes_visual_matches_and_existing_animal_links_by_ulb(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.multiple(
                server,
                STATE_DIR=root,
                DATABASE_FILE=root / "app.db",
                PHOTOS_DIR=root / "photos",
            ):
                bmc = server.create_report(valid_report())
                cmc_payload = valid_report()
                cmc_payload["ulbKey"] = "cmc"
                cmc = server.create_report(cmc_payload)

                self.assertEqual(
                    [match["animalId"] for match in server.find_similar_animals([0.5] * 192, ulb_key="bmc")],
                    [bmc["animalId"]],
                )
                self.assertEqual(
                    [match["animalId"] for match in server.find_similar_animals([0.5] * 192, ulb_key="cmc")],
                    [cmc["animalId"]],
                )
                wrong_ulb_link = valid_report()
                wrong_ulb_link["existingAnimalId"] = bmc["animalId"]
                wrong_ulb_link["ulbKey"] = "cmc"
                with self.assertRaises(RequestError):
                    server.create_report(wrong_ulb_link)

    def test_review_persists_and_updates_analytics(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.multiple(
                server,
                STATE_DIR=root,
                DATABASE_FILE=root / "app.db",
                PHOTOS_DIR=root / "photos",
            ):
                created = server.create_report(valid_report())
                result = server.review_reports([created["reportId"]], "Verified", "Animal assessed by field team.")

                self.assertEqual(result["status"], "Verified")
                self.assertEqual(server.dashboard_summary("bmc"), {
                    "animals": 1,
                    "reports": 1,
                    "pending_reports": 0,
                    "verified_reports": 1,
                    "rejected_reports": 0,
                })
                self.assertEqual(server.list_sightings("Ward 1", "bmc")[0]["status"], "Verified")

    def test_review_rejects_missing_reports_without_partial_updates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.multiple(
                server,
                STATE_DIR=root,
                DATABASE_FILE=root / "app.db",
                PHOTOS_DIR=root / "photos",
            ):
                created = server.create_report(valid_report())
                with self.assertRaises(RequestError):
                    server.review_reports([created["reportId"], "RPT-000000000000"], "Verified")

                with server.database_connection() as connection:
                    status = connection.execute(
                        "SELECT status FROM reports WHERE report_id = ?",
                        (created["reportId"],),
                    ).fetchone()["status"]
                self.assertEqual(status, "Pending review")

    def test_migrates_previous_database_schema(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            database_file = root / "app.db"
            connection = sqlite3.connect(database_file)
            try:
                connection.executescript(
                    """
                    CREATE TABLE animals (
                        animal_id TEXT PRIMARY KEY, animal_type TEXT NOT NULL, description TEXT NOT NULL,
                        ward TEXT NOT NULL, image_path TEXT NOT NULL, embedding TEXT NOT NULL, created_at TEXT NOT NULL,
                        vaccination_status TEXT NOT NULL DEFAULT 'Unknown',
                        sterilization_status TEXT NOT NULL DEFAULT 'Unknown'
                    );
                    CREATE TABLE reports (
                        report_id TEXT PRIMARY KEY, animal_id TEXT NOT NULL, image_path TEXT NOT NULL,
                        latitude REAL, longitude REAL, accuracy_m REAL, ward TEXT NOT NULL,
                        description TEXT NOT NULL, symptom TEXT NOT NULL, status TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    """
                )
            finally:
                connection.close()
            with patch.multiple(server, STATE_DIR=root, DATABASE_FILE=database_file):
                connection = server.connect_database()
                try:
                    animal_columns = {row["name"] for row in connection.execute("PRAGMA table_info(animals)")}
                    report_columns = {row["name"] for row in connection.execute("PRAGMA table_info(reports)")}
                finally:
                    connection.close()

            self.assertIn("ulb_key", animal_columns)
            self.assertTrue({"captured_at", "ulb_key", "reviewed_at", "review_note"}.issubset(report_columns))


class ApiRouteTests(unittest.TestCase):
    def test_report_filters_review_and_summary_routes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.multiple(
                server,
                STATE_DIR=root,
                STATE_FILE=root / "app-state.json",
                DATABASE_FILE=root / "app.db",
                PHOTOS_DIR=root / "photos",
            ):
                bmc_report = server.create_report(valid_report())
                cmc_payload = valid_report()
                cmc_payload["ulbKey"] = "cmc"
                cmc_report = server.create_report(cmc_payload)
                http_server = server.ThreadingHTTPServer(("127.0.0.1", 0), server.AppHandler)
                thread = threading.Thread(target=http_server.serve_forever, daemon=True)
                thread.start()
                base_url = f"http://127.0.0.1:{http_server.server_port}"

                def get_json(path):
                    with urlopen(f"{base_url}{path}", timeout=5) as response:
                        return json.loads(response.read())

                try:
                    with patch.dict(os.environ, {"MAPPLS_API_KEY": "test-mappls-key"}):
                        config = get_json("/api/config")
                    self.assertEqual(config["mapplsApiKey"], "test-mappls-key")

                    state_body = json.dumps(valid_state()).encode("utf-8")
                    state_request = Request(
                        f"{base_url}/api/state",
                        data=state_body,
                        headers={"Content-Type": "application/json"},
                        method="PUT",
                    )
                    with urlopen(state_request, timeout=5) as response:
                        self.assertTrue(json.loads(response.read())["ok"])
                    self.assertEqual(get_json("/api/state")["state"], valid_state())

                    reports = get_json(f"/api/reports?{urlencode({'ulbKey': 'cmc'})}")["reports"]
                    self.assertEqual([report["report_id"] for report in reports], [cmc_report["reportId"]])

                    sightings = get_json(f"/api/map/sightings?{urlencode({'ulbKey': 'bmc'})}")["sightings"]
                    self.assertEqual([sighting["report_id"] for sighting in sightings], [bmc_report["reportId"]])

                    review_body = json.dumps({
                        "reportIds": [cmc_report["reportId"]],
                        "status": "Verified",
                        "reviewNote": "Field review complete.",
                    }).encode("utf-8")
                    request = Request(
                        f"{base_url}/api/reports/review",
                        data=review_body,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urlopen(request, timeout=5) as response:
                        self.assertEqual(json.loads(response.read())["status"], "Verified")

                    summary = get_json(f"/api/dashboard/summary?{urlencode({'ulbKey': 'cmc'})}")["summary"]
                    self.assertEqual(summary["reports"], 1)
                    self.assertEqual(summary["verified_reports"], 1)
                finally:
                    http_server.shutdown()
                    http_server.server_close()
                    thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
