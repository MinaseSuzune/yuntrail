import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

import test_panel_auth


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'launcher'))
SPEC = importlib.util.spec_from_file_location('yuntrail_launcher_start', ROOT / 'launcher' / 'start.py')
START = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(START)

URL = 'http://127.0.0.1:4312/'
SESSION = {'url': URL, 'owner_id': 'owned-launch', 'using_default_password': True}


class LauncherEntryTest(unittest.TestCase):
    def test_existing_session_uses_clean_local_url_and_private_health_header(self):
        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary)
            (data / 'active.json').write_text(json.dumps({
                'url': URL + '?key=legacy-secret',
                'port': 4312,
                'key': 'local-secret',
                'owner_id': 'owned-launch',
            }), encoding='utf-8')
            response = io.BytesIO(b'{"ok":true,"using_default_password":true}')
            with patch.object(START, 'DATA', data), patch.object(
                    START.LOOPBACK_HTTP, 'open', return_value=response) as urlopen:
                self.assertEqual(START.existing(), SESSION)

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, URL + 'api/health')
        self.assertEqual(request.get_header('X-launcher-key'), 'local-secret')

    def test_new_session_prints_default_password_and_waits_for_shutdown(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            process = Mock()
            process.wait.return_value = 0
            output = io.StringIO()
            with patch.object(START, 'DATA', directory), patch.object(
                    START, 'SERVER_LOG', directory / 'server.log'), patch.object(
                    START, 'existing', side_effect=[None, SESSION]), patch.object(
                    START.secrets, 'token_hex', return_value='owned-launch'), patch.object(
                    START.subprocess, 'Popen', return_value=process) as popen, patch.object(
                    START.webbrowser, 'open', return_value=True) as open_browser, contextlib.redirect_stdout(output):
                self.assertEqual(START.main(), 0)

        self.assertIn('--no-browser', popen.call_args.args[0])
        self.assertIn('--watch-launcher', popen.call_args.args[0])
        self.assertEqual(popen.call_args.kwargs['stdin'], subprocess.PIPE)
        open_browser.assert_called_once_with(URL)
        process.wait.assert_called_once_with()
        process.stdin.close.assert_called_once_with()
        self.assertIn(f'面板地址：{URL}', output.getvalue())
        self.assertIn('默认密码：yuntrill-local', output.getvalue())
        self.assertIn('关闭这个启动终端会停止本地服务', output.getvalue())

    def test_reused_session_does_not_print_default_for_a_changed_password(self):
        output = io.StringIO()
        with patch.object(START, 'existing', return_value={**SESSION, 'using_default_password': False}), patch.object(
                START.subprocess, 'Popen') as popen, patch.object(
                START.webbrowser, 'open', return_value=True) as open_browser, contextlib.redirect_stdout(output):
            self.assertEqual(START.main(), 0)

        popen.assert_not_called()
        open_browser.assert_called_once_with(URL)
        self.assertNotIn('yuntrill-local', output.getvalue())
        self.assertIn('关闭最初启动它的终端', output.getvalue())

    def test_competing_console_does_not_take_over_liveness_pipe(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            process = Mock()
            with patch.object(START, 'DATA', directory), patch.object(
                    START, 'SERVER_LOG', directory / 'server.log'), patch.object(
                    START, 'existing', return_value=SESSION), patch.object(
                    START.secrets, 'token_hex', return_value='competing-launch'), patch.object(
                    START.subprocess, 'Popen', return_value=process):
                self.assertEqual(START.start_server(), (None, SESSION))
        process.stdin.close.assert_called_once_with()

    def test_interrupt_releases_server_liveness_pipe(self):
        process = Mock()
        process.wait.side_effect = KeyboardInterrupt
        with patch.object(START, 'existing', return_value=None), patch.object(
                START, 'start_server', return_value=(process, SESSION)), patch.object(
                START.webbrowser, 'open', return_value=True), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(START.main(), 130)
        process.stdin.close.assert_called_once_with()

    def test_terminating_launcher_stops_detached_server(self):
        with tempfile.TemporaryDirectory(prefix='yt-owner-') as temporary:
            root = Path(temporary)
            test_panel_auth.PanelAuthTest.copy_application(root)
            active_path = root / '.launcher/active.json'
            console_path = root / 'test-console.log'
            runner = ("import sys; sys.path.insert(0, 'launcher'); import start; "
                      "start.webbrowser.open = lambda url: True; sys.exit(start.main())")
            with console_path.open('w', encoding='utf-8') as console:
                process = subprocess.Popen([sys.executable, '-B', '-u', '-c', runner], cwd=root,
                                           stdout=console, stderr=console,
                                           env=dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8'),
                                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            fixture = test_panel_auth.PanelAuthTest()
            browser = fixture.browser()
            try:
                deadline = time.monotonic() + 15
                while (time.monotonic() < deadline and process.poll() is None and
                       '关闭这个启动终端' not in console_path.read_text(encoding='utf-8')):
                    time.sleep(.05)
                console = console_path.read_text(encoding='utf-8')
                self.assertIn('关闭这个启动终端', console, console)
                self.assertIn('默认密码：yuntrill-local', console)
                active = json.loads(active_path.read_text(encoding='utf-8'))
                with browser.open(active['url'], timeout=3) as response:
                    self.assertEqual(response.url, active['url'] + 'login')

                # Kill just the launcher; the detached HTTP process must exit on pipe EOF.
                process.terminate()
                process.wait(timeout=5)
                deadline = time.monotonic() + 8
                while active_path.exists() and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertFalse(active_path.exists())
                with self.assertRaises(URLError):
                    browser.open(active['url'], timeout=2)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)
                if active_path.is_file():
                    with contextlib.suppress(OSError, ValueError):
                        active = json.loads(active_path.read_text(encoding='utf-8'))
                        fixture.login(browser, active['url'], 'yuntrill-local').close()
                        fixture.post(browser, active['url'], 'api/shutdown', {}).close()


if __name__ == '__main__':
    unittest.main()
