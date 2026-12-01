# PashuRaksha Odisha

Mobile-first animal sighting and municipal review app for Odisha Urban Local Bodies. Citizens capture a photo with the device camera, attach a ward and available GPS location, and submit a report to the local Python/SQLite backend. Staff can review submitted reports, inspect map sightings, and view municipality-level report totals.

## Features

- Camera-only report capture opens a full-screen viewfinder and requires the rear-facing camera; there is no photo-upload picker or front-camera fallback.
- GPS is requested at capture time. Reports can still be submitted with a ward if GPS is unavailable.
- SQLite persistence for animal records, reports, photos, and review status.
- Ward and municipality filtering for reports and geotagged sightings.
- Optional Mappls live map (or Google Maps if configured) with the original vector map as a fallback.
- Coarse photo-color similarity suggestions. These are not face recognition, proof of identity, or health assessments.
- Optional Gemini-powered general information proxy; AI output is not medical advice.
- English/Odia UI, mobile and desktop layouts, local state persistence, and installable PWA assets.

## Run locally

From this folder, run:

```powershell
py .\server.py
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765).

Optional environment variables can be set before starting the server:

```powershell
$env:MAPPLS_API_KEY = "YOUR_RESTRICTED_MAPPLS_WEB_MAPS_KEY"
$env:GEMINI_API_KEY = "YOUR_SERVER_SIDE_GEMINI_KEY"
py .\server.py
```

The Mappls static key is sent to the browser for the Web Maps SDK, so restrict it to authorized application domains in the Mappls Console. If `MAPPLS_API_KEY` is absent, the app can use `GOOGLE_MAPS_API_KEY` instead. Keep the Gemini key server-side. Never commit keys to source control or HTML. The app does not use a face-recognition API/key; visual similarity is only a rough suggestion.

The server stores local state in `data\app-state.json` and reports, animal records, and captured photos in `data\app.db` and `data\photos`. The development server binds to loopback (`127.0.0.1`) and has no user authentication; do not expose it directly to the internet or use it for production records.

## Backend API

- `GET /api/health`, `GET /api/config`
- `GET /api/state`, `PUT /api/state`
- `GET /api/reports` with optional `ulbKey`, `ward`, and `status` filters
- `POST /api/reports`, `POST /api/reports/review`
- `GET /api/animals`, `POST /api/animals/match`
- `GET /api/map/sightings`, `GET /api/dashboard/summary`
- `POST /api/gemini`

## Install on a phone

For local development, open the app on the same device at `http://127.0.0.1:8765`. Camera and location access require a secure context (HTTPS, or localhost). For use across devices, deploy behind HTTPS with authentication and appropriate database/photo storage.

## Run backend tests

```powershell
py -m unittest .\test_server.py
```
