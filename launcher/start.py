"""Start the local panel and supervise it for the lifetime of this console."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
import urllib.request
import webbrowser

from panel_auth import DEFAULT_PANEL_PASSWORD

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / '.launcher'
SERVER_LOG = DATA / 'server.log'
STARTUP_TIMEOUT = 12
LOOPBACK_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def existing():
    try:
        active = json.loads((DATA / 'active.json').read_text(encoding='utf-8'))
        if not isinstance(active, dict):
            return None
        port_value = active['port']
        if isinstance(port_value, bool):
            return None
        port = int(port_value)
        key = active['key']
        if not 1 <= port <= 65535 or not isinstance(key, str) or not key:
            return None

        url = f'http://127.0.0.1:{port}/'
        request = urllib.request.Request(
            url + 'api/health', headers={'X-Launcher-Key': key})
        with LOOPBACK_HTTP.open(request, timeout=1) as response:
            result = json.load(response)
        if isinstance(result, dict) and result.get('ok') is True:
            return {'url': url, 'owner_id': active.get('owner_id'),
                    'using_default_password': result.get('using_default_password') is True}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def start_server():
    DATA.mkdir(exist_ok=True)
    interpreter = Path(sys.executable)
    windowless = interpreter.with_name('pythonw.exe')
    executable = str(windowless if windowless.exists() else interpreter)
    owner_id = secrets.token_hex(16)
    with SERVER_LOG.open('a', encoding='utf-8') as log:
        process = subprocess.Popen(
            [executable, '-B', '-u', str(ROOT / 'launcher/server.py'), '--no-browser', '--watch-launcher'],
            cwd=ROOT, stdin=subprocess.PIPE, stdout=log, stderr=log,
            env=dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1', YUNTRAIL_LAUNCH_ID=owner_id),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )

    # Only the console that started this process owns the liveness pipe.
    owned = False
    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            session = existing()
            if session:
                owned = session['owner_id'] == owner_id
                return (process if owned else None), session
            code = process.poll()
            if code is not None:
                raise RuntimeError(f'本地服务提前退出（退出码 {code}），请查看启动日志。')
            time.sleep(0.15)
        raise RuntimeError('本地服务没有在预期时间内启动。')
    finally:
        if not owned:
            process.stdin.close()


def main():
    process = None
    session = existing()
    if not session:
        try:
            process, session = start_server()
        except (OSError, RuntimeError) as exc:
            print(f'启动失败：{exc}')
            print(f'详细日志：{SERVER_LOG}')
            return 1

    url = session['url']
    try:
        print('YunTrail 工作台已启动。' if process is not None else 'YunTrail 工作台已在运行。')
        print(f'面板地址：{url}')
        if session['using_default_password']:
            print(f'默认密码：{DEFAULT_PANEL_PASSWORD}（登录后可在「运行环境」修改）')
        else:
            print('请使用当前的工作台密码登录。')
        try:
            opened = webbrowser.open(url)
        except Exception:
            opened = False
        if not opened:
            print('默认浏览器未能自动打开，请复制上方地址访问。')

        if process is None:
            print('已打开现有工作台；关闭最初启动它的终端才能结束服务。')
            return 0
        print('关闭这个启动终端会停止本地服务和正在运行的任务。')
        code = process.wait()
        if code == 0:
            print('本地服务已退出。')
        else:
            print(f'本地服务已退出（退出码 {code}）。日志：{SERVER_LOG}')
        return code
    except KeyboardInterrupt:
        if process is not None:
            print('正在停止本地服务。')
        return 130
    finally:
        if process is not None:
            process.stdin.close()


if __name__ == '__main__':
    raise SystemExit(main())
