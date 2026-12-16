"""In-memory 0.5-degree spatial grid index for fast corridor station lookups."""

from __future__ import annotations

import math
import threading
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterable, Optional

from routing.models import FuelStation

GRID_STEP_DEGREES = 0.5


@dataclass(frozen=True, slots=True)
class StationRecord:
    """Lightweight immutable representation of a geocoded fuel station."""

    opis_id: int
    name: str
    address: str
    city: str
    state: str
    retail_price: float
    latitude: float
    longitude: float


class StationSpatialIndex:
    """Spatial grid index allowing sub-millisecond corridor candidate queries."""

    def __init__(self, stations: Iterable[StationRecord]) -> None:
        self.stations: list[StationRecord] = list(stations)
        self.grid: dict[tuple[int, int], list[StationRecord]] = defaultdict(list)
        for st in self.stations:
            cell = (
                math.floor(st.latitude / GRID_STEP_DEGREES),
                math.floor(st.longitude / GRID_STEP_DEGREES),
            )
            self.grid[cell].append(st)

    @classmethod
    def from_database(cls) -> "StationSpatialIndex":
        """Load all geocoded FuelStation rows from the database into memory."""
        qs = FuelStation.objects.filter(
            latitude__isnull=False,
            longitude__isnull=False,
        ).values_list(
            "opis_id",
            "name",
            "address",
            "city",
            "state",
            "retail_price",
            "latitude",
            "longitude",
        )
        records = [
            StationRecord(
                opis_id=row[0],
                name=row[1],
                address=row[2],
                city=row[3],
                state=row[4],
                retail_price=float(row[5]),
                latitude=float(row[6]),
                longitude=float(row[7]),
            )
            for row in qs
        ]
        return cls(records)

    def query_corridor(
        self,
        route_coords_lon_lat: list[list[float]] | list[tuple[float, float]],
        radius_miles: float,
    ) -> list[StationRecord]:
        """Return deduplicated candidate stations within grid cells near the route."""
        if not route_coords_lon_lat or not self.stations:
            return []

        # 0.5 deg lon at 49N is ~22 miles; ceiling ensures no cell within radius_miles is missed
        cell_radius = max(1, math.ceil(radius_miles / 22.0))
        visited_cells: set[tuple[int, int]] = set()
        route_cells: set[tuple[int, int]] = set()

        prev_lat: Optional[float] = None
        prev_lon: Optional[float] = None

        for lon, lat in route_coords_lon_lat:
            if prev_lat is not None and prev_lon is not None:
                # Interpolate long straight segments (> 0.25 deg) so intermediate grid cells aren't skipped
                dlat = lat - prev_lat
                dlon = lon - prev_lon
                max_delta = max(abs(dlat), abs(dlon))
                if max_delta > 0.25:
                    steps = math.ceil(max_delta / 0.25)
                    for step in range(1, steps):
                        frac = step / steps
                        ilat = prev_lat + dlat * frac
                        ilon = prev_lon + dlon * frac
                        route_cells.add(
                            (
                                math.floor(ilat / GRID_STEP_DEGREES),
                                math.floor(ilon / GRID_STEP_DEGREES),
                            )
                        )
            route_cells.add(
                (
                    math.floor(lat / GRID_STEP_DEGREES),
                    math.floor(lon / GRID_STEP_DEGREES),
                )
            )
            prev_lat, prev_lon = lat, lon

        for lat_cell, lon_cell in route_cells:
            for dlat in range(-cell_radius, cell_radius + 1):
                for dlon in range(-cell_radius, cell_radius + 1):
                    visited_cells.add((lat_cell + dlat, lon_cell + dlon))

        seen_ids: set[int] = set()
        candidates: list[StationRecord] = []
        for cell in visited_cells:
            for st in self.grid.get(cell, ()):
                if st.opis_id not in seen_ids:
                    seen_ids.add(st.opis_id)
                    candidates.append(st)

        return candidates


_index_lock = threading.Lock()
_index_singleton: Optional[StationSpatialIndex] = None


def get_station_index() -> StationSpatialIndex:
    """Return the cached in-memory StationSpatialIndex, building it if needed."""
    global _index_singleton
    if _index_singleton is None:
        with _index_lock:
            if _index_singleton is None:
                _index_singleton = StationSpatialIndex.from_database()
    return _index_singleton


def invalidate_station_index() -> None:
    """Clear the cached StationSpatialIndex (e.g., after reloading CSV data)."""
    global _index_singleton
    with _index_lock:
        _index_singleton = None


def set_station_index_for_tests(index: Optional[StationSpatialIndex]) -> None:
    """Inject a custom StationSpatialIndex in unit tests."""
    global _index_singleton
    with _index_lock:
        _index_singleton = index
