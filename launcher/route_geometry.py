"""Geometry helpers for human-like distance route synthesis and point editing.

This module deliberately has no network, UI, or runtime imports. It only works
with the JSON task objects already present in the launcher.
"""
from __future__ import annotations

import copy
import math
import random
from bisect import bisect_left, bisect_right
from collections import defaultdict

from route_humanizer import (
    DEFAULT_ROUTE_PROFILE,
    LocalProjection,
    apply_corridor_offsets_global,
    blend_observed_lap,
    build_corridor_envelope,
    compute_frames_and_curvature,
    cumulative_distances_xy,
    guard_checkpoints_on_path,
    haversine_m,
    normalize_route_profile,
    pick_straight_phase_candidates,
    profile_spec,
    rotate_closed_loop,
    sync_manage_list,
    synthesize_human_kinematics,
)

EARTH_RADIUS_M = 6_371_000.0
MAX_SEGMENT_M = 100.0
MAX_POINTS = 30_000


class RouteGeometryError(ValueError):
    """A user-facing geometry failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def haversine_distance(first, second):
    """Return great-circle distance in metres for ``(lon, lat)`` pairs."""
    return haversine_m(first, second)


def _number(value, label, *, fallback=None):
    try:
        result = float(value)
    except (TypeError, ValueError):
        if fallback is not None:
            return float(fallback)
        raise RouteGeometryError('invalid_number', f'{label} 必须是有限数值')
    if not math.isfinite(result):
        if fallback is not None:
            return float(fallback)
        raise RouteGeometryError('invalid_number', f'{label} 必须是有限数值')
    return result


def _coordinate(value, index):
    try:
        if isinstance(value, dict):
            lon = value.get('lon', value.get('longitude'))
            lat = value.get('lat', value.get('latitude'))
        else:
            lon, lat = value[0], value[1]
        lon, lat = float(lon), float(lat)
    except (TypeError, ValueError, IndexError, KeyError):
        raise RouteGeometryError('invalid_coordinate', f'第 {index + 1} 个坐标必须是 [经度, 纬度]')
    if not math.isfinite(lon) or not math.isfinite(lat) or not -180 <= lon <= 180 or not -90 <= lat <= 90:
        raise RouteGeometryError('invalid_coordinate', f'第 {index + 1} 个坐标超出有效经纬度范围')
    return lon, lat


def coordinates_from_task(task):
    points = ((task or {}).get('data') or {}).get('pointsList') or []
    if not isinstance(points, list):
        raise RouteGeometryError('invalid_points', '路线 pointsList 格式无效')
    result = []
    for index, point in enumerate(points):
        raw = (point or {}).get('point')
        try:
            parts = str(raw).split(',')
            if len(parts) != 2:
                raise ValueError()
            result.append(_coordinate(parts, index))
        except (ValueError, TypeError):
            raise RouteGeometryError('invalid_coordinate', f'第 {index + 1} 个路线坐标格式无效')
    return result


def _cumulative(coordinates, *, check_gaps=True):
    if len(coordinates) < 2:
        raise RouteGeometryError('too_few_points', '路线至少需要两个坐标点')
    result = [0.0]
    for index, (first, second) in enumerate(zip(coordinates, coordinates[1:]), 1):
        distance = haversine_distance(first, second)
        if not math.isfinite(distance):
            raise RouteGeometryError('invalid_geometry', f'第 {index + 1} 个坐标段距离无效')
        if check_gaps and distance > MAX_SEGMENT_M:
            raise RouteGeometryError('route_gap', f'第 {index + 1} 个坐标段间距 {distance:.1f} 米，超过 100 米')
        result.append(result[-1] + distance)
    if result[-1] <= 0.01:
        raise RouteGeometryError('zero_length', '路线总长度必须大于 1 厘米')
    return result


def _shape_deviation(first, second, samples=21):
    """Compare two directed polylines at equal distance fractions."""
    first_cum = _cumulative(first, check_gaps=False)
    second_cum = _cumulative(second, check_gaps=False)

    def at_fraction(line, cum, fraction):
        distance = cum[-1] * fraction
        low, high = 0, len(cum) - 1
        while low + 1 < high:
            mid = (low + high) // 2
            if cum[mid] < distance:
                low = mid
            else:
                high = mid
        segment = cum[high] - cum[low]
        amount = 0.0 if segment <= 1e-9 else (distance - cum[low]) / segment
        a, b = line[low], line[high]
        return (a[0] + (b[0] - a[0]) * amount,
                a[1] + (b[1] - a[1]) * amount)

    return [haversine_distance(at_fraction(first, first_cum, n / (samples - 1)),
                               at_fraction(second, second_cum, n / (samples - 1)))
            for n in range(samples)]


def _shape_deviation_ranges(coordinates, cumulative, first_start, first_end,
                            second_start, second_end, samples=21):
    def at_fraction(start, end, fraction):
        distance = cumulative[start] + (cumulative[end] - cumulative[start]) * fraction
        high = bisect_left(cumulative, distance, lo=start, hi=end + 1)
        high = min(end, max(start, high))
        if high == start or cumulative[high] <= distance:
            low = high
        else:
            low = high - 1
        width = cumulative[high] - cumulative[low]
        amount = 0.0 if width <= 1e-9 else (distance - cumulative[low]) / width
        a, b = coordinates[low], coordinates[high]
        return (a[0] + (b[0] - a[0]) * amount,
                a[1] + (b[1] - a[1]) * amount)

    return [haversine_distance(at_fraction(first_start, first_end, n / (samples - 1)),
                               at_fraction(second_start, second_end, n / (samples - 1)))
            for n in range(samples)]


def _anchor_matches(coordinates, cumulative, radius_m=10.0):
    """Index nearby existing coordinates without a quadratic all-pairs scan."""
    latitude0 = math.radians(sum(point[1] for point in coordinates) / len(coordinates))
    origin_lon, origin_lat = coordinates[0]
    scale_x = max(1.0, 111_320.0 * math.cos(latitude0))
    projected = [((lon - origin_lon) * scale_x, (lat - origin_lat) * 111_320.0)
                 for lon, lat in coordinates]
    cell = radius_m
    grid = defaultdict(list)
    matches = [[] for _ in coordinates]
    for index, (x, y) in enumerate(projected):
        key_x, key_y = math.floor(x / cell), math.floor(y / cell)
        nearby = []
        for gx in range(key_x - 1, key_x + 2):
            for gy in range(key_y - 1, key_y + 2):
                for other in grid[(gx, gy)]:
                    travelled = cumulative[index] - cumulative[other]
                    if travelled < 100.0:
                        continue
                    deviation = math.hypot(x - projected[other][0], y - projected[other][1])
                    if deviation <= radius_m:
                        nearby.append((travelled, deviation, other))
        nearby.sort()
        groups = []
        for candidate in nearby:
            if not groups or candidate[0] - groups[-1][-1][0] > 20.0:
                groups.append([])
            groups[-1].append(candidate)
        for group in groups:
            other = min(group, key=lambda candidate: candidate[1])[2]
            matches[index].append(other)
            matches[other].append(index)
        grid[(key_x, key_y)].append(index)
    return matches


def detect_stable_lap(coordinates):
    """Find a repeated, stable, same-direction closed lap from existing points.

    Also returns ``lap_slices`` listing every observed traversal so downstream
    corridor synthesis can blend across real laps and learn track width.
    """
    if len(coordinates) < 12:
        raise RouteGeometryError('lap_not_found', '路线点太少，无法验证重复单圈')
    route_cumulative = _cumulative(coordinates)
    matches = _anchor_matches(coordinates, route_cumulative)
    candidates = []
    min_index_span = 8
    for start, occurrences in enumerate(matches):
        raw_ends = sorted(index for index in occurrences if index - start >= min_index_span)
        groups = []
        for index in raw_ends:
            travelled = route_cumulative[index] - route_cumulative[start]
            if not groups or travelled - groups[-1][-1][0] > 20.0:
                groups.append([])
            groups[-1].append((travelled, index))
        ends = [min(group, key=lambda pair: haversine_distance(
            coordinates[start], coordinates[pair[1]]))[1] for group in groups]
        if len(ends) < 2:
            continue
        for middle in ends:
            first_length = route_cumulative[middle] - route_cumulative[start]
            if first_length < 120.0 or first_length > 2500.0:
                continue
            low_dist = route_cumulative[middle] + first_length * 0.90
            high_dist = route_cumulative[middle] + first_length * 1.10
            low_index = bisect_left(route_cumulative, low_dist, lo=middle + 1)
            high_index = bisect_right(route_cumulative, high_dist, lo=low_index)
            lower, upper = bisect_left(ends, low_index), bisect_left(ends, high_index)
            for end in ends[lower:upper]:
                deviations = _shape_deviation_ranges(
                    coordinates, route_cumulative, start, middle, middle, end)
                sorted_dev = sorted(deviations)
                median = sorted_dev[len(sorted_dev) // 2]
                p90 = sorted_dev[min(len(sorted_dev) - 1, int(len(sorted_dev) * 0.9))]
                if median > max(8.0, first_length * 0.025) or p90 > max(20.0, first_length * 0.07):
                    continue
                slices = [(start, middle), (middle, end)]
                repeat_count = 2
                last = end
                reference_length = first_length
                while repeat_count < 12:
                    expected = route_cumulative[last] + reference_length
                    lo = bisect_left(route_cumulative, expected - max(20.0, reference_length * 0.10), lo=last + 1)
                    hi = bisect_right(route_cumulative, expected + max(20.0, reference_length * 0.10), lo=lo)
                    lo_pos, hi_pos = bisect_left(ends, lo), bisect_left(ends, hi)
                    viable = []
                    for next_end in ends[lo_pos:hi_pos]:
                        shape_length = route_cumulative[next_end] - route_cumulative[last]
                        if shape_length < 100.0:
                            continue
                        deviation = sorted(_shape_deviation_ranges(
                            coordinates, route_cumulative, start, middle, last, next_end))
                        med = deviation[len(deviation) // 2]
                        tail = deviation[min(len(deviation) - 1, int(len(deviation) * 0.9))]
                        if med <= max(8.0, reference_length * 0.025) and tail <= max(20.0, reference_length * 0.07):
                            viable.append((med, abs(shape_length - reference_length), next_end))
                    if not viable:
                        break
                    next_chosen = min(viable)[2]
                    slices.append((last, next_chosen))
                    last = next_chosen
                    repeat_count += 1
                candidates.append((repeat_count, -median, first_length, start, middle, end,
                                   median, p90, slices))
    if not candidates:
        raise RouteGeometryError(
            'lap_unreliable',
            '未能可靠识别到至少两圈同方向、形状稳定的重复单圈路线；请选含有重复圈段的路线')
    chosen = max(candidates, key=lambda item: (item[0], item[1], item[2]))
    repeat_count, _, lap_length, start, middle, end, median, p90, slices = chosen
    return {'start_index': start, 'end_index': middle,
            'comparison_end_index': end, 'lap_length_m': lap_length,
            'observed_laps': repeat_count, 'median_deviation_m': median,
            'p90_deviation_m': p90, 'lap_slices': slices}


def _detect_single_loop(coordinates, route_cumulative):
    """Fallback detector for a single closed loop (e.g., 1-lap campus ring)."""
    total_m = route_cumulative[-1]
    if len(coordinates) < 8 or total_m < 120.0:
        return None
    end_gap = haversine_distance(coordinates[0], coordinates[-1])
    if end_gap <= min(35.0, max(15.0, total_m * 0.04)):
        return {
            'start_index': 0,
            'end_index': len(coordinates) - 1,
            'lap_length_m': total_m,
            'observed_laps': 1,
            'lap_slices': [(0, len(coordinates) - 1)],
            'median_deviation_m': 0.0,
            'p90_deviation_m': 0.0,
        }
    matches = _anchor_matches(coordinates, route_cumulative, radius_m=22.0)
    best = None
    for start, occurrences in enumerate(matches):
        for end in occurrences:
            if end - start < 8:
                continue
            length = route_cumulative[end] - route_cumulative[start]
            if length < 120.0 or length > 5000.0:
                continue
            gap = haversine_distance(coordinates[start], coordinates[end])
            score = (length, -gap)
            if best is None or score > best[0]:
                best = (score, start, end, length)
    if best is None:
        return None
    _, start, end, length = best
    if length < max(120.0, total_m * 0.35):
        return None
    return {
        'start_index': start,
        'end_index': end,
        'lap_length_m': length,
        'observed_laps': 1,
        'lap_slices': [(start, end)],
        'median_deviation_m': 0.0,
        'p90_deviation_m': 0.0,
    }


def _detect_route_structure(coordinates):
    """Classify route into multi_lap, single_loop, or corridor_out_and_back."""
    route_cumulative = _cumulative(coordinates)
    try:
        lap = detect_stable_lap(coordinates)
        return 'multi_lap', lap, route_cumulative
    except RouteGeometryError:
        pass
    single = _detect_single_loop(coordinates, route_cumulative)
    if single is not None:
        return 'single_loop', single, route_cumulative
    if route_cumulative[-1] < 60.0:
        raise RouteGeometryError('lap_unreliable', '原路线过短，无法按里程生成路线')
    return 'corridor_out_and_back', {
        'start_index': 0,
        'end_index': len(coordinates) - 1,
        'lap_length_m': route_cumulative[-1],
        'observed_laps': 0,
        'lap_slices': [(0, len(coordinates) - 1)],
        'median_deviation_m': 0.0,
        'p90_deviation_m': 0.0,
    }, route_cumulative


def _interpolate_line(first, second, fraction):
    return (first[0] + (second[0] - first[0]) * fraction,
            first[1] + (second[1] - first[1]) * fraction)


def _task_point_template(points, index):
    return copy.deepcopy(points[min(max(index, 0), len(points) - 1)])


def _ensure_max_segment(coords, templates, max_seg_m=92.0):
    """Subdivide any segment approaching MAX_SEGMENT_M so output never trips route_gap."""
    if len(coords) < 2:
        return coords, templates
    out_c = [coords[0]]
    out_t = [templates[0]]
    for i in range(1, len(coords)):
        a, b = out_c[-1], coords[i]
        d = haversine_distance(a, b)
        if d <= 1e-6:
            continue
        if d > max_seg_m:
            steps = int(math.ceil(d / (max_seg_m * 0.75)))
            for s in range(1, steps):
                frac = s / steps
                out_c.append(_interpolate_line(a, b, frac))
                out_t.append(copy.deepcopy(templates[i]))
        out_c.append(b)
        out_t.append(copy.deepcopy(templates[i]))
    return out_c, out_t


def _trim_to_distance(coords, templates, target_m):
    """Trim a polyline cleanly to exact target_m metres."""
    if len(coords) < 2:
        return coords, templates
    out_c = [coords[0]]
    out_t = [templates[0]]
    acc = 0.0
    for i in range(1, len(coords)):
        a, b = out_c[-1], coords[i]
        d = haversine_distance(a, b)
        if d <= 1e-6:
            continue
        remaining = target_m - acc
        if remaining <= 0.0:
            break
        if d >= remaining:
            frac = remaining / d
            chosen = b if frac >= 0.999999 else _interpolate_line(a, b, frac)
            out_c.append(chosen)
            out_t.append(copy.deepcopy(templates[i]))
            acc += haversine_distance(a, chosen)
            break
        out_c.append(b)
        out_t.append(copy.deepcopy(templates[i]))
        acc += d
    return out_c, out_t


def _checkpoint_coverage_score(coords, checkpoint_task):
    """Quick score for candidate selection: (passes_all, hit_count, order_ok)."""
    if not isinstance(checkpoint_task, dict):
        return (True, 0, True)
    checkpoints = checkpoint_task.get('points')
    radius_m = checkpoint_task.get('radius_m')
    if (not isinstance(checkpoints, list) or not checkpoints or
            isinstance(radius_m, bool) or not isinstance(radius_m, (int, float)) or radius_m <= 0):
        return (True, 0, True)
    cp_list = [(float(cp[0]), float(cp[1])) for cp in checkpoints]
    # Subsample slightly for fast candidate scoring while still preserving close hits.
    step = max(1, len(coords) // 450)
    sampled = coords[::step]
    if sampled[-1] != coords[-1]:
        sampled.append(coords[-1])
    hit_indices = []
    for cp in cp_list:
        hits = [idx for idx, pt in enumerate(sampled) if haversine_distance(pt, cp) < radius_m * 0.98]
        hit_indices.append(hits)
    hit_count = sum(1 for h in hit_indices if h)
    required = checkpoint_task.get('local_required_count') or len(cp_list)
    order_ok = True
    if checkpoint_task.get('order_rule') == 'ordered':
        prev = -1
        for hits in hit_indices:
            found = next((idx for idx in hits if idx >= prev), None)
            if found is None:
                order_ok = False
                break
            prev = found
    start_ok = True if not checkpoint_task.get('start_point_required') else bool(hit_indices[0])
    end_ok = True if not checkpoint_task.get('end_point_required') else bool(hit_indices[-1])
    passes = hit_count >= required and order_ok and start_ok and end_ok
    return (passes, hit_count, order_ok)


def _extract_baselines(body, source_points, start, end):
    pace = _number(body.get('recodePace', 0), 'recodePace', fallback=0)
    if pace <= 0:
        source_duration = _number(body.get('duration', 0), 'duration', fallback=0)
        source_distance = _number(body.get('recordMileage', 0), 'recordMileage', fallback=0)
        pace = source_duration / 60.0 / source_distance if source_duration > 0 and source_distance > 0 else 6.2
    cadence = _number(body.get('recodeCadence', 0), 'recodeCadence', fallback=0)
    if cadence <= 0:
        t0 = _number(source_points[start].get('runTime', 0), 'runTime', fallback=0)
        t1 = _number(source_points[end].get('runTime', 0), 'runTime', fallback=0)
        s0 = _number(source_points[start].get('runStep', 0), 'runStep', fallback=0)
        s1 = _number(source_points[end].get('runStep', 0), 'runStep', fallback=0)
        if t1 > t0 and s1 > s0:
            cadence = (s1 - s0) * 60.0 / (t1 - t0)
        else:
            cadence = 168.0
    return pace, cadence


def _write_points(task, coordinates, times, steps, templates, *, speeds=None):
    body = task.setdefault('data', {})
    points = []
    mileage = 0.0
    prev_time = 0
    prev_step = 0
    for index, coordinate in enumerate(coordinates):
        if index:
            mileage += haversine_distance(coordinates[index - 1], coordinate)
        point = copy.deepcopy(templates[index])
        point['point'] = f'{coordinate[0]:.12f},{coordinate[1]:.12f}'
        point['runMileage'] = mileage
        raw_t = int(round(times[index]))
        raw_s = int(round(steps[index]))
        if index == 0:
            run_time = max(0, raw_t)
            run_step = max(0, raw_s)
        else:
            run_time = max(prev_time, raw_t)
            run_step = max(prev_step, raw_s)
        prev_time = run_time
        prev_step = run_step
        point['runTime'] = run_time
        point['runStep'] = run_step
        if speeds is not None and index < len(speeds):
            point['speed'] = speeds[index]
        elif index == 0:
            point['speed'] = '0.0'
        else:
            delta_time = max(0, point['runTime'] - points[-1]['runTime'])
            delta_m = mileage - points[-1]['runMileage']
            point['speed'] = ('0.0' if delta_m <= 0.01 or delta_time <= 0
                              else f'{min(25.0, delta_time / 60.0 / (delta_m / 1000.0)):.2f}')
        points.append(point)
    if len(points) < 2 or len(points) > MAX_POINTS:
        raise RouteGeometryError('point_limit', f'生成路线点数必须在 2～{MAX_POINTS} 之间')
    total_m = mileage
    duration = max(1, int(points[-1]['runTime'] - points[0]['runTime']))
    step_count = max(0, int(points[-1]['runStep'] - points[0]['runStep']))
    body['pointsList'] = points
    body['duration'] = duration
    body['recordMileage'] = total_m / 1000.0
    body['recodeCadence'] = (step_count * 60.0 / duration) if duration else 0.0
    body['recodePace'] = duration / 60.0 / (total_m / 1000.0)
    return total_m


def _smooth_close_xy(xy_pts):
    """Close a detected lap gently over its trailing ~12% instead of snapping one jump."""
    pts = list(xy_pts)
    if len(pts) < 4:
        if pts:
            pts[-1] = pts[0]
        return pts
    dx = pts[0][0] - pts[-1][0]
    dy = pts[0][1] - pts[-1][1]
    if math.hypot(dx, dy) <= 1e-6:
        pts[-1] = pts[0]
        return pts
    blend_n = min(len(pts) - 2, max(6, int(len(pts) * 0.14)))
    start_i = len(pts) - 1 - blend_n
    for offset in range(1, blend_n + 1):
        t = offset / blend_n
        w = t * t * (3.0 - 2.0 * t)
        idx = start_i + offset
        pts[idx] = (pts[idx][0] + dx * w, pts[idx][1] + dy * w)
    pts[-1] = pts[0]
    return pts


def _build_closed_loop_skeleton(
    lap_xy_list,
    base_templates,
    start_idx,
    reverse,
    target_m,
    spec,
    rng,
    *,
    randomize=True,
):
    """Assemble a multi-lap XY skeleton with per-lap real-trajectory blending."""
    # Generous over-generation absorbs GPS jitter smoothing shrinkage on dense real tracks.
    over_target = target_m * 1.15 + 120.0
    out_xy = []
    out_tmpls = []
    out_fracs = []
    out_lap_ids = []
    acc = 0.0
    lap_idx = 0
    full_laps = 0
    partial_fraction = 0.0

    while acc < over_target:
        if len(out_xy) >= MAX_POINTS - 8:
            break
        if randomize and len(lap_xy_list) >= 2:
            raw_lap = blend_observed_lap(lap_xy_list, spec, rng)
        else:
            raw_lap = list(lap_xy_list[0])
        rot_xy, rot_tmpls = rotate_closed_loop(raw_lap, base_templates, start_idx, reverse=reverse)
        rot_cum = cumulative_distances_xy(rot_xy)
        lap_len = max(1e-6, rot_cum[-1])
        lap_done = True
        for i in range(len(rot_xy)):
            if lap_idx > 0 and i == 0:
                continue
            pt = rot_xy[i]
            if out_xy:
                seg_d = math.hypot(pt[0] - out_xy[-1][0], pt[1] - out_xy[-1][1])
                if seg_d <= 1e-6:
                    continue
                acc += seg_d
            out_xy.append(pt)
            out_tmpls.append(rot_tmpls[i])
            out_fracs.append(rot_cum[i] / lap_len)
            out_lap_ids.append(lap_idx)
            if acc >= over_target:
                partial_fraction = rot_cum[i] / lap_len
                lap_done = False
                break
        if lap_done:
            full_laps += 1
        lap_idx += 1
        if lap_idx > 200:
            break
    return out_xy, out_tmpls, out_fracs, out_lap_ids, full_laps, partial_fraction


def _build_corridor_skeleton(
    coords_xy,
    templates,
    target_m,
    reverse,
    spec,
    rng,
    *,
    randomize=True,
    start_fraction=0.0,
):
    """Assemble an open-corridor skeleton (subsegment cut or smooth U-turn out-and-back)."""
    base_xy = list(reversed(coords_xy)) if reverse else list(coords_xy)
    base_tmpls = list(reversed(templates)) if reverse else list(templates)
    cum = cumulative_distances_xy(base_xy)
    total_m = max(1e-6, cum[-1])
    over_target = target_m * 1.15 + 120.0

    # Case 1: target fits inside a single pass -> take a varied contiguous slice.
    if over_target <= total_m:
        max_start_m = max(0.0, total_m - over_target)
        start_m = max_start_m * max(0.0, min(1.0, start_fraction))
        start_i = max(0, bisect_left(cum, start_m) - 1)
        out_xy = [base_xy[start_i]]
        out_tmpls = [base_tmpls[start_i]]
        out_fracs = [cum[start_i] / total_m]
        out_laps = [0]
        acc = 0.0
        for i in range(start_i + 1, len(base_xy)):
            seg_d = math.hypot(base_xy[i][0] - out_xy[-1][0], base_xy[i][1] - out_xy[-1][1])
            if seg_d <= 1e-6:
                continue
            acc += seg_d
            out_xy.append(base_xy[i])
            out_tmpls.append(base_tmpls[i])
            out_fracs.append(cum[i] / total_m)
            out_laps.append(0)
            if acc >= over_target:
                break
        return out_xy, out_tmpls, out_fracs, out_laps, 0, min(1.0, target_m / total_m)

    # Case 2: target longer than single pass -> smooth out-and-back with rounded turnaround.
    out_xy = []
    out_tmpls = []
    out_fracs = []
    out_laps = []
    acc = 0.0
    leg = 0
    _, normals, _ = compute_frames_and_curvature(base_xy, cum, closed=False)
    turn_side = 1.0 if (not randomize or rng.random() < 0.5) else -1.0

    while acc < over_target and leg < 120:
        forward = (leg % 2 == 0)
        idxs = range(len(base_xy)) if forward else range(len(base_xy) - 1, -1, -1)
        # Smoothly round the turnaround apex with a small lateral arc (~0.9m) so it is not a 180-deg spike.
        if leg > 0 and out_xy:
            end_i = 0 if forward else len(base_xy) - 1
            nx, ny = normals[end_i]
            apex_shift = 0.95 * turn_side * (1.0 if forward else -1.0)
            apex = (base_xy[end_i][0] + nx * apex_shift, base_xy[end_i][1] + ny * apex_shift)
            seg_d = math.hypot(apex[0] - out_xy[-1][0], apex[1] - out_xy[-1][1])
            if seg_d > 0.05:
                out_xy.append(apex)
                out_tmpls.append(base_tmpls[end_i])
                out_fracs.append(cum[end_i] / total_m)
                out_laps.append(leg)
                acc += seg_d
        for pos, i in enumerate(idxs):
            if leg > 0 and pos == 0:
                continue
            pt = base_xy[i]
            if out_xy:
                seg_d = math.hypot(pt[0] - out_xy[-1][0], pt[1] - out_xy[-1][1])
                if seg_d <= 1e-6:
                    continue
                acc += seg_d
            out_xy.append(pt)
            out_tmpls.append(base_tmpls[i])
            out_fracs.append(cum[i] / total_m)
            out_laps.append(leg)
            if acc >= over_target:
                break
        leg += 1
    return out_xy, out_tmpls, out_fracs, out_laps, max(0, leg - 1), 0.5


def generate_distance_route(
    task,
    target_distance_km,
    max_offset_m=0.8,
    rng=None,
    duration_jitter_ratio=0.0,
    cadence_jitter_spm=0.0,
    *,
    profile=DEFAULT_ROUTE_PROFILE,
    randomize=None,
    target_range_km=None,
    checkpoint_task=None,
):
    """Synthesize a natural, human-like route matching target distance/range.

    Supports multi-lap corridors, single loops, and open out-and-back routes
    with three risk/randomness presets (conservative, balanced, expressive).
    Returns ``(task_copy, metadata)``.
    """
    rng = rng or random
    target_m = _number(target_distance_km, 'distance target') * 1000.0
    max_offset_m = _number(max_offset_m, 'table_position_jitter_m')
    duration_jitter_ratio = _number(duration_jitter_ratio, 'table_duration_jitter_ratio')
    cadence_jitter_spm = _number(cadence_jitter_spm, 'table_cadence_jitter_spm')
    if not math.isfinite(target_m) or target_m <= 0:
        raise RouteGeometryError('target_out_of_range', '目标里程需要是大于零的有效数值')
    if not 0.0 <= max_offset_m <= 8.0:
        raise RouteGeometryError('drift_out_of_range', 'table_position_jitter_m 必须在 0～8 米之间')
    if not 0.0 <= duration_jitter_ratio <= 0.08:
        raise RouteGeometryError('duration_jitter_out_of_range', 'table_duration_jitter_ratio 必须在 0～0.08 之间')
    if not 0.0 <= cadence_jitter_spm <= 10.0:
        raise RouteGeometryError('cadence_jitter_out_of_range', 'table_cadence_jitter_spm 必须在 0～10 之间')

    profile_id = normalize_route_profile(profile)
    spec = profile_spec(profile_id)
    if randomize is None:
        randomize = bool(max_offset_m > 0 or duration_jitter_ratio > 0 or cadence_jitter_spm > 0)
    randomize = bool(randomize)

    # Effective lateral safety cap: if randomize is enabled, let presets drive
    # natural variation while still respecting user slider if raised/lowered.
    if not randomize:
        eff_max_offset = 0.0
    else:
        preset_cap = float(spec['single_lap_max_offset_m'])
        eff_max_offset = max_offset_m if max_offset_m > 0 else preset_cap
        # Even if user dragged slider to 8m, keep conservative/balanced bounded safely.
        safety_ceiling = {'conservative': 2.2, 'balanced': 3.2, 'expressive': 4.2}[profile_id]
        eff_max_offset = min(eff_max_offset, safety_ceiling)

    original = copy.deepcopy(task)
    body = original.get('data') or {}
    source_points = body.get('pointsList') or []
    coordinates = coordinates_from_task(original)
    mode, struct, _ = _detect_route_structure(coordinates)
    start, end = struct['start_index'], struct['end_index']
    lap_length = struct['lap_length_m']
    if lap_length <= 0:
        raise RouteGeometryError('lap_unreliable', '检测到的路线长度无效')

    base_pace, base_cadence = _extract_baselines(body, source_points, start, end)
    proj = LocalProjection(coordinates)

    # Build candidate target lengths within target_range_km when provided.
    min_m = max_m = target_m
    if target_range_km is not None:
        r_min, r_max = float(target_range_km[0]) * 1000.0, float(target_range_km[1]) * 1000.0
        if math.isfinite(r_min) and math.isfinite(r_max) and 0 < r_min <= r_max:
            min_m, max_m = r_min, r_max
    margin_m = min(5.0, max(0.0, (max_m - min_m) / 2.0))
    safe_min_m, safe_max_m = min_m + margin_m, max_m - margin_m
    candidate_targets = [max(safe_min_m, min(safe_max_m, target_m))]
    if randomize and safe_max_m - safe_min_m > 20.0:
        for _ in range(5):
            candidate_targets.append(rng.uniform(safe_min_m, safe_max_m))

    lap_xy_list: list[list[tuple[float, float]]] = []
    envelope = None
    chosen_phase = 0
    chosen_target_m = candidate_targets[0]
    chosen_start_frac = 0.0

    if mode in ('multi_lap', 'single_loop'):
        for s_i, e_i in struct['lap_slices']:
            seg_c = list(coordinates[s_i:e_i + 1])
            if len(seg_c) <= MAX_POINTS:
                lap_xy_list.append(_smooth_close_xy([proj.to_xy(c) for c in seg_c]))
        if not lap_xy_list:
            raise RouteGeometryError('point_limit', f'单圈点数超过 {MAX_POINTS}')
        base_templates = [_task_point_template(source_points, idx) for idx in range(start, end + 1)]
        base_templates[-1] = copy.deepcopy(base_templates[0])
        ref_xy = lap_xy_list[0]
        ref_cum = cumulative_distances_xy(ref_xy)
        _, _, ref_curv = compute_frames_and_curvature(ref_xy, ref_cum, closed=True)
        envelope = build_corridor_envelope(lap_xy_list, spec, eff_max_offset)

        phase_pool = (pick_straight_phase_candidates(ref_xy, ref_cum, ref_curv,
                                                     float(spec['phase_shift_span']), rng, count=6)
                      if randomize else [0])

        # Evaluate candidate (phase, target_m) tuples for checkpoint safety & straight stop
        # while always preserving the track's natural forward running direction.
        scored = []
        for ph in phase_pool[:5]:
            for cand_t in candidate_targets[:4]:
                sk_xy, sk_t, _, _, _, _ = _build_closed_loop_skeleton(
                    lap_xy_list, base_templates, ph, False, cand_t, spec, rng, randomize=False)
                sk_ll = [proj.to_lonlat(p) for p in sk_xy]
                sk_ll, _ = _trim_to_distance(sk_ll, sk_t, cand_t)
                cp_ok, hit_cnt, ord_ok = _checkpoint_coverage_score(sk_ll, checkpoint_task)
                end_xy = [proj.to_xy(p) for p in sk_ll[-min(len(sk_ll), 15):]]
                end_cum = cumulative_distances_xy(end_xy)
                _, _, end_k = compute_frames_and_curvature(end_xy, end_cum, closed=False)
                stop_curv = abs(end_k[-1]) if end_k else 0.0
                phase_bonus = 0.2 if (randomize and ph != 0) else 0.0
                score = (
                    (100.0 if cp_ok else 0.0)
                    + hit_cnt * 10.0
                    + (5.0 if ord_ok else 0.0)
                    - min(3.0, stop_curv * 40.0)
                    + phase_bonus
                    + (rng.uniform(0.0, 0.45) if randomize else 0.0)
                )
                scored.append((score, ph, cand_t))
        best = max(scored, key=lambda item: item[0])
        _, chosen_phase, chosen_target_m = best

        sk_xy, sk_tmpls, sk_fracs, sk_laps, full_laps, partial_fraction = _build_closed_loop_skeleton(
            lap_xy_list, base_templates, chosen_phase, False,
            chosen_target_m, spec, rng, randomize=randomize)
        base_ll = [proj.to_lonlat(p) for p in sk_xy]
        # Build corridor envelope in the EXACT same spatially-aligned rotated frame as the skeleton.
        start_xy = lap_xy_list[0][chosen_phase % max(1, len(lap_xy_list[0]) - 1)]
        aligned_laps_xy = []
        for idx_l, lxy in enumerate(lap_xy_list):
            if idx_l == 0:
                l_idx = chosen_phase
            else:
                body_len = max(1, len(lxy) - 1)
                l_idx = min(range(body_len),
                            key=lambda j: math.hypot(lxy[j][0] - start_xy[0], lxy[j][1] - start_xy[1]))
            aligned_laps_xy.append(
                rotate_closed_loop(lxy, [None] * len(lxy), l_idx, reverse=False)[0]
            )
        aligned_envelope = build_corridor_envelope(aligned_laps_xy, spec, eff_max_offset)
        envelope = aligned_envelope
        shifted_xy = (apply_corridor_offsets_global(
            sk_xy, sk_fracs, sk_laps, aligned_envelope, spec, eff_max_offset, rng)
            if randomize and eff_max_offset > 0 else list(sk_xy))
        shifted_ll = [proj.to_lonlat(p) for p in shifted_xy]
    else:
        # Open corridor (point-to-point or out-and-back), preserving natural forward start.
        raw_xy = [proj.to_xy(c) for c in coordinates]
        base_templates = [_task_point_template(source_points, idx) for idx in range(len(coordinates))]
        frac_pool = [rng.random() for _ in range(4)] if randomize else [0.0]

        scored = []
        for sf in frac_pool[:4]:
            for cand_t in candidate_targets[:3]:
                sk_xy, sk_t, _, _, _, _ = _build_corridor_skeleton(
                    raw_xy, base_templates, cand_t, False, spec, rng,
                    randomize=False, start_fraction=sf)
                sk_ll = [proj.to_lonlat(p) for p in sk_xy]
                sk_ll, _ = _trim_to_distance(sk_ll, sk_t, cand_t)
                cp_ok, hit_cnt, ord_ok = _checkpoint_coverage_score(sk_ll, checkpoint_task)
                score = (
                    (100.0 if cp_ok else 0.0)
                    + hit_cnt * 10.0
                    + (5.0 if ord_ok else 0.0)
                    + (rng.uniform(0.0, 0.35) if randomize else 0.0)
                )
                scored.append((score, sf, cand_t))
        _, chosen_start_frac, chosen_target_m = max(scored, key=lambda item: item[0])

        sk_xy, sk_tmpls, sk_fracs, sk_laps, full_laps, partial_fraction = _build_corridor_skeleton(
            raw_xy, base_templates, chosen_target_m, False, spec, rng,
            randomize=randomize, start_fraction=chosen_start_frac)
        base_ll = [proj.to_lonlat(p) for p in sk_xy]
        shifted_xy = (apply_corridor_offsets_global(
            sk_xy, sk_fracs, sk_laps, None, spec, eff_max_offset, rng)
            if randomize and eff_max_offset > 0 else list(sk_xy))
        shifted_ll = [proj.to_lonlat(p) for p in shifted_xy]

    # Guard checkpoints before trimming so hit points stay safely inside radii.
    guarded_ll, guarded_tmpls = guard_checkpoints_on_path(base_ll, shifted_ll, sk_tmpls, checkpoint_task)
    guarded_ll, guarded_tmpls = _ensure_max_segment(guarded_ll, guarded_tmpls)
    output_coords, output_tmpls = _trim_to_distance(guarded_ll, guarded_tmpls, chosen_target_m)
    output_coords, output_tmpls = _ensure_max_segment(output_coords, output_tmpls)

    if len(output_coords) < 2 or len(output_coords) > MAX_POINTS:
        raise RouteGeometryError('point_limit', f'生成路线点数必须在 2～{MAX_POINTS} 之间')

    final_distance = _cumulative(output_coords)[-1]
    if final_distance > chosen_target_m + 5.0 or final_distance < chosen_target_m - 5.0:
        raise RouteGeometryError(
            'target_tolerance',
            f'生成里程与目标相差 {abs(final_distance - chosen_target_m):.2f} 米，超过 5 米容差')
    if target_range_km is not None and (final_distance < min_m - 0.5 or final_distance > max_m + 0.5):
        raise RouteGeometryError('target_tolerance', '生成里程超出目标范围，请重试')

    output_times, output_steps, output_speeds, kin_meta = synthesize_human_kinematics(
        output_coords,
        base_pace,
        base_cadence,
        spec,
        rng,
        randomize=randomize,
        duration_jitter_ratio=duration_jitter_ratio,
        cadence_jitter_spm=cadence_jitter_spm,
    )

    result = copy.deepcopy(original)
    _write_points(result, output_coords, output_times, output_steps, output_tmpls, speeds=output_speeds)
    sync_manage_list(result.get('data') or {}, output_coords, checkpoint_task=checkpoint_task)

    phase_frac = 0.0
    if mode in ('multi_lap', 'single_loop') and lap_xy_list:
        denom = max(1, len(lap_xy_list[0]) - 1)
        phase_frac = round(chosen_phase / denom, 3)

    metadata = {
        'strategy': 'distance',
        'profile': profile_id,
        'profile_label': spec['label'],
        'generation_mode': mode,
        'corridor_bounded': bool(envelope and envelope.get('has_empirical_corridor')),
        'reversed': False,
        'phase_shift_fraction': phase_frac,
        'target_distance_km': chosen_target_m / 1000.0,
        'actual_distance_km': final_distance / 1000.0,
        'lap_length_m': lap_length,
        'lap_start_index': start,
        'lap_end_index': end,
        'observed_laps': struct['observed_laps'],
        'full_laps': full_laps,
        'partial_lap_fraction': round(partial_fraction, 3),
        'max_offset_m': eff_max_offset,
        'lap_match_median_deviation_m': struct['median_deviation_m'],
        'lap_match_p90_deviation_m': struct['p90_deviation_m'],
        'duration_factor': kin_meta.get('session_pace_factor', 1.0),
        'cadence': kin_meta.get('session_cadence_spm', base_cadence),
        'pace_style': kin_meta.get('pace_style', 'steady_cruise'),
        'micro_pauses': kin_meta.get('micro_pauses', 0),
        'pace_min': kin_meta.get('pace_min_min_per_km'),
        'pace_max': kin_meta.get('pace_max_min_per_km'),
        'cadence_min': kin_meta.get('cadence_min_spm'),
        'cadence_max': kin_meta.get('cadence_max_spm'),
    }
    return result, metadata


def humanize_original_route(
    task,
    max_offset_m=0.8,
    rng=None,
    duration_jitter_ratio=0.0,
    cadence_jitter_spm=0.0,
    *,
    profile=DEFAULT_ROUTE_PROFILE,
    randomize=True,
    checkpoint_task=None,
):
    """Apply corridor-safe drift, optional legal reversal, and human kinematics to an original route."""
    rng = rng or random
    profile_id = normalize_route_profile(profile)
    spec = profile_spec(profile_id)
    max_offset_m = _number(max_offset_m, 'table_position_jitter_m')
    duration_jitter_ratio = _number(duration_jitter_ratio, 'table_duration_jitter_ratio')
    cadence_jitter_spm = _number(cadence_jitter_spm, 'table_cadence_jitter_spm')
    if not 0.0 <= max_offset_m <= 8.0:
        raise RouteGeometryError('drift_out_of_range', 'table_position_jitter_m 必须在 0～8 米之间')
    if not 0.0 <= duration_jitter_ratio <= 0.08:
        raise RouteGeometryError('duration_jitter_out_of_range', 'table_duration_jitter_ratio 必须在 0～0.08 之间')
    if not 0.0 <= cadence_jitter_spm <= 10.0:
        raise RouteGeometryError('cadence_jitter_out_of_range', 'table_cadence_jitter_spm 必须在 0～10 之间')

    original = copy.deepcopy(task)
    body = original.get('data') or {}
    source_points = body.get('pointsList') or []
    coords = coordinates_from_task(original)
    _cumulative(coords)
    base_pace, base_cadence = _extract_baselines(body, source_points, 0, len(coords) - 1)
    if not randomize:
        return original, {'strategy': 'original', 'profile': profile_id, 'profile_label': spec['label']}

    proj = LocalProjection(coords)
    safety_ceiling = {'conservative': 2.2, 'balanced': 3.2, 'expressive': 4.2}[profile_id]
    eff_max_offset = min(max_offset_m if max_offset_m > 0 else float(spec['single_lap_max_offset_m']), safety_ceiling)

    work_coords = list(coords)
    work_tmpls = [_task_point_template(source_points, i) for i in range(len(source_points))]

    work_xy = [proj.to_xy(c) for c in work_coords]
    cum_xy = cumulative_distances_xy(work_xy)
    total_xy = max(1e-6, cum_xy[-1])
    fracs = [s / total_xy for s in cum_xy]
    # Try learning empirical corridor if this original route happens to have multiple laps.
    envelope = None
    try:
        lap = detect_stable_lap(work_coords)
        laps_xy = []
        for s_i, e_i in lap['lap_slices']:
            seg = list(work_coords[s_i:e_i + 1])
            seg[-1] = seg[0]
            laps_xy.append([proj.to_xy(c) for c in seg])
        if len(laps_xy) >= 2:
            envelope = build_corridor_envelope(laps_xy, spec, eff_max_offset)
            lap_len = max(1.0, lap['lap_length_m'])
            fracs = [(s % lap_len) / lap_len for s in cum_xy]
            lap_ids = [int(s // lap_len) for s in cum_xy]
        else:
            lap_ids = [0] * len(work_xy)
    except RouteGeometryError:
        lap_ids = [0] * len(work_xy)

    shifted_xy = (apply_corridor_offsets_global(work_xy, fracs, lap_ids, envelope, spec, eff_max_offset, rng)
                  if eff_max_offset > 0 else list(work_xy))
    shifted_ll = [proj.to_lonlat(p) for p in shifted_xy]
    guarded_ll, guarded_tmpls = guard_checkpoints_on_path(work_coords, shifted_ll, work_tmpls, checkpoint_task)
    output_coords, output_tmpls = _ensure_max_segment(guarded_ll, guarded_tmpls)
    _cumulative(output_coords)

    output_times, output_steps, output_speeds, kin_meta = synthesize_human_kinematics(
        output_coords, base_pace, base_cadence, spec, rng,
        randomize=True,
        duration_jitter_ratio=duration_jitter_ratio,
        cadence_jitter_spm=cadence_jitter_spm,
    )
    result = copy.deepcopy(original)
    total_m = _write_points(result, output_coords, output_times, output_steps, output_tmpls, speeds=output_speeds)
    sync_manage_list(result.get('data') or {}, output_coords, checkpoint_task=checkpoint_task)
    actual_max = max((haversine_distance(a, b) for a, b in zip(work_coords, output_coords)), default=0.0)
    result['data']['_randomization'] = {
        'profile': profile_id,
        'maxOffsetM': eff_max_offset,
        'actualMaxOffsetM': round(actual_max, 3),
        'durationFactor': kin_meta.get('session_pace_factor', 1.0),
        'cadence': kin_meta.get('session_cadence_spm', base_cadence),
        'paceStyle': kin_meta.get('pace_style', 'steady_cruise'),
    }
    metadata = {
        'strategy': 'original',
        'profile': profile_id,
        'profile_label': spec['label'],
        'corridor_bounded': bool(envelope and envelope.get('has_empirical_corridor')),
        'reversed': False,
        'actual_distance_km': total_m / 1000.0,
        'max_offset_m': eff_max_offset,
        'duration_factor': kin_meta.get('session_pace_factor', 1.0),
        'cadence': kin_meta.get('session_cadence_spm', base_cadence),
        'pace_style': kin_meta.get('pace_style', 'steady_cruise'),
        'micro_pauses': kin_meta.get('micro_pauses', 0),
        'pace_min': kin_meta.get('pace_min_min_per_km'),
        'pace_max': kin_meta.get('pace_max_min_per_km'),
        'cadence_min': kin_meta.get('cadence_min_spm'),
        'cadence_max': kin_meta.get('cadence_max_spm'),
    }
    return result, metadata


def edit_task_coordinates(task, coordinates):
    """Return a recalculated task for edited ``[lon, lat]`` arrays.

    The original task's pace and cadence are retained. Point-level time and step
    curves are interpolated by distance progress, so added and removed points do
    not introduce random timing changes.
    """
    if not isinstance(coordinates, (list, tuple)) or not 2 <= len(coordinates) <= MAX_POINTS:
        raise RouteGeometryError('point_limit', f'编辑坐标点数必须在 2～{MAX_POINTS} 之间')
    new_coords = [_coordinate(value, index) for index, value in enumerate(coordinates)]
    new_cumulative = _cumulative(new_coords)
    result = copy.deepcopy(task)
    body = result.get('data') or {}
    source_points = body.get('pointsList') or []
    if len(source_points) < 2:
        raise RouteGeometryError('invalid_points', '原路线至少需要两个点才能编辑')
    source_coords = coordinates_from_task(result)
    source_cumulative = _cumulative(source_coords)
    source_length = source_cumulative[-1]
    new_length = new_cumulative[-1]
    source_duration = _number(body.get('duration', 0), 'duration', fallback=0)
    raw_times = [_number(point.get('runTime', 0), 'runTime', fallback=0) for point in source_points]
    if raw_times[-1] > raw_times[0]:
        profile_times = [max(0.0, value - raw_times[0]) for value in raw_times]
        profile_duration = profile_times[-1]
    else:
        profile_duration = source_duration
        profile_times = [profile_duration * value / source_length for value in source_cumulative]
    old_distance_km = _number(body.get('recordMileage', 0), 'recordMileage', fallback=0)
    source_pace = _number(body.get('recodePace', 0), 'recodePace', fallback=0)
    if source_pace <= 0:
        source_pace = (source_duration / 60.0 / old_distance_km
                       if source_duration > 0 and old_distance_km > 0
                       else profile_duration / 60.0 / (source_length / 1000.0))
    if profile_duration <= 0:
        profile_duration = max(source_duration,
                               source_length / 1000.0 * source_pace * 60.0)
        profile_times = [profile_duration * value / source_length
                         for value in source_cumulative]
    duration = max(1, int(round(new_length / 1000.0 * source_pace * 60.0)))
    time_scale = duration / max(0.001, profile_duration)

    raw_steps = [_number(point.get('runStep', 0), 'runStep', fallback=0) for point in source_points]
    source_cadence = _number(body.get('recodeCadence', 0), 'recodeCadence', fallback=0)
    if source_cadence <= 0:
        step_duration = max(1.0, raw_times[-1] - raw_times[0])
        source_cadence = max(0.0, raw_steps[-1] - raw_steps[0]) * 60.0 / step_duration
    total_step_count = int(round(source_cadence * duration / 60.0))
    old_step_delta = max(0.0, raw_steps[-1] - raw_steps[0])
    if old_step_delta <= 0:
        profile_steps = [total_step_count * value / source_length for value in source_cumulative]
    else:
        profile_steps = [(max(0.0, value - raw_steps[0]) / old_step_delta) * total_step_count
                         for value in raw_steps]
    for index in range(1, len(profile_times)):
        profile_times[index] = max(profile_times[index], profile_times[index - 1])
        profile_steps[index] = max(profile_steps[index], profile_steps[index - 1])

    def interp(profile, distance):
        target = max(0.0, min(source_length, distance / new_length * source_length))
        low, high = 0, len(source_cumulative) - 1
        while low + 1 < high:
            middle = (low + high) // 2
            if source_cumulative[middle] < target:
                low = middle
            else:
                high = middle
        width = source_cumulative[high] - source_cumulative[low]
        fraction = 0.0 if width <= 1e-9 else (target - source_cumulative[low]) / width
        return profile[low] + (profile[high] - profile[low]) * fraction

    times = [interp(profile_times, distance) * time_scale for distance in new_cumulative]
    if times:
        times[0] = 0.0
        times[-1] = float(duration)
    steps = [interp(profile_steps, distance) for distance in new_cumulative]
    if steps:
        steps[0] = 0.0
        steps[-1] = float(total_step_count)

    templates = []
    for distance in new_cumulative:
        source_distance = distance / new_length * source_length
        right = min(len(source_cumulative) - 1,
                    bisect_left(source_cumulative, source_distance))
        candidates = (max(0, right - 1), right)
        nearest = min(candidates,
                      key=lambda index: abs(source_cumulative[index] - source_distance))
        templates.append(_task_point_template(source_points, nearest))
    _write_points(result, new_coords, times, steps, templates)
    return result


# Public alias used by callers that describe the operation as an edit.
edit_task_geometry = edit_task_coordinates
