"""Human-like route synthesis primitives, safety presets, and physiological kinematics.

Pure Python standard-library module with no network, UI, or runtime imports.
"""
from __future__ import annotations

import math
import random
from typing import Any

EARTH_RADIUS_M = 6_371_000.0
DEFAULT_ROUTE_PROFILE = 'conservative'

ROUTE_PROFILES: dict[str, dict[str, Any]] = {
    'conservative': {
        'id': 'conservative',
        'label': '稳健低风险',
        'short_desc': '默认推荐 · 紧贴真实跑道走廊，温和变化起终点与节奏',
        'risk_level': 'low',
        'randomness_level': 'low',
        'corridor_usage': 0.72,
        'single_lap_max_offset_m': 1.35,
        'corridor_extra_margin_m': 0.25,
        'curvature_pinch_gain': 45.0,
        'corner_min_scale': 0.22,
        'phase_shift_span': 0.28,
        'lap_blend_strength': 0.45,
        'lane_shift_ratio': 0.45,
        'seam_blend_m': 22.0,
        'session_pace_drift': 0.055,
        'local_pace_wave': 0.085,
        'session_cadence_drift': 6.5,
        'local_cadence_wave': 7.5,
        'curve_slowdown_max': 0.055,
        'micro_pause_prob': 0.0,
        'micro_pause_max_count': 0,
        'ui_defaults': {
            'jitter_m': 0.8,
            'pace_pct': 3.0,
            'cadence_spm': 4,
        },
    },
    'balanced': {
        'id': 'balanced',
        'label': '自然拟真',
        'short_desc': '明显错开起终点与每圈走线，真实快慢起伏，风险可控',
        'risk_level': 'medium',
        'randomness_level': 'medium',
        'corridor_usage': 0.90,
        'single_lap_max_offset_m': 2.15,
        'corridor_extra_margin_m': 0.55,
        'curvature_pinch_gain': 38.0,
        'corner_min_scale': 0.25,
        'phase_shift_span': 0.75,
        'lap_blend_strength': 0.78,
        'lane_shift_ratio': 0.72,
        'seam_blend_m': 30.0,
        'session_pace_drift': 0.095,
        'local_pace_wave': 0.135,
        'session_cadence_drift': 9.5,
        'local_cadence_wave': 11.0,
        'curve_slowdown_max': 0.075,
        'micro_pause_prob': 0.45,
        'micro_pause_max_count': 1,
        'ui_defaults': {
            'jitter_m': 1.8,
            'pace_pct': 5.0,
            'cadence_spm': 7,
        },
    },
    'expressive': {
        'id': 'expressive',
        'label': '高随机探索',
        'short_desc': '最大化每次路线与节奏差异，内置弯道收紧与走廊护栏防穿墙',
        'risk_level': 'elevated',
        'randomness_level': 'high',
        'corridor_usage': 1.00,
        'single_lap_max_offset_m': 3.00,
        'corridor_extra_margin_m': 0.85,
        'curvature_pinch_gain': 34.0,
        'corner_min_scale': 0.24,
        'phase_shift_span': 1.00,
        'lap_blend_strength': 1.00,
        'lane_shift_ratio': 0.92,
        'seam_blend_m': 36.0,
        'session_pace_drift': 0.135,
        'local_pace_wave': 0.185,
        'session_cadence_drift': 12.5,
        'local_cadence_wave': 14.5,
        'curve_slowdown_max': 0.095,
        'micro_pause_prob': 0.78,
        'micro_pause_max_count': 2,
        'ui_defaults': {
            'jitter_m': 3.0,
            'pace_pct': 7.5,
            'cadence_spm': 10,
        },
    },
}

PACE_STYLES = (
    'steady_cruise',
    'negative_split',
    'gentle_fatigue',
    'rhythm_waves',
    'warmup_and_kick',
)


def normalize_route_profile(name: Any) -> str:
    if name in (None, ''):
        return DEFAULT_ROUTE_PROFILE
    value = str(name).strip().lower()
    if value not in ROUTE_PROFILES:
        raise ValueError('路线拟真档位必须是 conservative、balanced 或 expressive')
    return value


def profile_spec(name: Any) -> dict[str, Any]:
    return dict(ROUTE_PROFILES[normalize_route_profile(name)])


def public_route_profiles() -> list[dict[str, Any]]:
    keys = ('id', 'label', 'short_desc', 'risk_level', 'randomness_level', 'ui_defaults')
    return [{k: ROUTE_PROFILES[pid][k] for k in keys}
            for pid in ('conservative', 'balanced', 'expressive')]


def haversine_m(first: tuple[float, float], second: tuple[float, float]) -> float:
    lon1, lat1 = first
    lon2, lat2 = second
    lat1_r, lon1_r, lat2_r, lon2_r = map(math.radians, (lat1, lon1, lat2, lon2))
    dlat, dlon = lat2_r - lat1_r, lon2_r - lon1_r
    a = (math.sin(dlat / 2.0) ** 2 +
         math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2.0) ** 2)
    return EARTH_RADIUS_M * 2.0 * math.asin(math.sqrt(min(1.0, a)))


