from collections import deque
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'launcher'))
import server


class ProgressTest(unittest.TestCase):
    def setUp(self):
        globals_patch = patch.multiple(server,
            JOB_ACTIVE=True, JOB_DRY=False, JOB_STARTED_MONO=None, PREFLIGHT_ACTIVE=False,
            TERMINAL=None, LOG=None, SEQ=0, EVENTS=deque(maxlen=3), SIGNAL_BUFFER='',
            JOB_PROGRESS={'uploaded_points': 0, 'point_count': 291, 'percent': 0,
                          'distance_km': 0, 'total_distance_km': 2.16,
                          'route_time_s': 0, 'duration_s': 544},
            JOB_POINT_TIMES=[i * 2 for i in range(291)], PROGRESS_BUFFER='')
        globals_patch.start()
        self.addCleanup(globals_patch.stop)
        clock_patch = patch.object(server.time, 'monotonic', return_value=100)
        self.clock = clock_patch.start()
        self.addCleanup(clock_patch.stop)
        progress_time = patch.multiple(server, PROGRESS_UPDATED_MONO=None, PROGRESS_FROZEN_AGE=None)
        progress_time.start()
        self.addCleanup(progress_time.stop)

    def test_fragmented_output_updates_progress_from_the_terminal(self):
        server.emit('[进度] 50/291 点 (17.')
        self.assertEqual(server.runtime()['progress']['percent'], 0)
        server.emit('2%) · 0.36 km · 等待 18.69 秒\n')
        progress = server.runtime()['progress']
        self.assertEqual(progress['percent'], 17.2)
        self.assertEqual(progress['uploaded_points'], 50)
        self.assertEqual(progress['distance_km'], .36)
        self.assertEqual(progress['route_time_s'], 98)
        self.assertEqual(progress['animation']['from']['uploaded_points'], 0)
        self.assertEqual(progress['animation']['duration_s'], 18.69)
        self.clock.return_value = 109
        self.assertEqual(server.runtime()['progress']['animation']['elapsed_s'], 9)

    def test_snapshot_survives_log_eviction_and_cannot_be_mutated_by_a_caller(self):
        server.emit('[进度] 50/291 点 (17.2%) · 0.36 km · 等待 18.69 秒\n')
        for _ in range(5):
            server.emit('unrelated output\n')
        snapshot = server.runtime()['progress']
        self.assertEqual(snapshot['percent'], 17.2)
        snapshot['percent'] = 99
        snapshot['animation']['from']['uploaded_points'] = 1000
        self.assertEqual(server.runtime()['progress']['percent'], 17.2)
        self.assertEqual(server.runtime()['progress']['animation']['from']['uploaded_points'], 0)

    def test_wrong_run_and_regressing_progress_are_ignored(self):
        server.emit('[进度] 50/291 点 (17.2%) · 0.36 km · 等待 18.69 秒\n')
        server.emit('[进度] 60/999 点 (6.0%) · 0.50 km · 等待 1.00 秒\n')
        server.emit('[进度] 40/291 点 (13.7%) · 0.29 km · 等待 1.00 秒\n')
        self.assertEqual(server.runtime()['progress']['uploaded_points'], 50)
        server.JOB_ACTIVE = False
        server.emit('[进度] 291/291 点 (100.0%) · 2.16 km · 等待 0.00 秒\n')
        self.assertEqual(server.runtime()['progress']['uploaded_points'], 50)
