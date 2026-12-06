"""Local workbench credentials and in-memory browser sessions."""
import hashlib
import json
import secrets
import threading
import time


DEFAULT_PANEL_PASSWORD = 'yuntrill-local'
_PASSWORD_ITERATIONS = 600_000
_MAX_SESSIONS = 32


class LoginLimited(ValueError):
    pass


class SessionExpired(ValueError):
    pass


def _digest(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, _PASSWORD_ITERATIONS)


def _valid_password(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        return False
    try:
        value.encode('utf-8')
    except UnicodeError:
        return False
    return True


class PanelAuth:
    def __init__(self, path, atomic_write):
        self.path = path
        self.atomic_write = atomic_write
        self.lock = threading.Lock()
        self.sessions = {}
        self.failed_logins = 0
        self.retry_at = 0
        try:
            saved = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            self.salt = secrets.token_bytes(16)
            self.digest = _digest(DEFAULT_PANEL_PASSWORD, self.salt)
            self.using_default_password = True
        except (OSError, ValueError):
            raise ValueError('无法读取本地工作台密码文件，请检查 .launcher/panel_password.json。') from None
        else:
            try:
                self.salt = bytes.fromhex(saved['salt'])
                self.digest = bytes.fromhex(saved['digest'])
                if saved['version'] != 1 or len(self.salt) != 16 or len(self.digest) != 32:
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise ValueError('本地工作台密码文件格式不正确，请检查 .launcher/panel_password.json。') from None
            self.using_default_password = self._matches(DEFAULT_PANEL_PASSWORD)

    def _matches(self, candidate):
        return _valid_password(candidate) and secrets.compare_digest(_digest(candidate, self.salt), self.digest)

    def login(self, password):
        with self.lock:
            if time.monotonic() < self.retry_at:
                raise LoginLimited('尝试次数过多，请稍等几秒再试。')
            if not self._matches(password):
                self.failed_logins += 1
                if self.failed_logins >= 5:
                    self.retry_at = time.monotonic() + 5
                    self.failed_logins = 0
                return ''
            self.failed_logins = 0
            session = secrets.token_urlsafe(32)
            if len(self.sessions) >= _MAX_SESSIONS:
                self.sessions.pop(next(iter(self.sessions)))
            self.sessions[session] = False
            return session

    def authenticated(self, session):
        with self.lock:
            return session in self.sessions

    def logout(self, session):
        with self.lock:
            self.sessions.pop(session, None)

    def change_password(self, session, current, new):
        if not _valid_password(new):
            raise ValueError('新密码不能为空，且最多 128 个字符。')
        with self.lock:
            if session not in self.sessions:
                raise SessionExpired('工作台登录已过期，请重新登录。')
            if not self._matches(current):
                raise ValueError('当前工作台密码不正确。')
            salt = secrets.token_bytes(16)
            digest = _digest(new, salt)
            self.atomic_write(self.path, json.dumps({'version': 1, 'salt': salt.hex(), 'digest': digest.hex()}))
            self.salt, self.digest = salt, digest
            self.using_default_password = new == DEFAULT_PANEL_PASSWORD
            self.sessions.clear()
            self.failed_logins = self.retry_at = 0

    def enable_terminal(self, session):
        with self.lock:
            if session not in self.sessions:
                raise SessionExpired('工作台登录已过期，请重新登录。')
            self.sessions[session] = True

    def terminal_enabled(self, session):
        with self.lock:
            return self.sessions.get(session, False)