class LocalProjection:
    """Equirectangular local metre projection around a route's centroid."""

    def __init__(self, coords: list[tuple[float, float]]):
        if not coords:
            self.lon0 = 0.0
            self.lat0 = 0.0
        else:
            self.lon0 = sum(c[0] for c in coords) / len(coords)
            self.lat0 = sum(c[1] for c in coords) / len(coords)
        self.scale_y = 111_320.0
        self.scale_x = max(1.0, 111_320.0 * math.cos(math.radians(self.lat0)))

    def to_xy(self, coord: tuple[float, float]) -> tuple[float, float]:
        return ((coord[0] - self.lon0) * self.scale_x,
                (coord[1] - self.lat0) * self.scale_y)

    def to_lonlat(self, xy: tuple[float, float]) -> tuple[float, float]:
        lon = self.lon0 + xy[0] / self.scale_x
        lat = self.lat0 + xy[1] / self.scale_y
        lon = max(-180.0, min(180.0, lon))
        lat = max(-90.0, min(90.0, lat))
        return (lon, lat)


def cumulative_distances_xy(pts: list[tuple[float, float]]) -> list[float]:
    cum = [0.0]
    for a, b in zip(pts, pts[1:]):
        cum.append(cum[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    return cum


def sample_polyline_at_distance(
    pts: list[tuple[float, float]],
    cum: list[float],
    dist: float,
) -> tuple[float, float]:
    if not pts:
        return (0.0, 0.0)
    if dist <= 0.0 or len(pts) == 1:
        return pts[0]
    total = cum[-1]
    if dist >= total:
        return pts[-1]
    lo, hi = 0, len(cum) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if cum[mid] < dist:
            lo = mid
        else:
            hi = mid
    span = cum[hi] - cum[lo]
    t = 0.0 if span <= 1e-9 else (dist - cum[lo]) / span
    a, b = pts[lo], pts[hi]
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def compute_frames_and_curvature(
    pts: list[tuple[float, float]],
    cum: list[float],
    window_m: float = 14.0,
    closed: bool = False,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]], list[float]]:
    """Compute robust unit tangents, left normals, and signed curvature (1/m)."""
    n = len(pts)
    if n < 2:
        return [(1.0, 0.0)] * n, [(0.0, 1.0)] * n, [0.0] * n
    total = cum[-1]
    if total <= 1e-6:
        return [(1.0, 0.0)] * n, [(0.0, 1.0)] * n, [0.0] * n
    eff_win = min(window_m, max(4.0, total * 0.12))

    def _pt_at(s: float) -> tuple[float, float]:
        if closed:
            s = s % total
        else:
            s = max(0.0, min(total, s))
        return sample_polyline_at_distance(pts, cum, s)

    tangents: list[tuple[float, float]] = []
    normals: list[tuple[float, float]] = []
    curvatures: list[float] = []
    for i in range(n):
        s = cum[i]
        p_prev = _pt_at(s - eff_win)
        p_cur = pts[i]
        p_next = _pt_at(s + eff_win)
        tx, ty = p_next[0] - p_prev[0], p_next[1] - p_prev[1]
        t_len = math.hypot(tx, ty)
        if t_len <= 1e-6:
            if i + 1 < n:
                tx, ty = pts[i + 1][0] - p_cur[0], pts[i + 1][1] - p_cur[1]
                t_len = math.hypot(tx, ty)
            elif i > 0:
                tx, ty = p_cur[0] - pts[i - 1][0], p_cur[1] - pts[i - 1][1]
                t_len = math.hypot(tx, ty)
        if t_len <= 1e-6:
            tx, ty = 1.0, 0.0
        else:
            tx, ty = tx / t_len, ty / t_len
        tangents.append((tx, ty))
        normals.append((-ty, tx))

        # Turning curvature via angle between incoming and outgoing chords.
        v1x, v1y = p_cur[0] - p_prev[0], p_cur[1] - p_prev[1]
        v2x, v2y = p_next[0] - p_cur[0], p_next[1] - p_cur[1]
        l1, l2 = math.hypot(v1x, v1y), math.hypot(v2x, v2y)
        if l1 <= 0.5 or l2 <= 0.5:
            curvatures.append(0.0)
        else:
            cross = v1x * v2y - v1y * v2x
            dot = max(-1.0, min(1.0, (v1x * v2x + v1y * v2y) / (l1 * l2)))
            angle = math.copysign(math.acos(dot), cross)
            arc = max(1.0, 0.5 * (l1 + l2))
            curvatures.append(angle / arc)
    return tangents, normals, curvatures


def corner_pinch_scale(curvature: float, spec: dict[str, Any]) -> float:
    gain = float(spec['curvature_pinch_gain'])
    floor = float(spec['corner_min_scale'])
    # Squared curvature emphasis keeps gentle straights agile while firmly
    # tightening turns (R<=40m) to prevent wall/fence clipping.
    k = abs(curvature)
    return max(floor, 1.0 / (1.0 + gain * k + (gain * k) ** 2 * 0.45))


