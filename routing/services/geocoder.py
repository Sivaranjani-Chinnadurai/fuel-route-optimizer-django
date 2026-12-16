"""Geocoding service for US start/finish locations with offline fast-path & caching."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

import requests
from django.conf import settings
from django.core.cache import cache

from routing.services.us_places import (
    get_us_place_index,
    is_within_us_bounds,
    normalize_state,
)


class GeocodingError(Exception):
    """Base error for location geocoding failures."""


class LocationNotFoundError(GeocodingError):
    """Raised when a location string cannot be resolved."""


class LocationOutsideUSAError(GeocodingError):
    """Raised when a resolved location lies outside the United States."""


class GeocodingServiceError(GeocodingError):
    """Raised when upstream geocoding APIs fail unexpectedly."""


@dataclass(frozen=True, slots=True)
class GeocodedLocation:
    """Resolved US location with coordinates and display label."""

    query: str
    display_name: str
    latitude: float
    longitude: float
    source: str
    external_calls_made: int = 0


_COORD_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
_ZIP_RE = re.compile(r"^\s*(\d{5})(?:-\d{4})?\s*$")


def _try_parse_coordinates(raw: Any) -> tuple[float, float] | None:
    """Parse lat/lon coordinates from either a dict or 'lat,lon' string."""
    if isinstance(raw, dict):
        lat = raw.get("lat") if "lat" in raw else raw.get("latitude")
        lon = raw.get("lon") if "lon" in raw else raw.get("lng", raw.get("longitude"))
        if lat is None or lon is None:
            raise GeocodingError("Coordinate object must include 'lat' and 'lon'/'lng'.")
        return float(lat), float(lon)

    if isinstance(raw, str):
        match = _COORD_RE.match(raw)
        if match:
            return float(match.group(1)), float(match.group(2))

    return None


def _try_local_us_lookup(query: str) -> GeocodedLocation | None:
    """Resolve US ZIP codes or 'City, State' strings offline with zero external API calls."""
    place_index = get_us_place_index()

    zip_match = _ZIP_RE.match(query)
    if zip_match:
        zip_code = zip_match.group(1)
        hit = place_index.lookup_zip(zip_code)
        if hit is not None:
            lat, lon, place_name, state_code = hit
            return GeocodedLocation(
                query=query,
                display_name=f"{place_name}, {state_code} {zip_code}, USA",
                latitude=lat,
                longitude=lon,
                source="local_zip_index",
                external_calls_made=0,
            )

    # Strip optional trailing ", USA" / ", United States" / ", US"
    cleaned = re.sub(
        r",?\s*(?:united\s+states(?:\s+of\s+america)?|usa|u\.s\.a\.|u\.s\.|us)\s*$",
        "",
        query.strip(),
        flags=re.IGNORECASE,
    ).strip()

    parts = [p.strip() for p in cleaned.split(",") if p.strip()]
    if len(parts) == 2 and not any(ch.isdigit() for ch in parts[0]):
        city_part, state_part = parts
        state_code = normalize_state(state_part)
        if state_code:
            coords = place_index.lookup_city_state(city_part, state_code, allow_fuzzy=False)
            if coords is not None:
                return GeocodedLocation(
                    query=query,
                    display_name=f"{city_part}, {state_code}, USA",
                    latitude=coords[0],
                    longitude=coords[1],
                    source="local_city_index",
                    external_calls_made=0,
                )

    return None


def _geocode_via_photon(query: str) -> tuple[float, float, str, str] | None:
    """Query Komoot Photon API and return (lat, lon, display_name, country_code) of top match."""
    resp = requests.get(
        settings.PHOTON_BASE_URL,
        params={"q": query, "limit": 5},
        headers={"User-Agent": settings.NOMINATIM_USER_AGENT},
        timeout=settings.EXTERNAL_API_TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    data = resp.json()
    features = data.get("features") or []
    if not features:
        return None

    # Prefer US feature if ambiguous unless top result is clearly non-US
    top_props = features[0].get("properties", {})
    top_cc = str(top_props.get("countrycode", "")).upper()

    chosen = features[0]
    for feat in features:
        props = feat.get("properties", {})
        if str(props.get("countrycode", "")).upper() == "US":
            # Only prefer US secondary result if user didn't explicitly ask for another country
            if top_cc == "US" or (
                not any(k in query.lower() for k in ("canada", "mexico", "uk", "france", "germany", "india"))
            ):
                chosen = feat
                break

    props = chosen.get("properties", {})
    cc = str(props.get("countrycode", "")).upper()
    lon, lat = chosen["geometry"]["coordinates"]
    label_parts = [
        props.get("name"),
        props.get("city"),
        props.get("state"),
        props.get("country"),
    ]
    display_name = ", ".join(str(p) for p in label_parts if p)
    return float(lat), float(lon), display_name or query, cc


def _geocode_via_nominatim(query: str) -> tuple[float, float, str, str] | None:
    """Fallback geocoding via OpenStreetMap Nominatim."""
    resp = requests.get(
        f"{settings.NOMINATIM_BASE_URL}/search",
        params={"q": query, "format": "json", "addressdetails": 1, "limit": 1},
        headers={"User-Agent": settings.NOMINATIM_USER_AGENT},
        timeout=settings.EXTERNAL_API_TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    results = resp.json()
    if not results:
        return None

    top = results[0]
    cc = str(top.get("address", {}).get("country_code", "")).upper()
    return (
        float(top["lat"]),
        float(top["lon"]),
        str(top.get("display_name", query)),
        cc,
    )


def geocode_us_location(raw_location: Any) -> GeocodedLocation:
    """Resolve a US location string or coordinate pair to a validated GeocodedLocation."""
    coords = _try_parse_coordinates(raw_location)
    if coords is not None:
        lat, lon = coords
        if not is_within_us_bounds(lat, lon):
            raise LocationOutsideUSAError(
                f"Coordinates ({lat:.4f}, {lon:.4f}) are outside the United States."
            )
        return GeocodedLocation(
            query=str(raw_location),
            display_name=f"{lat:.4f}, {lon:.4f}",
            latitude=lat,
            longitude=lon,
            source="coordinates",
            external_calls_made=0,
        )

    if not isinstance(raw_location, str) or not raw_location.strip():
        raise LocationNotFoundError("Location must be a non-empty string or coordinate pair.")

    query = " ".join(raw_location.strip().split())

    local_hit = _try_local_us_lookup(query)
    if local_hit is not None:
        return local_hit

    cache_key = "geocode:" + hashlib.sha256(query.lower().encode("utf-8")).hexdigest()[:24]
    cached = cache.get(cache_key)
    if cached is not None:
        if cached.get("error") == "outside_us":
            raise LocationOutsideUSAError(f"Location '{query}' is outside the United States.")
        if cached.get("error") == "not_found":
            raise LocationNotFoundError(f"Could not find location '{query}'.")
        return GeocodedLocation(
            query=query,
            display_name=cached["display_name"],
            latitude=cached["latitude"],
            longitude=cached["longitude"],
            source=cached["source"],
            external_calls_made=0,
        )

    calls_made = 0
    result: tuple[float, float, str, str] | None = None

    try:
        calls_made += 1
        result = _geocode_via_photon(query)
    except requests.RequestException:
        result = None

    if result is None:
        try:
            calls_made += 1
            result = _geocode_via_nominatim(query)
        except requests.RequestException as exc:
            raise GeocodingServiceError(
                f"Unable to reach geocoding service for '{query}': {exc}"
            ) from exc

    if result is None:
        cache.set(cache_key, {"error": "not_found"}, timeout=1800)
        raise LocationNotFoundError(f"Could not find US location '{query}'.")

    lat, lon, display_name, country_code = result
    if (country_code and country_code != "US") or not is_within_us_bounds(lat, lon):
        cache.set(cache_key, {"error": "outside_us"}, timeout=1800)
        raise LocationOutsideUSAError(
            f"Location '{query}' resolved outside the United States ({display_name})."
        )

    cache.set(
        cache_key,
        {
            "display_name": display_name,
            "latitude": lat,
            "longitude": lon,
            "source": "external_geocoder",
        },
        timeout=86400,
    )

    return GeocodedLocation(
        query=query,
        display_name=display_name,
        latitude=lat,
        longitude=lon,
        source="external_geocoder",
        external_calls_made=calls_made,
    )
