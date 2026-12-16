"""Offline US city/state and ZIP code coordinate lookup powered by GeoNames/pgeocode."""

from __future__ import annotations

import difflib
import logging
import re
import threading
from collections import defaultdict
from typing import Optional

logger = logging.getLogger(__name__)

US_STATES: set[str] = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
    "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
    "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
    "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI",
    "WY",
}

US_STATE_NAMES: dict[str, str] = {
    "alabama": "AL",
    "alaska": "AK",
    "arizona": "AZ",
    "arkansas": "AR",
    "california": "CA",
    "colorado": "CO",
    "connecticut": "CT",
    "delaware": "DE",
    "district of columbia": "DC",
    "washington dc": "DC",
    "washington d c": "DC",
    "florida": "FL",
    "georgia": "GA",
    "hawaii": "HI",
    "idaho": "ID",
    "illinois": "IL",
    "indiana": "IN",
    "iowa": "IA",
    "kansas": "KS",
    "kentucky": "KY",
    "louisiana": "LA",
    "maine": "ME",
    "maryland": "MD",
    "massachusetts": "MA",
    "michigan": "MI",
    "minnesota": "MN",
    "mississippi": "MS",
    "missouri": "MO",
    "montana": "MT",
    "nebraska": "NE",
    "nevada": "NV",
    "new hampshire": "NH",
    "new jersey": "NJ",
    "new mexico": "NM",
    "new york": "NY",
    "north carolina": "NC",
    "north dakota": "ND",
    "ohio": "OH",
    "oklahoma": "OK",
    "oregon": "OR",
    "pennsylvania": "PA",
    "rhode island": "RI",
    "south carolina": "SC",
    "south dakota": "SD",
    "tennessee": "TN",
    "texas": "TX",
    "utah": "UT",
    "vermont": "VT",
    "virginia": "VA",
    "washington": "WA",
    "west virginia": "WV",
    "wisconsin": "WI",
    "wyoming": "WY",
}

_ABBREV_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bst\b"), "saint"),
    (re.compile(r"\bste\b"), "sainte"),
    (re.compile(r"\bmt\b"), "mount"),
    (re.compile(r"\bft\b"), "fort"),
]


def normalize_state(state_raw: str) -> Optional[str]:
    """Normalize a US state abbreviation or full name to a 2-letter code."""
    if not state_raw:
        return None
    cleaned = re.sub(r"[.,]", " ", state_raw.strip()).strip()
    upper = cleaned.upper()
    if upper in US_STATES:
        return upper
    lower = re.sub(r"\s+", " ", cleaned.lower())
    return US_STATE_NAMES.get(lower)


def normalize_city_name(city: str) -> str:
    """Normalize a US city name for robust matching across spelling variations."""
    if not city:
        return ""
    text = city.lower().strip()
    text = re.sub(r"[.,'`\"/]+", " ", text)
    text = text.replace("-", " ")
    text = re.sub(r"\s+", " ", text).strip()
    for pattern, replacement in _ABBREV_PATTERNS:
        text = pattern.sub(replacement, text)
    return re.sub(r"\s+", " ", text).strip()


def compact_city_name(city: str) -> str:
    """Return a whitespace-free normalized city key (e.g. 'Mc Calla' -> 'mccalla')."""
    return normalize_city_name(city).replace(" ", "")


def is_within_us_bounds(lat: float, lon: float) -> bool:
    """Return True if (lat, lon) falls within CONUS, Alaska, or Hawaii bounds."""
    in_conus = 24.3 <= lat <= 49.5 and -125.0 <= lon <= -66.8
    in_alaska = 51.0 <= lat <= 71.5 and -179.5 <= lon <= -129.9
    in_hawaii = 18.8 <= lat <= 22.3 and -160.5 <= lon <= -154.7
    return in_conus or in_alaska or in_hawaii


