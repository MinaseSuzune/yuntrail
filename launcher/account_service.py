"""Account and history operations. No network or file writes on import."""
import configparser
from dataclasses import replace
from datetime import date as Date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import re
import secrets
import sys
import threading
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))
from core.transport_policy import ACCOUNT_READ_ROUTES, InsecureTransportError, require_school_transport

FIELDS = ('token', 'device_id', 'device_name', 'sys_edition', 'sys_version')
DATA_FIELDS = ('duration', 'recordMileage', 'recodeCadence', 'recodePace',
               'recodeDislikes', 'schoolId', 'runStep', 'runTime', 'runMileage')
POINT_FIELDS = ('point', 'runTime', 'runMileage', 'runStep', 'speed', 'isFence',
                'isMock', 'runStatus', 'index')
DATE_FIELDS = ('recordEndTime', 'endTime', 'recordStartTime', 'startTime')
UNKNOWN_DATE = '未知年份-未知月-未知日'
SCHOOL_TIMEZONE = timezone(timedelta(hours=8))
HISTORY_SESSION_TTL = 1800
HISTORY_SESSION_LIMIT = 8
SOURCE_TASK_ID_FIELDS = ('raId', 'taskId', 'task_id', 'runTaskId', 'run_task_id',
                        'runAreaId', 'run_area_id', 'sourceTaskId', 'source_task_id')
SOURCE_TASK_NAME_FIELDS = ('raName', 'raRunAreaName', 'runAreaName', 'areaName',
                           'taskName', 'task_name', 'runTaskName', 'run_task_name',
                           'raRunArea', 'runArea', 'run_area', 'sourceTaskName',
                           'source_task_name')


def _number(value):
    """Convert a finite numeric value without accepting booleans or containers."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not number.is_finite():
        return None
    return int(number) if number == number.to_integral_value() else float(number)


def _source_text(row, fields, *, allow_number=False):
    """Read a source label only from a known upstream field."""
    for field in fields:
        value = row.get(field)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, str):
            text = value.strip()
        elif allow_number and isinstance(value, int):
            text = str(value)
        else:
            continue
        if not text or len(text) > 128 or any(ord(char) < 32 for char in text):
            continue
        return text
    return None


def _source_task(row):
    """Return explicit task provenance without inferring it from labels."""
    return (_source_text(row, SOURCE_TASK_ID_FIELDS, allow_number=True),
            _source_text(row, SOURCE_TASK_NAME_FIELDS))


def duration_seconds(value):
    """Parse an API duration as seconds; numeric values already mean seconds."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        if ':' in value:
            parts = value.split(':')
            if len(parts) not in (2, 3) or any(not re.fullmatch(r'\d+(?:\.\d+)?', part) for part in parts):
                return None
            numbers = [Decimal(part) for part in parts]
            if len(numbers) == 2:
                minutes, seconds = numbers
                if seconds >= 60:
                    return None
                total = minutes * 60 + seconds
            else:
                hours, minutes, seconds = numbers
                if minutes >= 60 or seconds >= 60:
                    return None
                total = hours * 3600 + minutes * 60 + seconds
            return int(total) if total == total.to_integral_value() else float(total)
    seconds = _number(value)
    return seconds if seconds is not None and seconds >= 0 else None


def _epoch_date(value):
    """Read Unix seconds or milliseconds in the school's calendar timezone."""
    number = _number(value)
    if number is None:
        return None
    magnitude = abs(float(number))
    if magnitude >= 100_000_000_000:
        seconds = float(number) / 1000.0
    elif magnitude >= 100_000_000:
        seconds = float(number)
    else:
        return None
    try:
        return datetime.fromtimestamp(seconds, tz=SCHOOL_TIMEZONE).date()
    except (OverflowError, OSError, ValueError):
        return None


def _calendar_date(value):
    if value.tzinfo is not None:
        return value.astimezone(SCHOOL_TIMEZONE).date()
    return value.date()


