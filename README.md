# Fuel Route Optimizer API

A high-performance **Django 6** & **Django REST Framework** service that computes road-following US driving routes in a **single external routing call**, selects **cost-optimal fuel stops** from OPIS truckstop pricing within a **500-mile range (10 MPG)**, calculates total fuel expenditure, and returns both a **GeoJSON `FeatureCollection`** and an **interactive Leaflet map**.

---

## Highlights

- **Minimal External API Calls (1 call typical, 0 on cache hits):**
  - **Routing (`OSRM`)**: Fetches full driving geometry, distance, and duration in **one HTTP call** (`overview=full&geometries=geojson`).
  - **Offline-First US Geocoding**: Resolves `"City, ST"`, 5-digit US ZIP codes, and `"lat,lon"` strings locally in `< 1 ms` via a GeoNames/`pgeocode` US index (`0` external calls). Unstructured street addresses fall back to Komoot Photon (with Nominatim backup) and are cached.
  - **Strict US Validation**: Rejects non-US inputs with `400 Bad Request`.
- **Fast Spatial Corridor Lookup (`< 15 ms`):**
  - Pre-geocoded stations are loaded into an in-memory **0.5° × 0.5° spatial grid** (`StationSpatialIndex`) and projected onto resampled route segments to compute exact `mile_marker` and perpendicular `distance_from_route_miles`.
  - Automatically widens the search corridor locally (`15 mi` → `35 mi` → `60 mi`) across sparse highway stretches exceeding the 500-mile tank range.
- **Dijkstra Dynamic Programming Refueling Solver:**
  - Models vehicle physics (`500 miles` max range, `10.0 MPG`, `50.0 gallon` tank) over sorted corridor stations.
  - Evaluates reaching the finish directly, partial-filling to arrive empty at a strictly cheaper station ahead, or filling to capacity (`50.0 gal`) before prices climb.
  - Applies a tunable per-stop penalty (`stop_penalty_usd`, default `$3.00`) to avoid impractical 1–5 gallon micro-stops while capturing every meaningful price drop.
- **Interactive Visualization:**
  - Returns an encoded polyline, GeoJSON `FeatureCollection`, and a standalone Leaflet map endpoint (`/api/route/map/`) plus a ready-to-import Postman collection with an embedded Leaflet Visualizer.

---

## Architecture

```mermaid
flowchart LR
    A["Client Request (start, finish)"] --> B["US Geocoder (Local GeoNames / Photon fallback)"]
    B --> C["OSRM Driving Route (1 HTTP Call + Cache)"]
    C --> D["0.5 deg Spatial Grid + Segment Projection"]
    D --> E["Dijkstra DP Fuel Stop Optimizer (500 mi / 10 MPG)"]
    E --> F["JSON + GeoJSON + Leaflet Map URL"]
```

### Data & Optimization Pipeline

1. **Data Ingestion (`manage.py load_fuel_stations`)**
   - Reads `data/fuel-prices-for-be-assessment.csv` (falls back to `~/Downloads/fuel-prices-for-be-assessment.csv` or `FUEL_PRICES_CSV_PATH`).
   - Filters to US states (50 states + DC), deduplicates by `OPIS Truckstop ID` retaining the lowest `Retail Price`, and resolves city coordinates offline via `pgeocode` (with optional Photon/Nominatim fallback).
2. **Single-Call Routing (`routing/services/osrm.py`)**
   - Queries `router.project-osrm.org` once per uncached `(start, finish)` coordinate pair and caches the decoded coordinates, distance, duration, and precision-5 polyline.
3. **Corridor Projection (`routing/services/station_index.py` & `optimizer.py`)**
   - Queries bounding cells along the route, computes exact `mile_marker` along the polyline, and widens sparse gaps automatically if any segment exceeds 500 miles.
4. **Refueling Optimization (`routing/services/optimizer.py`)**
   - Runs Dijkstra DP over station states `(node, remaining_fuel)` and returns ordered `fuel_stops`, `total_fuel_cost_at_stops_usd`, and `total_trip_fuel_cost_usd`.

---

## Project Structure

