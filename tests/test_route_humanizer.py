from __future__ import annotations

import math
from pathlib import Path
import random
import statistics
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'launcher'))

from core.checkpoint import normalize_task, validate_route
from core.route_validation import validate_route_data
from route_geometry import (
    coordinates_from_task,
    generate_distance_route,
    haversine_distance,
    humanize_original_route,
)
from route_humanizer import DEFAULT_ROUTE_PROFILE, LocalProjection, normalize_route_profile
from route_plan import RoutePlanner
import server as launcher_server


def _stadium_loop_coords(laps=3, points_per_lap=84, lane_shifts=None):
    """Build a realistic 400m stadium track (two 85m straights + two R=36.5m curves)."""
    origin_lon, origin_lat = 117.2270, 31.7510
    scale_x = 111_320.0 * math.cos(math.radians(origin_lat))
    scale_y = 111_320.0
    straight = 85.0
    radius = 36.5
    lane_shifts = lane_shifts or [0.0, 1.4, -1.1]
    coords = []
    # Trace one stadium loop parameterized by arc angle/length.
    perim = 2.0 * straight + 2.0 * math.pi * radius
    for lap in range(laps):
        shift = lane_shifts[lap % len(lane_shifts)]
        for k in range(points_per_lap):
            if lap > 0 and k == 0:
                continue
            s = (k / points_per_lap) * perim
            r = radius + shift
            if s < straight:
                x, y = s, -r
            elif s < straight + math.pi * radius:
                theta = -math.pi / 2.0 + (s - straight) / radius
                x, y = straight + r * math.cos(theta), r * math.sin(theta)
            elif s < 2.0 * straight + math.pi * radius:
                d = s - (straight + math.pi * radius)
                x, y = straight - d, r
            else:
                theta = math.pi / 2.0 + (s - (2.0 * straight + math.pi * radius)) / radius
                x, y = r * math.cos(theta), r * math.sin(theta)
            coords.append((origin_lon + x / scale_x, origin_lat + y / scale_y))
    coords.append(coords[0])
    return coords


def _make_task_from_coords(coords, pace=6.0, cadence=170.0, manage_list=None):
    points = []
    mileage = 0.0
    elapsed = 0.0
    steps = 0.0
    for idx, (lon, lat) in enumerate(coords):
        if idx > 0:
            d = haversine_distance(coords[idx - 1], (lon, lat))
            mileage += d
            dt = (d / 1000.0) * pace * 60.0
            elapsed += dt
            steps += dt * cadence / 60.0
        points.append({
            'point': f'{lon:.12f},{lat:.12f}',
            'runTime': int(round(elapsed)),
            'runMileage': mileage,
            'runStep': int(round(steps)),
            'speed': '0.0' if idx == 0 else f'{pace:.2f}',
            'isFence': 'Y',
        })
    duration = max(1, int(round(elapsed)))
    return {
        'data': {
            'duration': duration,
            'recordMileage': mileage / 1000.0,
            'recodeCadence': cadence,
            'recodePace': duration / 60.0 / max(0.001, mileage / 1000.0),
            'recodeDislikes': 0,
            'manageList': manage_list if manage_list is not None else [],
            'pointsList': points,
        }
    }


def _open_corridor_coords(length_m=600.0, count=61):
    origin_lon, origin_lat = 117.2300, 31.7550
    scale_x = 111_320.0 * math.cos(math.radians(origin_lat))
    scale_y = 111_320.0
    coords = []
    for i in range(count):
        frac = i / (count - 1)
        x = frac * length_m
        y = 18.0 * math.sin(frac * math.pi * 1.5)
        coords.append((origin_lon + x / scale_x, origin_lat + y / scale_y))
    return coords