def smoothstep(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


def build_smooth_wave_by_distance(
    cum: list[float],
    step_min_m: float,
    step_max_m: float,
    rng: Any,
    *,
    amplitude: float = 1.0,
    closed: bool = False,
) -> list[float]:
    """Generate a C1 smooth random signal indexed by physical distance."""
    n = len(cum)
    if n == 0:
        return []
    total = cum[-1]
    if total <= 1e-6 or amplitude <= 0.0:
        return [0.0] * n
    anchors_s = [0.0]
    cur_s = 0.0
    while cur_s < total:
        step = rng.uniform(step_min_m, step_max_m)
        cur_s += max(4.0, step)
        if cur_s >= total - step_min_m * 0.45:
            anchors_s.append(total)
            break
        anchors_s.append(cur_s)
    if anchors_s[-1] < total:
        anchors_s.append(total)
    vals = [rng.uniform(-amplitude, amplitude) for _ in anchors_s]
    if closed and len(vals) >= 2:
        vals[-1] = vals[0]

    out: list[float] = []
    seg = 0
    last_seg = len(anchors_s) - 2
    for s in cum:
        while seg < last_seg and s > anchors_s[seg + 1]:
            seg += 1
        s0, s1 = anchors_s[seg], anchors_s[seg + 1]
        span = max(1e-6, s1 - s0)
        t = smoothstep((s - s0) / span)
        out.append(vals[seg] + (vals[seg + 1] - vals[seg]) * t)
    return out


def _nearest_point_on_polyline(
    target: tuple[float, float],
    pts: list[tuple[float, float]],
) -> tuple[float, tuple[float, float]]:
    """Return (min_distance, closest_point) from target to polyline pts."""
    best_d = 1e18
    best_p = pts[0]
    tx, ty = target
    for a, b in zip(pts, pts[1:]):
        abx, aby = b[0] - a[0], b[1] - a[1]
        denom = abx * abx + aby * aby
        if denom <= 1e-12:
            cx, cy = a
        else:
            t = max(0.0, min(1.0, ((tx - a[0]) * abx + (ty - a[1]) * aby) / denom))
            cx, cy = a[0] + abx * t, a[1] + aby * t
        d = math.hypot(tx - cx, ty - cy)
        if d < best_d:
            best_d = d
            best_p = (cx, cy)
    return best_d, best_p


def build_corridor_envelope(
    lap_xy_list: list[list[tuple[float, float]]],
    spec: dict[str, Any],
    max_offset_m: float,
    samples: int = 96,
) -> dict[str, Any]:
    """Extract empirical left/right corridor bounds from observed laps via spatial projection.

    Uses spatial nearest-point projection (not arc-fraction matching) so uneven GPS
    sampling density or lap length differences never cut across corners.
    """
    ref_xy = lap_xy_list[0]
    ref_cum = cumulative_distances_xy(ref_xy)
    ref_total = max(1e-6, ref_cum[-1])
    _, ref_normals, ref_curv = compute_frames_and_curvature(ref_xy, ref_cum, closed=True)

    frac_centers: list[tuple[float, float]] = []
    frac_normals: list[tuple[float, float]] = []
    frac_curv: list[float] = []
    for k in range(samples):
        frac = k / samples
        dist = frac * ref_total
        c = sample_polyline_at_distance(ref_xy, ref_cum, dist)
        idx = min(len(ref_cum) - 1, max(0, int(round(frac * (len(ref_cum) - 1)))))
        frac_centers.append(c)
        frac_normals.append(ref_normals[idx])
        frac_curv.append(ref_curv[idx])

    has_multi = len(lap_xy_list) >= 2
    usage = float(spec['corridor_usage'])
    extra_margin = float(spec['corridor_extra_margin_m'])
    single_cap = min(max_offset_m, float(spec['single_lap_max_offset_m'])) if max_offset_m > 0 else 0.0

    left_bounds: list[float] = []
    right_bounds: list[float] = []
    for k in range(samples):
        cx, cy = frac_centers[k]
        nx, ny = frac_normals[k]
        pinch = corner_pinch_scale(frac_curv[k], spec)
        if has_multi and max_offset_m > 0:
            projections = [0.0]
            for lap_xy in lap_xy_list[1:]:
                d, pt = _nearest_point_on_polyline((cx, cy), lap_xy)
                # Ignore wild GPS outliers (>5m away from the reference track).
                if d <= 5.0:
                    projections.append((pt[0] - cx) * nx + (pt[1] - cy) * ny)
            obs_min = min(projections)
            obs_max = max(projections)
            obs_mid = max(-1.5, min(1.5, 0.5 * (obs_min + obs_max)))
            half_obs = min(0.5 * (obs_max - obs_min), min(max_offset_m, 3.2))
            pad = min(max_offset_m, extra_margin) * pinch
            eff_half = min(max_offset_m, (half_obs * usage + pad) * pinch)
            min_half = min(max_offset_m, single_cap * 0.55) * pinch
            eff_half = max(eff_half, min_half)
            left_bounds.append(obs_mid - eff_half)
            right_bounds.append(obs_mid + eff_half)
        else:
            half = single_cap * pinch
            left_bounds.append(-half)
            right_bounds.append(half)

    sm_left, sm_right = [], []
    for k in range(samples):
        sm_left.append(0.25 * left_bounds[(k - 1) % samples] + 0.5 * left_bounds[k] + 0.25 * left_bounds[(k + 1) % samples])
        sm_right.append(0.25 * right_bounds[(k - 1) % samples] + 0.5 * right_bounds[k] + 0.25 * right_bounds[(k + 1) % samples])
    return {
        'samples': samples,
        'left': sm_left,
        'right': sm_right,
        'centers': frac_centers,
        'normals': frac_normals,
        'has_empirical_corridor': has_multi,
    }


def query_corridor_frame(
    envelope: dict[str, Any],
    frac: float,
) -> tuple[float, float, tuple[float, float], tuple[float, float]]:
    samples = envelope['samples']
    pos = (frac % 1.0) * samples
    i0 = int(math.floor(pos)) % samples
    i1 = (i0 + 1) % samples
    t = pos - math.floor(pos)
    lo = envelope['left'][i0] + (envelope['left'][i1] - envelope['left'][i0]) * t
    hi = envelope['right'][i0] + (envelope['right'][i1] - envelope['right'][i0]) * t
    c0, c1 = envelope['centers'][i0], envelope['centers'][i1]
    n0, n1 = envelope['normals'][i0], envelope['normals'][i1]
    cx = c0[0] + (c1[0] - c0[0]) * t
    cy = c0[1] + (c1[1] - c0[1]) * t
    nx = n0[0] + (n1[0] - n0[0]) * t
    ny = n0[1] + (n1[1] - n0[1]) * t
    n_len = math.hypot(nx, ny) or 1.0
    return lo, hi, (cx, cy), (nx / n_len, ny / n_len)


def query_corridor_bounds(envelope: dict[str, Any], frac: float) -> tuple[float, float]:
    samples = envelope['samples']
    pos = (frac % 1.0) * samples
    i0 = int(math.floor(pos)) % samples
    i1 = (i0 + 1) % samples
    t = pos - math.floor(pos)
    lo = envelope['left'][i0] + (envelope['left'][i1] - envelope['left'][i0]) * t
    hi = envelope['right'][i0] + (envelope['right'][i1] - envelope['right'][i0]) * t
    return lo, hi


def blend_observed_lap(
    lap_xy_list: list[list[tuple[float, float]]],
    spec: dict[str, Any],
    rng: Any,
) -> list[tuple[float, float]]:
    """Create a spatially-matched convex blend of real observed laps.

    Matches each point on lap 0 to the nearest spatial point on other laps
    (gated at <= 5 m), preventing arc-phase lag from chord-cutting corners.
    """
    base = lap_xy_list[0]
    k_count = len(lap_xy_list)
    if k_count < 2 or float(spec['lap_blend_strength']) <= 0.0:
        return list(base)
    base_cum = cumulative_distances_xy(base)
    base_total = max(1e-6, base_cum[-1])
    strength = float(spec['lap_blend_strength'])

    waves = [
        build_smooth_wave_by_distance(
            base_cum,
            max(40.0, base_total * 0.16),
            max(80.0, base_total * 0.36),
            rng,
            amplitude=1.6 * strength,
            closed=True,
        )
        for _ in range(k_count)
    ]
    base_biases = [rng.uniform(-0.8, 0.8) * strength for _ in range(k_count)]
    out: list[tuple[float, float]] = []
    for idx, p0 in enumerate(base):
        logits = [base_biases[j] + waves[j][idx] for j in range(k_count)]
        top = max(logits)
        exps = [math.exp(v - top) for v in logits]
        matched_pts = [p0]
        matched_w = [exps[0]]
        for j in range(1, k_count):
            d, pj = _nearest_point_on_polyline(p0, lap_xy_list[j])
            if d <= 5.0:
                matched_pts.append(pj)
                matched_w.append(exps[j])
        denom = sum(matched_w) or 1.0
        x = sum(pt[0] * w for pt, w in zip(matched_pts, matched_w)) / denom
        y = sum(pt[1] * w for pt, w in zip(matched_pts, matched_w)) / denom
        out.append((x, y))
    if out:
        out[-1] = out[0]
    return out


def pick_straight_phase_candidates(
    pts: list[tuple[float, float]],
    cum: list[float],
    curvatures: list[float],
    span_fraction: float,
    rng: Any,
    count: int = 5,
) -> list[int]:
    """Pick varied starting indices preferring straight, low-curvature segments."""
    n = len(pts) - 1  # Exclude duplicate closing vertex.
    if n <= 4 or span_fraction <= 0.02:
        return [0]
    total = max(1e-6, cum[-1])
    half_span = min(0.5, span_fraction * 0.5)
    # Build pool of indices within allowed phase span around index 0 (wrapping).
    pool = []
    for i in range(n):
        frac = cum[i] / total
        wrap_dist = min(frac, 1.0 - frac)
        if span_fraction >= 0.99 or wrap_dist <= half_span:
            pool.append(i)
    if not pool:
        return [0]
    # Score by straightness (lower |curvature| is better).
    abs_k = sorted(abs(curvatures[i]) for i in pool)
    cutoff = abs_k[min(len(abs_k) - 1, int(len(abs_k) * 0.65))]
    straight = [i for i in pool if abs(curvatures[i]) <= cutoff + 1e-4] or pool
    chosen = []
    for _ in range(max(1, count)):
        idx = rng.choice(straight)
        if idx not in chosen:
            chosen.append(idx)
    if 0 not in chosen:
        chosen.append(0)
    return chosen


def rotate_closed_loop(
    coords: list[tuple[float, float]],
    templates: list[Any],
    start_idx: int,
    reverse: bool = False,
) -> tuple[list[tuple[float, float]], list[Any]]:
    """Rotate a closed loop (where coords[-1] == coords[0]) to a new start index."""
    body_c = list(coords[:-1])
    body_t = list(templates[:-1])
    n = len(body_c)
    if n < 3:
        return list(coords), list(templates)
    start_idx = start_idx % n
    rot_c = body_c[start_idx:] + body_c[:start_idx]
    rot_t = body_t[start_idx:] + body_t[:start_idx]
    if reverse:
        rot_c = [rot_c[0]] + list(reversed(rot_c[1:]))
        rot_t = [rot_t[0]] + list(reversed(rot_t[1:]))
    rot_c.append(rot_c[0])
    rot_t.append(rot_t[0])
    return rot_c, rot_t


def apply_corridor_offsets_global(
    xy_points: list[tuple[float, float]],
    lap_fractions: list[float],
    lap_indices: list[int],
    envelope: dict[str, Any] | None,
    spec: dict[str, Any],
    max_offset_m: float,
    rng: Any,
) -> list[tuple[float, float]]:
    """Apply distance-driven, corridor-bounded lane shifting & breathing offsets.

    Offsets are continuous across the entire multi-lap run (eliminating pinned
    lap seams) and tightly pinched around corners to prevent wall clipping.
    """
    n = len(xy_points)
    if n < 3 or max_offset_m <= 0.0:
        return list(xy_points)
    cum = cumulative_distances_xy(xy_points)
    tangents, normals, curvatures = compute_frames_and_curvature(xy_points, cum, closed=False)

    # Independent per-lap lane bias (e.g. lap 1 inner lane, lap 2 outer lane),
    # blended smoothly across lap transitions so seams are never pinned or sharp.
    max_lap = max(lap_indices) if lap_indices else 0
    lane_ratio = float(spec['lane_shift_ratio'])
    lap_biases = [rng.uniform(-1.0, 1.0) * lane_ratio for _ in range(max_lap + 2)]
    # Encourage consecutive laps to actually choose distinct lanes.
    for j in range(1, len(lap_biases)):
        if abs(lap_biases[j] - lap_biases[j - 1]) < 0.28 * lane_ratio:
            lap_biases[j] = max(-lane_ratio, min(lane_ratio, -lap_biases[j - 1] * rng.uniform(0.65, 1.05)))

    # Smooth transition of lap bias across seam_blend_m metres.
    seam_m = max(10.0, float(spec['seam_blend_m']))
    lap_change_dists: list[tuple[float, int]] = [(0.0, lap_indices[0])]
    for i in range(1, n):
        if lap_indices[i] != lap_indices[i - 1]:
            lap_change_dists.append((cum[i], lap_indices[i]))

    def _lane_bias_at(s: float, lap_id: int) -> float:
        bias = lap_biases[min(lap_id, len(lap_biases) - 1)]
        for change_s, next_lap in lap_change_dists[1:]:
            delta = s - change_s
            if abs(delta) < seam_m:
                prev_lap = max(0, next_lap - 1)
                b0 = lap_biases[min(prev_lap, len(lap_biases) - 1)]
                b1 = lap_biases[min(next_lap, len(lap_biases) - 1)]
                t = smoothstep((delta + seam_m) / (2.0 * seam_m))
                return b0 + (b1 - b0) * t
        return bias

    # Mid-frequency breathing weave and gentle low-frequency drift (by distance).
    low_wave = build_smooth_wave_by_distance(cum, 55.0, 120.0, rng, amplitude=0.55)
    mid_wave = build_smooth_wave_by_distance(cum, 18.0, 38.0, rng, amplitude=0.35)
    tangential_wave = build_smooth_wave_by_distance(cum, 24.0, 50.0, rng, amplitude=min(0.45, max_offset_m * 0.25))

    single_cap = min(max_offset_m, float(spec['single_lap_max_offset_m']))
    shifted: list[tuple[float, float]] = []
    for i in range(n):
        pinch = corner_pinch_scale(curvatures[i], spec)
        tx, ty = tangents[i]
        nx, ny = normals[i]
        px, py = xy_points[i]
        if envelope is not None:
            lo, hi, center_xy, env_n = query_corridor_frame(envelope, lap_fractions[i])
            cur_lat = (px - center_xy[0]) * env_n[0] + (py - center_xy[1]) * env_n[1]
            mid = 0.5 * (lo + hi)
            half_w = max(0.0, 0.5 * (hi - lo))
            normalized_signal = _lane_bias_at(cum[i], lap_indices[i]) + low_wave[i] + mid_wave[i]
            desired_lat = mid + half_w * math.tanh(normalized_signal * 1.15)
            target_lat = max(lo, min(hi, 0.35 * cur_lat + 0.65 * desired_lat))
            delta_lat = target_lat - cur_lat
            tangential = tangential_wave[i] * (pinch * pinch)
            dx = env_n[0] * delta_lat + tx * tangential
            dy = env_n[1] * delta_lat + ty * tangential
            # Final hard wall-clipping guard: never shift further than allowed radius from base path.
            hard_cap = max_offset_m * (0.35 + 0.65 * pinch)
            mag = math.hypot(dx, dy)
            if mag > hard_cap and mag > 1e-9:
                scale = hard_cap / mag
                dx *= scale
                dy *= scale
            shifted.append((px + dx, py + dy))
        else:
            half = single_cap * pinch
            lo, hi = -half, half
            normalized_signal = _lane_bias_at(cum[i], lap_indices[i]) + low_wave[i] + mid_wave[i]
            lateral = max(lo, min(hi, half * math.tanh(normalized_signal * 1.15)))
            tangential = tangential_wave[i] * (pinch * pinch)
            shifted.append((px + nx * lateral + tx * tangential,
                            py + ny * lateral + ty * tangential))
    return shifted


def _point_to_segment_projection(
    p: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> tuple[float, float, tuple[float, float]]:
    abx, aby = b[0] - a[0], b[1] - a[1]
    denom = abx * abx + aby * aby
    if denom <= 1e-12:
        return 0.0, math.hypot(p[0] - a[0], p[1] - a[1]), a
    t = max(0.0, min(1.0, ((p[0] - a[0]) * abx + (p[1] - a[1]) * aby) / denom))
    proj = (a[0] + abx * t, a[1] + aby * t)
    return t, math.hypot(p[0] - proj[0], p[1] - proj[1]), proj


def guard_checkpoints_on_path(
    base_coords: list[tuple[float, float]],
    shifted_coords: list[tuple[float, float]],
    templates: list[Any],
    checkpoint_task: dict[str, Any] | None,
) -> tuple[list[tuple[float, float]], list[Any]]:
    """Keep shifted path inside hit checkpoints and inject chord samples if skipped."""
    if not isinstance(checkpoint_task, dict):
        return list(shifted_coords), list(templates)
    checkpoints = checkpoint_task.get('points')
    radius_m = checkpoint_task.get('radius_m')
    if (not isinstance(checkpoints, list) or not checkpoints or
            isinstance(radius_m, bool) or not isinstance(radius_m, (int, float)) or radius_m <= 0):
        return list(shifted_coords), list(templates)

    cp_tuples = [(float(cp[0]), float(cp[1])) for cp in checkpoints]
    coords = list(shifted_coords)
    tmpls = list(templates)

    # 1. Pin any point that was safely inside a checkpoint on the base path
    #    but drifted near or outside the radius.
    safe_inner = radius_m * 0.78
    for i in range(len(coords)):
        b_pt = base_coords[min(i, len(base_coords) - 1)]
        s_pt = coords[i]
        for cp in cp_tuples:
            base_d = haversine_m(b_pt, cp)
            if base_d < radius_m * 0.92:
                shifted_d = haversine_m(s_pt, cp)
                if shifted_d >= safe_inner:
                    # Pull smoothly back toward the safe base point.
                    blend = min(1.0, (shifted_d - safe_inner) / max(0.5, shifted_d - base_d + 0.5))
                    coords[i] = (
                        s_pt[0] + (b_pt[0] - s_pt[0]) * blend,
                        s_pt[1] + (b_pt[1] - s_pt[1]) * blend,
                    )
                    break

    # 2. If a segment crosses a checkpoint circle without either endpoint landing
    #    strictly inside radius_m, inject the closest point along the chord.
    proj = LocalProjection(coords)
    cp_xy = [proj.to_xy(cp) for cp in cp_tuples]
    for cp_idx, cp in enumerate(cp_tuples):
        if any(haversine_m(pt, cp) < radius_m for pt in coords):
            continue
        best = None
        cxy = cp_xy[cp_idx]
        for seg_i in range(len(coords) - 1):
            a_xy = proj.to_xy(coords[seg_i])
            b_xy = proj.to_xy(coords[seg_i + 1])
            t, dist_xy, closest_xy = _point_to_segment_projection(cxy, a_xy, b_xy)
            if 0.02 < t < 0.98 and dist_xy < radius_m * 0.95:
                cand_ll = proj.to_lonlat(closest_xy)
                real_d = haversine_m(cand_ll, cp)
                if real_d < radius_m * 0.96:
                    if best is None or real_d < best[0]:
                        best = (real_d, seg_i + 1, cand_ll, tmpls[seg_i])
        if best is not None:
            _, insert_at, cand_ll, tmpl = best
            coords.insert(insert_at, cand_ll)
            tmpls.insert(insert_at, tmpl)
    return coords, tmpls


def sync_manage_list(
    task_body: dict[str, Any],
    final_coords: list[tuple[float, float]],
    checkpoint_task: dict[str, Any] | None = None,
) -> None:
    """Clean or update manageList so stale marked=Y checkpoints never break validation."""
    manage_list = task_body.get('manageList')
    if not isinstance(manage_list, list) or not manage_list:
        return
    checkpoints = None
    radius_m = None
    if isinstance(checkpoint_task, dict):
        pts = checkpoint_task.get('points')
        rad = checkpoint_task.get('radius_m')
        if (isinstance(pts, list) and pts and not isinstance(rad, bool) and
                isinstance(rad, (int, float)) and rad > 0):
            checkpoints = [(float(p[0]), float(p[1])) for p in pts]
            radius_m = float(rad)

    for item in manage_list:
        if not isinstance(item, dict):
            continue
        if str(item.get('marked') or '').strip().upper() != 'Y':
            continue
        raw_pt = item.get('point')
        try:
            parts = str(raw_pt).split(',')
            if len(parts) != 2:
                raise ValueError()
            pt = (float(parts[0]), float(parts[1]))
        except (ValueError, TypeError):
            item['marked'] = 'N'
            continue
        if checkpoints is not None and radius_m is not None:
            errors = [max(abs(pt[0] - cp[0]), abs(pt[1] - cp[1])) for cp in checkpoints]
            best_idx = min(range(len(errors)), key=errors.__getitem__)
            if errors[best_idx] > 1e-7:
                item['marked'] = 'N'
                continue
            cp = checkpoints[best_idx]
            covered = any(haversine_m(sample, cp) < radius_m for sample in final_coords)
            if not covered:
                item['marked'] = 'N'
        else:
            min_d = min((haversine_m(sample, pt) for sample in final_coords), default=1e9)
            if min_d > 30.0:
                item['marked'] = 'N'


def synthesize_human_kinematics(
    coords: list[tuple[float, float]],
    base_pace: float,
    base_cadence: float,
    spec: dict[str, Any],
    rng: Any,
    *,
    randomize: bool = True,
    duration_jitter_ratio: float = 0.0,
    cadence_jitter_spm: float = 0.0,
) -> tuple[list[float], list[float], list[str], dict[str, Any]]:
    """Synthesize realistic human pace, time, cadence, and step curves.

    Produces rich, physiologically coherent variations across sessions and laps
    while guaranteeing monotonic cumulative time/steps and spike-free speeds.
    """
    n = len(coords)
    if n < 2:
        return [0.0] * n, [0.0] * n, ['0.0'] * n, {}
    proj = LocalProjection(coords)
    xy = [proj.to_xy(c) for c in coords]
    cum = cumulative_distances_xy(xy)
    # Use haversine segment lengths so timing aligns exactly with stored runMileage.
    seg_m = [haversine_m(a, b) for a, b in zip(coords, coords[1:])]
    cum_m = [0.0]
    for d in seg_m:
        cum_m.append(cum_m[-1] + d)
    total_m = max(1e-3, cum_m[-1])
    _, _, curvatures = compute_frames_and_curvature(xy, cum, closed=False)

    # Healthy physiological baseline clamping while respecting authentic device cadence.
    ref_pace = float(base_pace) if math.isfinite(base_pace) and base_pace > 0 else 6.2
    ref_pace = max(3.5, min(12.0, ref_pace))
    ref_cadence = float(base_cadence) if math.isfinite(base_cadence) and base_cadence > 0 else 165.0
    ref_cadence = max(100.0, min(198.0, ref_cadence))

    if not randomize:
        times = [0.0]
        steps = [0.0]
        for d in seg_m:
            dt = (d / 1000.0) * ref_pace * 60.0
            times.append(times[-1] + dt)
            steps.append(steps[-1] + dt * ref_cadence / 60.0)
        speeds = _compute_windowed_speeds(cum_m, times, ref_pace)
        return times, steps, speeds, {
            'pace_style': 'steady_deterministic',
            'session_pace_factor': 1.0,
            'session_cadence_spm': round(ref_cadence, 2),
            'micro_pauses': 0,
            'pace_min_min_per_km': round(ref_pace, 2),
            'pace_max_min_per_km': round(ref_pace, 2),
            'cadence_min_spm': round(ref_cadence, 1),
            'cadence_max_spm': round(ref_cadence, 1),
        }

    # Combine preset profile with user slider hints while keeping rich human variation.
    pace_drift = max(float(spec['session_pace_drift']), float(duration_jitter_ratio))
    pace_wave_amp = float(spec['local_pace_wave'])
    cad_drift = max(float(spec['session_cadence_drift']), float(cadence_jitter_spm))
    cad_wave_amp = float(spec['local_cadence_wave'])
    curve_slow_max = float(spec['curve_slowdown_max'])

    style = rng.choice(PACE_STYLES)
    # Triangular distribution gives natural spread without clustering at extremes.
    session_pace_factor = rng.triangular(1.0 - pace_drift, 1.0 + pace_drift, 1.0)
    session_pace = max(3.6, min(10.8, ref_pace * session_pace_factor))
    session_pace_factor = session_pace / ref_pace

    # Speed-coupled session cadence anchored to the runner's authentic cadence habit.
    speed_ratio = ref_pace / session_pace
    coupled_cadence = ref_cadence * (speed_ratio ** 0.24)
    cad_scale = min(1.0, ref_cadence / 160.0)
    eff_cad_drift = cad_drift * (0.65 + 0.35 * cad_scale)
    eff_cad_wave = cad_wave_amp * (0.65 + 0.35 * cad_scale)
    session_cadence = coupled_cadence + rng.triangular(-eff_cad_drift, eff_cad_drift, 0.0)
    cad_lo_session = max(100.0, ref_cadence * 0.84)
    cad_hi_session = min(195.0, ref_cadence * 1.18)
    session_cadence = max(cad_lo_session, min(cad_hi_session, session_cadence))

    # Multi-scale independent waves along TOTAL distance (never repeated per lap!).
    pace_low = build_smooth_wave_by_distance(cum_m, 170.0, 340.0, rng, amplitude=pace_wave_amp * 0.65)
    pace_mid = build_smooth_wave_by_distance(cum_m, 55.0, 115.0, rng, amplitude=pace_wave_amp * 0.45)
    cad_low = build_smooth_wave_by_distance(cum_m, 130.0, 270.0, rng, amplitude=eff_cad_wave * 0.60)
    cad_mid = build_smooth_wave_by_distance(cum_m, 45.0, 95.0, rng, amplitude=eff_cad_wave * 0.35)

    # Optional brief natural slowdowns (e.g. catching breath / passing crowd).
    pauses: list[tuple[float, float, float]] = []
    max_pauses = int(spec.get('micro_pause_max_count', 0))
    if max_pauses > 0 and total_m >= 1000.0 and rng.random() < float(spec.get('micro_pause_prob', 0.0)):
        n_pauses = 1 if (max_pauses == 1 or total_m < 2200.0 or rng.random() < 0.55) else 2
        for k in range(n_pauses):
            lo_f = 0.24 + k * 0.34
            hi_f = min(0.82, lo_f + 0.24)
            center_m = total_m * rng.uniform(lo_f, hi_f)
            sigma_m = rng.uniform(22.0, 42.0)
            depth = rng.uniform(0.16, 0.30)
            pauses.append((center_m, sigma_m, depth))

    wave_cycles = rng.uniform(2.2, 4.5)
    wave_phase = rng.uniform(0.0, math.tau)
    style_strength = 0.7 + 0.6 * rng.random()

    def _macro_factor(frac: float, dist_m: float) -> float:
        warmup = 0.06 * math.exp(-dist_m / 110.0)
        if style == 'steady_cruise':
            return 1.0 + warmup + 0.015 * math.sin(frac * math.tau) * style_strength
        if style == 'negative_split':
            return 1.0 + warmup + (0.065 - 0.125 * smoothstep(frac)) * style_strength
        if style == 'gentle_fatigue':
            late_kick = -0.025 * math.exp(-((1.0 - frac) / 0.07) ** 2)
            return 1.0 + warmup + (-0.035 + 0.105 * smoothstep(max(0.0, (frac - 0.25) / 0.75))) * style_strength + late_kick
        if style == 'rhythm_waves':
            return 1.0 + warmup + 0.075 * math.sin(frac * math.tau * wave_cycles + wave_phase) * style_strength
        # warmup_and_kick
        strong_warm = 0.11 * math.exp(-dist_m / 150.0) * style_strength
        finish_kick = -0.105 * math.exp(-((total_m - dist_m) / 180.0) ** 2) * style_strength
        return 1.0 + strong_warm + finish_kick

    pace_lo = max(3.5, session_pace * 0.72)
    pace_hi = min(13.5, session_pace * 1.55)
    times = [0.0]
    steps = [0.0]
    seg_paces: list[float] = []
    seg_cadences: list[float] = []

    for i, d in enumerate(seg_m):
        mid_m = 0.5 * (cum_m[i] + cum_m[i + 1])
        frac = mid_m / total_m
        macro = _macro_factor(frac, mid_m)
        local_wave = 1.0 + pace_low[i] + pace_mid[i]
        curv = max(abs(curvatures[i]), abs(curvatures[i + 1]))
        curve_mult = 1.0 + curve_slow_max * min(1.0, curv * 18.0)

        pause_add = 0.0
        for c_m, sig_m, depth in pauses:
            z = (mid_m - c_m) / sig_m
            if abs(z) < 3.5:
                pause_add += depth * math.exp(-0.5 * z * z)

        local_pace = session_pace * macro * local_wave * curve_mult * (1.0 + pause_add)
        local_pace = max(pace_lo, min(pace_hi, local_pace))
        dt = (d / 1000.0) * local_pace * 60.0 if d > 1e-6 else 0.0

        # Biomechanical cadence coupling: faster pace -> higher cadence + independent wave.
        local_speed_ratio = session_pace / local_pace
        pause_cad_drop = (24.0 * (0.65 + 0.35 * cad_scale)) * pause_add
        local_cad = (session_cadence * (local_speed_ratio ** 0.28)
                     + cad_low[i] + cad_mid[i] - pause_cad_drop)
        # Keep local cadence in a smooth, natural band around session_cadence.
        local_cad_lo = max(92.0, session_cadence * 0.78)
        local_cad_hi = min(198.0, session_cadence * 1.20)
        local_cad = max(local_cad_lo, min(local_cad_hi, local_cad))

        times.append(times[-1] + dt)
        steps.append(steps[-1] + dt * local_cad / 60.0)
        if d > 0.2:
            seg_paces.append(local_pace)
            seg_cadences.append(local_cad)

    speeds = _compute_windowed_speeds(cum_m, times, session_pace)
    meta = {
        'pace_style': style,
        'session_pace_factor': round(session_pace_factor, 4),
        'session_cadence_spm': round(session_cadence, 2),
        'micro_pauses': len(pauses),
        'pace_min_min_per_km': round(min(seg_paces) if seg_paces else session_pace, 2),
        'pace_max_min_per_km': round(max(seg_paces) if seg_paces else session_pace, 2),
        'cadence_min_spm': round(min(seg_cadences) if seg_cadences else session_cadence, 1),
        'cadence_max_spm': round(max(seg_cadences) if seg_cadences else session_cadence, 1),
    }
    return times, steps, speeds, meta


def _compute_windowed_speeds(
    cum_m: list[float],
    float_times: list[float],
    fallback_pace: float,
    window_s: float = 3.5,
) -> list[str]:
    """Compute smooth, spike-free per-point pace strings (min/km) over a ~3.5 s window."""
    n = len(cum_m)
    if n == 0:
        return []
    speeds = ['0.0']
    lo = 0
    for i in range(1, n):
        t_i = float_times[i]
        while lo + 1 < i and t_i - float_times[lo + 1] >= window_s:
            lo += 1
        dt = t_i - float_times[lo]
        dm = cum_m[i] - cum_m[lo]
        if dm <= 0.05 or dt <= 0.05:
            pace = fallback_pace
        else:
            pace = (dt / 60.0) / (dm / 1000.0)
        pace = max(2.5, min(25.0, pace))
        speeds.append(f'{pace:.2f}')
    return speeds