class USPlaceIndex:
    """In-memory offline index mapping US (city, state) and ZIP codes to coordinates."""

    def __init__(
        self,
        city_coords: Optional[dict[tuple[str, str], tuple[float, float]]] = None,
        compact_coords: Optional[dict[tuple[str, str], tuple[float, float]]] = None,
        zip_coords: Optional[dict[str, tuple[float, float, str, str]]] = None,
    ) -> None:
        self.city_coords: dict[tuple[str, str], tuple[float, float]] = city_coords or {}
        self.compact_coords: dict[tuple[str, str], tuple[float, float]] = compact_coords or {}
        self.zip_coords: dict[str, tuple[float, float, str, str]] = zip_coords or {}
        self._cities_by_state: dict[str, list[str]] = defaultdict(list)
        for norm_city, st in self.city_coords:
            self._cities_by_state[st].append(norm_city)

    @classmethod
    def from_pgeocode(cls) -> "USPlaceIndex":
        """Build the index from pgeocode's US GeoNames postal code dataset."""
        import pgeocode

        nomi = pgeocode.Nominatim("us")
        df = nomi._data

        city_acc: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
        compact_acc: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
        zip_coords: dict[str, tuple[float, float, str, str]] = {}

        subset = df[["postal_code", "place_name", "state_code", "latitude", "longitude"]].dropna()
        for postal, place, state, lat, lon in subset.itertuples(index=False, name=None):
            state_code = str(state).strip().upper()
            if state_code not in US_STATES:
                continue
            lat_f = float(lat)
            lon_f = float(lon)
            place_str = str(place).strip()
            postal_str = str(postal).strip().zfill(5)

            zip_coords[postal_str] = (lat_f, lon_f, place_str, state_code)

            norm_city = normalize_city_name(place_str)
            if norm_city:
                city_acc[(norm_city, state_code)].append((lat_f, lon_f))
                compact_acc[(norm_city.replace(" ", ""), state_code)].append((lat_f, lon_f))

        def _mean_coords(acc: dict[tuple[str, str], list[tuple[float, float]]]) -> dict[tuple[str, str], tuple[float, float]]:
            return {
                key: (
                    sum(p[0] for p in pts) / len(pts),
                    sum(p[1] for p in pts) / len(pts),
                )
                for key, pts in acc.items()
            }

        city_coords = _mean_coords(city_acc)
        compact_coords = _mean_coords(compact_acc)

        # Common aliases not always identical in GeoNames postal names
        if ("new york", "NY") in city_coords:
            city_coords.setdefault(("new york city", "NY"), city_coords[("new york", "NY")])
            compact_coords.setdefault(("newyorkcity", "NY"), city_coords[("new york", "NY")])

        return cls(
            city_coords=city_coords,
            compact_coords=compact_coords,
            zip_coords=zip_coords,
        )

    def lookup_city_state(
        self,
        city: str,
        state: str,
        *,
        allow_fuzzy: bool = True,
    ) -> Optional[tuple[float, float]]:
        """Look up (latitude, longitude) for a US city and state."""
        state_code = normalize_state(state)
        if not state_code:
            return None

        norm_city = normalize_city_name(city)
        if not norm_city:
            return None

        exact = self.city_coords.get((norm_city, state_code))
        if exact is not None:
            return exact

        compact = self.compact_coords.get((norm_city.replace(" ", ""), state_code))
        if compact is not None:
            return compact

        if allow_fuzzy:
            candidates = self._cities_by_state.get(state_code, [])
            if candidates:
                matches = difflib.get_close_matches(norm_city, candidates, n=1, cutoff=0.86)
                if matches:
                    return self.city_coords[matches[0], state_code]

        return None

    def lookup_zip(self, postal_code: str) -> Optional[tuple[float, float, str, str]]:
        """Look up (lat, lon, place_name, state_code) for a 5-digit US ZIP code."""
        cleaned = postal_code.strip()
        if not re.fullmatch(r"\d{5}", cleaned):
            return None
        return self.zip_coords.get(cleaned)


_place_index_lock = threading.Lock()
_place_index_singleton: Optional[USPlaceIndex] = None


def get_us_place_index() -> USPlaceIndex:
    """Return the lazily initialized singleton USPlaceIndex."""
    global _place_index_singleton
    if _place_index_singleton is None:
        with _place_index_lock:
            if _place_index_singleton is None:
                try:
                    _place_index_singleton = USPlaceIndex.from_pgeocode()
                except Exception as exc:
                    logger.warning("Failed to initialize offline pgeocode index: %s", exc)
                    _place_index_singleton = USPlaceIndex()
    return _place_index_singleton


def set_us_place_index_for_tests(index: Optional[USPlaceIndex]) -> None:
    """Override or reset the singleton USPlaceIndex (for unit tests)."""
    global _place_index_singleton
    with _place_index_lock:
        _place_index_singleton = index