```text
fuel-route-optimizer-django/
├── config/
│   ├── settings.py                 # Django 6 settings, cache, vehicle constants & env config
│   ├── urls.py
│   ├── asgi.py
│   └── wsgi.py
├── routing/
│   ├── management/commands/
│   │   └── load_fuel_stations.py   # OPIS CSV ingestion & offline geocoding command
│   ├── migrations/
│   ├── services/
│   │   ├── geocoder.py             # Offline-first US geocoding + Photon/Nominatim fallback
│   │   ├── optimizer.py            # Corridor projection & Dijkstra DP refueling solver
│   │   ├── osrm.py                 # Single-call OSRM client & polyline encoder
│   │   ├── planner.py              # End-to-end route orchestration, GeoJSON & caching
│   │   ├── station_index.py        # In-memory 0.5 deg spatial grid index
│   │   └── us_places.py            # GeoNames/pgeocode US city, state & ZIP index
│   ├── templates/routing/
│   │   └── map.html                # Interactive Leaflet map template
│   ├── models.py                   # FuelStation model with spatial & price indexes
│   ├── serializers.py              # DRF request validation
│   ├── tests.py                    # Unit & integration test suite
│   ├── urls.py
│   └── views.py                    # API endpoints & HTML map view
├── data/
│   └── fuel-prices-for-be-assessment.csv
├── postman_collection.json         # Postman collection with Leaflet Visualizer
├── requirements.txt
├── .env.example
└── manage.py
```

---

## Quickstart

### Prerequisites
- **Python 3.12+** (tested on Python 3.13 + Django 6.1.4)

### 1. Setup & Run (Windows PowerShell)

```powershell
# Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# Install dependencies
pip install -r requirements.txt

# Apply database migrations
python manage.py migrate

# Load & geocode US fuel stations from data/fuel-prices-for-be-assessment.csv
python manage.py load_fuel_stations

# Run the test suite
python manage.py test

# Start the development server
python manage.py runserver
```

### 1b. Setup & Run (macOS / Linux)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py load_fuel_stations
python manage.py test
python manage.py runserver
```

### Management Command Options

```text
python manage.py load_fuel_stations [--csv PATH] [--skip-remote-geocode] [--clear]
```

| Flag | Description |
| :--- | :--- |
| `--csv PATH` | Override CSV file path (defaults to `FUEL_PRICES_CSV_PATH` or `data/fuel-prices-for-be-assessment.csv`). |
| `--skip-remote-geocode` | Use offline `pgeocode` lookup only; skip Photon/Nominatim fallback for unmatched towns. |
| `--clear` | Delete existing `FuelStation` records before importing. |

---

## Configuration

Copy `.env.example` to `.env` if you want to customize runtime defaults:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `DJANGO_SECRET_KEY` | dev key | Django cryptographic secret key |
| `DJANGO_DEBUG` | `True` | Enable/disable Django debug mode |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1,*` | Comma-separated allowed hostnames |
| `OSRM_BASE_URL` | `https://router.project-osrm.org` | OSRM routing server base URL |
| `PHOTON_BASE_URL` | `https://photon.komoot.io/api/` | Photon geocoder endpoint |
| `NOMINATIM_BASE_URL` | `https://nominatim.openstreetmap.org` | Nominatim backup geocoder endpoint |
| `NOMINATIM_USER_AGENT` | `FuelRouteOptimizer/1.0 (...)` | Custom User-Agent for upstream geocoders |
| `EXTERNAL_API_TIMEOUT_SECONDS` | `15` | HTTP timeout for OSRM / geocoder calls |
| `FUEL_PRICES_CSV_PATH` | `data/fuel-prices-for-be-assessment.csv` | Path to OPIS fuel price CSV |

---

## API Reference

### 1. Plan Optimal Fuel Route

**`POST /api/route/`** or **`GET /api/route/?start=...&finish=...`**

#### Request Parameters

| Field | Type | Required | Default | Constraints / Notes |
| :--- | :--- | :---: | :---: | :--- |
| `start` | `string \| object` | Yes | — | `"City, ST"`, US address, 5-digit ZIP, or `{"lat": ..., "lon": ...}` |
| `finish` | `string \| object` | Yes | — | `"City, ST"`, US address, 5-digit ZIP, or `{"lat": ..., "lon": ...}` |
| `corridor_miles` | `float` | No | `15.0` | `1.0` – `60.0` miles from route polyline |
| `initial_fuel_gallons` | `float` | No | `50.0` | `0.0` – `50.0` gallons (`50.0` = full tank at departure) |
| `stop_penalty_usd` | `float` | No | `3.0` | `0.0` – `25.0` USD penalty per stop to avoid micro-top-ups |
| `include_geometry` | `boolean` | No | `true` | Include full GeoJSON route `LineString` & encoded polyline |

#### Example Request

```bash
curl -X POST http://127.0.0.1:8000/api/route/ \
  -H "Content-Type: application/json" \
  -d '{
    "start": "New York, NY",
    "finish": "Los Angeles, CA"
  }'
```

#### Example Response (`200 OK`)

