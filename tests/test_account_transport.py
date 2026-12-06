import configparser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import threading
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'launcher'))

import account_service
from core.transport_policy import InsecureTransportError


class SchoolHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        self.server.calls.append((self.path, self.headers.get('token')))
        if self.server.redirect:
            self.send_response(307)
            self.send_header('Location', '/redirected')
            self.end_headers()
            return
        status = getattr(self.server, 'http_status', 200)
        if status != 200:
            self.send_response(status)
            self.end_headers()
            self.wfile.write(json.dumps({'code': status, 'msg': 'synthetic upstream body'}).encode())
            return
        replies = getattr(self.server, 'replies', {
            '/m-api/run/getHomeRunInfo': {'cralist': [{'id': 42}]},
            '/m-api/run/listXnYearXqByStudentId': [{'key': '测试学期', 'value': 'test-term'}],
            '/m-api/run/crsReocordInfoList': {'rank': [{'rankList': [
                {'id': 99, 'recordMileage': 2, 'duration': 600, 'recordStartTime': '2026-01-01 00:00:00'}
            ]}]},
        })
        data = replies[self.path]
        business_code = getattr(self.server, 'business_code', None)
        if business_code is not None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({'code': business_code, 'msg': 'synthetic business body'}).encode())
            return
        if (getattr(self.server, 'reject_tail', False) and self.path.endswith('/splitPointCheating') and
                sum(path == self.path for path, _ in self.server.calls) == 3):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({'code': 500, 'msg': 'synthetic tail rejection'}).encode())
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({'code': 200, 'data': data}).encode())