class RouteHumanizerTest(unittest.TestCase):
    def test_default_profile_is_lowest_risk_conservative(self):
        self.assertEqual(DEFAULT_ROUTE_PROFILE, 'conservative')
        self.assertEqual(launcher_server.default_settings()['route_profile'], 'conservative')
        self.assertEqual(normalize_route_profile(None), 'conservative')
        self.assertEqual(normalize_route_profile('expressive'), 'expressive')
        with self.assertRaises(ValueError):
            normalize_route_profile('unsafe_mode')

    def test_three_presets_produce_distinct_human_variation_and_rich_kinematics(self):
        track = _make_task_from_coords(_stadium_loop_coords(laps=3))
        stats = {}
        for profile in ('conservative', 'balanced', 'expressive'):
            start_coords = []
            session_paces = []
            session_cadences = []
            intra_pace_spans = []
            styles = set()
            reversals = 0
            for seed in range(1, 13):
                rng = random.Random(seed * 131 + len(profile))
                gen, meta = generate_distance_route(
                    track,
                    target_distance_km=1.6,
                    max_offset_m=3.5,
                    rng=rng,
                    duration_jitter_ratio=0.05,
                    cadence_jitter_spm=6.0,
                    profile=profile,
                    randomize=True,
                    target_range_km=(1.45, 1.75),
                )
                validate_route_data(gen)
                pts = gen['data']['pointsList']
                coords = coordinates_from_task(gen)
                start_coords.append(coords[0])
                session_paces.append(gen['data']['recodePace'])
                session_cadences.append(gen['data']['recodeCadence'])
                styles.add(meta['pace_style'])
                if meta['reversed']:
                    reversals += 1
                # No zero speed spikes after start, and no absurd >25 min/km spikes.
                speeds = [float(p['speed']) for p in pts[1:]]
                self.assertTrue(all(2.5 <= s <= 25.0 for s in speeds),
                                f'{profile} speed out of range: min={min(speeds)}, max={max(speeds)}')
                intra_pace_spans.append(max(speeds) - min(speeds))
                # Ensure lap-1 and lap-2 seams are not pinned to the exact same coordinate.
                lap_len = meta['lap_length_m']
                lap2_idx = next((i for i, p in enumerate(pts) if p['runMileage'] >= lap_len), None)
                self.assertIsNotNone(lap2_idx)
                # Ensure intra-run cadence and pace stay healthy.
                self.assertTrue(3.8 <= gen['data']['recodePace'] <= 10.5)
                self.assertTrue(138.0 <= gen['data']['recodeCadence'] <= 195.0)
                self.assertTrue(1.45 - 1e-4 <= gen['data']['recordMileage'] <= 1.75 + 1e-4)

            # Compute pairwise diversity of starting positions.
            pair_dists = [
                haversine_distance(start_coords[i], start_coords[j])
                for i in range(len(start_coords))
                for j in range(i + 1, len(start_coords))
            ]
            stats[profile] = {
                'mean_start_spread': statistics.mean(pair_dists),
                'pace_std': statistics.stdev(session_paces),
                'cadence_std': statistics.stdev(session_cadences),
                'mean_intra_pace_span': statistics.mean(intra_pace_spans),
                'styles': len(styles),
                'reversals': reversals,
            }

        # Every tier has meaningful non-zero pace/cadence/start diversity (not robotic copies).
        for profile in ('conservative', 'balanced', 'expressive'):
            self.assertGreater(stats[profile]['mean_start_spread'], 4.0)
            self.assertGreater(stats[profile]['mean_intra_pace_span'], 0.45)
            self.assertGreaterEqual(stats[profile]['styles'], 2)

        # Never reverses on any preset; expressive still explores wider start & kinematic spread.
        for profile in ('conservative', 'balanced', 'expressive'):
            self.assertEqual(stats[profile]['reversals'], 0)
        self.assertGreater(stats['expressive']['mean_start_spread'], stats['conservative']['mean_start_spread'])
        self.assertGreater(stats['expressive']['mean_intra_pace_span'], stats['conservative']['mean_intra_pace_span'])

    def test_expressive_preset_still_bounds_deviation_and_pinches_corners(self):
        base_coords = _stadium_loop_coords(laps=3, lane_shifts=[0.0, 1.0, -1.0])
        track = _make_task_from_coords(base_coords)
        proj = LocalProjection(base_coords)
        ref_xy = [proj.to_xy(c) for c in base_coords[:85]]

        def _dist_to_polyline(px, py):
            best = 1e9
            for (ax, ay), (bx, by) in zip(ref_xy, ref_xy[1:]):
                abx, aby = bx - ax, by - ay
                denom = abx * abx + aby * aby
                t = 0.0 if denom <= 1e-12 else max(0.0, min(1.0, ((px - ax) * abx + (py - ay) * aby) / denom))
                d = math.hypot(px - (ax + abx * t), py - (ay + aby * t))
                if d < best:
                    best = d
            return best

        max_dev_overall = 0.0
        corner_devs = []
        straight_devs = []
        for seed in range(1, 16):
            gen, meta = generate_distance_route(
                track,
                target_distance_km=1.2,
                max_offset_m=8.0,  # Even with max slider, safety ceiling + corridor holds.
                rng=random.Random(seed * 97),
                duration_jitter_ratio=0.08,
                cadence_jitter_spm=10.0,
                profile='expressive',
                randomize=True,
            )
            self.assertTrue(meta['corridor_bounded'])
            for c in coordinates_from_task(gen):
                px, py = proj.to_xy(c)
                nearest_d = _dist_to_polyline(px, py)
                max_dev_overall = max(max_dev_overall, nearest_d)
                # Straight sections have x in [15, 70]; sharp turns are at x < 0 or x > 85.
                if 15.0 <= px <= 70.0:
                    straight_devs.append(nearest_d)
                elif px < -8.0 or px > 93.0:
                    corner_devs.append(nearest_d)

        # Even on highest randomness with 8m slider, stays tightly near the real track (no wall clipping!).
        self.assertLess(max_dev_overall, 4.2)
        self.assertGreater(statistics.mean(straight_devs), statistics.mean(corner_devs))

    def test_single_loop_and_open_corridor_routes_succeed(self):
        # Single loop (only 1 lap; legacy algorithm failed with lap_unreliable).
        single_loop = _make_task_from_coords(_stadium_loop_coords(laps=1))
        gen_single, meta_single = generate_distance_route(
            single_loop,
            target_distance_km=1.5,
            max_offset_m=1.8,
            rng=random.Random(42),
            profile='balanced',
            randomize=True,
            target_range_km=(1.4, 1.6),
        )
        validate_route_data(gen_single)
        self.assertEqual(meta_single['generation_mode'], 'single_loop')
        self.assertAlmostEqual(gen_single['data']['recordMileage'], meta_single['actual_distance_km'], places=4)

        # Open corridor shorter target (slice) and longer target (smooth out-and-back).
        open_route = _make_task_from_coords(_open_corridor_coords(length_m=600.0))
        gen_short, meta_short = generate_distance_route(
            open_route,
            target_distance_km=0.4,
            max_offset_m=1.2,
            rng=random.Random(7),
            profile='conservative',
            randomize=True,
        )
        validate_route_data(gen_short)
        self.assertEqual(meta_short['generation_mode'], 'corridor_out_and_back')
        self.assertAlmostEqual(gen_short['data']['recordMileage'], 0.4, delta=0.01)

        gen_long, meta_long = generate_distance_route(
            open_route,
            target_distance_km=1.45,
            max_offset_m=2.0,
            rng=random.Random(9),
            profile='balanced',
            randomize=True,
        )
        validate_route_data(gen_long)
        self.assertEqual(meta_long['generation_mode'], 'corridor_out_and_back')
        self.assertAlmostEqual(gen_long['data']['recordMileage'], 1.45, delta=0.01)

    def test_checkpoint_guard_order_safety_and_manage_list_sync(self):
        coords = _stadium_loop_coords(laps=3)
        cp1, cp2, cp3 = coords[10], coords[35], coords[60]
        stale_far_cp = (coords[0][0] + 0.02, coords[0][1] + 0.02)
        manage_list = [
            {'point': f'{cp1[0]:.12f},{cp1[1]:.12f}', 'marked': 'Y'},
            {'point': f'{stale_far_cp[0]:.12f},{stale_far_cp[1]:.12f}', 'marked': 'Y'},
        ]
        track = _make_task_from_coords(coords, manage_list=manage_list)
        ordered_task = normalize_task({
            'id': 'task-ordered',
            'raType': 'T1',
            'points': '|'.join([
                f'{cp1[0]:.12f},{cp1[1]:.12f}',
                f'{cp2[0]:.12f},{cp2[1]:.12f}',
                f'{cp3[0]:.12f},{cp3[1]:.12f}',
            ]),
            'cardRange': 12,
            'raIsOrderSign': 'Y',
            'raIsStartPoint': 'Y',
            'raIsEndPoint': 'Y',
            'raSingleMileageMin': 1.0,
            'raSingleMileageMax': 2.0,
        })
        self.assertTrue(ordered_task['rule_known'])

        for seed in range(1, 9):
            gen, meta = generate_distance_route(
                track,
                target_distance_km=1.5,
                max_offset_m=3.0,
                rng=random.Random(seed * 53),
                profile='expressive',
                randomize=True,
                target_range_km=(1.2, 1.8),
                checkpoint_task=ordered_task,
            )
            self.assertFalse(meta['reversed'])
            check = validate_route(ordered_task, gen)
            self.assertTrue(check['ok'], f'seed={seed} failed checkpoint check: {check}')
            # Stale unmapped manageList entry must be demoted so validation passes.
            self.assertEqual(gen['data']['manageList'][1]['marked'], 'N')

        # Unordered T3 task also preserves natural forward direction and passes 100% validation.
        unordered_task = normalize_task({
            'id': 'task-unordered',
            'raType': 'T3',
            'points': '|'.join([
                f'{cp1[0]:.12f},{cp1[1]:.12f}',
                f'{cp2[0]:.12f},{cp2[1]:.12f}',
                f'{cp3[0]:.12f},{cp3[1]:.12f}',
            ]),
            'cardRange': 12,
            'raDislikes': 3,
            'raIsOrderSign': 'N',
            'raIsStartPoint': 'N',
            'raIsEndPoint': 'N',
            'raSingleMileageMin': 1.0,
            'raSingleMileageMax': 2.0,
        })
        self.assertTrue(unordered_task['rule_known'])
        for seed in range(1, 11):
            gen, meta = generate_distance_route(
                track,
                target_distance_km=1.5,
                max_offset_m=3.0,
                rng=random.Random(seed * 71),
                profile='expressive',
                randomize=True,
                target_range_km=(1.2, 1.8),
                checkpoint_task=unordered_task,
            )
            self.assertFalse(meta['reversed'])
            check = validate_route(unordered_task, gen)
            self.assertTrue(check['ok'], f'T3 seed={seed} failed: {check}')

    def test_humanize_original_route_and_planner_profile_fingerprint(self):
        track = _make_task_from_coords(_stadium_loop_coords(laps=2))
        gen, meta = humanize_original_route(
            track, max_offset_m=1.8, rng=random.Random(19),
            duration_jitter_ratio=0.04, cadence_jitter_spm=5.0,
            profile='balanced', randomize=True,
        )
        validate_route_data(gen)
        self.assertEqual(meta['profile'], 'balanced')
        self.assertIn('pace_style', meta)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            routes_dir = root / 'routes'
            routes_dir.mkdir()
            import json
            (routes_dir / 'track.json').write_text(json.dumps(track), encoding='utf-8')
            cfg = (
                "[Yun]\nyun_host = https://sports.test/api\nschool_host = http://school.test/m-api\n"
                "school_id = s1\nschool_name = Test\nplatform = android\napp_edition = 3.6.7\n"
                "[Run]\ntask_id = t1\ntable_position_jitter_m = 1.2\n"
                "table_duration_jitter_ratio = 0.04\ntable_cadence_jitter_spm = 5\n"
                "split_count = 10\nstrides = 0.8\n"
            )
            planner = RoutePlanner(root / 'data')
            base_settings = {
                'mode': 'table', 'randomize': True, 'route_strategy': 'distance',
                'route_profile': 'conservative', 'distance_min_km': 1.2, 'distance_max_km': 1.6,
                'selected_task_id': 't1', 'selected_route_id': 'track', 'route_index': -1,
                'task_dir': str(routes_dir),
            }
            plan = planner.generate(base_settings, cfg)
            self.assertEqual(plan['profile'], 'conservative')
            # Switching route_profile must invalidate old snapshot fingerprint.
            changed = dict(base_settings, route_profile='expressive')
            with self.assertRaises(ValueError):
                planner.validate(plan['id'], changed, cfg)

    def test_environment_endpoint_does_not_deadlock_under_watch_launcher(self):
        import http.cookiejar
        import json
        import shutil
        import subprocess
        import time
        import urllib.parse
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(ROOT / 'launcher', root / 'launcher',
                            ignore=shutil.ignore_patterns('__pycache__', 'vendor'))
            shutil.copytree(ROOT / 'core', root / 'core',
                            ignore=shutil.ignore_patterns('config.ini', '__pycache__'))
            log = (root / 'srv.log').open('w', encoding='utf-8')
            exe = Path(sys.executable)
            windowless = exe.with_name('pythonw.exe')
            launch_exe = str(windowless if windowless.exists() else exe)
            proc = subprocess.Popen(
                [launch_exe, '-B', '-u', str(root / 'launcher/server.py'),
                 '--no-browser', '--watch-launcher'],
                cwd=root, stdin=subprocess.PIPE, stdout=log, stderr=log,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            try:
                active_file = root / '.launcher' / 'active.json'
                deadline = time.monotonic() + 10.0
                while not active_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.assertTrue(active_file.exists(), 'isolated server did not start')
                url = json.loads(active_file.read_text(encoding='utf-8'))['url']
                cj = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({}),
                    urllib.request.HTTPCookieProcessor(cj),
                )
                form = urllib.parse.urlencode({'password': 'yuntrill-local'}).encode('utf-8')
                req = urllib.request.Request(
                    url + 'login', data=form,
                    headers={'Content-Type': 'application/x-www-form-urlencoded',
                             'Origin': url.rstrip('/')},
                )
                opener.open(req, timeout=5).read()
                t0 = time.monotonic()
                env_payload = json.loads(opener.open(url + 'api/environment', timeout=12).read())
                self.assertLess(time.monotonic() - t0, 12.0)
                self.assertTrue(env_payload.get('python_version'))
            finally:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=8)
                log.close()


if __name__ == '__main__':
    unittest.main()