def _date_value(value, allow_epoch=False):
    """Return a complete date or an explicit (optional month, day) fragment."""
    if isinstance(value, datetime):
        return ('full', _calendar_date(value))
    if isinstance(value, Date):
        return ('full', value)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        if allow_epoch:
            epoch = _epoch_date(value)
            if epoch:
                return ('full', epoch)
        numeric = str(value).strip()
        if re.fullmatch(r'\d{8}', numeric):
            try:
                return ('full', datetime.strptime(numeric, '%Y%m%d').date())
            except ValueError:
                return None
        return None

    text = str(value).strip()
    if not text:
        return None
    if allow_epoch and re.fullmatch(r'[+-]?\d+(?:\.\d+)?', text):
        epoch = _epoch_date(text)
        if epoch:
            return ('full', epoch)
    # ISO-8601 dates and timestamps retain their represented calendar date.
    iso = text[:-1] + '+00:00' if text.endswith(('Z', 'z')) else text
    try:
        parsed = datetime.fromisoformat(iso)
        return ('full', _calendar_date(parsed))
    except ValueError:
        try:
            return ('full', Date.fromisoformat(text))
        except ValueError:
            pass
    # Some list endpoints provide a date without its year, e.g. "25日 12:04".
    match = re.fullmatch(r'(\d{1,2})\s*月\s*(\d{1,2})\s*日(?:\s+.*)?', text)
    if match:
        month, day = map(int, match.groups())
        return ('partial', month, day) if _valid_month_day(month, day) else None
    match = re.fullmatch(r'(\d{1,2})\s*[-/.]\s*(\d{1,2})(?:\s*日)?(?:\s+.*)?', text)
    if match:
        month, day = map(int, match.groups())
        return ('partial', month, day) if _valid_month_day(month, day) else None
    match = re.fullmatch(r'(\d{1,2})\s*日(?:\s+.*)?', text)
    if match:
        day = int(match.group(1))
        return ('partial', None, day) if 1 <= day <= 31 else None
    return None


def _valid_month_day(month, day):
    try:
        Date(2000, month, day)
        return True
    except (TypeError, ValueError):
        return False


def _year(value):
    text = str(value).strip() if value is not None else ''
    if re.fullmatch(r'\d{4}', text):
        number = int(text)
        return number if 1 <= number <= 9999 else None
    return None


def _month(value):
    text = str(value).strip() if value is not None else ''
    if re.fullmatch(r'\d{1,2}', text):
        number = int(text)
        return number if 1 <= number <= 12 else None
    return None


def _month_parts(source):
    if not isinstance(source, dict):
        return None, None
    year = None
    month = None
    for key in ('runYearMonth', 'recordYearMonth', 'yearMonth'):
        value = str(source.get(key) or '').strip()
        match = re.fullmatch(r'(\d{4})[-/]?(\d{1,2})', value)
        if match:
            candidate_year, candidate_month = int(match.group(1)), int(match.group(2))
            if 1 <= candidate_year <= 9999 and 1 <= candidate_month <= 12:
                year, month = candidate_year, candidate_month
                break
    if year is None:
        for key in ('year', 'runYear', 'recordYear'):
            year = _year(source.get(key))
            if year is not None:
                break
    if month is None:
        for key in ('month', 'runMonth', 'recordMonth'):
            value = source.get(key)
            match = re.fullmatch(r'\s*(\d{4})[-/](\d{1,2})\s*', str(value or ''))
            if match:
                candidate_year, candidate_month = int(match.group(1)), int(match.group(2))
                if year is None:
                    year = candidate_year
                month = candidate_month if 1 <= candidate_month <= 12 else None
            else:
                month = _month(value)
            if month is not None:
                break
    return year, month


