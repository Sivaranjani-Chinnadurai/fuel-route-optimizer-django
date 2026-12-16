"""Management command to ingest and geocode US fuel stations from the OPIS CSV."""

from __future__ import annotations

import csv
import time
from pathlib import Path
from typing import Optional

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from routing.models import FuelStation
from routing.services.station_index import invalidate_station_index
from routing.services.us_places import (
    US_STATES,
    get_us_place_index,
    is_within_us_bounds,
    normalize_state,
)


def _remote_geocode_city_state(
    city: str,
    state: str,
    session: requests.Session,
) -> Optional[tuple[float, float]]:
    """Fallback geocoding via Photon (with Nominatim backup) for unmatched rural towns."""
    query = f"{city}, {state}, USA"
    try:
        resp = session.get(
            settings.PHOTON_BASE_URL,
            params={"q": query, "limit": 5},
            timeout=10,
        )
        if resp.status_code == 200:
            data = resp.json()
            for feature in data.get("features", []):
                props = feature.get("properties", {})
                if str(props.get("countrycode", "")).upper() != "US":
                    continue
                lon, lat = feature["geometry"]["coordinates"]
                if is_within_us_bounds(float(lat), float(lon)):
                    return float(lat), float(lon)
    except requests.RequestException:
        pass

    try:
        resp = session.get(
            f"{settings.NOMINATIM_BASE_URL}/search",
            params={"q": query, "countrycodes": "us", "format": "json", "limit": 1},
            timeout=10,
        )
        if resp.status_code == 200:
            results = resp.json()
            if results:
                lat = float(results[0]["lat"])
                lon = float(results[0]["lon"])
                if is_within_us_bounds(lat, lon):
                    return lat, lon
    except (requests.RequestException, ValueError, KeyError, IndexError):
        pass

    return None


class Command(BaseCommand):
    """Load deduplicated US fuel stations from CSV and resolve coordinates."""

    help = "Load OPIS fuel stations from CSV into the database and geocode US cities."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--csv",
            type=str,
            default="",
            help="Path to fuel prices CSV file (defaults to settings.FUEL_PRICES_CSV_PATH).",
        )
        parser.add_argument(
            "--skip-remote-geocode",
            action="store_true",
            help="Only use offline pgeocode lookup; do not call Photon/Nominatim for unmatched towns.",
        )
        parser.add_argument(
            "--clear",
            action="store_true",
            help="Delete existing FuelStation rows before loading.",
        )

    def handle(self, *args, **options) -> None:
        csv_path = Path(options["csv"]) if options["csv"] else Path(settings.FUEL_PRICES_CSV_PATH)
        if not csv_path.exists():
            raise CommandError(
                f"CSV file not found at '{csv_path}'. "
                "Place fuel-prices-for-be-assessment.csv in data/ or pass --csv <path>."
            )

        self.stdout.write(f"Reading fuel dataset from {csv_path}...")

        deduped: dict[int, dict] = {}
        skipped_non_us = 0
        skipped_invalid = 0

        with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                try:
                    opis_id = int(str(row["OPIS Truckstop ID"]).strip())
                    price = float(str(row["Retail Price"]).strip())
                except (KeyError, TypeError, ValueError):
                    skipped_invalid += 1
                    continue

                state_raw = str(row.get("State", "")).strip()
                state_code = normalize_state(state_raw)
                if not state_code or state_code not in US_STATES:
                    skipped_non_us += 1
                    continue

                city = " ".join(str(row.get("City", "")).strip().split())
                name = " ".join(str(row.get("Truckstop Name", "")).strip().split())
                address = " ".join(str(row.get("Address", "")).strip().split())
                rack_raw = str(row.get("Rack ID", "")).strip()
                rack_id = int(rack_raw) if rack_raw.isdigit() else None

                existing = deduped.get(opis_id)
                if existing is None or price < existing["retail_price"]:
                    deduped[opis_id] = {
                        "opis_id": opis_id,
                        "name": name,
                        "address": address,
                        "city": city,
                        "state": state_code,
                        "rack_id": rack_id,
                        "retail_price": price,
                    }

        self.stdout.write(
            f"Parsed {len(deduped)} unique US stations "
            f"(skipped {skipped_non_us} non-US rows, {skipped_invalid} invalid rows)."
        )

        place_index = get_us_place_index()
        unique_cities = {(item["city"], item["state"]) for item in deduped.values()}
        city_coords: dict[tuple[str, str], tuple[float, float]] = {}
        unmatched_cities: list[tuple[str, str]] = []

        for city, state in sorted(unique_cities):
            coords = place_index.lookup_city_state(city, state, allow_fuzzy=True)
            if coords is not None:
                city_coords[(city, state)] = coords
            else:
                unmatched_cities.append((city, state))

        self.stdout.write(
            f"Offline geocoder matched {len(city_coords)}/{len(unique_cities)} unique US cities."
        )

        if unmatched_cities and not options["skip_remote_geocode"]:
            self.stdout.write(
                f"Resolving {len(unmatched_cities)} remaining cities via Photon/Nominatim..."
            )
            session = requests.Session()
            session.headers.update({"User-Agent": settings.NOMINATIM_USER_AGENT})
            for city, state in unmatched_cities:
                coords = _remote_geocode_city_state(city, state, session)
                if coords is not None:
                    city_coords[(city, state)] = coords
                time.sleep(0.15)

        stations_to_save: list[FuelStation] = []
        missing_coords_count = 0

        for item in deduped.values():
            coords = city_coords.get((item["city"], item["state"]))
            lat = coords[0] if coords else None
            lon = coords[1] if coords else None
            if coords is None:
                missing_coords_count += 1

            stations_to_save.append(
                FuelStation(
                    opis_id=item["opis_id"],
                    name=item["name"],
                    address=item["address"],
                    city=item["city"],
                    state=item["state"],
                    rack_id=item["rack_id"],
                    retail_price=item["retail_price"],
                    latitude=lat,
                    longitude=lon,
                )
            )

        with transaction.atomic():
            if options["clear"]:
                FuelStation.objects.all().delete()

            existing_map = {
                st.opis_id: st
                for st in FuelStation.objects.filter(
                    opis_id__in=[s.opis_id for s in stations_to_save]
                )
            }
            to_create: list[FuelStation] = []
            to_update: list[FuelStation] = []

            for station in stations_to_save:
                existing_obj = existing_map.get(station.opis_id)
                if existing_obj is None:
                    to_create.append(station)
                else:
                    existing_obj.name = station.name
                    existing_obj.address = station.address
                    existing_obj.city = station.city
                    existing_obj.state = station.state
                    existing_obj.rack_id = station.rack_id
                    existing_obj.retail_price = station.retail_price
                    existing_obj.latitude = station.latitude
                    existing_obj.longitude = station.longitude
                    to_update.append(existing_obj)

            if to_create:
                FuelStation.objects.bulk_create(to_create, batch_size=500)
            if to_update:
                FuelStation.objects.bulk_update(
                    to_update,
                    ["name", "address", "city", "state", "rack_id", "retail_price", "latitude", "longitude"],
                    batch_size=500,
                )

        invalidate_station_index()

        self.stdout.write(
            self.style.SUCCESS(
                f"Done! Created {len(to_create)}, updated {len(to_update)} US fuel stations "
                f"({len(stations_to_save) - missing_coords_count} geocoded, {missing_coords_count} missing coords)."
            )
        )
