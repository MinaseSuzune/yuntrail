"""Smooth correlated trajectory drift and pace/cadence recalculation."""
from __future__ import annotations

import copy
import math
import random
from typing import Any


EARTH_RADIUS_M = 6_371_000.0


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return spherical great-circle distance in metres between two coordinates."""
    lat1_r, lon1_r, lat2_r, lon2_r = map(math.radians, (lat1, lon1, lat2, lon2))
    dlat = lat2_r - lat1_r
    dlon = lon2_r - lon1_r
    a = math.sin(dlat / 2.0) ** 2 + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2.0) ** 2
    return EARTH_RADIUS_M * 2.0 * math.asin(min(1.0, math.sqrt(a)))


def _smooth_offsets(count: int, max_offset_m: float, rng: Any, anchor_step: int = 35) -> list[tuple[float, float]]:
    """Generate low-frequency C1-continuous 2D offsets across anchor points."""
    if count <= 0:
        return []
    anchors = list(range(0, count, max(2, int(anchor_step))))
    if anchors[-1] != count - 1:
        anchors.append(count - 1)

    vectors = []
    for _ in anchors:
        angle = rng.uniform(0.0, math.tau)
        radius = max_offset_m * math.sqrt(rng.random())
        vectors.append((math.cos(angle) * radius, math.sin(angle) * radius))

    offsets = [(0.0, 0.0)] * count
    for seg in range(len(anchors) - 1):
        start, end = anchors[seg], anchors[seg + 1]
        east0, north0 = vectors[seg]
        east1, north1 = vectors[seg + 1]
        span = max(1, end - start)
        for idx in range(start, end + 1):
            t = (idx - start) / span
            smooth = t * t * (3.0 - 2.0 * t)
            offsets[idx] = (
                east0 + (east1 - east0) * smooth,
                north0 + (north1 - north0) * smooth,
            )
    return offsets


def add_drift(
    data: dict,
    max_offset_m: float = 0.8,
    duration_jitter_ratio: float = 0.03,
    cadence_jitter_spm: float = 4.0,
    rng: Any = None,
) -> dict:
    """Apply smooth coordinate drift and consistent timing/cadence jitter to a route copy."""
    rng = rng or random
    cloned = copy.deepcopy(data)
    max_offset_m = float(max_offset_m)
    duration_jitter_ratio = float(duration_jitter_ratio)
    cadence_jitter_spm = float(cadence_jitter_spm)

    if not 0.0 <= max_offset_m <= 8.0:
        raise ValueError("table_position_jitter_m 必须在 0～8 米之间")
    if not 0.0 <= duration_jitter_ratio <= 0.08:
        raise ValueError("table_duration_jitter_ratio 必须在 0～0.08 之间")
    if not 0.0 <= cadence_jitter_spm <= 10.0:
        raise ValueError("table_cadence_jitter_spm 必须在 0～10 之间")

    body = cloned.get("data") or {}
    points = body.get("pointsList") or []
    if len(points) < 2:
        raise ValueError("轨迹至少需要两个点才能添加随机偏移")

    coords = []
    for point in points:
        lon_s, lat_s = str(point["point"]).split(",")
        coords.append((float(lon_s), float(lat_s)))

    offsets = _smooth_offsets(len(points), max_offset_m, rng)
    shifted = []
    for (lon, lat), (east_m, north_m) in zip(coords, offsets):
        lat_new = lat + north_m / 111320.0
        lon_scale = 111320.0 * max(0.1, math.cos(math.radians(lat)))
        lon_new = lon + east_m / lon_scale
        if (
            not math.isfinite(lon_new)
            or not math.isfinite(lat_new)
            or not -180.0 <= lon_new <= 180.0
            or not -90.0 <= lat_new <= 90.0
        ):
            raise ValueError("随机化后路线坐标无效")
        shifted.append((lon_new, lat_new))

    cumulative = [0.0]
    for first, second in zip(shifted, shifted[1:]):
        segment = haversine_distance(first[1], first[0], second[1], second[0])
        if not math.isfinite(segment) or segment > 100.0:
            raise ValueError("随机化后相邻坐标间距无效或超过 100 米")
        cumulative.append(cumulative[-1] + segment)

    distance_km = cumulative[-1] / 1000.0
    if not math.isfinite(distance_km) or distance_km <= 0.0:
        raise ValueError("随机化后的路线没有有效里程")

    duration_factor = rng.uniform(1.0 - duration_jitter_ratio, 1.0 + duration_jitter_ratio)
    original_cadence = float(body.get("recodeCadence") or 0)
    cadence = max(1, int(round(original_cadence + rng.uniform(-cadence_jitter_spm, cadence_jitter_spm))))

    original_times = [int(round(float(point.get("runTime") or 0))) for point in points]
    original_steps = [int(round(float(point.get("runStep") or 0))) for point in points]
    first_time = int(round(original_times[0] * duration_factor))
    first_step = original_steps[0]
    previous_time = first_time

    for idx, point in enumerate(points):
        lon, lat = shifted[idx]
        point["point"] = f"{lon:.8f},{lat:.8f}"
        point["runMileage"] = cumulative[idx]
        candidate_time = int(round(original_times[idx] * duration_factor))
        if idx and original_times[idx] > original_times[idx - 1]:
            run_time = max(previous_time + 1, candidate_time)
        else:
            run_time = max(previous_time, candidate_time)
        point["runTime"] = run_time
        point["runStep"] = first_step + int(round(max(0, run_time - first_time) * cadence / 60.0))
        if idx == 0:
            point["speed"] = "0.0"
        else:
            delta_km = (cumulative[idx] - cumulative[idx - 1]) / 1000.0
            delta_min = (run_time - previous_time) / 60.0
            point["speed"] = (
                "0.0"
                if delta_km <= 0 or delta_min <= 0
                else f"{min(900.0, delta_min / delta_km):.2f}"
            )
        previous_time = run_time

    duration = max(previous_time, int(round(float(body.get("duration") or previous_time) * duration_factor)))
    body["duration"] = duration
    body["recordMileage"] = distance_km
    body["recodeCadence"] = cadence
    body["recodePace"] = duration / 60.0 / distance_km
    body["_randomization"] = {
        "maxOffsetM": max_offset_m,
        "actualMaxOffsetM": max(math.hypot(east, north) for east, north in offsets),
        "durationFactor": duration_factor,
        "cadence": cadence,
    }
    return cloned