def _term_year(term, month):
    """Use only a single explicit term year or a date range that selects one year."""
    if isinstance(term, str):
        text_values = [term]
    elif isinstance(term, dict):
        direct_years = {_year(term.get(key)) for key in ('year', 'runYear', 'recordYear')}
        direct_years.discard(None)
        if len(direct_years) == 1:
            return direct_years.pop()
        text_values = [str(term.get(key) or '') for key in
                       ('key', 'label', 'period', 'sjd', 'name', 'startDate', 'endDate',
                        'startTime', 'endTime', 'beginTime', 'finishTime')]
    else:
        return None
    years = {int(value) for text in text_values for value in re.findall(r'(?<!\d)(\d{4})(?!\d)', text)}
    if len(years) == 1:
        return years.pop()
    if month is None or not isinstance(term, dict):
        return None

    # Date ranges explicitly supplied by the school can resolve the year of a month.
    dates = []
    for text in text_values:
        for match in re.finditer(r'(?<!\d)(\d{4}-\d{1,2}-\d{1,2})(?!\d)', text):
            try:
                dates.append(Date.fromisoformat(match.group(1)))
            except ValueError:
                pass
    candidate_years = set()
    for start, end in zip(dates, dates[1:]):
        if start > end or end.year - start.year > 10:
            continue
        for year in range(start.year, end.year + 1):
            month_start = Date(year, month, 1)
            if month == 12:
                next_month = Date(year + 1, 1, 1) if year < 9999 else Date.max
            else:
                next_month = Date(year, month + 1, 1)
            month_end = next_month - timedelta(days=1)
            if month_end >= start and month_start <= end:
                candidate_years.add(year)
    return next(iter(candidate_years)) if len(candidate_years) == 1 else None


def _normalized_date(row, month=None, term=None):
    values = [(key, _date_value(row.get(key), allow_epoch=True)) for key in DATE_FIELDS]
    for _, parsed in values:
        if parsed and parsed[0] == 'full':
            return parsed[1].isoformat()
    partial = next((parsed for _, parsed in values if parsed and parsed[0] == 'partial'), None)
    if not partial:
        return UNKNOWN_DATE
    _, parsed_month, day = partial
    row_year, row_month = _month_parts(row)
    group_year, group_month = _month_parts(month)
    final_month = parsed_month or row_month or group_month
    final_year = row_year or group_year or _term_year(term, final_month)
    year_text = f'{final_year:04d}' if final_year is not None else '未知年份'
    month_text = f'{final_month:02d}' if final_month is not None else '未知月'
    return f'{year_text}-{month_text}-{day:02d}'


def _derived_duration(row):
    def full_datetime(value):
        if isinstance(value, datetime):
            return value
        if not isinstance(value, str):
            return None
        text = value.strip()
        if not text:
            return None
        if text.endswith(('Z', 'z')):
            text = text[:-1] + '+00:00'
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None

    for start_key, end_key in (('recordStartTime', 'recordEndTime'), ('startTime', 'endTime')):
        start, end = full_datetime(row.get(start_key)), full_datetime(row.get(end_key))
        if not start or not end or bool(start.tzinfo) != bool(end.tzinfo):
            continue
        try:
            seconds = (end - start).total_seconds()
        except (TypeError, ValueError):
            continue
        if math.isfinite(seconds) and seconds > 0:
            return int(seconds) if seconds.is_integer() else seconds

    points = row.get('pointsList')
    if isinstance(points, list) and len(points) >= 2:
        first = duration_seconds(points[0].get('runTime')) if isinstance(points[0], dict) else None
        last = duration_seconds(points[-1].get('runTime')) if isinstance(points[-1], dict) else None
        if first is not None and last is not None and last > first:
            return last - first
    return None


def _record_duration(row):
    for key in ('duration', 'recordDuration', 'runTime'):
        value = duration_seconds(row.get(key))
        # A zero duration is an API placeholder for a record; try its timestamps or points.
        if value is not None and value > 0:
            return value
    return _derived_duration(row)


