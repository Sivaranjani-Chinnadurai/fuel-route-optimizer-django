"""OSRM single-call driving route client with caching and polyline encoding."""

from __future__ import annotations

from dataclasses import dataclass

import requests
from django.conf import settings
from django.core.cache import cache

METERS_PER_MILE = 1609.344


class RoutingError(Exception):
    """Base exception for routing failures."""


class RouteNotFoundError(RoutingError):
    """Raised when OSRM cannot find a drivable route between points."""


class RoutingServiceError(RoutingError):
    """Raised when OSRM is unreachable or returns an unexpected error."""


@dataclass(frozen=True, slots=True)
class RouteResult:
    """Driving route returned by OSRM."""

    distance_miles: float
    duration_minutes: float
    coordinates_lon_lat: list[list[float]]
    encoded_polyline: str
    external_calls_made: int = 0


def encode_polyline(coordinates_lon_lat: list[list[float]]) -> str:
    """Encode [lon, lat] coordinates into Google precision-5 polyline format."""
    output: list[str] = []
    prev_lat = 0
    prev_lon = 0

    for lon, lat in coordinates_lon_lat:
        ilat = round(lat * 1e5)
        ilon = round(lon * 1e5)

        for diff in (ilat - prev_lat, ilon - prev_lon):
            val = ~(diff << 1) if diff < 0 else (diff << 1)
            while val >= 0x20:
                output.append(chr((0x20 | (val & 0x1F)) + 63))
                val >>= 5
            output.append(chr(val + 63))

        prev_lat = ilat
        prev_lon = ilon

    return "".join(output)


def fetch_driving_route(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
) -> RouteResult:
    """Fetch a driving route between two US coordinates in a single OSRM call."""
    cache_key = f"osrm_route:{start_lat:.4f},{start_lon:.4f}:{end_lat:.4f},{end_lon:.4f}"
    cached = cache.get(cache_key)
    if cached is not None:
        return RouteResult(
            distance_miles=cached["distance_miles"],
            duration_minutes=cached["duration_minutes"],
            coordinates_lon_lat=cached["coordinates_lon_lat"],
            encoded_polyline=cached["encoded_polyline"],
            external_calls_made=0,
        )

    url = (
        f"{settings.OSRM_BASE_URL}/route/v1/driving/"
        f"{start_lon:.6f},{start_lat:.6f};{end_lon:.6f},{end_lat:.6f}"
    )

    try:
        resp = requests.get(
            url,
            params={
                "overview": "full",
                "geometries": "geojson",
                "steps": "false",
            },
            headers={"User-Agent": settings.NOMINATIM_USER_AGENT},
            timeout=settings.EXTERNAL_API_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        payload = resp.json()
    except requests.RequestException as exc:
        raise RoutingServiceError(f"Failed to contact OSRM routing API: {exc}") from exc
    except ValueError as exc:
        raise RoutingServiceError("Invalid JSON received from OSRM routing API.") from exc

    if payload.get("code") != "Ok" or not payload.get("routes"):
        msg = payload.get("message") or payload.get("code") or "No drivable route found."
        raise RouteNotFoundError(f"OSRM could not compute route: {msg}")

    route = payload["routes"][0]
    coords = route.get("geometry", {}).get("coordinates", [])
    if len(coords) < 2:
        raise RouteNotFoundError("OSRM returned an empty route geometry.")

    distance_miles = float(route["distance"]) / METERS_PER_MILE
    duration_minutes = float(route["duration"]) / 60.0
    polyline = encode_polyline(coords)

    cache.set(
        cache_key,
        {
            "distance_miles": distance_miles,
            "duration_minutes": duration_minutes,
            "coordinates_lon_lat": coords,
            "encoded_polyline": polyline,
        },
        timeout=3600,
    )

    return RouteResult(
        distance_miles=distance_miles,
        duration_minutes=duration_minutes,
        coordinates_lon_lat=coords,
        encoded_polyline=polyline,
        external_calls_made=1,
    )