```json
{
  "start": {
    "query": "New York, NY",
    "display_name": "New York, NY",
    "latitude": 40.7143,
    "longitude": -74.006,
    "source": "local_city_index"
  },
  "finish": {
    "query": "Los Angeles, CA",
    "display_name": "Los Angeles, CA",
    "latitude": 34.0522,
    "longitude": -118.2437,
    "source": "local_city_index"
  },
  "route": {
    "distance_miles": 2798.99,
    "duration_minutes": 2987.0,
    "duration_human": "49h 47m",
    "encoded_polyline": "...",
    "map_url": "http://127.0.0.1:8000/api/route/map/?start=New+York%2C+NY&finish=Los+Angeles%2C+CA"
  },
  "fuel_summary": {
    "vehicle_max_range_miles": 500.0,
    "vehicle_mpg": 10.0,
    "tank_capacity_gallons": 50.0,
    "initial_tank_gallons": 50.0,
    "total_gallons_consumed": 279.9,
    "total_gallons_purchased_at_stops": 229.9,
    "total_fuel_cost_at_stops_usd": 698.9,
    "total_trip_fuel_cost_usd": 852.85,
    "initial_fuel_reference_price_usd": 3.079,
    "stops_count": 7,
    "candidate_stations_considered": 266,
    "corridor_miles_used": 15.0,
    "cheapest_station_on_route": {
      "opis_id": 68368,
      "name": "AKAL TRAVEL CENTER",
      "city": "Waco",
      "state": "NE",
      "retail_price_per_gallon": 2.799,
      "mile_marker": 1336.01
    },
    "currency": "USD"
  },
  "fuel_stops": [
    {
      "stop_number": 1,
      "opis_id": 72445,
      "name": "SHEETZ #639",
      "address": "I-80 Exit 223",
      "city": "Youngstown",
      "state": "OH",
      "latitude": 41.077573,
      "longitude": -80.680313,
      "retail_price_per_gallon": 3.059,
      "mile_marker": 395.43,
      "distance_from_route_miles": 4.88,
      "gallons_purchased": 35.39,
      "fuel_cost_usd": 108.26,
      "tank_gallons_on_arrival": 10.457,
      "tank_gallons_on_departure": 45.847
    }
  ],
  "map": {
    "type": "FeatureCollection",
    "features": []
  },
  "meta": {
    "external_api_calls": {
      "geocoding": 0,
      "routing": 1,
      "total": 1
    },
    "execution_time_ms": 420.5,
    "cached": false
  }
}
```

#### Error Responses

| Status | `error` Code | Cause |
| :--- | :--- | :--- |
| `400 Bad Request` | `validation_error` / `geocoding_error` / `route_not_found` | Missing/invalid fields, unrecognized location, location outside the USA, or no driving route |
| `422 Unprocessable Entity` | `optimization_error` | No feasible fueling sequence within the 500-mile tank range |
| `502 Bad Gateway` | `upstream_service_error` | Upstream OSRM or geocoding service unreachable/timed out |

---

### 2. Interactive Map View

**`GET /api/route/map/?start=New%20York,%20NY&finish=Los%20Angeles,%20CA`**

Renders a standalone interactive **Leaflet** map showing the driving polyline, Start/Finish pins, numbered fuel stop markers with price/gallon/cost popups, and a live summary banner. Supports optional `corridor_miles` and `initial_fuel_gallons` query parameters.

---

### 3. Fuel Station Directory

**`GET /api/stations/`**

Inspect loaded US fuel stations stored in SQLite.

| Query Param | Description | Default |
| :--- | :--- | :--- |
| `state` | Filter by 2-letter US state code (e.g., `TX`) | — |
| `city` | Case-insensitive partial city match | — |
| `max_price` | Maximum `retail_price` (USD/gal) | — |
| `limit` | Number of stations returned (`1` – `200`) | `50` |

---

### 4. Health Check

**`GET /api/health/`**

Returns service readiness and the count of loaded and geocoded US fuel stations:

```json
{
  "status": "ok",
  "loaded_us_stations": 6626,
  "geocoded_us_stations": 6626
}
```

---

## Postman Collection

Import [`postman_collection.json`](./postman_collection.json) into Postman (`base_url` defaults to `http://127.0.0.1:8000`). Request **2** includes a **Postman Visualizer** script that renders an interactive Leaflet map directly inside Postman's **Visualize** tab.

---

## Running Tests

```powershell
python manage.py test
```

The test suite (`routing/tests.py`) validates CSV parsing and deduplication, offline geocoding, US boundary validation, Dijkstra DP refueling edge cases, and end-to-end API responses with mocked upstream OSRM calls.
