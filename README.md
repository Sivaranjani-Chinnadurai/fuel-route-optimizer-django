# Fuel Route Optimizer API (Django 6)

A high-performance Django REST API that calculates driving routes between any two locations in the USA, selects the **cost-optimal fuel stops** along the route from the OPIS truckstop dataset (respecting a **500-mile maximum vehicle range** and **10 MPG** fuel efficiency), returns total fuel expenditure, and provides both a **GeoJSON FeatureCollection** and an **interactive Leaflet map**.

---

## Key Features & Architecture

1. **Minimal External API Calls (1 call ideal, 0 on cache hits)**
   - **Routing (`OSRM`)**: Uses the free public OpenStreetMap Routing Machine (`https://router.project-osrm.org/route/v1/driving/...`) in **a single HTTP call** (`overview=full&geometries=geojson`) to retrieve road-following route geometry, total distance, and duration.
   - **Geocoding (`Local US Place Index` + `Photon/Nominatim` fallback)**:
     - `"City, State"`, 5-digit US ZIP codes, and `"lat,lon"` inputs resolve **offline in < 1 ms** using a prebuilt GeoNames/pgeocode US place index (**0 external geocoding calls**).
     - Arbitrary US street addresses fall back to Komoot Photon (with OpenStreetMap Nominatim backup) and are cached locally, keeping total external API calls per request at **1–3** (typically **1**).
   - **US-Only Validation**: Rejects locations outside the United States with `400 Bad Request`.

2. **Fast Spatial Corridor Matching (< 15 ms)**
   - During data ingestion (`python manage.py load_fuel_stations`), OPIS stations are filtered to US states, deduplicated by `OPIS Truckstop ID` (keeping the lowest retail price), geocoded offline via `pgeocode`, and stored in SQLite with spatial/price indexes.
   - At query time, stations are indexed in an in-memory **0.5° × 0.5° spatial grid** (`StationSpatialIndex`) and projected onto resampled route segments to compute exact `mile_marker` and perpendicular `distance_from_route_miles`.
   - If any sparse highway stretch exceeds 500 miles within the default 15-mile corridor, the corridor locally widens (35 mi → 60 mi) to bridge the gap automatically.

3. **Optimal Refueling Algorithm (Dijkstra DP with Stop-Penalty Tradeoff)**
   - Vehicle parameters: `max_range = 500 miles`, `mpg = 10.0`, `tank_capacity = 50.0 gallons`.
   - Uses a **Dijkstra dynamic programming** solver over candidate corridor stations:
     - Evaluates reaching the destination directly, partial-filling just enough to reach a strictly cheaper station ahead with 0 remaining range, or filling to 50 gallons before prices rise.
     - Applies a configurable per-stop inconvenience penalty (`stop_penalty_usd`, default `$3.00`) so the route avoids unrealistic micro-stops (e.g., 1–5 gallon top-ups for tiny per-gallon savings) while capturing all meaningful price drops.
   - Reports both `total_fuel_cost_at_stops_usd` (money spent at en-route stops given `initial_tank_gallons`, default `50.0`) and `total_trip_fuel_cost_usd` (full trip consumption of `distance_miles / 10` gallons). Setting `initial_fuel_gallons=0` purchases 100% of consumed fuel at stops.

---

## Project Structure

```text
BackendDjango/
├── config/                  # Django 6 settings, URLs, WSGI/ASGI
├── routing/
│   ├── management/commands/
│   │   └── load_fuel_stations.py   # OPIS CSV ingestion & offline geocoding
│   ├── migrations/
│   ├── services/
│   │   ├── geocoder.py      # Offline-first US geocoding + Photon/Nominatim
│   │   ├── optimizer.py     # Corridor projection + optimal refueling solver
│   │   ├── osrm.py          # Single-call OSRM client + polyline encoder
│   │   ├── planner.py       # Route orchestration, GeoJSON map & caching
│   │   ├── station_index.py # In-memory 0.5° spatial grid index
│   │   └── us_places.py     # GeoNames/pgeocode US city & ZIP lookup
│   ├── templates/routing/
│   │   └── map.html         # Interactive Leaflet map view
│   ├── models.py            # FuelStation model
│   ├── serializers.py       # DRF input validation
│   ├── tests.py             # Unit & integration test suite
│   ├── urls.py
│   └── views.py
├── data/                    # Place fuel-prices-for-be-assessment.csv here
├── postman_collection.json  # Ready-to-import Postman collection + Visualizer
├── requirements.txt
└── manage.py
```

