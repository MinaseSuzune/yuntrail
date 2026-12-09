from http.cookiejar import CookieJar
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener

import test_account_transport
from test_account_transport import ROOT
from core.protocol import HttpStatusException, SportsApiClient, profile_from_conf
from core.transport_policy import InsecureTransportError
import account_service


class WorkoutTransportTest(unittest.TestCase):
    def setUp(self):
        self.account = test_account_transport.AccountTransportTest()
        self.account.setUp()
        self.addCleanup(self.account.doCleanups)
        self.school = self.account.school
        task = {'id': 42, 'schoolId': 'test-school', 'raType': 'T1', 'raRunArea': 'test-area',
                'raDislikes': 1, 'raSingleMileageMin': 1, 'raSingleMileageMax': 2.5,
                'runFaceStatus': 'N', 'cardRange': 10, 'points': '0,0|0.005,0'}
        self.school.replies = {
            '/m-api/run/getHomeRunInfo': {'cralist': [task]},
            '/m-api/run/start': {'id': 'test-record', 'studentId': 'test-user', 'canSport': 'Y',
                                'recordStartTime': '2000-01-01 00:00:00'},
            '/m-api/run/splitPointCheating': None,
            '/m-api/run/isStandard': {'isStandard': 'Y', 'isCheat': 'N'},
            '/m-api/run/finish': None,
            '/m-api/run/appFace/runFaceInfoComparison': {'status': 'Y'},
        }

    def client(self):
        config = account_service.config(self.account.config)
        return SportsApiClient(profile_from_conf(config), base_url=self.account.host)

    def test_execution_client_supports_configured_http_workout_urls(self):
        client = self.client()
        for route in ('/run/start', '/run/splitPointCheating', '/run/isStandard', '/run/finish',
                      '/run/appFace/runFaceInfoComparison'):
            self.assertEqual(client.post_json(route, '{}')['code'], 200)
        self.assertEqual(len(self.school.calls), 5)

    def test_execution_client_rejects_redirect_and_other_http_destinations(self):
        client = self.client()
        for url in (self.account.host + '/elsewhere', self.account.host.replace('127.0.0.1', 'localhost') + '/run/start'):
            with self.assertRaises(InsecureTransportError):
                client.post_json('/run/start', absolute_url=url)
        self.assertEqual(self.school.calls, [])
        self.school.redirect = True
        with self.assertRaises(HttpStatusException) as error:
            client.post_json('/run/start')
        self.assertEqual(error.exception.status, 307)
        self.assertEqual(len(self.school.calls), 1)

    def test_start_button_launches_engine_and_finishes_on_http_school(self):
        state = self.launch_workout()
        self.assertEqual(state['exit_code'], 0, state['events'])
        self.assertEqual(state['progress']['uploaded_points'], 21)
        self.assertEqual(state['progress']['percent'], 100)
        self.assertEqual(state['progress']['route_time_s'], 2)
        self.assertEqual(state['outcome'], 'accepted')
        paths = [path for path, _ in self.school.calls]
        self.assertEqual(paths.count('/m-api/run/getHomeRunInfo'), 2)
        self.assertEqual(paths.count('/m-api/run/start'), 1)
        self.assertEqual(paths.count('/m-api/run/splitPointCheating'), 3)
        self.assertEqual(paths.count('/m-api/run/isStandard'), 1)
        self.assertEqual(paths.count('/m-api/run/finish'), 1)

    def test_failed_tail_does_not_report_full_progress_or_finish(self):
        self.school.reject_tail = True
        state = self.launch_workout()
        self.assertNotEqual(state['exit_code'], 0)
        self.assertEqual(state['progress']['uploaded_points'], 20)
        self.assertEqual(state['progress']['percent'], 95.2)
        self.assertEqual(state['outcome'], 'rejected')
        self.assertNotIn('/m-api/run/finish', [path for path, _ in self.school.calls])

    def launch_workout(self):
        mileage = math.radians(.01) * 6371
        route = {'data': {'duration': 2, 'recordMileage': mileage, 'recodeCadence': 150,
                         'recodePace': 2 / 60 / mileage, 'recodeDislikes': 0, 'manageList': [],
                         'pointsList': [{'point': f'{.0005 * i},0', 'runTime': i / 10,
                                         'runMileage': mileage * 1000 * i / 20,
                                         'runStep': i * 2, 'speed': 1} for i in range(21)]}}
        with tempfile.TemporaryDirectory(prefix='yuntrail-http-run-') as folder:
            root = Path(folder)
            for name in ('core', 'launcher'):
                shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns(
                    'config.ini', '__pycache__', '.venv', 'vendor', 'route_library'))
            config = account_service.config(self.account.config)
            config['Run']['task_id'] = '42'
            output = io.StringIO()
            config.write(output)
            (root / 'core/config.ini').write_text(output.getvalue(), encoding='utf-8')
            with (root / 'test-server.log').open('w', encoding='utf-8') as log:
                process = subprocess.Popen([sys.executable, '-B', '-u', str(root / 'launcher/server.py'), '--no-browser'],
                                           cwd=root, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                                           env=dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8'),
                                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                try:
                    active_path = root / '.launcher/active.json'
                    self.wait_for(active_path.is_file)
                    active = json.loads(active_path.read_text(encoding='utf-8'))
                    opener = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
                    base = f'http://127.0.0.1:{active["port"]}'
                    login = Request(base + '/login', data=urlencode({'password': 'yuntrill-local'}).encode())
                    with opener.open(login, timeout=20) as response:
                        self.assertEqual(response.url, base + '/')

                    def api(path, body=None):
                        request = Request(base + path,
                                          data=None if body is None else json.dumps(body).encode(),
                                          headers={'Content-Type': 'application/json'})
                        with opener.open(request, timeout=20) as response:
                            return json.load(response)

                    tasks = api('/api/account/tasks', {})
                    api('/api/save', {'settings': dict(tasks['settings'], randomize=False), 'revision': tasks['revision']})
                    imported = api('/api/routes/import', {'files': [
                        {'name': 'test.json', 'content': json.dumps(route)},
                        {'name': 'invalid.json', 'content': '{'},
                    ]})
                    self.assertEqual(len(imported['imported']), 1)
                    self.assertEqual([item['name'] for item in imported['rejected']], ['invalid.json'])
                    plan = api('/api/route/prepare', {})['plan']
                    other_tab_plan = api('/api/route/prepare', {})['plan']
                    self.assertNotEqual(plan['id'], other_tab_plan['id'])
                    self.assertTrue(plan['checkpoint']['validation']['ok'])
                    started = api('/api/run', {'route_plan_id': plan['id'], 'dry_run': False,
                                              'checkpoint_fingerprint': plan['checkpoint']['task']['fingerprint']})
                    self.assertTrue(started['running'])
                    self.assertEqual(started['progress']['percent'], 0)
                    self.assertEqual(started['progress']['plan_id'], plan['id'])

                    def finished():
                        state = api('/api/events?after=' + str(started['job_start_cursor']))
                        output = ''.join(event['text'] for event in state['events'])
                        matches = re.findall(r'\[进度\] (\d+)/21 点 \(([\d.]+)%\) · ([\d.]+) km', output)
                        if matches:
                            uploaded, percent, mileage = matches[-1]
                            self.assertEqual(state['progress']['uploaded_points'], int(uploaded))
                            self.assertEqual(state['progress']['percent'], float(percent))
                            self.assertEqual(state['progress']['distance_km'], float(mileage))
                        return state if not state['running'] else None

                    state = self.wait_for(finished)
                    reloaded = api('/api/bootstrap')
                    for key in ('uploaded_points', 'percent', 'distance_km', 'route_time_s'):
                        self.assertEqual(reloaded['progress'][key], state['progress'][key])
                    replayed = api('/api/events?after=' + str(state['event_cursor'] + 1000))
                    self.assertEqual(replayed['event_cursor'], state['event_cursor'])
                    self.assertTrue(state['events'])
                    self.assertEqual(replayed['events'], api('/api/events?after=0')['events'])
                    self.assertTrue(api('/api/shutdown', {})['ok'])
                    self.assertEqual(process.wait(5), 0)
                    return state
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(5)

    def wait_for(self, check):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            result = check()
            if result:
                return result
            time.sleep(.05)
        self.fail('Timed out waiting for launcher state')