def normalize_record(row, month=None, term=None):
    """Return the small, sanitized summary used by the history list UI."""
    if not isinstance(row, dict):
        raise TypeError('history record must be a mapping')
    source_task_id, source_task_name = _source_task(row)
    return {
        'date': _normalized_date(row, month=month, term=term),
        'distance_km': _number(row.get('recordMileage')),
        'duration': _record_duration(row),
        'pace': _number(row.get('recodePace')),
        'source_task_id': source_task_id,
        'source_task_name': source_task_name,
    }


def config(text):
    conf = configparser.ConfigParser(interpolation=None)
    conf.read_string(text)
    return conf



# Account requests must use the same interpreter as execution/photo tools.
# Configuration and passwords travel only over stdin, never command arguments.
_interpreter_provider = None


class SelectedEnvironmentError(ValueError):
    pass


class RemoteDecodeError(ValueError):
    pass


class RemoteBusinessError(ValueError):
    def __init__(self, code=None):
        self.code = code
        super().__init__('Business request rejected')


class RemoteHttpError(ValueError):
    def __init__(self, status=None):
        self.status = status
        super().__init__('HTTP request failed')


def _safe_numeric_code(value):
    text = str(value) if not isinstance(value, bool) and value is not None else ''
    return int(text) if re.fullmatch(r'\d{1,6}', text) else None


def configure_interpreter(provider):
    global _interpreter_provider
    _interpreter_provider = provider


def _selected_interpreter():
    if _interpreter_provider is None:
        return None
    selected = Path(_interpreter_provider()).resolve()
    current = Path(sys.executable).resolve()
    if current.name.lower() == 'pythonw.exe':
        current = current.with_name('python.exe')
    return selected if selected != current else None


def _environment_message():
    try:
        return json.loads((Path(__file__).parent/'copy.json').read_text(encoding='utf-8'))['ui']['error_environment']
    except (OSError, ValueError, KeyError):
        return 'Python environment unavailable.'


