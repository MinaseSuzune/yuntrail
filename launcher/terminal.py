"""A real, lazy-started persistent PowerShell session with streamed pipe I/O."""
import base64
import codecs
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading


class PowerShellSession:
    def __init__(self, cwd, emit, lock):
        self.initial_cwd = str(cwd)
        self.cwd = str(cwd)
        self.emit = emit
        self.lock = lock
        self.process = None
        self.busy = False
        self.status = '等待指令'
        self.exit_code = None
        self.command = []
        self.generation = 0
        self.stopping = False
        self.marker = '__LOCAL_PS_' + secrets.token_hex(16) + '__'

    def _script(self):
        # Invoke-Expression runs explicitly entered commands inside this session.
        # No shell or script is launched merely by opening a browser page.
        return r'''
[Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$OutputEncoding = [Console]::OutputEncoding
$ProgressPreference = 'SilentlyContinue'
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $env:LOCAL_RUNNER_CWD
while ($true) {
    $localRunnerLine = [Console]::ReadLine()
    if ($null -eq $localRunnerLine) { break }
    $global:LASTEXITCODE = 0
    try {
        Invoke-Expression $localRunnerLine | Out-Default
        $localRunnerOK = $?
        $localRunnerCode = if (-not $localRunnerOK) { 1 } else { $global:LASTEXITCODE }
    } catch {
        [Console]::WriteLine($_.ToString())
        $localRunnerCode = 1
    }
    $localRunnerState = @{cwd=$PWD.Path; exit_code=$localRunnerCode} | ConvertTo-Json -Compress
    [Console]::WriteLine("`n" + $env:LOCAL_RUNNER_MARKER + $localRunnerState)
}
'''

    def _start(self):
        exe = shutil.which('powershell') or shutil.which('pwsh')
        if not exe:
            raise ValueError('找不到 PowerShell，请检查系统安装')
        env = dict(os.environ, LOCAL_RUNNER_CWD=self.cwd, LOCAL_RUNNER_MARKER=self.marker,
                   PYTHONIOENCODING='utf-8', PYTHONUTF8='1', PYTHONUNBUFFERED='1')
        self.process = subprocess.Popen([exe, '-NoLogo', '-NoProfile', '-Command', self._script()],
                                        cwd=self.cwd, env=env, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.generation += 1
        generation = self.generation
        threading.Thread(target=self._read, args=(self.process, generation), daemon=True).start()

    def submit(self, text):
        if not isinstance(text, str) or not text.strip():
            raise ValueError('请输入 PowerShell 指令')
        if '\n' in text or '\r' in text:
            raise ValueError('每次请输入一条指令，可用分号组合 PowerShell 语句')
        with self.lock:
            if self.stopping and self.process is not None and self.process.poll() is None:
                raise RuntimeError('PowerShell 正在停止，请稍候。')
            if self.busy:
                raise RuntimeError('当前指令尚未结束；输入会发送给正在执行的进程')
            self.stopping = False
            self.busy = True
            self.status = 'PowerShell 执行中'
            self.exit_code = None
            self.command = [text]
            try:
                if self.process is None or self.process.poll() is not None:
                    self._start()
                self.emit('\nPS ' + self.cwd + '> ' + text + '\n')
                self.process.stdin.write((text + '\n').encode('utf-8'))
                self.process.stdin.flush()
            except Exception:
                self.busy = False
                self.status = 'PowerShell 启动失败'
                raise

    def write_input(self, text):
        with self.lock:
            if not self.busy or self.process is None or self.process.poll() is not None:
                raise RuntimeError('当前 PowerShell 没有正在执行的指令')
            self.process.stdin.write((text + '\n').encode('utf-8'))
            self.process.stdin.flush()

    def _read(self, process, generation):
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        pending = ''
        try:
            while True:
                raw = os.read(process.stdout.fileno(), 4096)
                if not raw:
                    break
                pending += decoder.decode(raw)
                # Hold only possible partial control markers; prompts without a
                # newline are delivered immediately, including Python input().
                while pending:
                    at = pending.find(self.marker)
                    if at >= 0:
                        if at:
                            self.emit(pending[:at])
                            pending = pending[at:]
                        end = pending.find('\n')
                        if end < 0:
                            break
                        state = json.loads(pending[len(self.marker):end].strip())
                        pending = pending[end + 1:]
                        with self.lock:
                            if generation != self.generation:
                                continue
                            self.cwd = state['cwd']
                            self.exit_code = state.get('exit_code', 0)
                            self.status = 'PowerShell 指令已结束' if not self.exit_code else 'PowerShell 指令失败'
                            self.busy = False
                            self.emit('[PowerShell] 退出码 ' + str(self.exit_code) + '\n')
                        continue
                    hold = 0
                    for count in range(1, min(len(pending), len(self.marker)) + 1):
                        if self.marker.startswith(pending[-count:]):
                            hold = count
                    safe = pending[:-hold] if hold else pending
                    if safe:
                        self.emit(safe)
                    pending = pending[-hold:] if hold else ''
                    break
            pending += decoder.decode(b'', final=True)
            if pending:
                self.emit(pending)
            code = process.wait()
            with self.lock:
                if generation == self.generation:
                    self.busy = False
                    self.exit_code = code
                    self.status = '已停止' if self.stopping else 'PowerShell 会话已关闭'
                    self.emit('[' + self.status + ']\n')
        except Exception as exc:
            with self.lock:
                if generation == self.generation:
                    self.busy = False
                    self.status = 'PowerShell 输出读取失败'
                    self.emit('[终端错误] ' + str(exc) + '\n')
        finally:
            process.stdout.close()
            process.stdin.close()

    def stop(self):
        with self.lock:
            process = self.process
            if process is None or process.poll() is not None:
                return
            if self.stopping:
                return
            self.stopping = True
            self.status = '停止中'
        try:
            if os.name == 'nt':
                result = subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], stdin=subprocess.DEVNULL, capture_output=True,
                                        creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)
                if result.returncode and process.poll() is None:
                    process.terminate()
            else:
                process.terminate()
            process.wait(timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            with self.lock:
                if self.process is process and process.poll() is None:
                    self.stopping = False
                    self.status = 'PowerShell 停止失败'
            raise