---

## Setup & Installation

```powershell
# 1. Create and activate a virtual environment (Python 3.12+ required for Django 6.1)
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Copy the CSV dataset into data/ (so it stays inside your Git repo)
Copy-Item "$HOME\Downloads\fuel-prices-for-be-assessment.csv" .\data\fuel-prices-for-be-assessment.csv

# 4. Run migrations
python manage.py migrate

# 5. Load & geocode US fuel stations into SQLite (~1-3 seconds offline)
python manage.py load_fuel_stations

# 6. Run unit & integration tests
python manage.py test

# 7. Start the development server
python manage.py runserver
```

*(Note: `load_fuel_stations` also checks `~/Downloads/fuel-prices-for-be-assessment.csv` automatically if `data/fuel-prices-for-be-assessment.csv` is not yet copied. Pass `--skip-remote-geocode` if running completely offline.)*

---

## API Endpoints

### 1. Plan Optimal Fuel Route
- **`POST /api/route/`** or **`GET /api/route/?start=...&finish=...`**

**Request Body (`POST`):**
```json
{
  "start": "New York, NY",
  "finish": "Los Angeles, CA",
  "corridor_miles": 15.0,
  "initial_fuel_gallons": 50.0,
  "include_geometry": true
}
```

**Response (`200 OK`):**
- `start`, `finish`: Resolved coordinates and display names
- `route`: `distance_miles`, `duration_minutes`, `duration_human`, `encoded_polyline`, `map_url`
- `fuel_summary`: `total_gallons_consumed`, `total_gallons_purchased_at_stops`, `total_fuel_cost_at_stops_usd`, `total_trip_fuel_cost_usd`, `stops_count`, etc.
- `fuel_stops`: Ordered list of optimal stops with `opis_id`, `name`, `address`, `city`, `state`, `retail_price_per_gallon`, `mile_marker`, `gallons_purchased`, `fuel_cost_usd`
- `map`: GeoJSON `FeatureCollection` (route `LineString` + Start/Finish/Fuel Stop `Point`s)
- `meta`: `external_api_calls` breakdown (`geocoding`, `routing`, `total`), `execution_time_ms`, `cached`

### 2. Interactive Map View
- **`GET /api/route/map/?start=New%20York,%20NY&finish=Los%20Angeles,%20CA`**
- Renders a full-screen interactive Leaflet map with route polyline, Start/Finish markers, numbered fuel stop pins with popups, and a live cost summary bar.

### 3. Inspect Loaded Fuel Stations
- **`GET /api/stations/?state=TX&max_price=2.90&limit=20`**

### 4. Health Check
- **`GET /api/health/`**

---

## Postman & Loom Demo Guide

1. Import `postman_collection.json` into Postman.
2. Run **1. Health Check** to show the loaded US fuel stations in SQLite.
3. Run **2. Plan Optimal Route (New York, NY -> Los Angeles, CA)**:
   - Highlight `meta.external_api_calls.total` (`1` call on first run, `0` cached).
   - Click the **Visualize** tab in Postman to display the interactive Leaflet map directly inside Postman.
   - Click `route.map_url` in the JSON response to open the standalone interactive map in your browser.
4. Run **4. Plan Route via GET (Empty Starting Tank)** or **5. Short Route Within 500mi Range** and **8. Validation Error (Outside USA)** to demonstrate edge cases.
5. Briefly walk through `routing/management/commands/load_fuel_stations.py`, `routing/services/station_index.py`, `routing/services/osrm.py`, and `routing/services/optimizer.py`.
