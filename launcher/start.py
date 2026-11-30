"""Double-click bootstrap; reuse an existing local launcher session."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / '.launcher'


def words(key):
    return json.loads((ROOT / 'launcher/copy.json').read_text(encoding='utf-8'))['boot'][key]


def existing():
    try:
        active = json.loads((DATA / 'active.json').read_text(encoding='utf-8'))
        url = 'http://127.0.0.1:' + str(int(active['port']))
        request = urllib.request.Request(url + '/api/health', headers={'X-Launcher-Key': active['key']})
        with urllib.request.urlopen(request, timeout=1) as response:
            result = json.load(response)
        if result.get('ok') is True:
            return active['url']
    except Exception:
        pass
    return None


def main():
    url = existing()
    if url:
        webbrowser.open(url)
        return
    DATA.mkdir(exist_ok=True)
    interpreter = Path(sys.executable)
    windowless = interpreter.with_name('pythonw.exe')
    exe = str(windowless if windowless.exists() else interpreter)
    with (DATA / 'server.log').open('a', encoding='utf-8') as log:
        process = subprocess.Popen([exe, str(ROOT / 'launcher/server.py')], cwd=ROOT,
                                   stdout=log, stderr=log,
                                   env=dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1'),
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    for _ in range(80):
        if existing():
            return
        if process.poll() not in (None, 0):
            break
        time.sleep(0.15)
    message = words('start_failed') + '\n' + str(DATA / 'server.log')
    if os.name == 'nt':
        ctypes.windll.user32.MessageBoxW(None, message, words('startup_title'), 16)
    else:
        print(message)


if __name__ == '__main__':
    main()