class AccountTransportTest(unittest.TestCase):
    def setUp(self):
        self.school = ThreadingHTTPServer(('127.0.0.1', 0), SchoolHandler)
        self.school.calls = []
        self.school.redirect = False
        self.school.http_status = 200
        self.school.business_code = None
        worker = threading.Thread(target=self.school.serve_forever, daemon=True, kwargs={'poll_interval': .01})
        worker.start()
        self.addCleanup(self.school.server_close)
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.school.shutdown)

        self.host = f'http://127.0.0.1:{self.school.server_port}/m-api'
        config = configparser.ConfigParser(interpolation=None)
        config.read(ROOT / 'core/config.example.ini', encoding='utf-8-sig')
        config['Yun']['school_host'] = self.host
        config['User'].update(token='synthetic-token', device_id='test-device', device_name='Test Phone',
                              sys_edition='16', sys_version='16')
        text = io.StringIO()
        config.write(text)
        self.config = text.getvalue()

    def test_configured_http_school_can_read_tasks_and_history_terms(self):
        self.assertEqual(account_service.fetch_home_run_rows(self.config), [{'id': 42}])
        terms = account_service.HistoryService().terms(self.config)['terms']
        self.assertEqual(terms[0]['label'], '测试学期')
        self.assertEqual(self.school.calls, [
            ('/m-api/run/getHomeRunInfo', 'synthetic-token'),
            ('/m-api/run/listXnYearXqByStudentId', 'synthetic-token'),
        ])

    def test_selected_interpreter_can_read_configured_http_school(self):
        result = account_service._selected_call(sys.executable, {'operation': 'post_json', 'text': self.config,
                                                'route': '/run/getHomeRunInfo'})
        self.assertEqual(result['data']['cralist'], [{'id': 42}])

    def test_default_history_term_can_be_queried_immediately(self):
        history = account_service.HistoryService()
        terms = history.terms(self.config)
        records = history.records(self.config, terms['session_id'], terms['terms'][0]['key'])['records']
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['distance_km'], 2)
        self.assertEqual(records[0]['date'], '2026-01-01')

    def test_history_sessions_survive_other_tabs_refreshing_terms(self):
        history = account_service.HistoryService()
        first_tab = history.terms(self.config)
        second_tab = history.terms(self.config)

        self.assertNotEqual(first_tab['session_id'], second_tab['session_id'])
        first_records = history.records(self.config, first_tab['session_id'], first_tab['terms'][0]['key'])
        second_records = history.records(self.config, second_tab['session_id'], second_tab['terms'][0]['key'])
        self.assertEqual(len(first_records['records']), 1)
        self.assertEqual(len(second_records['records']), 1)

    def test_history_sessions_have_ttl_and_a_hard_capacity(self):
        now = [0]
        history = account_service.HistoryService(clock=lambda: now[0])
        sessions = [history.terms(self.config) for _ in range(account_service.HISTORY_SESSION_LIMIT + 1)]

        self.assertEqual(len(history.sessions), account_service.HISTORY_SESSION_LIMIT)
        with self.assertRaisesRegex(ValueError, '本次查询已过期'):
            history.records(self.config, sessions[0]['session_id'], sessions[0]['terms'][0]['key'])

        now[0] = account_service.HISTORY_SESSION_TTL
        with self.assertRaisesRegex(ValueError, '本次查询已过期'):
            history.records(self.config, sessions[-1]['session_id'], sessions[-1]['terms'][0]['key'])
        self.assertEqual(history.sessions, {})

    def test_term_identity_is_stable_and_does_not_expose_the_term_value(self):
        route = '/m-api/run/listXnYearXqByStudentId'
        self.school.replies = {route: [
            {'key': '秋季学期', 'value': 'synthetic-table-a', 'sjd': '2025-09'},
            {'key': '相同标题', 'value': 'synthetic-table-b', 'sjd': '2026-01'},
        ]}
        history = account_service.HistoryService()
        first = history.terms(self.config)['terms']

        self.school.replies[route] = [
            {'key': '改名后的学期', 'value': 'synthetic-table-a', 'sjd': '2025-09'},
            {'key': '相同标题', 'value': 'synthetic-table-b', 'sjd': '2026-01'},
        ]
        refreshed = history.terms(self.config)['terms']

        self.assertEqual(first[0]['identity'], refreshed[0]['identity'])
        self.assertNotEqual(first[0]['identity'], first[1]['identity'])
        self.assertNotIn('synthetic-table-a', first[0]['identity'])
        self.assertTrue(all(len(term['identity']) == 24 for term in first))

    def test_iso_and_epoch_timestamps_use_the_same_school_calendar_day(self):
        instant = datetime(2025, 12, 31, 16, 30, tzinfo=timezone.utc)
        epoch_milliseconds = int(instant.timestamp() * 1000)

        iso_date = account_service.normalize_record({'recordStartTime': instant.isoformat()})['date']
        epoch_date = account_service.normalize_record({'recordStartTime': epoch_milliseconds})['date']
        local_iso_date = account_service.normalize_record(
            {'recordStartTime': '2026-01-01T00:30:00+08:00'})['date']

        self.assertEqual(iso_date, '2026-01-01')
        self.assertEqual(epoch_date, iso_date)
        self.assertEqual(local_iso_date, iso_date)

    def test_selected_python_http_status_keeps_safe_auth_and_server_classification(self):
        client = account_service._SelectedPythonClient(Path(sys.executable), self.config)
        for status, kind in ((401, 'auth'), (403, 'permission'), (503, 'server')):
            with self.subTest(status=status):
                self.school.http_status = status
                with self.assertRaises(account_service.AccountRequestError) as error:
                    account_service.response(client, '/run/getHomeRunInfo')
                self.assertEqual(error.exception.kind, kind)
                self.assertEqual(error.exception.code, status)
                self.assertNotIn('synthetic upstream body', str(error.exception))
                self.assertNotIn('synthetic-token', str(error.exception))

    def test_selected_python_proxy_preserves_business_error_code(self):
        self.school.business_code = 403
        client = account_service._SelectedPythonClient(Path(sys.executable), self.config)

        with self.assertRaises(account_service.AccountRequestError) as error:
            account_service.response(client, '/run/getHomeRunInfo')

        self.assertEqual(error.exception.kind, 'permission')
        self.assertEqual(error.exception.code, 403)
        with self.assertRaises(account_service.RemoteBusinessError) as remote_error:
            client.post_json('/run/getHomeRunInfo', raise_on_business_code=True)
        self.assertEqual(remote_error.exception.code, 403)

    def test_http_account_redirect_does_not_forward_token(self):
        self.school.redirect = True
        with self.assertRaises(account_service.AccountRequestError) as error:
            account_service.fetch_home_run_rows(self.config)
        self.assertEqual(error.exception.code, 307)
        self.assertEqual(self.school.calls, [('/m-api/run/getHomeRunInfo', 'synthetic-token')])

    def test_http_exception_is_limited_to_configured_read_urls(self):
        client = account_service.client_for(self.config)
        with self.assertRaises(InsecureTransportError):
            client.post_json('/run/start')
        with self.assertRaises(InsecureTransportError):
            client.post_json('/run/getHomeRunInfo', absolute_url=self.host + '/elsewhere')
        with self.assertRaises(InsecureTransportError):
            account_service.password_login(self.config, 'synthetic-user', 'synthetic-password')
        self.assertEqual(self.school.calls, [])
