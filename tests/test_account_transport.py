import configparser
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
        replies = getattr(self.server, 'replies', {
            '/m-api/run/getHomeRunInfo': {'cralist': [{'id': 42}]},
            '/m-api/run/listXnYearXqByStudentId': [{'key': '测试学期', 'value': 'test-term'}],
            '/m-api/run/crsReocordInfoList': {'rank': [{'rankList': [
                {'id': 99, 'recordMileage': 2, 'duration': 600, 'recordStartTime': '2026-01-01 00:00:00'}
            ]}]},
        })
        data = replies[self.path]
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
