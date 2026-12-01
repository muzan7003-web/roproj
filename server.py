#!/usr/bin/env python3
"""Local PashuRaksha web app and persistence/API backend."""

from __future__ import annotations

import json
import base64
import math
import os
import re
import sqlite3
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parent
APP_FILE = ROOT / "pashuraksha_odisha_mobile_app_command_center (1).html"
STATE_DIR = ROOT / "data"
STATE_FILE = STATE_DIR / "app-state.json"
DATABASE_FILE = STATE_DIR / "app.db"
PHOTOS_DIR = STATE_DIR / "photos"
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_PHOTO_BYTES = 4 * 1024 * 1024
EMBEDDING_SIZE = 8 * 8 * 3
ALLOWED_TABS = {"spot", "map", "vet", "id", "health"}
ALLOWED_ULBS = {"bmc", "cmc", "puri", "rourkela", "berhampur", "sambalpur"}
ALLOWED_ANIMAL_TYPES = {"Dog", "Cat", "Other"}
ALLOWED_SYMPTOMS = {
    "Normal",
    "Accident SOS",
    "Drooling (Rabies Alert)",
    "Skin / Mange",
    "Aggressive",
}
STATE_LOCK = RLock()
STATIC_FILES = {
    "/manifest.webmanifest": (ROOT / "manifest.webmanifest", "application/manifest+json; charset=utf-8"),
    "/service-worker.js": (ROOT / "service-worker.js", "application/javascript; charset=utf-8"),
    "/app-icon.svg": (ROOT / "app-icon.svg", "image/svg+xml"),
}


class RequestError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def validate_app_state(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RequestError(400, "State must be a JSON object.")

    required = {
        "activeTab",
        "activeUlb",
        "verifiedPoints",
        "pendingPoints",
        "wards",
        "dogs",
        "sosList",
        "spotLogs",
    }
    missing = required.difference(value)
    if missing:
        raise RequestError(400, f"State is missing required fields: {', '.join(sorted(missing))}.")
    if not isinstance(value["activeTab"], str) or value["activeTab"] not in ALLOWED_TABS:
        raise RequestError(400, "Unknown active tab.")
    if not isinstance(value["activeUlb"], str) or value["activeUlb"] not in ALLOWED_ULBS:
        raise RequestError(400, "Unknown municipality.")

    for field in ("verifiedPoints", "pendingPoints"):
        points = value[field]
        if isinstance(points, bool) or not isinstance(points, int) or points < 0:
            raise RequestError(400, f"{field} must be a non-negative integer.")

    if not isinstance(value["wards"], dict) or len(value["wards"]) > 100:
        raise RequestError(400, "wards must be an object containing at most 100 entries.")
    for field in ("dogs", "sosList", "spotLogs"):
        if not isinstance(value[field], list) or len(value[field]) > 5000:
            raise RequestError(400, f"{field} must be a list containing at most 5000 entries.")
    return value


def read_app_state() -> dict[str, Any] | None:
    if not STATE_FILE.exists():
        return None
    with STATE_LOCK:
        try:
            with STATE_FILE.open("r", encoding="utf-8") as state_file:
                return validate_app_state(json.load(state_file))
        except (OSError, json.JSONDecodeError) as error:
            raise RequestError(500, "Saved app state could not be read.") from error


def write_app_state(value: Any) -> None:
    state = validate_app_state(value)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    temporary_path: str | None = None
    with STATE_LOCK:
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=STATE_DIR,
                prefix=".app-state-",
                suffix=".tmp",
                delete=False,
            ) as state_file:
                temporary_path = state_file.name
                json.dump(state, state_file, ensure_ascii=False, separators=(",", ":"))
                state_file.flush()
                os.fsync(state_file.fileno())
            os.replace(temporary_path, STATE_FILE)
        except OSError as error:
            if temporary_path and os.path.exists(temporary_path):
                os.unlink(temporary_path)
            raise RequestError(500, "App state could not be saved.") from error