def _selected_call(interpreter, payload):
    import os
    import subprocess
    try:
        result = subprocess.run(
            [str(interpreter), '-B', str(Path(__file__).resolve()), '--selected-runtime'],
            input=json.dumps(payload, ensure_ascii=False), capture_output=True,
            encoding='utf-8', errors='replace', timeout=60,
            env=dict(os.environ, PYTHONUTF8='1', PYTHONIOENCODING='utf-8'),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            raise SelectedEnvironmentError(_environment_message())
        reply = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise SelectedEnvironmentError(_environment_message()) from None
    if reply.get('ok'):
        return reply['result']
    kind = reply.get('kind', '')
    if kind in ('ImportError', 'ModuleNotFoundError', 'SelectedEnvironmentError'):
        raise SelectedEnvironmentError(_environment_message())
    if kind == 'InsecureTransportError':
        raise InsecureTransportError()
    if kind == 'HttpStatusException':
        raise RemoteHttpError(_safe_numeric_code(reply.get('status')))
    if 'Decode' in kind:
        raise RemoteDecodeError('Decode failed')
    if 'Business' in kind:
        raise RemoteBusinessError(_safe_numeric_code(reply.get('code')))
    if payload.get('operation') == 'login':
        raise ValueError('这次登录没有完成，请检查账号、密码和网络后再试。')
    raise ConnectionError('Selected-runtime request failed')


class _SelectedPythonClient:
    def __init__(self, interpreter, text):
        self.interpreter = interpreter
        self.text = text

    def post_json(self, route, body='', **options):
        if route not in ACCOUNT_READ_ROUTES or set(options)-{'raise_on_business_code'}:
            raise ValueError('Unsupported account operation')
        interpreter = _selected_interpreter() or self.interpreter
        return _selected_call(interpreter, {'operation':'post_json', 'text':self.text,
                                           'route':route, 'body':body, 'options':options})


def _selected_runtime_main():
    import contextlib
    import io
    reply = None
    payload = None
    try:
        payload = json.load(sys.stdin)
        # Protocol debug output must not pollute JSON or persist credentials.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            if payload.get('operation') == 'post_json':
                route, options = payload['route'], payload.get('options', {})
                if route not in ACCOUNT_READ_ROUTES or set(options)-{'raise_on_business_code'}:
                    raise ValueError('Unsupported account operation')
                result = client_for(payload['text']).post_json(route, payload.get('body', ''), **options)
            elif payload.get('operation') == 'login':
                result = password_login(payload['text'], payload['username'], payload['password'])
            else:
                raise ValueError('Unsupported account operation')
        reply = {'ok':True, 'result':result}
    except Exception as exc:
        # Never return exception bodies: upstream errors can echo credentials.
        kind = type(exc).__name__
        reply = {'ok':False, 'kind':kind}
        if kind == 'HttpStatusException':
            reply['status'] = _safe_numeric_code(getattr(exc, 'status', None))
        elif kind == 'BusinessException':
            reply['code'] = _safe_numeric_code(getattr(exc, 'code', None))
    finally:
        if isinstance(payload, dict):
            payload.clear()
    print(json.dumps(reply, ensure_ascii=False))


def client_for(text, transport=None, login=False):
    conf = config(text)
    school_host = conf.get('Yun', 'school_host')
    if transport is None:
        require_school_transport(school_host, allow_http=not login)
    selected = _selected_interpreter() if transport is None else None
    if selected is not None:
        if not login:
            missing = [name for name in FIELDS if not conf.get("User", name, fallback="").strip()]
            if missing:
                raise ValueError("账号资料还差：" + "、".join(missing) + "。请先到「账号与学校」保存后再查询。")
        return _SelectedPythonClient(selected, text)
    try:
        from core.protocol import SportsApiClient, profile_from_conf, school_account_read_transport, school_transport
    except ImportError:
        raise SelectedEnvironmentError(_environment_message()) from None
    if not login:
        missing = [name for name in FIELDS if not conf.get('User', name, fallback='').strip()]
        if missing:
            raise ValueError('账号资料还差：' + '、'.join(missing) + '。请先到「账号与学校」保存后再查询。')
        if transport is None:
            transport = school_account_read_transport(school_host)
    elif transport is None:
        transport = school_transport(school_host, ())
    return SportsApiClient(profile_from_conf(conf), base_url=school_host,
                           transport=transport, timeout=(5, 18))


def fetch_home_run_rows(text, transport=None):
    """Fetch current task rows through an injectable account transport.

    The caller should immediately reduce these transient upstream rows to the
    task fields and checkpoint rules it needs; raw rows are not persisted.
    """
    client = client_for(text, transport=transport)
    reply = response(client, '/run/getHomeRunInfo')
    data = reply.get('data') if isinstance(reply, dict) else None
    rows = data.get('cralist') if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError('服务器没有返回有效的任务列表，请稍后重试。')
    return [row for row in rows if isinstance(row, dict) and row.get('id') is not None]


class AccountRequestError(ValueError):
    """Safe request classification: never carries upstream bodies or credentials."""
    def __init__(self, kind, route, code=None):
        self.kind = kind
        self.route = route if route in ACCOUNT_READ_ROUTES else ''
        self.code = _safe_numeric_code(code)
        key = {'server': 'request_server_error', 'auth': 'request_auth_error',
               'permission': 'request_permission_error', 'rejected': 'request_rejected',
               'network': 'request_network_error', 'decode': 'request_decode_error'}[kind]
        try:
            template = json.loads((Path(__file__).parent / 'copy.json').read_text(encoding='utf-8'))['ui'][key]
        except (OSError, ValueError, KeyError):
            template = 'Request failed ({code}).'
        super().__init__(template.replace('{code}', str(self.code) if self.code is not None else 'unknown'))


def _request_error(route, code):
    value = str(code)
    kind = ('auth' if value == '401' else 'permission' if value == '403' else
            'server' if re.fullmatch(r'5\d{2}', value) else 'rejected')
    return AccountRequestError(kind, route, code)


def response(client, route, body=''):
    """Expose only safe error kinds/codes; do not infer an expired Token from a 500."""
    try:
        result = client.post_json(route, json.dumps(body, ensure_ascii=False) if body != '' else '')
    except (SelectedEnvironmentError, InsecureTransportError):
        raise
    except Exception as exc:
        name = type(exc).__name__
        if 'Decode' in name:
            raise AccountRequestError('decode', route) from None
        if 'Business' in name:
            raise _request_error(route, getattr(exc, 'code', None)) from None
        status = getattr(exc, 'status', None)
        if status is not None and status != -1:
            raise _request_error(route, status) from None
        raise AccountRequestError('network', route) from None
    if not isinstance(result, dict):
        raise AccountRequestError('decode', route)
    if str(result.get('code')) != '200':
        raise _request_error(route, result.get('code'))
    return result

def route_template(result):
    data = result.get('data')
    if not isinstance(data, dict):
        raise ValueError('这条记录没有轨迹详情。')
    points, manage = data.get('pointsList'), data.get('manageList', [])
    if not isinstance(points, list) or len(points) < 2 or not isinstance(manage, list):
        raise ValueError('这条记录没有可导入的轨迹点。')
    clean = {key: data[key] for key in DATA_FIELDS if key in data}
    clean_points = [{key: p[key] for key in POINT_FIELDS if key in p}
                    for p in points if isinstance(p, dict)]
    if len(clean_points) < 2:
        raise ValueError('这条记录没有可导入的轨迹点。')
    details = normalize_record(data)
    if details['duration'] is None:
        clean.pop('duration', None)
    else:
        clean['duration'] = details['duration']
    if not _number(clean.get('recodePace')) and details['duration'] and details['distance_km']:
        clean['recodePace'] = details['duration'] / 60 / details['distance_km']
    clean['pointsList'] = clean_points
    clean['manageList'] = [{key: p[key] for key in ('point', 'marked', 'index') if key in p}
                           for p in manage if isinstance(p, dict)]
    return {'msg': 'route', 'code': 200, 'data': clean}


class HistorySessionExpired(ValueError):
    pass


class HistoryService:
    """Bounded ephemeral account sessions, each bound to its saved configuration."""
    def __init__(self, transport=None, clock=time.monotonic):
        self.transport = transport
        self.clock = clock
        self.lock = threading.RLock()
        self.session = None
        self.sessions = {}

    @staticmethod
    def fingerprint(text):
        conf = config(text)
        body = {name: dict(conf[name]) for name in ('Yun', 'User')}
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    def invalidate(self):
        with self.lock:
            self.sessions.clear()
            self.session = None

    def _prune_sessions(self, now):
        expired = [session_id for session_id, session in self.sessions.items()
                   if now - session['created'] >= HISTORY_SESSION_TTL]
        for session_id in expired:
            self.sessions.pop(session_id, None)
        if self.session is not None and self.session['id'] in expired:
            self.session = None

    def _session(self, text, session_id):
        now = self.clock()
        self._prune_sessions(now)
        s = self.sessions.get(session_id) if isinstance(session_id, str) and session_id else None
        if s is None:
            raise HistorySessionExpired('本次查询已过期，请重新点击「读取历史记录」。')
        if s['fingerprint'] != self.fingerprint(text):
            self.sessions.pop(session_id, None)
            if self.session is s:
                self.session = None
            raise ValueError('账号资料已经改变，请重新查询历史路线。')
        return s

    def terms(self, text):
        with self.lock:
            now = self.clock()
            self._prune_sessions(now)
            client = client_for(text, self.transport)
            rows = response(client, '/run/listXnYearXqByStudentId').get('data')
            if rows is None:
                rows = []
            if not isinstance(rows, list):
                raise ValueError('学期列表格式不正确，请稍后再试。')
            terms = {}
            for row in rows:
                if isinstance(row, dict) and row.get('value'):
                    terms[secrets.token_hex(8)] = row
            while len(self.sessions) >= HISTORY_SESSION_LIMIT:
                oldest_id = next(iter(self.sessions))
                oldest = self.sessions.pop(oldest_id)
                if self.session is oldest:
                    self.session = None
            session = {'id': secrets.token_hex(16), 'fingerprint': self.fingerprint(text),
                       'created': now, 'client': client, 'terms': terms, 'records': {},
                       'details': {}, 'raw_details': {}, 'areas': {}}
            self.sessions[session['id']] = session
            self.session = session
            return {'session_id': session['id'],
                    'terms': [{'key': key, 'label': str(row.get('key') or '未命名学期'),
                               'period': str(row.get('sjd') or ''),
                               'identity': hashlib.sha256(json.dumps(
                                   row['value'], ensure_ascii=False, sort_keys=True,
                                   separators=(',', ':')).encode('utf-8')).hexdigest()[:24]}
                              for key, row in terms.items()]}

    def records(self, text, session_id, term_key):
        with self.lock:
            s = self._session(text, session_id)
            if not isinstance(term_key, str) or not term_key or term_key not in s['terms']:
                raise ValueError('请从本次查询到的学期中选择。')
            term = s['terms'][term_key]
            table = term['value']
            data = response(s['client'], '/run/crsReocordInfoList', {'tableName': table}).get('data')
            if data is None:
                data = {}
            if not isinstance(data, dict):
                raise ValueError('历史记录格式不正确，请稍后再试。')
            months = data.get('rank')
            if months is None:
                months = []
            if not isinstance(months, list):
                raise ValueError('历史记录格式不正确，请稍后再试。')
            result = []
            refreshed_records = {}
            for month in months:
                if not isinstance(month, dict):
                    raise ValueError('历史记录格式不正确，请稍后再试。')
                rows = month.get('rankList')
                if rows is None:
                    rows = []
                if not isinstance(rows, list):
                    raise ValueError('历史记录格式不正确，请稍后再试。')
                for row in rows:
                    if not isinstance(row, dict) or row.get('id') is None:
                        continue
                    key = secrets.token_hex(12)
                    summary = normalize_record(row, month=month, term=term)
                    refreshed_records[key] = {'id': row['id'], 'table': table, 'row': row,
                                              'summary': summary}
                    result.append({'key': key, **summary})
            obsolete = [key for key, record in s['records'].items() if record['table'] == table]
            for bucket in ('records', 'details', 'raw_details', 'areas'):
                for key in obsolete:
                    s[bucket].pop(key, None)
            s['records'].update(refreshed_records)
            result.sort(key=lambda row: (
                bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}', row['date'])), row['date']), reverse=True)
            return {'records': result}

    @staticmethod
    def _record_for(s, record_key):
        if not isinstance(record_key, str) or not record_key or record_key not in s['records']:
            raise ValueError('请从本次查询到的记录中选择路线。')
        return s['records'][record_key]

    @staticmethod
    def _detail_reply(s, record_key):
        # The decoded upstream payload stays in this expiring, account-bound session.
        raw_details = s.setdefault('raw_details', {})
        if record_key not in raw_details:
            rec = s['records'][record_key]
            raw_details[record_key] = response(
                s['client'], '/run/crsReocordInfo', {'id': rec['id'], 'tableName': rec['table']})
        return raw_details[record_key]

    def _enrich_record_summary(self, s, record_key):
        reply = self._detail_reply(s, record_key)
        source = reply.get('data') if isinstance(reply, dict) else None
        if not isinstance(source, dict):
            raise ValueError('这条记录没有轨迹详情。')
        rec = s['records'][record_key]
        detail_summary = normalize_record(source)
        for field in ('duration', 'distance_km', 'pace', 'source_task_id', 'source_task_name'):
            if detail_summary[field] is not None:
                rec['summary'][field] = detail_summary[field]
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', detail_summary['date']):
            rec['summary']['date'] = detail_summary['date']
        s['areas'][record_key] = {'source_task_id': detail_summary['source_task_id'],
                                  'source_task_name': detail_summary['source_task_name']}
        return rec['summary']

    def detail(self, text, session_id, record_key):
        with self.lock:
            s = self._session(text, session_id)
            self._record_for(s, record_key)
            reply = self._detail_reply(s, record_key)
            self._enrich_record_summary(s, record_key)
            if record_key not in s['details']:
                s['details'][record_key] = route_template(reply)
            # Callers cannot mutate our cached result.
            return json.loads(json.dumps(s['details'][record_key], ensure_ascii=False))

    def record_summary(self, text, session_id, record_key):
        with self.lock:
            s = self._session(text, session_id)
            self._record_for(s, record_key)
            return dict(self._enrich_record_summary(s, record_key))

    def source_task_id(self, text, session_id, record_key):
        """Return an exact list/detail task ID; names never imply an identifier."""
        with self.lock:
            s = self._session(text, session_id)
            rec = self._record_for(s, record_key)
            value = rec.get('summary', {}).get('source_task_id')
            if value:
                return value
            # Keep compatibility with sessions populated before the summary has
            # been normalized, and avoid a detail request when the list has it.
            value, _ = _source_task(rec.get('row', {}))
            if value:
                return value
            detail = s.get('areas', {}).get(record_key, {})
            value = detail.get('source_task_id')
            if value:
                return value
            self._enrich_record_summary(s, record_key)
            return s['records'][record_key]['summary'].get('source_task_id')


def password_login(text, username, password, transport=None):
    if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
        raise ValueError('先填好账号和密码，再点登录。')
    if len(username) > 256 or len(password) > 1024:
        raise ValueError('账号或密码长度不正确。')
    selected = _selected_interpreter() if transport is None else None
    if selected is not None:
        return _selected_call(selected, {"operation":"login", "text":text, "username":username, "password":password})
    conf = config(text)
    client = client_for(text, transport, login=True)
    edition = conf.get('User', 'sys_edition', fallback='').strip() or '14'
    device = conf.get('User', 'device_id', fallback='').strip() or str(secrets.randbelow(9 * 10**15) + 10**15)
    name = conf.get('User', 'device_name', fallback='').strip() or 'Android'
    system = conf.get('User', 'sys_version', fallback='').strip() or edition
    client.profile = replace(client.profile, token='', device_id=device, device_name=name, sys_version=system)
    route = conf.get('Yun', 'school_login_url', fallback='appLogin')
    if not route or any(c in route for c in '/\\?#'):
        raise ValueError('学校登录接口配置不正确，请检查高级设置。')
    body = {'password': password, 'schoolId': conf.get('Yun', 'school_id'), 'userName': username.strip(), 'type': '1'}
    try:
        result = client.post_json('/login/' + route, json.dumps(body, ensure_ascii=False), fixed_envelope=True)
    except InsecureTransportError:
        raise
    except Exception:
        raise ValueError('这次登录没有完成，请检查账号、密码和网络后再试。') from None
    data = result.get('data') if isinstance(result, dict) else None
    if not isinstance(result, dict) or str(result.get('code')) != '200' or not isinstance(data, dict) or not data.get('token'):
        raise ValueError('登录未成功，请核对账号和密码。')
    return {'token': str(data['token']), 'device_id': device, 'device_name': name,
            'sys_edition': edition, 'sys_version': system}


if __name__ == "__main__" and sys.argv[1:] == ["--selected-runtime"]:
    _selected_runtime_main()
