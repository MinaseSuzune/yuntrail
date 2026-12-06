import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'launcher'))
sys.path.insert(0, str(ROOT))

import server
from run_state import ManagedRun, RunOutput


class ProgressTest(unittest.TestCase):
    def setUp(self):
        self.run = ManagedRun()
        patcher = patch.multiple(server, RUN=self.run, LAST_KIND='managed', TERMINAL=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.launch()

    def launch(self, dry=False):
        self.run.begin(dry)
        self.run.attach({'id': 'test-plan', 'prepared': {'point_count': 291, 'distance_km': 5, 'duration': 580}})

    def event(self, uploaded, count=291):
        return {'type': 'progress', 'phase': 'uploading', 'confirmed_uploaded_points': uploaded,
                'point_count': count, 'distance_km': .42, 'route_time_s': 2 * (uploaded - 1)}

    def test_fragmented_output_preserves_prompt_and_updates_confirmed_progress(self):
        ordinary = []
        marker = '@@test-run-marker@@'
        stream = RunOutput(marker, ordinary.append, self.run.accept)
        line = marker + json.dumps(self.event(30)) + '\n'
        stream.feed('please confirm: ' + line[:7])
        self.assertEqual(ordinary, ['please confirm: '])
        stream.feed(line[7:35])
        stream.feed(line[35:] + '[进度] 30/291 点\n')
        stream.finish()
        self.assertEqual(''.join(ordinary), 'please confirm: [进度] 30/291 点\n')
        progress = server.runtime()['progress']
        self.assertEqual(progress['uploaded_points'], 30)
        self.assertEqual(progress['percent'], 10.3)
        self.assertEqual(progress['route_time_s'], 58)
        self.assertNotIn('animation', progress)

    def test_snapshot_cannot_be_mutated_by_a_caller(self):
        self.run.accept(self.event(50))
        snapshot = server.runtime()['progress']
        snapshot['uploaded_points'] = 1
        self.assertEqual(server.runtime()['progress']['uploaded_points'], 50)

    def test_wrong_count_and_regressing_progress_are_ignored(self):
        self.run.accept(self.event(50))
        self.run.accept(self.event(300, count=300))
        self.run.accept(self.event(40))
        self.assertEqual(server.runtime()['progress']['uploaded_points'], 50)

    def test_stop_after_remote_start_keeps_result_unknown(self):
        self.run.accept({'type': 'phase', 'phase': 'starting'})
        self.run.request_stop()
        self.run.finish(-1)
        result = server.runtime()
        self.assertEqual(result['phase'], 'finished')
        self.assertEqual(result['outcome'], 'unknown')
        self.assertFalse(result['running'])
        self.assertIn('本机已停止', result['status'])

    def test_completed_dry_run_is_not_reported_as_formal_progress(self):
        self.launch(dry=True)
        self.run.accept(self.event(291))
        self.run.finish(0)
        result = server.runtime()
        self.assertTrue(result['dry_run'])
        self.assertEqual(result['run_mode'], 'offline')
        self.assertEqual(result['outcome'], 'offline_ok')
        self.assertFalse(result['running'])
