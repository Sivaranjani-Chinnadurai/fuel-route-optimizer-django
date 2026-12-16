"""Optimal fuel-stop selection along a route using spatial projection and greedy lookahead."""

from __future__ import annotations

import heapq
import math
from dataclasses import dataclass
from typing import Optional

from routing.services.station_index import StationRecord, StationSpatialIndex, get_station_index

EARTH_RADIUS_MILES = 3958.7613
MILES_PER_DEGREE_LAT = 69.172


class OptimizationError(Exception):
    """Raised when a feasible refueling plan cannot be constructed."""


class UnreachableRouteError(OptimizationError):
    """Raised when a segment > max_range_miles lacks any reachable fuel station."""


@dataclass(frozen=True, slots=True)
class ProjectedStation:
    """A fuel station projected onto the driving route polyline."""

    station: StationRecord
    mile_marker: float
    distance_from_route_miles: float


@dataclass(frozen=True, slots=True)
class FuelStopPlan:
    """An optimal refueling stop and the exact fuel purchased there."""

    station: StationRecord
    mile_marker: float
    distance_from_route_miles: float
    gallons_purchased: float
    fuel_cost: float
    tank_gallons_on_arrival: float
    tank_gallons_on_departure: float


@dataclass(frozen=True, slots=True)
class OptimizationResult:
    """Complete refueling plan and cost summary for a route."""

    total_distance_miles: float
    vehicle_max_range_miles: float
    vehicle_mpg: float
    tank_capacity_gallons: float
    initial_tank_gallons: float
    total_gallons_consumed: float
    total_gallons_purchased_at_stops: float
    total_fuel_cost_at_stops: float
    total_trip_fuel_cost: float
    initial_fuel_reference_price: Optional[float]
    candidate_stations_considered: int
    corridor_miles_used: float
    fuel_stops: list[FuelStopPlan]
    cheapest_station_on_route: Optional[ProjectedStation]


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two (lat, lon) points in miles."""
    rlat1 = math.radians(lat1)
    rlon1 = math.radians(lon1)
    rlat2 = math.radians(lat2)
    rlon2 = math.radians(lon2)

    dlat = rlat2 - rlat1
    dlon = rlon2 - rlon1
    a = math.sin(dlat / 2.0) ** 2 + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(a)))


@dataclass(frozen=True, slots=True)
class _RouteSegment:
    """Resampled route segment with cumulative mile markers and bounding box."""

    lat1: float
    lon1: float
    lat2: float
    lon2: float
    start_mile: float
    length_miles: float
    cos_lat: float
    min_lat: float
    max_lat: float
    min_lon: float
    max_lon: float


def _build_route_segments(
    coords_lon_lat: list[list[float]] | list[tuple[float, float]],
    total_distance_miles: float,
) -> list[_RouteSegment]:
    """Convert dense polyline coordinates into ~1.5-mile segments for fast projection."""
    if len(coords_lon_lat) < 2:
        return []

    raw_cum = [0.0]
    for i in range(1, len(coords_lon_lat)):
        lon_a, lat_a = coords_lon_lat[i - 1]
        lon_b, lat_b = coords_lon_lat[i]
        raw_cum.append(raw_cum[-1] + haversine_miles(lat_a, lon_a, lat_b, lon_b))

    geom_total = raw_cum[-1]
    scale = (total_distance_miles / geom_total) if geom_total > 0 and total_distance_miles > 0 else 1.0

    # Decimate micro-turns (< 1.0 mile) while preserving overall shape
    sampled_indices = [0]
    last_kept_mile = 0.0
    for i in range(1, len(coords_lon_lat) - 1):
        mile = raw_cum[i] * scale
        if mile - last_kept_mile >= 1.0:
            sampled_indices.append(i)
            last_kept_mile = mile
    sampled_indices.append(len(coords_lon_lat) - 1)

    segments: list[_RouteSegment] = []
    for k in range(len(sampled_indices) - 1):
        idx_a = sampled_indices[k]
        idx_b = sampled_indices[k + 1]
        lon1, lat1 = float(coords_lon_lat[idx_a][0]), float(coords_lon_lat[idx_a][1])
        lon2, lat2 = float(coords_lon_lat[idx_b][0]), float(coords_lon_lat[idx_b][1])
        start_m = raw_cum[idx_a] * scale
        end_m = raw_cum[idx_b] * scale
        seg_len = max(0.0, end_m - start_m)
        mid_lat = 0.5 * (lat1 + lat2)
        segments.append(
            _RouteSegment(
                lat1=lat1,
                lon1=lon1,
                lat2=lat2,
                lon2=lon2,
                start_mile=start_m,
                length_miles=seg_len,
                cos_lat=math.cos(math.radians(mid_lat)),
                min_lat=min(lat1, lat2),
                max_lat=max(lat1, lat2),
                min_lon=min(lon1, lon2),
                max_lon=max(lon1, lon2),
            )
        )
    return segments


def _project_point_to_segments(
    lat: float,
    lon: float,
    segments: list[_RouteSegment],
    max_detour_miles: float,
) -> Optional[tuple[float, float]]:
    """Return (mile_marker, perpendicular_distance_miles) if within max_detour_miles."""
    lat_pad = (max_detour_miles / MILES_PER_DEGREE_LAT) + 0.05
    cos_lat = max(0.2, math.cos(math.radians(lat)))
    lon_pad = (max_detour_miles / (MILES_PER_DEGREE_LAT * cos_lat)) + 0.05

    best_dist_sq = max_detour_miles * max_detour_miles
    best_mile: Optional[float] = None

    for seg in segments:
        if (
            lat < seg.min_lat - lat_pad
            or lat > seg.max_lat + lat_pad
            or lon < seg.min_lon - lon_pad
            or lon > seg.max_lon + lon_pad
        ):
            continue

        scale_x = MILES_PER_DEGREE_LAT * seg.cos_lat
        ax = seg.lon1 * scale_x
        ay = seg.lat1 * MILES_PER_DEGREE_LAT
        bx = seg.lon2 * scale_x
        by = seg.lat2 * MILES_PER_DEGREE_LAT
        px = lon * scale_x
        py = lat * MILES_PER_DEGREE_LAT

        abx = bx - ax
        aby = by - ay
        ab_len_sq = abx * abx + aby * aby
        if ab_len_sq <= 1e-12:
            t = 0.0
        else:
            t = ((px - ax) * abx + (py - ay) * aby) / ab_len_sq
            if t < 0.0:
                t = 0.0
            elif t > 1.0:
                t = 1.0

        proj_x = ax + t * abx
        proj_y = ay + t * aby
        dx = px - proj_x
        dy = py - proj_y
        dist_sq = dx * dx + dy * dy

        if dist_sq <= best_dist_sq:
            best_dist_sq = dist_sq
            best_mile = seg.start_mile + t * seg.length_miles

    if best_mile is None:
        return None
    return best_mile, math.sqrt(best_dist_sq)


def _deduplicate_by_mile_marker(stations: list[ProjectedStation]) -> list[ProjectedStation]:
    """Collapse multiple stations at virtually the same exit (<0.05 mi), keeping the cheapest."""
    if not stations:
        return []
    ordered = sorted(
        stations,
        key=lambda s: (s.mile_marker, s.station.retail_price, s.distance_from_route_miles),
    )
    result: list[ProjectedStation] = [ordered[0]]
    for st in ordered[1:]:
        if st.mile_marker - result[-1].mile_marker < 0.05:
            # Keep the cheaper one (or closer if same price)
            prev = result[-1]
            if (st.station.retail_price, st.distance_from_route_miles) < (
                prev.station.retail_price,
                prev.distance_from_route_miles,
            ):
                result[-1] = st
        else:
            result.append(st)
    return result


def _find_large_gaps(
    stations: list[ProjectedStation],
    total_distance_miles: float,
    max_range_miles: float,
) -> list[tuple[float, float]]:
    """Return any (start_mile, end_mile) intervals lacking a station within max_range_miles."""
    points = [0.0] + [s.mile_marker for s in stations] + [total_distance_miles]
    gaps: list[tuple[float, float]] = []
    for i in range(len(points) - 1):
        if points[i + 1] - points[i] > max_range_miles:
            gaps.append((points[i], points[i + 1]))
    return gaps


def project_stations_onto_route(
    coords_lon_lat: list[list[float]] | list[tuple[float, float]],
    total_distance_miles: float,
    corridor_miles: float = 15.0,
    max_range_miles: float = 500.0,
    station_index: Optional[StationSpatialIndex] = None,
) -> tuple[list[ProjectedStation], float]:
    """Find and project fuel stations along the route, widening locally if a gap > max_range exists."""
    index = station_index or get_station_index()
    segments = _build_route_segments(coords_lon_lat, total_distance_miles)
    if not segments:
        return [], corridor_miles

    def _collect(radius: float) -> list[ProjectedStation]:
        candidates = index.query_corridor(coords_lon_lat, radius_miles=radius)
        projected: list[ProjectedStation] = []
        for st in candidates:
            hit = _project_point_to_segments(st.latitude, st.longitude, segments, radius)
            if hit is not None:
                mile_marker, dist_miles = hit
                projected.append(
                    ProjectedStation(
                        station=st,
                        mile_marker=min(max(mile_marker, 0.0), total_distance_miles),
                        distance_from_route_miles=dist_miles,
                    )
                )
        return _deduplicate_by_mile_marker(projected)

    effective_corridor = corridor_miles
    projected = _collect(corridor_miles)

    # If any leg exceeds vehicle range (e.g. sparse rural highway), locally widen corridor to bridge it
    for fallback_radius in (35.0, 60.0):
        if fallback_radius <= corridor_miles:
            continue
        gaps = _find_large_gaps(projected, total_distance_miles, max_range_miles)
        if not gaps:
            break
        wider = _collect(fallback_radius)
        existing_ids = {p.station.opis_id for p in projected}
        added_any = False
        for p in wider:
            if p.station.opis_id in existing_ids:
                continue
            if any(gap_start < p.mile_marker < gap_end for gap_start, gap_end in gaps):
                projected.append(p)
                existing_ids.add(p.station.opis_id)
                added_any = True
        if added_any:
            projected = _deduplicate_by_mile_marker(projected)
            effective_corridor = max(effective_corridor, fallback_radius)

    return projected, effective_corridor


def optimize_fuel_stops(
    projected_stations: list[ProjectedStation],
    total_distance_miles: float,
    max_range_miles: float = 500.0,
    mpg: float = 10.0,
    initial_tank_gallons: Optional[float] = None,
    corridor_miles_used: float = 15.0,
    stop_penalty_usd: float = 3.0,
) -> OptimizationResult:
    """
    Compute the minimum-cost refueling plan along a 1D route using Dijkstra DP.

    Models exact tank capacity (max_range_miles) with an optional per-stop overhead
    (stop_penalty_usd, default $3.00) so the optimizer avoids unrealistic 1-gallon
    micro-stops along monotonically rising price stretches while remaining provably
    optimal for (fuel_cost + stops * stop_penalty_usd).
    """
    tank_capacity_gallons = max_range_miles / mpg
    if initial_tank_gallons is None:
        initial_tank_gallons = tank_capacity_gallons
    initial_tank_gallons = min(max(float(initial_tank_gallons), 0.0), tank_capacity_gallons)
    initial_fuel_miles = initial_tank_gallons * mpg

    stations = _deduplicate_by_mile_marker(
        [s for s in projected_stations if 0.0 <= s.mile_marker <= total_distance_miles]
    )

    cheapest_on_route = (
        min(stations, key=lambda s: (s.station.retail_price, s.distance_from_route_miles))
        if stations
        else None
    )

    total_gallons_consumed = total_distance_miles / mpg

    # Pick a realistic reference price for any initial tank fuel consumed on the trip
    near_start = [s for s in stations if s.mile_marker <= min(75.0, total_distance_miles)]
    if near_start:
        initial_ref_price: Optional[float] = min(s.station.retail_price for s in near_start)
    elif cheapest_on_route is not None:
        initial_ref_price = cheapest_on_route.station.retail_price
    else:
        initial_ref_price = None

    if total_distance_miles <= initial_fuel_miles:
        trip_cost = (
            round(total_gallons_consumed * initial_ref_price, 2)
            if initial_ref_price is not None
            else 0.0
        )
        return OptimizationResult(
            total_distance_miles=round(total_distance_miles, 2),
            vehicle_max_range_miles=max_range_miles,
            vehicle_mpg=mpg,
            tank_capacity_gallons=round(tank_capacity_gallons, 2),
            initial_tank_gallons=round(initial_tank_gallons, 2),
            total_gallons_consumed=round(total_gallons_consumed, 2),
            total_gallons_purchased_at_stops=0.0,
            total_fuel_cost_at_stops=0.0,
            total_trip_fuel_cost=trip_cost,
            initial_fuel_reference_price=initial_ref_price,
            candidate_stations_considered=len(stations),
            corridor_miles_used=corridor_miles_used,
            fuel_stops=[],
            cheapest_station_on_route=cheapest_on_route,
        )

    if not stations:
        raise UnreachableRouteError(
            f"Route is {total_distance_miles:.1f} miles (> {initial_fuel_miles:.1f} mi initial range), "
            "but no fuel stations were found along the route corridor."
        )

    n = len(stations)
    finish_node = n

    # State history: (prev_state_id, station_idx_where_bought, bought_miles, fuel_cost, arr_fuel, dep_fuel)
    history: list[tuple[Optional[int], Optional[int], float, float, float, float]] = [
        (None, None, 0.0, 0.0, initial_fuel_miles, initial_fuel_miles)
    ]
    # Priority queue items: (effective_cost, node_idx, -arrival_fuel, state_id)
    pq: list[tuple[float, int, float, int]] = []
    best_fuel: list[float] = [-1.0] * (n + 1)

    if initial_tank_gallons == 0.0:
        origin_candidates = [j for j in range(n) if stations[j].mile_marker <= 25.0]
        if not origin_candidates:
            raise UnreachableRouteError(
                f"First reachable fuel station is at mile {stations[0].mile_marker:.1f}, "
                "exceeding initial range of 0.0 miles."
            )
        for j in origin_candidates:
            sid = len(history)
            history.append((0, None, 0.0, 0.0, 0.0, 0.0))
            heapq.heappush(pq, (0.0, j, 0.0, sid))
    else:
        reachable_from_start = [
            j for j in range(n) if stations[j].mile_marker <= initial_fuel_miles + 1e-6
        ]
        if not reachable_from_start:
            raise UnreachableRouteError(
                f"First reachable fuel station is at mile {stations[0].mile_marker:.1f}, "
                f"exceeding initial range of {initial_fuel_miles:.1f} miles."
            )
        for j in reachable_from_start:
            arr_f = max(0.0, initial_fuel_miles - stations[j].mile_marker)
            sid = len(history)
            history.append((0, None, 0.0, 0.0, arr_f, arr_f))
            heapq.heappush(pq, (0.0, j, -arr_f, sid))

    winning_sid: Optional[int] = None

    while pq:
        eff_cost, idx, neg_f, sid = heapq.heappop(pq)
        f = -neg_f

        if f <= best_fuel[idx] + 1e-6:
            continue
        best_fuel[idx] = f

        if idx == finish_node:
            winning_sid = sid
            break

        curr_mile = stations[idx].mile_marker
        curr_price = stations[idx].station.retail_price
        dist_to_end = total_distance_miles - curr_mile

        # Option 1: Reach finish directly from station idx
        if dist_to_end <= max_range_miles + 1e-6:
            bought_miles = max(0.0, dist_to_end - f)
            if bought_miles <= 1e-6:
                rem_f = f - dist_to_end
                if rem_f > best_fuel[finish_node] + 1e-6:
                    next_sid = len(history)
                    history.append((sid, None, 0.0, 0.0, f, f))
                    heapq.heappush(pq, (eff_cost, finish_node, -rem_f, next_sid))
            else:
                stop_fuel_cost = (bought_miles / mpg) * curr_price
                next_eff_cost = eff_cost + stop_penalty_usd + stop_fuel_cost
                if 0.0 > best_fuel[finish_node] + 1e-6:
                    next_sid = len(history)
                    history.append((sid, idx, bought_miles, stop_fuel_cost, f, f + bought_miles))
                    heapq.heappush(pq, (next_eff_cost, finish_node, 0.0, next_sid))

        # Option 2: Partial fill at idx to reach a strictly cheaper station j with 0 fuel
        for j in range(idx + 1, n):
            dist = stations[j].mile_marker - curr_mile
            if dist > max_range_miles + 1e-6:
                break
            if dist > f + 1e-6 and stations[j].station.retail_price < curr_price:
                if 0.0 <= best_fuel[j] + 1e-6:
                    continue
                bought_miles = dist - f
                stop_fuel_cost = (bought_miles / mpg) * curr_price
                next_eff_cost = eff_cost + stop_penalty_usd + stop_fuel_cost
                next_sid = len(history)
                history.append((sid, idx, bought_miles, stop_fuel_cost, f, dist))
                heapq.heappush(pq, (next_eff_cost, j, 0.0, next_sid))

        # Option 3: Fill tank to max_range_miles at idx and drive to a reachable station j
        if dist_to_end > max_range_miles + 1e-6 and f < max_range_miles - 1e-6:
            bought_miles = max_range_miles - f
            stop_fuel_cost = (bought_miles / mpg) * curr_price
            next_eff_cost = eff_cost + stop_penalty_usd + stop_fuel_cost
            for j in range(idx + 1, n):
                dist = stations[j].mile_marker - curr_mile
                if dist > max_range_miles + 1e-6:
                    break
                arr_f = max(0.0, max_range_miles - dist)
                if arr_f <= best_fuel[j] + 1e-6:
                    continue
                next_sid = len(history)
                history.append((sid, idx, bought_miles, stop_fuel_cost, f, max_range_miles))
                heapq.heappush(pq, (next_eff_cost, j, -arr_f, next_sid))

    if winning_sid is None:
        raise UnreachableRouteError(
            f"No feasible fuel route found within {max_range_miles:.0f}-mile tank range."
        )

    # Reconstruct stops from winning state chain
    raw_stops: list[tuple[int, float, float, float, float]] = []
    cursor: Optional[int] = winning_sid
    while cursor is not None:
        prev_sid, st_idx, bought_m, f_cost, arr_f, dep_f = history[cursor]
        if st_idx is not None and bought_m > 1e-6:
            raw_stops.append((st_idx, bought_m, f_cost, arr_f, dep_f))
        cursor = prev_sid
    raw_stops.reverse()

    fuel_stops: list[FuelStopPlan] = []
    for st_idx, bought_m, _, arr_f, dep_f in raw_stops:
        proj = stations[st_idx]
        gallons_bought = bought_m / mpg
        fuel_stops.append(
            FuelStopPlan(
                station=proj.station,
                mile_marker=round(proj.mile_marker, 2),
                distance_from_route_miles=round(proj.distance_from_route_miles, 2),
                gallons_purchased=round(gallons_bought, 3),
                fuel_cost=round(gallons_bought * proj.station.retail_price, 2),
                tank_gallons_on_arrival=round(arr_f / mpg, 3),
                tank_gallons_on_departure=round(dep_f / mpg, 3),
            )
        )

    total_gallons_purchased = sum(s.gallons_purchased for s in fuel_stops)
    total_cost_at_stops = sum(s.fuel_cost for s in fuel_stops)

    initial_cost = (
        initial_tank_gallons * initial_ref_price
        if initial_ref_price is not None
        else 0.0
    )
    total_trip_cost = total_cost_at_stops + initial_cost

    return OptimizationResult(
        total_distance_miles=round(total_distance_miles, 2),
        vehicle_max_range_miles=max_range_miles,
        vehicle_mpg=mpg,
        tank_capacity_gallons=round(tank_capacity_gallons, 2),
        initial_tank_gallons=round(initial_tank_gallons, 2),
        total_gallons_consumed=round(total_gallons_consumed, 2),
        total_gallons_purchased_at_stops=round(total_gallons_purchased, 2),
        total_fuel_cost_at_stops=round(total_cost_at_stops, 2),
        total_trip_fuel_cost=round(total_trip_cost, 2),
        initial_fuel_reference_price=initial_ref_price,
        candidate_stations_considered=len(stations),
        corridor_miles_used=corridor_miles_used,
        fuel_stops=fuel_stops,
        cheapest_station_on_route=cheapest_on_route,
    )
