from contextlib import contextmanager
from http.cookiejar import CookieJar
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, ProxyHandler, Request, build_opener


ROOT = Path(__file__).resolve().parent.parent


class PanelAuthTest(unittest.TestCase):
    @contextmanager
    def launch(self, root):
        with (root / 'server-test.log').open('w', encoding='utf-8') as log:
            proc = subprocess.Popen([sys.executable, '-B', '-u', str(root / 'launcher/server.py'), '--no-browser'],
                                    cwd=root, stdout=log, stderr=log,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                                    env=dict(os.environ, PYTHONUTF8='1'))
            try:
                path = root / '.launcher/active.json'
                deadline = time.monotonic() + 10
                while not path.is_file() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(.03)
                self.assertTrue(path.is_file(), (root / 'server-test.log').read_text(encoding='utf-8'))
                active = json.loads(path.read_text(encoding='utf-8'))
                self.assertEqual(active['url'], f'http://127.0.0.1:{active["port"]}/')
                yield active
            finally:
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=10)

    @staticmethod
    def browser():
        return build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

    @staticmethod
    def login(browser, url, password):
        return browser.open(Request(url + 'login', data=urlencode({'password': password}).encode()), timeout=10)

    @staticmethod
    def post(browser, url, path, body):
        request = Request(url + path, data=json.dumps(body).encode(), headers={'Content-Type': 'application/json'})
        return browser.open(request, timeout=10)

    def assert_status(self, status, request, *args, **kwargs):
        with self.assertRaises(HTTPError) as caught:
            request(*args, **kwargs)
        self.assertEqual(caught.exception.code, status)
        caught.exception.close()

    @staticmethod
    def copy_application(root):
        shutil.copytree(ROOT / 'launcher', root / 'launcher', ignore=shutil.ignore_patterns('__pycache__', 'vendor'))
        shutil.copytree(ROOT / 'core', root / 'core', ignore=shutil.ignore_patterns('config.ini', '__pycache__', 'route_library'))

    def test_panel_requires_password_and_persists_changes(self):
        with tempfile.TemporaryDirectory(prefix='ytauth-') as folder:
            root = Path(folder)
            self.copy_application(root)
            example = root / 'core/config.example.ini'
            config = example.read_text(encoding='utf-8')
            config = config.replace('token =', 'token = synthetic-panel-fixture', 1)
            (root / 'core/config.ini').write_text(config, encoding='utf-8')
            password = 'synthetic-改密-123'
            with self.launch(root) as active:
                url = active['url']
                first, second = self.browser(), self.browser()
                with first.open(url, timeout=10) as login:
                    self.assertEqual(login.url, url + 'login')
                    self.assertEqual(login.headers['Referrer-Policy'], 'same-origin')
                    self.assertNotIn(active['key'], login.read().decode())
                self.assert_status(401, first.open, url + 'api/bootstrap', timeout=10)
                machine = {'X-Launcher-Key': active['key']}
                with first.open(Request(url + 'api/health', headers=machine), timeout=10) as health:
                    state = json.load(health)
                    self.assertTrue(state['ok'])
                    self.assertIs(state['using_default_password'], True)
                self.assert_status(401, first.open, Request(url + 'api/bootstrap', headers=machine), timeout=10)
                self.assert_status(401, self.login, first, url, 'wrong-synthetic')
                with self.login(first, url, 'yuntrill-local') as page:
                    self.assertEqual(page.url, url)
                    self.assertNotIn(active['key'], page.read().decode())
                self.login(second, url, 'yuntrill-local').close()
                with first.open(url + 'api/bootstrap', timeout=10) as response:
                    data = response.read().decode()
                    self.assertNotIn('synthetic-panel-fixture', data)
                    self.assertNotIn('config_text', json.loads(data))
                with first.open(url + 'api/account/config', timeout=10) as response:
                    self.assertEqual(json.load(response)['config_sections']['User']['token'], 'synthetic-panel-fixture')
                self.assert_status(403, self.post, first, url, 'api/terminal', {'text': ''})
                self.assert_status(400, self.post, first, url, 'api/panel/password',
                                   {'current_password': 'wrong-synthetic', 'new_password': password})
                self.post(first, url, 'api/panel/password',
                          {'current_password': 'yuntrill-local', 'new_password': password}).close()
                self.assert_status(401, second.open, url + 'api/bootstrap', timeout=10)
                self.assert_status(401, second.open, url + 'api/events?after=0', timeout=10)
                with first.open(Request(url + 'api/health', headers=machine), timeout=10) as health:
                    self.assertIs(json.load(health)['using_default_password'], False)
                self.assert_status(401, self.login, first, url, 'yuntrill-local')
                self.login(first, url, password).close()
                self.post(first, url, 'api/panel/logout', {}).close()
                self.assert_status(401, first.open, url + 'api/bootstrap', timeout=10)
                self.login(first, url, password).close()
                self.post(first, url, 'api/shutdown', {}).close()
                deadline = time.monotonic() + 8
                while (root / '.launcher/active.json').exists() and time.monotonic() < deadline:
                    time.sleep(.03)
                self.assertFalse((root / '.launcher/active.json').exists())
            digest = (root / '.launcher/panel_password.json').read_text(encoding='utf-8')
            self.assertNotIn(password, digest)
            self.assertNotIn('yuntrill-local', digest)
            with self.launch(root) as active:
                first = self.browser()
                url = active['url']
                machine = {'X-Launcher-Key': active['key']}
                with first.open(Request(url + 'api/health', headers=machine), timeout=10) as health:
                    self.assertIs(json.load(health)['using_default_password'], False)
                self.assert_status(401, self.login, first, url, 'yuntrill-local')
                self.login(first, url, password).close()
                self.post(first, url, 'api/panel/password',
                          {'current_password': password, 'new_password': 'yuntrill-local'}).close()
                with first.open(Request(url + 'api/health', headers=machine), timeout=10) as health:
                    self.assertIs(json.load(health)['using_default_password'], True)
                self.login(first, url, 'yuntrill-local').close()
                self.post(first, url, 'api/shutdown', {}).close()

    def test_backup_restore_and_cleanup_through_panel_routes(self):
        with tempfile.TemporaryDirectory(prefix='ytdata-') as folder:
            root = Path(folder)
            self.copy_application(root)
            (root / 'core/config.ini').write_text(
                (root / 'core/config.example.ini').read_text(encoding='utf-8').replace(
                    'token =', 'token = synthetic-backup-fixture', 1),
                encoding='utf-8',
            )
            with self.launch(root) as active:
                browser = self.browser()
                url = active['url']
                self.assert_status(401, browser.open, url + 'api/data/backup', timeout=10)
                self.login(browser, url, 'yuntrill-local').close()
                with browser.open(url + 'api/data', timeout=10) as response:
                    self.assertTrue(json.load(response)['categories'])
                with browser.open(url + 'api/data/backup', timeout=10) as response:
                    self.assertEqual(response.headers.get_content_type(), 'application/zip')
                    archive_bytes = response.read()
                with browser.open(Request(url + 'api/data/backup', headers={'Accept': 'application/zip'}),
                                  timeout=10) as response:
                    self.assertIsNone(response.headers.get('Content-Disposition'))
                    with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                        self.assertIn('manifest.json', archive.namelist())
                with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
                    self.assertNotIn(b'synthetic-backup-fixture', archive.read('config/config.ini'))

                def upload(path):
                    return Request(url + path, data=archive_bytes, headers={'Content-Type': 'application/zip'})

                with browser.open(upload('api/data/restore/validate'), timeout=10) as response:
                    self.assertTrue(json.load(response)['valid'])
                self.assert_status(400, browser.open, upload('api/data/restore'), timeout=10)
                with browser.open(upload('api/data/restore?confirm=1'), timeout=10) as response:
                    restored = json.load(response)
                    self.assertFalse(restored['server_reload_required'])
                    self.assertIn('readiness', restored['bootstrap'])
                with browser.open(url + 'api/account/config', timeout=10) as response:
                    self.assertEqual(json.load(response)['config_sections']['User']['token'], 'synthetic-backup-fixture')
                run_path = root / '.launcher/runs/20000101-123456-000000'
                run_path.mkdir(parents=True)
                (run_path / 'terminal.log').write_text('synthetic log', encoding='utf-8')
                self.assert_status(400, self.post, browser, url, 'api/data/cleanup', {'categories': ['runs']})
                with self.post(browser, url, 'api/data/cleanup', {'categories': ['runs'], 'confirm': True}) as response:
                    self.assertEqual(json.load(response)['removed']['runs'], 1)
                self.assertFalse(run_path.exists())
                self.post(browser, url, 'api/shutdown', {}).close()
