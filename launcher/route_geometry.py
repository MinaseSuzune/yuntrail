"""Geometry helpers for distance based route generation and point editing.

This module deliberately has no network, UI, or runtime imports. It only works
with the JSON task objects already present in the launcher.
"""
from __future__ import annotations

import copy
import math
import random
from collections import defaultdict
from bisect import bisect_left, bisect_right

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
    lon1, lat1 = first
    lon2, lat2 = second
    lat1, lon1, lat2, lon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    dlat, dlon = lat2 - lat1, lon2 - lon1
    value = (math.sin(dlat / 2.0) ** 2 +
             math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2)
    return EARTH_RADIUS_M * 2.0 * math.asin(math.sqrt(min(1.0, value)))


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
        # Local equirectangular interpolation is stable at the short route scales
        # accepted here and avoids longitude wrap in the comparison.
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
        # Dense GPS samples can place hundreds of coordinates within 10 m of
        # each other. Keep one best anchor per ~20 m travelled-distance cluster
        # so repeated laps stay cheap to find even for 30,000-point inputs.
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

    Three visits to a boundary are required, giving two independently observed
    traversals to compare. This intentionally rejects a route that only happens
    to have nearby first and last points.
    """
    if len(coordinates) < 12:
        raise RouteGeometryError('lap_not_found', '路线点太少，无法验证重复单圈')
    _cumulative(coordinates)
    route_cumulative = _cumulative(coordinates)
    matches = _anchor_matches(coordinates, route_cumulative)
    candidates = []
    min_index_span = 8
    for start, occurrences in enumerate(matches):
        raw_ends = sorted(index for index in occurrences if index - start >= min_index_span)
        # A 10 m spatial radius can match several adjacent GPS samples around
        # the same lap crossing. Collapse each such crossing to its closest
        # existing point before comparing directed shapes.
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
            candidate_positions = [bisect_left(ends, low_index), bisect_left(ends, high_index)]
            lower, upper = candidate_positions
            for end in ends[lower:upper]:
                second_length = route_cumulative[end] - route_cumulative[middle]
                deviations = _shape_deviation_ranges(
                    coordinates, route_cumulative, start, middle, middle, end)
                sorted_dev = sorted(deviations)
                median = sorted_dev[len(sorted_dev) // 2]
                p90 = sorted_dev[min(len(sorted_dev) - 1, int(len(sorted_dev) * 0.9))]
                if median > max(8.0, first_length * 0.025) or p90 > max(20.0, first_length * 0.07):
                    continue
                # Count further shape-consistent traversals when present. For
                # each next lap choose the recurrence nearest the expected
                # distance; local 10 m neighbours are retained as candidates,
                # then the directed shape check disambiguates them.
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
                    last = min(viable)[2]
                    repeat_count += 1
                candidates.append((repeat_count, -median, first_length, start, middle, end,
                                   median, p90))
    if not candidates:
        raise RouteGeometryError(
            'lap_unreliable',
            '未能可靠识别到至少两圈同方向、形状稳定的重复单圈路线；请选含有重复圈段的路线')
    # Prefer the most repeatedly observed lap, then the closest shape match,
    # then the longer lap if two candidates are otherwise equally reliable.
    chosen = max(candidates, key=lambda item: (item[0], item[1], item[2]))
    repeat_count, _, lap_length, start, middle, end, median, p90 = chosen
    return {'start_index': start, 'end_index': middle,
            'comparison_end_index': end, 'lap_length_m': lap_length,
            'observed_laps': repeat_count, 'median_deviation_m': median,
            'p90_deviation_m': p90}


def _offset_lap(coordinates, max_offset_m, rng):
    if max_offset_m <= 0 or len(coordinates) < 4:
        return list(coordinates)
    count = len(coordinates)
    anchors = sorted(set([0, count - 1, *range(0, count, max(2, count // 10))]))
    if anchors[-1] != count - 1:
        anchors.append(count - 1)
    vectors = [(0.0, 0.0)]
    for _ in anchors[1:-1]:
        angle = rng.uniform(0.0, math.tau)
        radius = max_offset_m * math.sqrt(rng.random())
        vectors.append((math.cos(angle) * radius, math.sin(angle) * radius))
    vectors.append((0.0, 0.0))
    offsets = [(0.0, 0.0)] * count
    for part in range(len(anchors) - 1):
        begin, finish = anchors[part], anchors[part + 1]
        east0, north0 = vectors[part]
        east1, north1 = vectors[part + 1]
        width = max(1, finish - begin)
        for index in range(begin, finish + 1):
            t = (index - begin) / width
            t = t * t * (3.0 - 2.0 * t)
            offsets[index] = (east0 + (east1 - east0) * t,
                              north0 + (north1 - north0) * t)
    result = []
    for (lon, lat), (east, north) in zip(coordinates, offsets):
        lat_new = lat + north / 111_320.0
        lon_scale = max(0.1, 111_320.0 * math.cos(math.radians(lat)))
        result.append((lon + east / lon_scale, lat_new))
    # Every lap shares its original anchor exactly, so the joins remain smooth.
    result[0] = coordinates[0]
    result[-1] = coordinates[0]
    return result


def _interpolate_line(first, second, fraction):
    # All accepted individual segments are <=100m, so this interpolation keeps
    # the requested cut distance well below the five metre tolerance.
    return (first[0] + (second[0] - first[0]) * fraction,
            first[1] + (second[1] - first[1]) * fraction)


def _task_point_template(points, index):
    return copy.deepcopy(points[min(max(index, 0), len(points) - 1)])


def _write_points(task, coordinates, times, steps, templates):
    body = task.setdefault('data', {})
    points = []
    mileage = 0.0
    for index, coordinate in enumerate(coordinates):
        if index:
            mileage += haversine_distance(coordinates[index - 1], coordinate)
        point = copy.deepcopy(templates[index])
        point['point'] = f'{coordinate[0]:.12f},{coordinate[1]:.12f}'
        point['runMileage'] = mileage
        point['runTime'] = int(round(times[index]))
        point['runStep'] = int(round(steps[index]))
        if index == 0:
            point['speed'] = '0.0'
        else:
            delta_time = max(0, point['runTime'] - points[-1]['runTime'])
            delta_m = mileage - points[-1]['runMileage']
            point['speed'] = ('0.0' if delta_m <= 0.01 or delta_time <= 0
                              else f'{delta_time / 60.0 / (delta_m / 1000.0):.2f}')
        points.append(point)
    if len(points) < 2 or len(points) > MAX_POINTS:
        raise RouteGeometryError('point_limit', f'生成路线点数必须在 2～{MAX_POINTS} 之间')
    total_m = mileage
    duration = max(1, int(points[-1]['runTime'] - points[0]['runTime']))
    step_count = max(0, int(round(steps[-1] - steps[0])))
    body['pointsList'] = points
    body['duration'] = duration
    body['recordMileage'] = total_m / 1000.0
    body['recodeCadence'] = (step_count * 60.0 / duration) if duration else 0.0
    body['recodePace'] = duration / 60.0 / (total_m / 1000.0)
    return total_m


def generate_distance_route(task, target_distance_km, max_offset_m=0.8, rng=None,
                            duration_jitter_ratio=0.0, cadence_jitter_spm=0.0):
    """Repeat a detected lap to a target length, cutting its final partial lap.

    Returns ``(task_copy, metadata)``. The actual geometry is cut to within
    centimetres of the sampled target and every repeated lap starts and ends at
    the same existing anchor coordinate.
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
    original = copy.deepcopy(task)
    body = original.get('data') or {}
    source_points = body.get('pointsList') or []
    coordinates = coordinates_from_task(original)
    lap = detect_stable_lap(coordinates)
    start, end = lap['start_index'], lap['end_index']
    lap_coords = list(coordinates[start:end + 1])
    lap_coords[-1] = lap_coords[0]
    if len(lap_coords) > MAX_POINTS:
        raise RouteGeometryError('point_limit', f'单圈点数超过 {MAX_POINTS}')
    base_cumulative = _cumulative(lap_coords)
    lap_length = base_cumulative[-1]
    if lap_length <= 0:
        raise RouteGeometryError('lap_unreliable', '检测到的单圈长度无效')

    source_times = [_number(source_points[index].get('runTime', 0), 'runTime', fallback=0)
                    for index in range(start, end + 1)]
    source_steps = [_number(source_points[index].get('runStep', 0), 'runStep', fallback=0)
                    for index in range(start, end + 1)]
    pace = _number(body.get('recodePace', 0), 'recodePace', fallback=0)
    if pace <= 0:
        source_duration = _number(body.get('duration', 0), 'duration', fallback=0)
        source_distance = _number(body.get('recordMileage', 0), 'recordMileage', fallback=0)
        pace = source_duration / 60.0 / source_distance if source_duration > 0 and source_distance > 0 else 7.0
    cadence = _number(body.get('recodeCadence', 0), 'recodeCadence', fallback=0)
    if cadence <= 0:
        cadence = 150.0

    segment_times, raw_step_deltas = [], []
    for index in range(1, len(lap_coords)):
        source_dt = source_times[index] - source_times[index - 1]
        distance = base_cumulative[index] - base_cumulative[index - 1]
        if source_dt <= 0:
            source_dt = (distance / 1000.0 * pace * 60.0) if pace > 0 else 1.0
        segment_times.append(max(0.05, source_dt))
        raw_step_deltas.append(max(0.0, source_steps[index] - source_steps[index - 1]))
    lap_duration = sum(segment_times)
    raw_steps = sum(raw_step_deltas)
    desired_lap_steps = cadence * lap_duration / 60.0
    if raw_steps > 0 and abs(raw_steps - desired_lap_steps) <= max(2.0, desired_lap_steps * 0.20):
        step_deltas = raw_step_deltas
    else:
        raw_total = raw_steps or float(len(raw_step_deltas))
        step_deltas = [value * desired_lap_steps / raw_total for value in
                       (raw_step_deltas if raw_steps > 0 else [1.0] * len(raw_step_deltas))]

    output_coords = [lap_coords[0]]
    output_times = [0.0]
    output_steps = [0.0]
    templates = [_task_point_template(source_points, start)]
    actual_distance = 0.0
    elapsed, total_steps = 0.0, 0.0
    full_laps = 0
    partial_fraction = 0.0
    loop_guard = 0
    while actual_distance < target_m - 0.0001:
        loop_guard += 1
        if len(output_coords) >= MAX_POINTS:
            raise RouteGeometryError('point_limit', f'生成路线超过 {MAX_POINTS} 个采样点，请缩短目标里程或减少模板采样点')
        varied = _offset_lap(lap_coords, max_offset_m, rng)
        if loop_guard > 1 and haversine_distance(output_coords[-1], varied[0]) > 0.01:
            raise RouteGeometryError('seam_discontinuity', '重复单圈连接处不连续')
        lap_completed = True
        for segment_index in range(1, len(varied)):
            first, second = varied[segment_index - 1], varied[segment_index]
            segment_m = haversine_distance(first, second)
            if segment_m > MAX_SEGMENT_M:
                raise RouteGeometryError('route_gap', f'生成路线坐标段间距 {segment_m:.1f} 米，超过 100 米')
            if segment_m <= 1e-6:
                continue
            remaining = target_m - actual_distance
            fraction = min(1.0, remaining / segment_m)
            chosen = second if fraction >= 1.0 else _interpolate_line(first, second, fraction)
            actual_segment = haversine_distance(output_coords[-1], chosen)
            if actual_segment > MAX_SEGMENT_M:
                raise RouteGeometryError('route_gap', f'生成路线坐标段间距 {actual_segment:.1f} 米，超过 100 米')
            output_coords.append(chosen)
            dt = segment_times[segment_index - 1] * fraction
            ds = step_deltas[segment_index - 1] * fraction
            elapsed += dt
            total_steps += ds
            output_times.append(elapsed)
            output_steps.append(total_steps)
            templates.append(_task_point_template(source_points, start + segment_index))
            actual_distance += actual_segment
            if fraction < 1.0:
                partial_fraction = fraction
                lap_completed = False
                break
        if lap_completed:
            full_laps += 1
        if len(output_coords) > MAX_POINTS:
            raise RouteGeometryError('point_limit', f'生成路线点数超过 {MAX_POINTS}')
    # Formatting coordinates to eight decimals can introduce a tiny final
    # distance shift, which remains far beneath the explicit five metre limit.
    final_distance = _cumulative(output_coords)[-1]
    if final_distance > target_m + 5.0 or final_distance < target_m - 5.0:
        raise RouteGeometryError('target_tolerance',
                                 f'生成里程与目标相差 {abs(final_distance-target_m):.2f} 米，超过 5 米容差')
    duration_factor = rng.uniform(1.0 - duration_jitter_ratio,
                                  1.0 + duration_jitter_ratio)
    adjusted_cadence = max(1.0, cadence + rng.uniform(-cadence_jitter_spm,
                                                       cadence_jitter_spm))
    output_times = [value * duration_factor for value in output_times]
    target_steps = (output_times[-1] - output_times[0]) * adjusted_cadence / 60.0
    source_steps_total = output_steps[-1] - output_steps[0]
    if source_steps_total > 0:
        step_scale = target_steps / source_steps_total
        output_steps = [value * step_scale for value in output_steps]
    result = copy.deepcopy(original)
    _write_points(result, output_coords, output_times, output_steps, templates)
    metadata = {
        'strategy': 'distance', 'target_distance_km': target_m / 1000.0,
        'actual_distance_km': final_distance / 1000.0,
        'lap_length_m': lap_length, 'lap_start_index': start,
        'lap_end_index': end, 'observed_laps': lap['observed_laps'],
        'full_laps': full_laps, 'partial_lap_fraction': partial_fraction,
        'max_offset_m': max_offset_m,
        'lap_match_median_deviation_m': lap['median_deviation_m'],
        'lap_match_p90_deviation_m': lap['p90_deviation_m'],
        'duration_factor': duration_factor,
        'cadence': adjusted_cadence,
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
    # Clamp malformed source profiles to monotonic cumulative curves.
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

    # Reuse source point fields at the nearest distance progress. The geometry
    # and all derived fields below are always replaced.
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