def connect_database() -> sqlite3.Connection:
    DATABASE_FILE.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_FILE, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS animals (
            animal_id TEXT PRIMARY KEY,
            ulb_key TEXT NOT NULL DEFAULT 'bmc',
            animal_type TEXT NOT NULL,
            description TEXT NOT NULL,
            ward TEXT NOT NULL,
            image_path TEXT NOT NULL,
            embedding TEXT NOT NULL,
            created_at TEXT NOT NULL,
            vaccination_status TEXT NOT NULL DEFAULT 'Unknown',
            sterilization_status TEXT NOT NULL DEFAULT 'Unknown'
        );
        CREATE TABLE IF NOT EXISTS reports (
            report_id TEXT PRIMARY KEY,
            animal_id TEXT NOT NULL REFERENCES animals(animal_id),
            ulb_key TEXT NOT NULL DEFAULT 'bmc',
            image_path TEXT NOT NULL,
            latitude REAL,
            longitude REAL,
            accuracy_m REAL,
            captured_at TEXT NOT NULL,
            ward TEXT NOT NULL,
            description TEXT NOT NULL,
            symptom TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'Pending review',
            reviewed_at TEXT,
            review_note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_reports_created_at ON reports(created_at);
        CREATE INDEX IF NOT EXISTS idx_reports_ward ON reports(ward);
        CREATE INDEX IF NOT EXISTS idx_reports_animal_id ON reports(animal_id);
        """
    )
    animal_columns = {row["name"] for row in connection.execute("PRAGMA table_info(animals)")}
    if "ulb_key" not in animal_columns:
        connection.execute("ALTER TABLE animals ADD COLUMN ulb_key TEXT NOT NULL DEFAULT 'bmc'")
    report_columns = {row["name"] for row in connection.execute("PRAGMA table_info(reports)")}
    for column, definition in (
        ("captured_at", "TEXT NOT NULL DEFAULT ''"),
        ("ulb_key", "TEXT NOT NULL DEFAULT 'bmc'"),
        ("reviewed_at", "TEXT"),
        ("review_note", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in report_columns:
            connection.execute(f"ALTER TABLE reports ADD COLUMN {column} {definition}")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_reports_ulb_status ON reports(ulb_key, status)")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_animals_ulb_key ON animals(ulb_key)")
    return connection


@contextmanager
def database_connection():
    connection = connect_database()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def validate_embedding(value: Any) -> list[float]:
    if not isinstance(value, list) or len(value) != EMBEDDING_SIZE:
        raise RequestError(400, f"Photo embedding must contain {EMBEDDING_SIZE} values.")
    if any(
        isinstance(component, bool)
        or not isinstance(component, (int, float))
        or not math.isfinite(component)
        or not 0 <= component <= 1
        for component in value
    ):
        raise RequestError(400, "Photo embedding values must be finite numbers from 0 to 1.")
    return [float(component) for component in value]


def validate_coordinates(latitude: Any, longitude: Any, accuracy: Any) -> tuple[float | None, float | None, float | None]:
    if latitude is None and longitude is None:
        if accuracy is not None:
            raise RequestError(400, "GPS accuracy requires a latitude and longitude.")
        return None, None, None
    if (
        isinstance(latitude, bool)
        or isinstance(longitude, bool)
        or not isinstance(latitude, (int, float))
        or not isinstance(longitude, (int, float))
        or not math.isfinite(latitude)
        or not math.isfinite(longitude)
        or not -90 <= latitude <= 90
        or not -180 <= longitude <= 180
    ):
        raise RequestError(400, "GPS latitude and longitude must be valid coordinate pairs.")
    if accuracy is not None and (
        isinstance(accuracy, bool)
        or not isinstance(accuracy, (int, float))
        or not math.isfinite(accuracy)
        or not 0 <= accuracy <= 100000
    ):
        raise RequestError(400, "GPS accuracy must be a non-negative number of metres.")
    return float(latitude), float(longitude), float(accuracy) if accuracy is not None else None


def find_similar_animals(embedding: Any, limit: int = 5, ulb_key: str = "bmc") -> list[dict[str, Any]]:
    candidate = validate_embedding(embedding)
    if not isinstance(ulb_key, str) or ulb_key not in ALLOWED_ULBS:
        raise RequestError(400, "Unknown municipality.")
    with database_connection() as connection:
        rows = connection.execute(
            "SELECT animal_id, animal_type, description, ward, embedding FROM animals WHERE ulb_key = ?",
            (ulb_key,),
        ).fetchall()

    matches = []
    for row in rows:
        saved = json.loads(row["embedding"])
        if len(saved) != EMBEDDING_SIZE:
            continue
        mean_squared_error = sum((left - right) ** 2 for left, right in zip(candidate, saved)) / EMBEDDING_SIZE
        similarity = max(0.0, 1.0 - math.sqrt(mean_squared_error) / 0.58)
        if similarity >= 0.5:
            matches.append({
                "animalId": row["animal_id"],
                "animalType": row["animal_type"],
                "description": row["description"],
                "ward": row["ward"],
                "similarity": round(similarity, 3),
            })
    return sorted(matches, key=lambda match: match["similarity"], reverse=True)[:limit]


def validate_report(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RequestError(400, "Report must be a JSON object.")

    description = value.get("description")
    ward = value.get("ward")
    animal_type = value.get("animalType")
    symptom = value.get("symptom")
    if not isinstance(description, str) or not description.strip() or len(description) > 500:
        raise RequestError(400, "Description must contain between 1 and 500 characters.")
    if not isinstance(ward, str) or not ward.strip() or len(ward) > 200:
        raise RequestError(400, "Ward must contain between 1 and 200 characters.")
    if not isinstance(animal_type, str) or animal_type not in ALLOWED_ANIMAL_TYPES:
        raise RequestError(400, "Animal type must be Dog, Cat, or Other.")
    if not isinstance(symptom, str) or symptom not in ALLOWED_SYMPTOMS:
        raise RequestError(400, "Unknown observation category.")

    photo_data = value.get("photoData")
    if not isinstance(photo_data, str):
        raise RequestError(400, "A camera-captured photo is required.")
    photo_match = re.fullmatch(r"data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/]+={0,2})", photo_data)
    if not photo_match:
        raise RequestError(400, "Photo must be a JPEG, PNG, or WebP data URL.")
    try:
        photo = base64.b64decode(photo_match.group(2), validate=True)
    except ValueError as error:
        raise RequestError(400, "Photo data is not valid base64.") from error
    if not photo or len(photo) > MAX_PHOTO_BYTES:
        raise RequestError(413, "Photo must be smaller than 4 MB.")
    if (
        (photo_match.group(1) == "jpeg" and not photo.startswith(b"\xff\xd8\xff"))
        or (photo_match.group(1) == "png" and not photo.startswith(b"\x89PNG\r\n\x1a\n"))
        or (photo_match.group(1) == "webp" and (len(photo) < 12 or photo[:4] != b"RIFF" or photo[8:12] != b"WEBP"))
    ):
        raise RequestError(400, "Photo content does not match its image format.")

    latitude, longitude, accuracy = validate_coordinates(
        value.get("latitude"),
        value.get("longitude"),
        value.get("accuracyMeters"),
    )
    embedding = validate_embedding(value.get("embedding"))
    captured_at = value.get("capturedAt")
    if not isinstance(captured_at, str) or len(captured_at) > 40:
        raise RequestError(400, "A valid photo capture timestamp is required.")
    try:
        captured_at = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise RequestError(400, "Photo capture timestamp must be ISO 8601.") from error
    if captured_at.tzinfo is None:
        raise RequestError(400, "Photo capture timestamp must include a timezone.")
    captured_at = captured_at.astimezone(timezone.utc).isoformat()
    existing_animal_id = value.get("existingAnimalId")
    if existing_animal_id is not None and (
        not isinstance(existing_animal_id, str)
        or not re.fullmatch(r"ANM-[A-Z0-9-]{4,80}", existing_animal_id)
    ):
        raise RequestError(400, "Existing animal ID is invalid.")
    ulb_key = value.get("ulbKey", "bmc")
    if not isinstance(ulb_key, str) or ulb_key not in ALLOWED_ULBS:
        raise RequestError(400, "Unknown municipality.")

    return {
        "description": description.strip(),
        "ward": ward.strip(),
        "animal_type": animal_type,
        "symptom": symptom,
        "photo": photo,
        "photo_extension": photo_match.group(1),
        "latitude": latitude,
        "longitude": longitude,
        "accuracy_m": accuracy,
        "embedding": embedding,
        "captured_at": captured_at,
        "existing_animal_id": existing_animal_id,
        "ulb_key": ulb_key,
    }


def create_report(value: Any) -> dict[str, Any]:
    report = validate_report(value)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PHOTOS_DIR.mkdir(parents=True, exist_ok=True)
    photo_name = f"{uuid4().hex}.{report['photo_extension']}"
    photo_path = PHOTOS_DIR / photo_name
    created_at = datetime.now(timezone.utc).isoformat()
    report_id = f"RPT-{uuid4().hex[:12].upper()}"
    animal_id = report["existing_animal_id"]
    is_new_animal = animal_id is None

    try:
        with database_connection() as connection:
            if animal_id:
                animal = connection.execute(
                    "SELECT animal_id, animal_type, ulb_key FROM animals WHERE animal_id = ?",
                    (animal_id,),
                ).fetchone()
                if animal is None:
                    raise RequestError(404, "The selected animal record no longer exists.")
                if animal["animal_type"] != report["animal_type"]:
                    raise RequestError(400, "Selected animal type does not match the report.")
                if animal["ulb_key"] != report["ulb_key"]:
                    raise RequestError(400, "Selected animal belongs to a different municipality.")
            else:
                animal_id = f"ANM-{uuid4().hex[:12].upper()}"

            photo_path.write_bytes(report["photo"])
            if is_new_animal:
                connection.execute(
                    """
                    INSERT INTO animals (animal_id, ulb_key, animal_type, description, ward, image_path, embedding, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        animal_id,
                        report["ulb_key"],
                        report["animal_type"],
                        report["description"],
                        report["ward"],
                        photo_name,
                        json.dumps(report["embedding"], separators=(",", ":")),
                        created_at,
                    ),
                )
            connection.execute(
                """
                INSERT INTO reports (
                    report_id, animal_id, ulb_key, image_path, latitude, longitude, accuracy_m,
                    captured_at, ward, description, symptom, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report_id,
                    animal_id,
                    report["ulb_key"],
                    photo_name,
                    report["latitude"],
                    report["longitude"],
                    report["accuracy_m"],
                    report["captured_at"],
                    report["ward"],
                    report["description"],
                    report["symptom"],
                    created_at,
                ),
            )
    except RequestError:
        if photo_path.exists():
            photo_path.unlink()
        raise
    except sqlite3.Error as error:
        if photo_path.exists():
            photo_path.unlink()
        raise RequestError(500, "Report could not be saved.") from error
    except OSError as error:
        if photo_path.exists():
            photo_path.unlink()
        raise RequestError(500, "Report photo could not be saved.") from error

    return {
        "reportId": report_id,
        "animalId": animal_id,
        "status": "Pending review",
        "ulbKey": report["ulb_key"],
        "createdAt": created_at,
        "capturedAt": report["captured_at"],
        "imageUrl": f"/api/photos/{photo_name}",
        "isNewAnimal": is_new_animal,
        "latitude": report["latitude"],
        "longitude": report["longitude"],
        "accuracyMeters": report["accuracy_m"],
    }


def list_sightings(ward: str | None = None, ulb_key: str | None = None) -> list[dict[str, Any]]:
    query = """
        SELECT reports.report_id, reports.animal_id, reports.ulb_key, animals.animal_type, reports.ward,
               reports.latitude, reports.longitude, reports.status, reports.created_at
        FROM reports JOIN animals ON animals.animal_id = reports.animal_id
        WHERE reports.latitude IS NOT NULL AND reports.longitude IS NOT NULL
    """
    parameters: list[str] = []
    if ward:
        query += " AND reports.ward = ?"
        parameters.append(ward)
    if ulb_key:
        if not isinstance(ulb_key, str) or ulb_key not in ALLOWED_ULBS:
            raise RequestError(400, "Unknown municipality.")
        query += " AND reports.ulb_key = ?"
        parameters.append(ulb_key)
    query += " ORDER BY reports.created_at DESC LIMIT 1000"
    with database_connection() as connection:
        rows = connection.execute(query, parameters).fetchall()
    return [dict(row) for row in rows]


def review_reports(report_ids: Any, status: Any, review_note: Any = "") -> dict[str, Any]:
    if (
        not isinstance(report_ids, list)
        or not report_ids
        or len(report_ids) > 100
        or any(not isinstance(report_id, str) or not re.fullmatch(r"RPT-[A-F0-9]{12}", report_id) for report_id in report_ids)
        or len(set(report_ids)) != len(report_ids)
    ):
        raise RequestError(400, "Provide between 1 and 100 unique valid report IDs.")
    if not isinstance(status, str) or status not in {"Verified", "Rejected"}:
        raise RequestError(400, "Review status must be Verified or Rejected.")
    if not isinstance(review_note, str) or len(review_note) > 500:
        raise RequestError(400, "Review note must be 500 characters or fewer.")

    reviewed_at = datetime.now(timezone.utc).isoformat()
    placeholders = ",".join("?" for _ in report_ids)
    with database_connection() as connection:
        existing_ids = {
            row["report_id"]
            for row in connection.execute(
                f"SELECT report_id FROM reports WHERE report_id IN ({placeholders})",
                report_ids,
            ).fetchall()
        }
        missing_ids = set(report_ids).difference(existing_ids)
        if missing_ids:
            raise RequestError(404, "One or more reports were not found.")
        connection.execute(
            f"""
            UPDATE reports
            SET status = ?, reviewed_at = ?, review_note = ?
            WHERE report_id IN ({placeholders})
            """,
            [status, reviewed_at, review_note.strip(), *report_ids],
        )

    return {"reportIds": report_ids, "status": status, "reviewedAt": reviewed_at}


def dashboard_summary(ulb_key: str | None = None) -> dict[str, Any]:
    if ulb_key is not None and (not isinstance(ulb_key, str) or ulb_key not in ALLOWED_ULBS):
        raise RequestError(400, "Unknown municipality.")
    parameters = (ulb_key, ulb_key) * 5
    with database_connection() as connection:
        summary = connection.execute(
            """
            SELECT (SELECT COUNT(*) FROM animals WHERE (? IS NULL OR ulb_key = ?)) AS animals,
                   (SELECT COUNT(*) FROM reports WHERE (? IS NULL OR ulb_key = ?)) AS reports,
                   (SELECT COUNT(*) FROM reports WHERE status = 'Pending review' AND (? IS NULL OR ulb_key = ?)) AS pending_reports,
                   (SELECT COUNT(*) FROM reports WHERE status = 'Verified' AND (? IS NULL OR ulb_key = ?)) AS verified_reports,
                   (SELECT COUNT(*) FROM reports WHERE status = 'Rejected' AND (? IS NULL OR ulb_key = ?)) AS rejected_reports
            """,
            parameters,
        ).fetchone()
    return dict(summary)


class AppHandler(SimpleHTTPRequestHandler):
    server_version = "PashuRaksha/1.0"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, format_string: str, *args: Any) -> None:
        print(f"{self.address_string()} - {format_string % args}")

    def send_json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def read_json_body(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as error:
            raise RequestError(400, "Invalid Content-Length header.") from error
        if length <= 0 or length > MAX_REQUEST_BYTES:
            raise RequestError(413 if length > MAX_REQUEST_BYTES else 400, "Request body is empty or too large.")
        try:
            return json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise RequestError(400, "Request body must contain valid JSON.") from error

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        query = parse_qs(urlsplit(self.path).query)
        try:
            if path == "/api/health":
                with database_connection() as connection:
                    connection.execute("SELECT 1")
                self.send_json(200, {
                    "ok": True,
                    "database": "ok",
                    "geminiConfigured": bool(os.environ.get("GEMINI_API_KEY")),
                })
                return
            if path == "/api/config":
                self.send_json(200, {
                    "mapplsApiKey": os.environ.get("MAPPLS_API_KEY", "").strip(),
                    "googleMapsApiKey": os.environ.get("GOOGLE_MAPS_API_KEY", "").strip(),
                })
                return
            if path == "/api/state":
                self.send_json(200, {"state": read_app_state()})
                return
            if path == "/api/animals":
                ulb_key = query.get("ulbKey", [None])[0]
                if ulb_key is not None and ulb_key not in ALLOWED_ULBS:
                    raise RequestError(400, "Unknown municipality.")
                where_clause = "WHERE animals.ulb_key = ?" if ulb_key else ""
                with database_connection() as connection:
                    rows = connection.execute(
                        f"""
                        SELECT animals.animal_id, animals.ulb_key, animals.animal_type, animals.description, animals.ward,
                               animals.created_at, animals.vaccination_status, animals.sterilization_status,
                               COUNT(reports.report_id) AS sighting_count
                        FROM animals LEFT JOIN reports ON reports.animal_id = animals.animal_id
                        {where_clause}
                        GROUP BY animals.animal_id ORDER BY animals.created_at DESC LIMIT 1000
                        """,
                        (ulb_key,) if ulb_key else (),
                    ).fetchall()
                self.send_json(200, {"animals": [dict(row) for row in rows]})
                return
            animal_match = re.fullmatch(r"/api/animals/(ANM-[A-Z0-9-]{4,80})", path)
            if animal_match:
                with database_connection() as connection:
                    animal = connection.execute(
                        """
                        SELECT animals.animal_id, animals.ulb_key, animals.animal_type, animals.description, animals.ward,
                               animals.created_at, animals.vaccination_status, animals.sterilization_status,
                               COUNT(reports.report_id) AS sighting_count
                        FROM animals LEFT JOIN reports ON reports.animal_id = animals.animal_id
                        WHERE animals.animal_id = ? GROUP BY animals.animal_id
                        """,
                        (animal_match.group(1),),
                    ).fetchone()
                if animal is None:
                    raise RequestError(404, "Animal record not found.")
                self.send_json(200, {"animal": dict(animal)})
                return
            if path == "/api/reports":
                ulb_key = query.get("ulbKey", [None])[0]
                ward = query.get("ward", [None])[0]
                status = query.get("status", [None])[0]
                if ulb_key is not None and ulb_key not in ALLOWED_ULBS:
                    raise RequestError(400, "Unknown municipality.")
                if status is not None and status not in {"Pending review", "Verified", "Rejected"}:
                    raise RequestError(400, "Unknown report status.")
                clauses = []
                parameters = []
                for column, value in (("reports.ulb_key", ulb_key), ("reports.ward", ward), ("reports.status", status)):
                    if value is not None:
                        clauses.append(f"{column} = ?")
                        parameters.append(value)
                where_clause = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                with database_connection() as connection:
                    reports = connection.execute(
                        f"""
                        SELECT reports.report_id, reports.animal_id, reports.ulb_key, animals.animal_type,
                               reports.latitude, reports.longitude, reports.accuracy_m, reports.captured_at,
                               reports.ward, reports.description, reports.symptom, reports.status,
                               reports.reviewed_at, reports.review_note, reports.created_at,
                               '/api/photos/' || reports.image_path AS image_url
                        FROM reports JOIN animals ON animals.animal_id = reports.animal_id
                        {where_clause} ORDER BY reports.created_at DESC LIMIT 1000
                        """,
                        parameters,
                    ).fetchall()
                self.send_json(200, {"reports": [dict(report) for report in reports]})
                return
            if path == "/api/map/sightings":
                ward = query.get("ward", [None])[0]
                ulb_key = query.get("ulbKey", [None])[0]
                self.send_json(200, {"sightings": list_sightings(ward, ulb_key)})
                return
            if path == "/api/dashboard/summary":
                self.send_json(200, {"summary": dashboard_summary(query.get("ulbKey", [None])[0])})
                return
            photo_match = re.fullmatch(r"/api/photos/([a-f0-9]{32}\.(?:jpeg|png|webp))", path)
            if photo_match:
                self.send_photo(PHOTOS_DIR / photo_match.group(1))
                return
            if path in ("/", "/index.html", f"/{APP_FILE.name}"):
                self.send_file(APP_FILE, "text/html; charset=utf-8", no_cache=True)
                return
            if path in STATIC_FILES:
                file_path, content_type = STATIC_FILES[path]
                self.send_file(file_path, content_type)
                return
            self.send_json(404, {"error": "Not found."})
        except RequestError as error:
            self.send_json(error.status, {"error": str(error)})
        except sqlite3.Error as error:
            self.send_json(500, {"error": "App database is unavailable."})

    def do_PUT(self) -> None:
        if urlsplit(self.path).path != "/api/state":
            self.send_json(404, {"error": "Not found."})
            return
        try:
            write_app_state(self.read_json_body())
            self.send_json(200, {"ok": True})
        except RequestError as error:
            self.send_json(error.status, {"error": str(error)})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/animals/match":
            try:
                payload = self.read_json_body()
                if not isinstance(payload, dict):
                    raise RequestError(400, "Match request must be a JSON object.")
                self.send_json(200, {
                    "matches": find_similar_animals(
                        payload.get("embedding"),
                        ulb_key=payload.get("ulbKey", "bmc"),
                    )
                })
            except RequestError as error:
                self.send_json(error.status, {"error": str(error)})
            except (sqlite3.Error, json.JSONDecodeError) as error:
                self.send_json(500, {"error": "Animal matching is unavailable."})
            return
        if path == "/api/reports":
            try:
                report = create_report(self.read_json_body())
                self.send_json(201, {"report": report})
            except RequestError as error:
                self.send_json(error.status, {"error": str(error)})
            return
        if path == "/api/reports/review":
            try:
                payload = self.read_json_body()
                if not isinstance(payload, dict):
                    raise RequestError(400, "Review request must be a JSON object.")
                result = review_reports(
                    payload.get("reportIds"),
                    payload.get("status"),
                    payload.get("reviewNote", ""),
                )
                self.send_json(200, result)
            except RequestError as error:
                self.send_json(error.status, {"error": str(error)})
            except sqlite3.Error:
                self.send_json(500, {"error": "Report review could not be saved."})
            return
        if path != "/api/gemini":
            self.send_json(404, {"error": "Not found."})
            return
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            self.send_json(503, {"error": "Gemini is not configured. Set GEMINI_API_KEY on the server."})
            return
        try:
            payload = self.read_json_body()
            if not isinstance(payload, dict) or not isinstance(payload.get("contents"), list):
                raise RequestError(400, "Gemini request must include a contents array.")
            encoded = json.dumps(payload).encode("utf-8")
            request = urllib.request.Request(
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent",
                data=encoded,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=45) as response:
                    self.send_json(200, json.loads(response.read()))
            except urllib.error.HTTPError as error:
                self.send_json(502, {"error": f"Gemini request failed (HTTP {error.code})."})
            except (urllib.error.URLError, TimeoutError) as error:
                self.send_json(502, {"error": "Gemini service is unavailable."})
        except RequestError as error:
            self.send_json(error.status, {"error": str(error)})
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            self.send_json(502, {"error": "Gemini returned an invalid response."})

    def send_file(self, file_path: Path, content_type: str, no_cache: bool = False) -> None:
        try:
            content = file_path.read_bytes()
        except OSError:
            self.send_json(404, {"error": "App asset not found."})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache" if no_cache else "public, max-age=3600")
        self.end_headers()
        self.wfile.write(content)

    def send_photo(self, file_path: Path) -> None:
        content_types = {
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
        }
        try:
            content = file_path.read_bytes()
        except OSError:
            self.send_json(404, {"error": "Report photo not found."})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_types[file_path.suffix])
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        self.wfile.write(content)


def main() -> None:
    if not APP_FILE.is_file():
        raise SystemExit(f"App HTML file not found: {APP_FILE}")
    port = int(os.environ.get("PASHURAKSHA_PORT", "8765"))
    server = ThreadingHTTPServer(("127.0.0.1", port), AppHandler)
    print(f"PashuRaksha is running at http://127.0.0.1:{port}", flush=True)
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping PashuRaksha.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
