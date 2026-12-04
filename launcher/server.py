"""Local-only launcher and workbench API server."""
import base64
from collections import Counter, deque
import configparser
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import mimetypes
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse
import webbrowser
import math
from terminal import PowerShellSession
from environment_service import EnvironmentService, default_interpreter
import re
from account_service import AccountRequestError, HistoryService, password_login, route_template, client_for, response, configure_interpreter, fetch_home_run_rows
from route_collections import RouteCollections, RouteManifestError

APP = Path(__file__).resolve().parent
ROOT = APP.parent
PROJECT = ROOT / 'core'
sys.path.insert(0, str(ROOT))
from route_plan import RoutePlanner
from core.checkpoint import fetch_task as fetch_checkpoint_task, validate_route as validate_checkpoint_route, normalize_task as normalize_checkpoint_task
from core.route_validation import DRY_ROUTE_REJECTED, DRY_ROUTE_UNCHECKED, validate_route_data
from core.transport_policy import InsecureTransportError, require_school_transport
DATA = ROOT / '.launcher'
CONFIG = PROJECT / 'config.ini'
KEY = secrets.token_urlsafe(32)
LOCK = threading.RLock()
PROC = None
EVENTS = deque(maxlen=5000)
SEQ = 0
STATUS = '就绪'
EXIT_CODE = None
WAITING = False
COMMAND = []
MANAGED_PROCESS_COMMAND = []
STOP_REQUESTED = False
JOB_ACTIVE = False
PREFLIGHT_ACTIVE = False
SHUTTING_DOWN = False
JOB_DRY = False
JOB_STARTED_MONO = None
JOB_PROGRESS = None
JOB_POINT_TIMES = []
PROGRESS_BUFFER = ''
PROGRESS_UPDATED_MONO = None
PROGRESS_FROZEN_AGE = None
SIGNAL_BUFFER = ''
LOG = None
SERVER = None
SETTINGS = None
configure_interpreter(lambda: (SETTINGS or {}).get("interpreter") or default_interpreter())
JOB_START_CURSOR = 0
TERMINAL = None
LAST_KIND = 'idle'
PHOTO_LOCK = threading.Lock()
REMOTE_GATE = threading.Lock()
ACCOUNT_BUSY = False
ENV_INSTALL_ACTIVE = False
HISTORY = HistoryService()
COLLECTIONS = RouteCollections(DATA)
TASK_CACHE = {}
TASK_SUMMARY_VERSION = 2
THEMES = ('paper', 'jirai', 'monokai', 'dracula', 'nord', 'solarized', 'github', 'latte')
ENVIRONMENT = EnvironmentService(ROOT)


def task_library(task_id=None, config_text=None):
    task_id = task_id if task_id is not None else (SETTINGS or {}).get('selected_task_id', '')
    if not task_id:
        return PROJECT / 'route_library' / 'unbound'
    text = config_text
    if text is None:
        try:
            text = CONFIG.read_text(encoding='utf-8-sig')
        except OSError:
            text = ''
    scope = COLLECTIONS.account_scope(text)
    return COLLECTIONS.routes_dir(scope, str(task_id))


def ui_state():
    default = {'theme': 'paper', 'onboarding': {'step': 0, 'dismissed': False, 'started': False}}
    try:
        body = json.loads((DATA / 'ui.json').read_text(encoding='utf-8'))
        if body.get('theme') in THEMES:
            default['theme'] = body['theme']
        intro = body.get('onboarding', {})
        default['onboarding'] = {'step': max(0, min(4, int(intro.get('step', 0)))),
                                 'dismissed': bool(intro.get('dismissed', False)), 'started': bool(intro.get('started', False))}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return default


def save_ui(body):
    with LOCK:
        state = ui_state()
        if 'theme' in body:
            if body['theme'] not in THEMES:
                raise ValueError('这个主题不存在。')
            state['theme'] = body['theme']
        if 'onboarding' in body:
            intro = body['onboarding']
            if not isinstance(intro, dict):
                raise ValueError('新手引导设置格式不正确。')
            state['onboarding'] = {'step': max(0, min(4, int(intro.get('step', 0)))),
                                   'dismissed': bool(intro.get('dismissed', False)), 'started': bool(intro.get('started', True))}
        DATA.mkdir(exist_ok=True)
        atomic_write(DATA / 'ui.json', json.dumps(state, ensure_ascii=False))
        return state


def update_progress(text):
    global PROGRESS_BUFFER, PROGRESS_UPDATED_MONO, PROGRESS_FROZEN_AGE
    PROGRESS_BUFFER += text
    lines = PROGRESS_BUFFER.split('\n')
    PROGRESS_BUFFER = lines.pop()[-4096:]
    for line in lines:
        match = re.fullmatch(r'\[进度\] (\d+)/(\d+) 点 \((\d+(?:\.\d+)?)%\) · (\d+(?:\.\d+)?) km · 等待 (\d+(?:\.\d+)?) 秒', line.strip())
        if not match:
            continue
        uploaded, total = int(match[1]), int(match[2])
        percent, mileage = float(match[3]), float(match[4])
        if (total != JOB_PROGRESS['point_count'] or not JOB_PROGRESS['uploaded_points'] < uploaded <= total or
                not 0 <= percent <= 100 or not math.isfinite(mileage)):
            continue
        previous = {key: JOB_PROGRESS[key] for key in ('uploaded_points', 'distance_km', 'route_time_s')}
        JOB_PROGRESS['animation'] = {'from': previous, 'duration_s': max(.25, float(match[5]))}
        PROGRESS_UPDATED_MONO = time.monotonic()
        PROGRESS_FROZEN_AGE = None
        route_time = JOB_POINT_TIMES[uploaded - 1] - JOB_POINT_TIMES[0] if uploaded else 0
        JOB_PROGRESS.update(uploaded_points=uploaded, percent=percent, distance_km=mileage,
                            route_time_s=max(0, min(JOB_PROGRESS['duration_s'], route_time)))


def emit(text):
    global SEQ, WAITING, SIGNAL_BUFFER, LOG
    with LOCK:
        if JOB_ACTIVE and JOB_PROGRESS is not None:
            update_progress(text)
        SEQ += 1
        EVENTS.append({'id': SEQ, 'text': text})
        if JOB_ACTIVE:
            SIGNAL_BUFFER += text
            markers = [('[启动器等待输入]', True), ('[启动器输入已收到]', False)]
            matched = sorted([(SIGNAL_BUFFER.rfind(marker), flag, len(marker))
                              for marker, flag in markers if marker in SIGNAL_BUFFER])
            if matched:
                pos, WAITING, length = matched[-1]
                SIGNAL_BUFFER = SIGNAL_BUFFER[pos + length:]
            SIGNAL_BUFFER = SIGNAL_BUFFER[-40:]
        if LOG:
            try:
                LOG.write(text)
                LOG.flush()
            except OSError:
                failed_log, LOG = LOG, None
                try:
                    failed_log.close()
                except OSError:
                    pass
                emit('[启动器] 无法继续写入日志文件，输出仍会显示在终端。\n')


def running():
    return PREFLIGHT_ACTIVE or JOB_ACTIVE or (TERMINAL is not None and TERMINAL.busy)


def runtime():
    managed = PREFLIGHT_ACTIVE or JOB_ACTIVE
    kind = 'managed' if managed else 'shell' if TERMINAL is not None and TERMINAL.busy else 'idle'
    shell_last = LAST_KIND == 'shell' and TERMINAL is not None and not managed
    elapsed_s = round(max(0.0, time.monotonic() - JOB_STARTED_MONO), 2) if JOB_STARTED_MONO is not None else 0.0
    progress = dict(JOB_PROGRESS) if JOB_PROGRESS is not None and not shell_last else None
    if progress is not None and 'animation' in progress:
        animation = progress['animation']
        age = PROGRESS_FROZEN_AGE if PROGRESS_FROZEN_AGE is not None else time.monotonic() - PROGRESS_UPDATED_MONO
        progress['animation'] = {**animation, 'from': dict(animation['from']),
                                 'elapsed_s': min(animation['duration_s'], max(0, age)),
                                 'frozen': PROGRESS_FROZEN_AGE is not None}
    return {'running': running(), 'status': TERMINAL.status if shell_last else STATUS,
            'exit_code': TERMINAL.exit_code if shell_last else EXIT_CODE,
            'waiting': WAITING if JOB_ACTIVE else False, 'kind': kind,
            'dry_run': JOB_DRY if managed else False, 'elapsed_s': elapsed_s,
            'progress': progress,
            'install': ENVIRONMENT.install_status(include_logs=False),
            'cwd': TERMINAL.cwd if shell_last else str(ROOT),
            'command': TERMINAL.command if shell_last else COMMAND,
            'runtime_command': MANAGED_PROCESS_COMMAND if JOB_ACTIVE else [],
            'event_cursor': SEQ, 'job_start_cursor': JOB_START_CURSOR}


def parse_config(text):
    if not isinstance(text, str):
        raise ValueError('config.ini 内容必须为文本。')
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(text)
    for section in ('Yun', 'User', 'Run', 'Login'):
        if section not in parser:
            raise ValueError('config.ini 缺少 [' + section + '] 分节')
    for key in ('min_distance', 'allow_overflow_distance', 'single_mileage_min_offset',
                'single_mileage_max_offset', 'cadence_min_offset', 'cadence_max_offset',
                'min_consume', 'max_consume', 'strides'):
        if not math.isfinite(float(parser.get('Run', key))):
            raise ValueError(key + ' 必须是有限数字。')
    if parser.getint('Run', 'split_count') < 2:
        raise ValueError('split_count 至少为 2')
    for key, limit in [('table_position_jitter_m', 8),
                       ('table_duration_jitter_ratio', 0.08),
                       ('table_cadence_jitter_spm', 10)]:
        value = parser.getfloat('Run', key, fallback=0)
        if not math.isfinite(value) or value < 0 or value > limit:
            raise ValueError(key + ' 超出有效范围（0–' + str(limit) + '）')
    exclude = json.loads(parser.get('Run', 'exclude_points', fallback='[]'))
    if not isinstance(exclude, list):
        raise ValueError('exclude_points 必须是 JSON 数组')
    return {section: dict(parser.items(section)) for section in parser.sections()}


def resolve(path):
    p = Path(path).expanduser()
    return p.resolve() if p.is_absolute() else (PROJECT / p).resolve()


def route_collection(task_id, text):
    if not task_id:
        return {'task_id': '', 'routes': [], 'pending_deletions': []}
    return COLLECTIONS.list(COLLECTIONS.account_scope(text), task_id)


def public_routes(items):
    return [{key: value for key, value in item.items() if key != 'path'} for item in items]


def default_settings():
    return {'interpreter': default_interpreter(), 'mode': 'table', 'randomize': True,
            'selected_task_id': '', 'task_selection_initialized': False,
            'selected_route_id': '',
            'route_strategy': 'original', 'distance_min_km': 1.5, 'distance_max_km': 5.0,
            'route_index': -1, 'task_dir': str(task_library('')),
            'quick': False, 'auto_confirm': True, 'auto_login': False,
            'save_login': False, 'use_face': False,
            'face_photo': '', 'face_detection': '',
            'face_video': '', 'face_mirror': False}


def normalize(settings, config_text=None):
    if not isinstance(settings, dict):
        raise ValueError('界面设置格式不正确。')
    result = default_settings()
    result.update({k: v for k, v in settings.items() if k in result})
    task_id = result['selected_task_id']
    if task_id in (None, ''):
        result['selected_task_id'] = ''
    elif isinstance(task_id, (str, int)) and not isinstance(task_id, bool) and len(str(task_id).strip()) <= 128 and str(task_id).strip():
        result['selected_task_id'] = str(task_id).strip()
    else:
        raise ValueError('服务器任务编号格式不正确。')
    if not isinstance(result['task_selection_initialized'], bool):
        raise ValueError('任务选择状态格式不正确。')
    route_id = result['selected_route_id']
    if route_id in (None, ''):
        result['selected_route_id'] = ''
    elif isinstance(route_id, str) and len(route_id) <= 256 and route_id.strip() and not any(ord(c) < 32 for c in route_id):
        result['selected_route_id'] = route_id.strip()
    else:
        raise ValueError('路线编号格式不正确。')
    for name in ('randomize', 'quick', 'auto_confirm', 'auto_login', 'save_login', 'use_face', 'face_mirror'):
        if not isinstance(result[name], bool):
            raise ValueError(name + ' 必须是布尔值')
    result['auto_login'] = False
    result['save_login'] = False
    if result['mode'] not in ('table', 'map'):
        raise ValueError('运行模式无效')
    if result['route_strategy'] not in ('original', 'distance'):
        raise ValueError('路线生成方式不正确。')
    for key in ('distance_min_km', 'distance_max_km'):
        value = float(result[key])
        if not math.isfinite(value) or value <= 0:
            raise ValueError('里程必须是有限的正数。')
        result[key] = value
    if result['distance_min_km'] > result['distance_max_km']:
        raise ValueError('最少里程不能大于最多里程。')
    result['route_index'] = -1
    for name in ('interpreter', 'face_photo', 'face_detection', 'face_video'):
        if not isinstance(result[name], str):
            raise ValueError(name + ' 必须是路径字符串')
    result['face_video'] = ''
    if not result['interpreter']:
        result['interpreter'] = default_interpreter()
    else:
        result['interpreter'] = default_interpreter(result['interpreter'])
    result['task_dir'] = str(task_library(result['selected_task_id'], config_text))
    if not result['selected_task_id']:
        result['selected_route_id'] = ''
    return result


def restore_settings(saved, text):
    settings = normalize(saved, text)
    task_id, route_id = settings['selected_task_id'], settings['selected_route_id']
    if not task_id or not route_id:
        return settings
    scope = COLLECTIONS.account_scope(text)
    try:
        COLLECTIONS.path_for(scope, task_id, route_id)
    except RouteManifestError:
        return settings
    except ValueError:
        preferred = COLLECTIONS.get_preferences(scope, task_id)['selected_route_id']
        if preferred:
            try:
                COLLECTIONS.path_for(scope, task_id, preferred)
            except ValueError:
                preferred = ''
        settings['selected_route_id'] = preferred
    return settings


def atomic_write(path, text):
    temp = path.with_name(f'{path.name}.{secrets.token_hex(6)}.tmp')
    try:
        temp.write_text(text, encoding='utf-8', newline='')
        os.replace(temp, path)
    except Exception:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

def save(payload):
    global SETTINGS
    with LOCK:
        if ENV_INSTALL_ACTIVE:
            raise RuntimeError('隔离环境安装期间不能修改配置。')
        if running():
            raise RuntimeError('任务运行期间不能修改配置，请先等待结束或停止')
        old_config = CONFIG.read_text(encoding='utf-8-sig')
        if 'revision' in payload and payload['revision'] != config_revision(old_config):
            raise RuntimeError('配置已在另一页面更新，请刷新页面后再保存。')
        config = payload.get('config_text', old_config)
        parse_config(config)
        requested = payload.get('settings', SETTINGS)
        if not isinstance(requested, dict):
            raise ValueError('界面设置格式不正确。')
        requested = dict(requested)
        if COLLECTIONS.account_scope(old_config) != COLLECTIONS.account_scope(config):
            requested['selected_task_id'] = ''
            requested['selected_route_id'] = ''
            requested['task_selection_initialized'] = False
        previous_task = str((SETTINGS or {}).get('selected_task_id') or '')
        new_task = str(requested.get('selected_task_id') or '').strip()
        collection_scope = COLLECTIONS.account_scope(config)
        if new_task and new_task != previous_task:
            identity = checkpoint_account_scope(config)
            cached = TASK_CACHE.get(identity)
            if not cached or new_task not in cached.get('ids', set()):
                raise ValueError('请先读取当前账号的任务列表，再选择服务器任务。')
            preference = COLLECTIONS.get_preferences(collection_scope, new_task)
            preferred_id = preference.get('selected_route_id', '')
            if preferred_id:
                try:
                    COLLECTIONS.path_for(collection_scope, new_task, preferred_id)
                    requested['selected_route_id'] = preferred_id
                except ValueError:
                    requested['selected_route_id'] = ''
            else:
                requested['selected_route_id'] = ''
            requested['route_index'] = -1
        candidate = normalize(requested, config)
        if candidate['selected_task_id'] and candidate['selected_route_id']:
            COLLECTIONS.path_for(collection_scope, candidate['selected_task_id'], candidate['selected_route_id'])
        conf = configparser.ConfigParser(interpolation=None)
        conf.read_string(config)
        conf.set('Run', 'task_id', candidate['selected_task_id'])
        conf.set('Login', 'username', '')
        conf.set('Login', 'password', '')
        output = io.StringIO()
        conf.write(output)
        config = output.getvalue()
        DATA.mkdir(exist_ok=True)
        if config != old_config:
            backups = DATA / 'config_backups'
            backups.mkdir(exist_ok=True)
            backup_conf = configparser.ConfigParser(interpolation=None)
            backup_conf.read_string(old_config)
            excluded = {'token', 'map_key', 'sign', 'privatekey', 'cipherkey',
                        'cipherkeyencrypted', 'md5key', 'username', 'password'}
            for section in backup_conf.values():
                for key in excluded:
                    section.pop(key, None)
            backup_text = io.StringIO()
            backup_conf.write(backup_text)
            atomic_write(backups / (datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.ini'), backup_text.getvalue())
            atomic_write(CONFIG, config)
        old_settings = SETTINGS
        settings_written = False
        try:
            if candidate != old_settings:
                atomic_write(DATA / 'settings.json', json.dumps(candidate, ensure_ascii=False, indent=2))
                settings_written = True
                if candidate['selected_task_id'] and (candidate['selected_task_id'], candidate['selected_route_id']) != (
                        old_settings['selected_task_id'], old_settings['selected_route_id']):
                    COLLECTIONS.set_preferences(collection_scope, candidate['selected_task_id'],
                                                candidate['selected_route_id'])
        except (OSError, ValueError):
            if config != old_config:
                atomic_write(CONFIG, old_config)
            if settings_written:
                atomic_write(DATA / 'settings.json', json.dumps(old_settings, ensure_ascii=False, indent=2))
            raise
        SETTINGS = candidate


def config_revision(text):
    settings = json.dumps(SETTINGS, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256((settings + '\n' + text).encode('utf-8')).hexdigest()


def cli(settings, dry=False):
    args = ['--config_path', str(CONFIG)]
    if settings.get('checkpoint_fingerprint') and not dry:
        args += ['--checkpoint-fingerprint', settings['checkpoint_fingerprint']]
    if settings['mode'] == 'table' and not dry:
        args += ['--task_path', settings['task_dir']]
    if dry:
        fixture = APP / ('offline_face_home.json' if settings['use_face'] else 'offline_plain_home.json')
        args += ['--dry-run', '--task_path', settings['task_dir'], '--dry-home', str(fixture)]
        if settings['randomize']:
            args += ['--drift']
    if settings['use_face']:
        if settings['face_photo']:
            args += ['--face-photo', settings['face_photo']]
        if settings['face_detection']:
            args += ['--face-detection', settings['face_detection']]
        if settings['face_mirror']:
            args += ['--face-mirror']
    return args


def command_preview(settings, dry=False, *, available=None):
    checkpoint_fingerprint = settings.get('checkpoint_fingerprint')
    settings = normalize(settings)
    if isinstance(checkpoint_fingerprint, str) and re.fullmatch(r'[0-9a-f]{64}', checkpoint_fingerprint):
        settings['checkpoint_fingerprint'] = checkpoint_fingerprint
    route_name = '每次随机选一条'
    if settings.get('selected_route_id'):
        try:
            if available is None:
                text = CONFIG.read_text(encoding='utf-8-sig')
                available = route_collection(settings['selected_task_id'], text)['routes']
            match = next((item for item in available if item.get('route_id') == settings['selected_route_id']), None)
            route_name = match.get('display_name') or match['name'] if match else '选择的路线当前不可用'
        except (ValueError, OSError):
            route_name = '选择的路线当前不可用'
    summary = '本地路线；' + route_name + '；轨迹与节奏微调' + ('开启' if settings['randomize'] else '关闭')
    return {'command': [settings['interpreter'], 'core/engine.py', *cli(settings, dry)],
            'cwd': str(ROOT), 'interaction_summary': summary,
            'runtime_note': '网页按钮将直接使用当前预览路线快照；也可在终端按参数运行 core/engine.py。'}


def checkpoint_scope(settings, text):
    identity = {'account': checkpoint_account_scope(text),
                'task_id': str(settings.get('selected_task_id') or '')}
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def checkpoint_account_scope(text):
    conf = configparser.ConfigParser(interpolation=None)
    conf.read_string(text)
    return hashlib.sha256(json.dumps([dict(conf.items('User')), dict(conf.items('Yun'))], sort_keys=True).encode()).hexdigest()


def task_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def summarize_task_rows(rows):
    """Reduce transient school task rows to safe UI fields and checkpoint rules."""
    choices, bundles = [], {}
    for row in rows:
        raw_id = row.get('id') if isinstance(row, dict) else None
        if raw_id is None or isinstance(raw_id, bool):
            continue
        task_id = str(raw_id).strip()
        if not task_id or task_id in bundles or len(task_id) > 128 or any(ord(c) < 32 for c in task_id):
            continue
        label = next((str(row[key]).strip() for key in
                      ('raName', 'raRunAreaName', 'runAreaName', 'name', 'areaName')
                      if row.get(key)), '')[:160]
        label = label or ('任务 ID ' + task_id)
        face_status = str(row.get('runFaceStatus') or '').strip().upper()
        choices.append({'id': task_id, 'label': label,
                        'min_km': task_number(row.get('raSingleMileageMin')),
                        'max_km': task_number(row.get('raSingleMileageMax')),
                        'face_required': {'Y': True, 'N': False}.get(face_status)})
        bundles[task_id] = checkpoint_bundle(normalize_checkpoint_task(row))
    labels = Counter(item['label'] for item in choices)
    for item in choices:
        if labels[item['label']] > 1:
            item['label'] += ' · ID ' + item['id']
    return choices, bundles


def sanitize_task_summary(task, *, explicit_face_flag):
    if not isinstance(task, dict):
        return None
    task_id = task.get('id')
    if not isinstance(task_id, str) or not task_id or len(task_id) > 128:
        return None
    label = task.get('label')
    face = task.get('face_required')
    # Older cached false values include missing fields from the server.
    if not isinstance(face, bool) or (face is False and not explicit_face_flag):
        face = None
    return {'id': task_id, 'label': label[:160] if isinstance(label, str) else '',
            'min_km': task_number(task.get('min_km')), 'max_km': task_number(task.get('max_km')),
            'face_required': face}


def save_task_catalog(identity, tasks):
    """Persist only reduced task labels and numeric UI fields, never raw rows."""
    path = DATA / 'task_catalog.json'
    try:
        catalog = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        catalog = {'version': 1, 'accounts': {}}
    if not isinstance(catalog, dict) or catalog.get('version') != 1 or not isinstance(catalog.get('accounts'), dict):
        catalog = {'version': 1, 'accounts': {}}
    safe_tasks = [summary for task in tasks if (summary := sanitize_task_summary(task, explicit_face_flag=True))]
    catalog['accounts'][identity] = {'summary_version': TASK_SUMMARY_VERSION, 'tasks': safe_tasks,
                                     'updated_at': datetime.now().isoformat(timespec='seconds')}
    # Bound the small UI cache; most recently updated identities remain.
    catalog['accounts'] = dict(sorted(catalog['accounts'].items(), key=lambda item: str(item[1].get('updated_at', '')), reverse=True)[:20])
    DATA.mkdir(exist_ok=True)
    atomic_write(path, json.dumps(catalog, ensure_ascii=False))


def cached_task_summaries(text):
    identity = checkpoint_account_scope(text)
    cached = TASK_CACHE.get(identity)
    if isinstance(cached, dict) and isinstance(cached.get('tasks'), list):
        return cached['tasks']
    try:
        catalog = json.loads((DATA / 'task_catalog.json').read_text(encoding='utf-8'))
        account = catalog.get('accounts', {}).get(identity, {})
        tasks = account.get('tasks', [])
        explicit_face_flag = account.get('summary_version') == TASK_SUMMARY_VERSION
    except (OSError, ValueError, AttributeError):
        tasks = []
        explicit_face_flag = False
    if not isinstance(tasks, list):
        tasks = []
    safe = [summary for task in tasks if (summary := sanitize_task_summary(task, explicit_face_flag=explicit_face_flag))]
    TASK_CACHE[identity] = {'ids': {task['id'] for task in safe}, 'tasks': safe}
    return safe


def cached_checkpoints(settings, text):
    try:
        value = json.loads((DATA / 'checkpoint_state.json').read_text(encoding='utf-8'))
        if value.get('scope') == checkpoint_scope(settings, text):
            bundle = value.get('checkpoints')
        elif value.get('account_scope') == checkpoint_account_scope(text):
            bundle = value.get('tasks', {}).get(settings.get('selected_task_id', ''))
        else:
            return {}
        return bundle if isinstance(bundle, dict) else {}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return {}


def checkpoint_bundle(task, plan=None, error=None):
    if error:
        return {'task': None, 'fetch_error': error,
                'validation': {'ok': False, 'reason': error, 'point_results': []}}
    result = {'task': task}
    if plan:
        route = json.loads(Path(plan['path']).read_text(encoding='utf-8'))
        result['validation'] = validate_checkpoint_route(task, route)
    return result


def decorate_plan(plan, settings, text, bundle=None):
    if plan is None:
        return None
    data = cached_checkpoints(settings, text) if bundle is None else bundle
    if data.get('task'):
        data = checkpoint_bundle(data['task'], plan)
    plan['checkpoint'] = data
    return plan


def read_checkpoints(settings, text, *, for_run=False):
    global ACCOUNT_BUSY
    if not REMOTE_GATE.acquire(blocking=False):
        raise RuntimeError('正在读取账号资料，请等这次查询结束。')
    try:
        with LOCK:
            if (SHUTTING_DOWN or JOB_ACTIVE or (PREFLIGHT_ACTIVE and (not for_run or STOP_REQUESTED)) or
                    (TERMINAL is not None and TERMINAL.busy) or ENV_INSTALL_ACTIVE or PHOTO_LOCK.locked()):
                raise RuntimeError('请等当前任务结束后再更新打卡点。')
            ACCOUNT_BUSY = True
        task_id = settings.get('selected_task_id')
        if not task_id:
            raise ValueError('请先选择服务器任务。')
        try:
            rows = fetch_home_run_rows(text)
            task_summaries, bundles = summarize_task_rows(rows)
            identity = checkpoint_account_scope(text)
            bundle = bundles.get(str(task_id))
            if bundle is None:
                raise ValueError('这项任务已不在列表里。请到「路线管理」刷新任务列表，再选一项。')
        except InsecureTransportError:
            raise
        except ValueError as exc:
            if '已不在' in str(exc) or '已不存在' in str(exc):
                raise
            bundle = checkpoint_bundle(None, error='打卡点读取失败，请核对账号资料和网络后重试。')
        except Exception:
            # The protocol helper sanitizes business/network errors; never expose raw responses.
            bundle = checkpoint_bundle(None, error='打卡点读取失败，请核对账号资料和网络后重试。')
        with LOCK:
            current_text = CONFIG.read_text(encoding='utf-8-sig')
            if checkpoint_scope(SETTINGS, current_text) != checkpoint_scope(settings, text):
                raise ValueError('查询期间账号或跑步任务已变更，请重新更新打卡点。')
            if not for_run and not bundle.get('fetch_error'):
                save_task_catalog(identity, task_summaries)
                TASK_CACHE[identity] = {'ids': set(bundles), 'tasks': task_summaries}
                atomic_write(DATA / 'checkpoint_state.json', json.dumps(
                    {'account_scope': identity, 'tasks': bundles,
                     'scope': checkpoint_scope(settings, text), 'checkpoints': bundle}, ensure_ascii=False))
        return bundle
    finally:
        with LOCK:
            ACCOUNT_BUSY = False
        REMOTE_GATE.release()


def refresh_checkpoints(payload):
    with LOCK:
        settings = dict(SETTINGS)
        text = CONFIG.read_text(encoding='utf-8-sig')
        plan_id = payload.get('route_plan_id')
        plan = RoutePlanner(DATA).validate(plan_id, settings, text) if plan_id else None
    bundle = read_checkpoints(settings, text)
    with LOCK:
        # A refresh never regenerates or silently replaces the edited route.
        if plan:
            current = RoutePlanner(DATA).current(settings, text)
            if not current or current['id'] != plan['id']:
                raise RuntimeError('路线刚刚发生变化，请重新更新打卡点。')
            plan = decorate_plan(plan, settings, text, bundle)
        return {'checkpoints': bundle, 'plan': plan}


def prepare_route(payload):
    with LOCK:
        if ENV_INSTALL_ACTIVE or running() or ACCOUNT_BUSY:
            raise RuntimeError('请等当前任务结束后再刷新路线。')
        text = payload.get('config_text', CONFIG.read_text(encoding='utf-8-sig'))
        settings = normalize(payload.get('settings', SETTINGS), text)
        parse_config(text)
        if not route_collection(settings['selected_task_id'], text)['routes']:
            raise ValueError('当前任务还没有路线，请先导入个人路线。')
        if settings != SETTINGS or text != CONFIG.read_text(encoding='utf-8-sig'):
            raise ValueError('请先保存路线参数，再生成当前快照。')
        plan = RoutePlanner(DATA).generate(settings, text)
        return {'plan': decorate_plan(plan, settings, text),
                'routes': public_routes(route_collection(settings['selected_task_id'], text)['routes'])}


def edit_route(payload, restore=False):
    with LOCK:
        if running() or ENV_INSTALL_ACTIVE or ACCOUNT_BUSY:
            raise RuntimeError('请等当前任务结束后再编辑路线。')
        text = CONFIG.read_text(encoding='utf-8-sig')
        planner = RoutePlanner(DATA)
        if restore:
            plan = planner.restore(payload.get('base_id'), SETTINGS, text)
        else:
            plan = planner.edit(payload.get('base_id'), payload.get('points'), SETTINGS, text)
        return {'plan': decorate_plan(plan, SETTINGS, text)}


def prepare_photo(payload):
    with LOCK:
        if ENV_INSTALL_ACTIVE:
            raise RuntimeError('依赖安装结束后才能处理照片。')
        if running():
            raise RuntimeError('请在当前进程结束后处理照片')
        if not PHOTO_LOCK.acquire(blocking=False):
            raise RuntimeError('已有照片正在处理，请稍候')
        interpreter = SETTINGS['interpreter']
    try:
        source_id = payload.get('source_id')
        if source_id:
            if not isinstance(source_id, str) or not re.fullmatch(r'[a-f0-9]{32}', source_id):
                raise ValueError('照片处理编号无效')
            folder = DATA / 'media' / source_id
            source = folder / 'original_input.bin'
            if not source.is_file() or source.is_symlink():
                raise ValueError('原始照片不存在，请重新选择')
        else:
            source_id = secrets.token_hex(16)
            folder = DATA / 'media' / source_id
            source = folder / 'original_input.bin'
            if payload.get('path'):
                path = resolve(payload['path'])
                if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
                    raise ValueError('请选择 20 MB 以内的照片')
                raw = path.read_bytes()
                name = path.name
            else:
                item = payload.get('file') or {}
                raw = base64.b64decode(item.get('base64', ''), validate=True)
                name = str(item.get('name', 'photo'))
            if not raw or len(raw) > 20 * 1024 * 1024:
                raise ValueError('照片为空或超过 20 MB')
            folder.mkdir(parents=True)
            source.write_bytes(raw)
            (folder / 'source.json').write_text(json.dumps({'name': name}, ensure_ascii=False), encoding='utf-8')
        command = [interpreter, '-B', '-u', str(APP / 'photo_tool.py'), '--source', str(source), '--output', str(folder)]
        if payload.get('face_index') is not None:
            index = int(payload['face_index'])
            if index < 0:
                raise ValueError('人脸序号无效')
            command += ['--face-index', str(index)]
        result = subprocess.run(command, capture_output=True, encoding='utf-8', errors='replace',
                                timeout=90, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                                env=dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUTF8='1'))
        try:
            reply = json.loads(result.stdout)
        except (ValueError, TypeError):
            raise ValueError('照片工具未能启动，请查看依赖安装。' + result.stderr[-500:]) from None
        reply['source_id'] = source_id
        if reply.get('ok'):
            for key in ('photo_path', 'detection_path'):
                path = Path(reply[key]).resolve()
                if not path.is_relative_to(folder.resolve()) or not path.is_file():
                    raise ValueError('照片工具返回了无效的输出路径')
            metadata = {key: value for key, value in reply.items() if not key.endswith('_data_url')}
            atomic_write(folder / 'result.json', json.dumps(metadata, ensure_ascii=False))
        return reply
    finally:
        PHOTO_LOCK.release()


def validate_route_content(raw, name):
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError(name + ' 超过 8 MB')
    try:
        obj = json.loads(raw.decode('utf-8-sig'))
        validate_route_data(obj)
    except ValueError as exc:
        raise ValueError(f'{name} {exc}') from None
    return obj


def import_routes(payload):
    """Validate incoming route data and add it to the selected task collection."""
    with LOCK:
        if ENV_INSTALL_ACTIVE:
            raise RuntimeError('依赖安装结束后才能导入路线。')
        if running():
            raise RuntimeError('请在当前任务结束后再导入路线')
        selected_task = str(SETTINGS.get('selected_task_id') or '')
        target_task = payload.get('target_task_id', payload.get('task_id', selected_task))
        if not selected_task or target_task is None or str(target_task).strip() != selected_task:
            raise ValueError('请以当前选定的跑步任务作为路线导入目标。')
        incoming = []
        for entry in payload.get('files', []):
            if not isinstance(entry, dict) or not isinstance(entry.get('name'), str) or not isinstance(entry.get('content'), str):
                raise ValueError('路线文件数据格式无效。')
            incoming.append((entry['name'], entry['content'].encode('utf-8'), entry.get('provenance')))
        for entry in payload.get('paths', []):
            path = resolve(entry)
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 8 * 1024 * 1024:
                raise ValueError('请选择有效的路线 JSON 文件（每个文件不超过 8 MB）。')
            incoming.append((path.name, path.read_bytes(), None))
        if not incoming or len(incoming) > 30:
            raise ValueError('每次请选择 1–30 个路线 JSON 文件')
        reserved = {'CON', 'PRN', 'AUX', 'NUL', *('COM' + str(i) for i in range(1, 10)),
                    *('LPT' + str(i) for i in range(1, 10))}
        prepared = []
        for name, raw, provenance in incoming:
            if (Path(name).name != name or not name.lower().endswith('.json') or
                    re.search(r'[<>:"/\\|?*]', name)):
                raise ValueError('无效的路线文件名：' + name)
            if Path(name).stem.upper() in reserved:
                raise ValueError('Windows 不支持此文件名：' + name)
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError(name + ' 超过 8 MB')
            obj = route_template(json.loads(raw.decode('utf-8-sig')))
            normalized = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
            validate_route_content(normalized.encode('utf-8'), name)
            if not isinstance(provenance, dict):
                provenance = {'source': 'file'}
            prepared.append({'name': name, 'content': normalized, 'provenance': provenance})
        text = CONFIG.read_text(encoding='utf-8-sig')
        scope = COLLECTIONS.account_scope(text)
        result = COLLECTIONS.import_routes(scope, selected_task, prepared)
        imported = result['imported']
        if payload.get('activate', True) and imported:
            settings = dict(SETTINGS)
            settings['selected_route_id'] = imported[0]['route_id']
            settings['route_index'] = -1
            save({'settings': settings})
        # A pure rename does not change route content or the current plan; import
        # does because it changes the collection's candidate set.
        return {**bootstrap(), 'task_id': selected_task,
                'imported': imported, 'duplicates': result['duplicates']}


def account_operation(action, body):
    global ACCOUNT_BUSY
    if action == 'select-task':
        with LOCK:
            if running() or ENV_INSTALL_ACTIVE or ACCOUNT_BUSY:
                raise RuntimeError('请等当前操作结束后再切换任务。')
            text = CONFIG.read_text(encoding='utf-8-sig')
            raw_selected = body.get('task_id')
            selected = '' if raw_selected is None else str(raw_selected).strip()
            choices = cached_task_summaries(text)
            if selected and not any(task['id'] == selected for task in choices):
                raise ValueError('这项任务当前不可选。请刷新任务列表再试。')
            settings = dict(SETTINGS, selected_task_id=selected, task_selection_initialized=True)
            if selected != SETTINGS['selected_task_id']:
                settings['selected_route_id'] = ''
            save({'settings': settings})
            return bootstrap()
    if action in ('terms', 'records', 'summary', 'detail'):
        acquired = REMOTE_GATE.acquire(timeout=30)
    else:
        acquired = REMOTE_GATE.acquire(blocking=False)
    if not acquired:
        raise RuntimeError('正在处理另一个账号请求，请稍等。')
    try:
        with LOCK:
            if ENV_INSTALL_ACTIVE:
                raise RuntimeError('依赖安装结束后才能查询或登录账号。')
            if running():
                raise RuntimeError('先等当前任务结束，再查询或登录。')
            ACCOUNT_BUSY = True
            text = CONFIG.read_text(encoding='utf-8-sig')
        if action == 'login':
            if body.get('acknowledged') is not True:
                raise ValueError('请先勾选登录确认，再点「登录并保存 Token」。')
            values = password_login(text, body.get('username'), body.get('password'))
            with LOCK:
                if CONFIG.read_text(encoding='utf-8-sig') != text:
                    raise ValueError('登录期间配置改变了，请核对资料后再登录。')
                conf = configparser.ConfigParser(interpolation=None)
                conf.read_string(text)
                for key, value in values.items():
                    conf.set('User', key, value)
                conf.set('Login', 'username', '')
                conf.set('Login', 'password', '')
                output = io.StringIO()
                conf.write(output)
                save({'config_text': output.getvalue()})
                HISTORY.invalidate()
                return bootstrap()
        session, record = body.get('session_id'), body.get('record_key')
        if action == 'tasks':
            rows = fetch_home_run_rows(text)
            choices, bundles = summarize_task_rows(rows)
            cache_key = checkpoint_account_scope(text)
            with LOCK:
                if CONFIG.read_text(encoding='utf-8-sig') != text:
                    raise ValueError('账号资料已改变，请重新读取任务列表。')
                save_task_catalog(cache_key, choices)
                TASK_CACHE[cache_key] = {'ids': set(bundles), 'tasks': choices}
                if not SETTINGS.get('selected_task_id') and not SETTINGS.get('task_selection_initialized') and len(choices) == 1:
                    settings = dict(SETTINGS)
                    settings['selected_task_id'] = choices[0]['id']
                    settings['task_selection_initialized'] = True
                    settings['selected_route_id'] = ''
                    settings['route_index'] = -1
                    save({'settings': settings})
                current_text = CONFIG.read_text(encoding='utf-8-sig')
                selected_id = str(SETTINGS.get('selected_task_id') or '')
                if selected_id in TASK_CACHE[cache_key]['ids']:
                    selection_status = 'selected'
                elif selected_id:
                    selection_status = 'missing'
                elif choices:
                    selection_status = 'required'
                else:
                    selection_status = 'empty'
                atomic_write(DATA / 'checkpoint_state.json', json.dumps(
                    {'account_scope': cache_key, 'tasks': bundles,
                     'scope': checkpoint_scope(SETTINGS, current_text),
                     'checkpoints': bundles.get(selected_id, {})}, ensure_ascii=False))
                result = bootstrap()
                result['selection_status'] = selection_status
                return result
        if action == 'terms':
            return HISTORY.terms(text)
        if action == 'records':
            return HISTORY.records(text, session, body.get('term_key'))
        if action == 'summary':
            return {'record': {'key': record, **HISTORY.record_summary(text, session, record)}}
        if action in ('detail', 'import'):
            obj = HISTORY.detail(text, session, record)
            source_task_id = HISTORY.source_task_id(text, session, record)
            raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            validate_route_content(raw, '历史路线')
            record_summary = HISTORY.record_summary(text, session, record)
            if action == 'detail':
                return {'route': RoutePlannerSummary(obj), 'source_task_id': source_task_id,
                        'record': record_summary}
            with LOCK:
                target_task = body.get('target_task_id', body.get('task_id'))
                if target_task is None or str(target_task).strip() != str(SETTINGS.get('selected_task_id') or ''):
                    raise ValueError('历史路线须导入至当前选定的跑步任务。')
                if HISTORY.fingerprint(CONFIG.read_text(encoding='utf-8-sig')) != HISTORY.fingerprint(text):
                    raise ValueError('账号资料已改变，请重新查询。')
                name = 'history_' + hashlib.sha256(raw).hexdigest()[:14] + '.json'
                provenance = {'source': 'history', 'date': str(record_summary.get('date') or '')[:64]}
                if source_task_id:
                    provenance['source_task_id'] = source_task_id
                    if record_summary.get('source_task_name'):
                        provenance['source_task_name'] = record_summary['source_task_name']
                return import_routes({'task_id': str(target_task),
                                      'files': [{'name': name, 'content': raw.decode('utf-8'),
                                                 'provenance': provenance}],
                                      'activate': body.get('activate', True)})
        raise ValueError('未知的账号操作。')
    finally:
        with LOCK:
            ACCOUNT_BUSY = False
        REMOTE_GATE.release()


def route_operation(action, body):
    with LOCK:
        if ENV_INSTALL_ACTIVE:
            raise RuntimeError('依赖安装期间不能修改路线收藏。')
        if running():
            raise RuntimeError('任务运行期间不能修改路线收藏。')
        current_task = str(SETTINGS.get('selected_task_id') or '')
        task_id = body.get('task_id', current_task)
        if not current_task or task_id is None or str(task_id).strip() != current_task:
            raise ValueError('请在当前选定的跑步任务下操作路线。')
        scope = COLLECTIONS.account_scope(CONFIG.read_text(encoding='utf-8-sig'))
        if action == 'rename':
            COLLECTIONS.rename(scope, current_task, body.get('route_id'), body.get('name'))
            return bootstrap()
        if action == 'delete':
            route_ids = body.get('route_ids')
            text = CONFIG.read_text(encoding='utf-8-sig')
            planner = RoutePlanner(DATA)
            previous_plan = planner.current(SETTINGS, text)
            result = COLLECTIONS.delete(scope, current_task, route_ids)
            if previous_plan and previous_plan.get('source_route_id') in route_ids:
                planner.pointer.unlink(missing_ok=True)
            settings = dict(SETTINGS)
            if settings.get('selected_route_id') in (route_ids or []):
                settings['selected_route_id'] = ''
                settings['route_index'] = -1
                save({'settings': settings})
            return {**bootstrap(), 'operation_id': result['operation_id']}
        if action == 'undo':
            COLLECTIONS.undo(scope, current_task, body.get('operation_id'))
            return bootstrap()
        if action == 'export':
            route_ids = body.get('route_ids')
            if route_ids is None and body.get('route_id') is not None:
                route_ids = [body.get('route_id')]
            return COLLECTIONS.export(scope, current_task, route_ids)
        if action == 'list':
            return {'task_id': current_task, 'routes': public_routes(COLLECTIONS.list(scope, current_task)['routes'])}
        raise ValueError('未知的路线收藏操作。')


def RoutePlannerSummary(obj):
    from route_plan import summary
    return summary(obj)


def environment_status(interpreter=None):
    with LOCK:
        selected = SETTINGS['interpreter'] if interpreter is None else interpreter
        installing = ENV_INSTALL_ACTIVE
    if installing:
        cached = ENVIRONMENT.cached_status(selected)
        if cached is not None:
            return cached
    return ENVIRONMENT.check(selected)


def environment_check(payload):
    if set(payload) - {'interpreter'}:
        raise ValueError('环境检查只接受可选的 interpreter 路径。')
    with LOCK:
        if ENV_INSTALL_ACTIVE:
            raise RuntimeError('隔离环境安装期间不能启动另一个环境检查。')
        selected = payload['interpreter'] if 'interpreter' in payload else SETTINGS['interpreter']
    return ENVIRONMENT.check(selected, force=True)


def environment_install(payload):
    global ENV_INSTALL_ACTIVE
    if set(payload) - {'source', 'interpreter', 'group'}:
        raise ValueError('安装请求只接受 source、group 和可选的 interpreter。')
    source = payload.get('source', 'tuna')
    group = payload.get('group', 'core')
    if group not in ('core', 'photo'):
        raise ValueError('依赖分组无效。')
    with LOCK:
        if SHUTTING_DOWN:
            raise RuntimeError('正在退出工作台。')
        if ENV_INSTALL_ACTIVE:
            raise RuntimeError('依赖安装已经在进行中。')
        if running() or ACCOUNT_BUSY or REMOTE_GATE.locked() or PHOTO_LOCK.locked():
            raise RuntimeError('请等待当前任务、终端命令或账号请求结束后再安装依赖。')
        selected = payload['interpreter'] if 'interpreter' in payload else SETTINGS['interpreter']
        ENV_INSTALL_ACTIVE = True

    def install_complete(success, installed_interpreter, error):
        global SETTINGS, ENV_INSTALL_ACTIVE
        try:
            if success and installed_interpreter:
                with LOCK:
                    candidate = dict(SETTINGS)
                    candidate['interpreter'] = installed_interpreter
                    candidate = normalize(candidate)
                    DATA.mkdir(exist_ok=True)
                    atomic_write(DATA / 'settings.json', json.dumps(candidate, ensure_ascii=False, indent=2))
                    SETTINGS = candidate
                    HISTORY.invalidate()
        finally:
            with LOCK:
                ENV_INSTALL_ACTIVE = False

    try:
        return ENVIRONMENT.start_install(source=source, interpreter=selected, on_complete=install_complete, group=group)
    except Exception:
        with LOCK:
            ENV_INSTALL_ACTIVE = False
        raise


def terminal_command(text):
    global TERMINAL, JOB_START_CURSOR, LAST_KIND
    with LOCK:
        if SHUTTING_DOWN:
            raise RuntimeError('正在退出工作台。')
        if ENV_INSTALL_ACTIVE:
            raise RuntimeError('依赖安装期间不能执行终端命令。')
        if JOB_ACTIVE or PREFLIGHT_ACTIVE:
            raise RuntimeError('项目任务正在运行；输入会发送给该任务，请先停止才能执行另一条指令')
        if TERMINAL is None:
            TERMINAL = PowerShellSession(ROOT, emit, LOCK)
        JOB_START_CURSOR = SEQ
        TERMINAL.submit(text)
        LAST_KIND = 'shell'
        return runtime()


def process_input(text):
    global WAITING
    if not isinstance(text, str) or '\n' in text or '\r' in text:
        raise ValueError('每次只发送一行输入')
    with LOCK:
        if JOB_ACTIVE and PROC is not None and PROC.poll() is None:
            PROC.stdin.write((text + '\n').encode('utf-8'))
            PROC.stdin.flush()
            WAITING = False
        elif TERMINAL is not None and TERMINAL.busy:
            TERMINAL.write_input(text)
        else:
            raise RuntimeError('当前没有正在执行的进程；请在终端输入 PowerShell 指令')
    return {'ok': True}


def bootstrap():
    text = CONFIG.read_text(encoding='utf-8-sig')
    task_id = str(SETTINGS.get('selected_task_id') or '')
    route_error = ''
    try:
        collection = route_collection(task_id, text)
        collection['routes'] = public_routes(collection['routes'])
    except (OSError, ValueError) as exc:
        route_error = str(exc)
        collection = {'task_id': task_id, 'routes': [], 'pending_deletions': []}
    available = collection['routes']
    parsed_config = parse_config(text)
    user = parsed_config['User']
    photo_source = SETTINGS.get('face_photo')
    photo_detection = SETTINGS.get('face_detection')
    photo_ok = bool(SETTINGS.get('use_face') and photo_source and photo_detection and
                    resolve(photo_source).is_file() and resolve(photo_detection).is_file())
    cached_tasks = cached_task_summaries(text)
    if task_id:
        selection_status = 'selected' if any(str(task.get('id')) == task_id for task in cached_tasks) else 'unverified'
    elif SETTINGS.get('task_selection_initialized'):
        selection_status = 'required' if cached_tasks else 'empty'
    else:
        selection_status = 'required' if cached_tasks else 'unknown'
    photo_tool_available = (APP / 'photo_tool.py').is_file() and (APP / 'models/face_detection_yunet_2023mar.onnx').is_file()
    preview = command_preview(SETTINGS, available=available)
    return {'root': str(ROOT), 'project': str(PROJECT), 'settings': SETTINGS, 'revision': config_revision(text),
            'ui_state': ui_state(), 'personal_routes': available,
            'personal_route_error': route_error, 'personal_dir': SETTINGS['task_dir'],
            'tasks': cached_tasks, 'selected_task_id': task_id,
            'selection_status': selection_status,
            'selected_task_label': next((task.get('label') for task in cached_tasks if str(task.get('id')) == task_id), ''),
            'route_collection': collection, 'delete_operations': collection['pending_deletions'],
            'readiness': {'account': all(user.get(k, '').strip() for k in ('token', 'device_id', 'device_name', 'sys_edition', 'sys_version')),
                          'route': bool(available), 'personal_routes': len(available), 'photo': photo_ok,
                          'task': bool(task_id and any(task['id'] == task_id for task in cached_tasks))},
            'account_busy': ACCOUNT_BUSY,
            'config_text': text, 'config_sections': parsed_config,
            'routes': available, 'route_error': route_error,
            'python_candidates': list(dict.fromkeys(filter(None, [default_interpreter(), shutil.which('python'),
                str(PROJECT / '.venv/Scripts/python.exe'), str(ENVIRONMENT.runtime_venv / 'Scripts/python.exe')]))),
            **runtime(),
            'command': preview['command'], 'command_preview': preview,
            'route_plan': decorate_plan(RoutePlanner(DATA).current(SETTINGS, text), SETTINGS, text) if available else None,
            'checkpoints': cached_checkpoints(SETTINGS, text),
            'photo_tool': {'available': photo_tool_available,
                           'model_name': 'YuNet', 'model_bytes': 232589}}


def validate_run(settings, dry, text):
    exe = Path(settings['interpreter'])
    if not exe.is_file():
        raise ValueError('Python 解释器不存在，请重新选择')
    if exe.suffix.lower() != '.exe' or not exe.name.lower().startswith(('python', 'pypy')):
        raise ValueError('请选择 Python 解释器（python.exe 或 pythonw.exe）')
    sections = parse_config(text)
    if not dry and not all(sections['User'].get(key, '').strip() for key in ('token', 'device_id', 'device_name', 'sys_edition', 'sys_version')):
        raise ValueError('账号资料还没有填齐，请先到「账号与学校」保存五项信息。')
    if not dry and not settings.get('selected_task_id'):
        raise ValueError('请先点击「读取任务」，再选一项跑步任务。')
    if settings['mode'] == 'table' or dry:
        available = route_collection(settings['selected_task_id'], text)['routes']
        if not available:
            raise ValueError('当前任务还没有路线，请先到「路线管理」导入一条路线。')
        if settings.get('selected_route_id') and not any(item.get('route_id') == settings['selected_route_id'] for item in available):
            raise ValueError('所选路线已不存在，请重新选择并点击「刷新路线」。')
    if not dry and settings['mode'] == 'map' and not sections['User'].get('map_key', '').strip():
        raise ValueError('地图模式需要填写 map_key 后再运行')
    if settings['use_face']:
        source = settings['face_photo']
        if not source or not resolve(source).is_file():
            raise ValueError('人脸照片文件不存在，请重新选择')
        if not settings['face_detection'] or not resolve(settings['face_detection']).is_file():
            raise ValueError('人脸识别文件不存在，请先生成或重新选择')
        json.loads(resolve(settings['face_detection']).read_text(encoding='utf-8-sig'))
    # Import checks run in a separate Python process.
    environment = ENVIRONMENT.check(str(exe), force=True)
    if not environment['ok']:
        missing = '、'.join(environment['missing_required'])
        raise ValueError('Python 环境尚未就绪，缺少或无法加载：' + missing + '。请先到「运行环境」安装核心依赖。')


def start_run(payload):
    global PREFLIGHT_ACTIVE, STATUS, EXIT_CODE, JOB_DRY, STOP_REQUESTED, LAST_KIND, COMMAND
    global JOB_PROGRESS, JOB_POINT_TIMES, PROGRESS_BUFFER
    global PROGRESS_UPDATED_MONO, PROGRESS_FROZEN_AGE
    dry = payload.get('dry_run', False)
    if not isinstance(dry, bool):
        raise ValueError('dry_run 必须是布尔值。')
    with LOCK:
        if SHUTTING_DOWN:
            raise RuntimeError('正在退出工作台。')
        if ENV_INSTALL_ACTIVE or running() or ACCOUNT_BUSY or REMOTE_GATE.locked() or PHOTO_LOCK.locked():
            raise RuntimeError('已有任务正在处理，请等结束后再开始。')
        candidate_text = payload.get('config_text', CONFIG.read_text(encoding='utf-8-sig'))
        candidate = normalize(payload.get('settings', SETTINGS), candidate_text)
        if candidate['mode'] != 'table':
            raise ValueError('请先在本地路线模式下生成并预览路线，再进行检查或运行。')
        planner = RoutePlanner(DATA)
        plan = planner.current(candidate, candidate_text)
        if not plan or plan['id'] != payload.get('route_plan_id'):
            raise ValueError('当前路线预览已过期，请点击「刷新路线」后再试。')
        if 'config_text' in payload or 'settings' in payload:
            save(payload)
        settings = dict(SETTINGS)
        text = CONFIG.read_text(encoding='utf-8-sig')
        checkpoint_task = cached_checkpoints(settings, text).get('task')
        fingerprint = (checkpoint_task or {}).get('fingerprint')
        if not dry and (not fingerprint or payload.get('checkpoint_fingerprint') != fingerprint):
            raise ValueError('请更新打卡点并核对预览后再开始。')
        PREFLIGHT_ACTIVE, JOB_DRY, STOP_REQUESTED = True, dry, False
        LAST_KIND, STATUS, EXIT_CODE, COMMAND = 'managed', '正在核对启动条件', None, []
        JOB_PROGRESS, JOB_POINT_TIMES, PROGRESS_BUFFER = None, [], ''
        PROGRESS_UPDATED_MONO = PROGRESS_FROZEN_AGE = None

    try:
        route = json.loads(Path(plan['path']).read_text(encoding='utf-8-sig'))
        sections = parse_config(text)
        run_config = sections['Run']
        validate_route_data(route, split_count=int(run_config['split_count']), strides=run_config['strides'])
        if not dry:
            require_school_transport(sections['Yun']['school_host'], allow_http=True)
            latest = read_checkpoints(settings, text, for_run=True)
            task = latest.get('task')
            if not task:
                raise ValueError(latest.get('fetch_error') or '无法核对当前打卡规则。')
            if task.get('fingerprint') != fingerprint:
                raise ValueError('打卡点或规则已更新，请更新打卡点并核对预览后再开始。')
            validation = validate_checkpoint_route(task, route)
            if not validation['ok']:
                raise ValueError(validation['reason'])
        with LOCK:
            if STOP_REQUESTED or SHUTTING_DOWN:
                raise RuntimeError('启动已取消。')
        validate_run(settings, dry, text)
        with LOCK:
            if STOP_REQUESTED or SHUTTING_DOWN:
                raise RuntimeError('启动已取消。')
            if CONFIG.read_text(encoding='utf-8-sig') != text or SETTINGS != settings:
                raise RuntimeError('核对期间配置发生变化，本次未启动，请重新核对。')
            current = RoutePlanner(DATA).current(settings, text)
            if not current or current['id'] != plan['id']:
                raise RuntimeError('核对期间路线发生变化，本次未启动。')
            if dry:
                settings['dry_checkpoint_task'] = checkpoint_task
            else:
                settings['checkpoint_fingerprint'] = fingerprint
            result = _launch_process(settings, plan, dry)
            PREFLIGHT_ACTIVE = False
            return result
    except Exception:
        with LOCK:
            PREFLIGHT_ACTIVE, JOB_DRY = False, False
            if STOP_REQUESTED or SHUTTING_DOWN:
                STATUS = '已停止'
                raise RuntimeError('启动已取消。') from None
            STATUS = '启动失败 / 未创建进程'
        raise


def _launch_process(settings, plan, dry):
    global PROC, STATUS, EXIT_CODE, WAITING, COMMAND, LOG, JOB_ACTIVE, JOB_STARTED_MONO
    global JOB_START_CURSOR, MANAGED_PROCESS_COMMAND, SIGNAL_BUFFER
    global JOB_PROGRESS, JOB_POINT_TIMES
    with LOCK:
        folder = DATA / 'runs' / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        folder.mkdir(parents=True)
        snapshot = folder / 'settings.json'
        task_folder = folder / 'task'
        task_folder.mkdir()
        copied = task_folder / 'route.json'
        shutil.copy2(plan['path'], copied)
        if hashlib.sha256(copied.read_bytes()).hexdigest() != plan['sha256']:
            raise ValueError('本次路线复制校验失败，未执行主程序')
        settings['prepared_route'] = {'id': plan['id'], 'path': str(copied),
                                      'sha256': plan['sha256'], 'source_name': plan['source_name']}
        prepared = plan['prepared']
        JOB_POINT_TIMES = list(prepared['point_times'])
        JOB_PROGRESS = {'uploaded_points': 0, 'point_count': prepared['point_count'], 'percent': 0,
                        'distance_km': 0, 'total_distance_km': prepared['distance_km'],
                        'route_time_s': 0, 'duration_s': prepared['duration'], 'plan_id': plan['id']}
        snapshot.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding='utf-8')
        command = [settings['interpreter'], '-u', str(PROJECT / 'engine.py'), '--settings', str(snapshot), *cli(settings, dry)]
        MANAGED_PROCESS_COMMAND = command
        COMMAND = command_preview(settings, dry)['command']
        LOG = (folder / 'terminal.log').open('w', encoding='utf-8')
        JOB_START_CURSOR = SEQ
        EXIT_CODE = None
        WAITING = False
        SIGNAL_BUFFER = ''
        STATUS = '离线检查中' if dry else '运行中'
        emit('\n' + '─' * 50 + '\n[' + STATUS + '] ' + datetime.now().strftime('%Y-%m-%d %H:%M:%S') + '\n')
        emit('[命令] ' + subprocess.list2cmdline(COMMAND) + '\n')
        emit('[执行进程] ' + subprocess.list2cmdline(command) + '\n')
        emit('[运行配置] 模式=' + settings['mode'] + '，微调=' + str(settings['randomize']) + '\n')
        emit('[预览一致性] 路线编号=' + plan['id'] + '；SHA256=' + plan['sha256'] + '；执行阶段不再微调\n')
        if dry:
            emit('[离线检查] 本地模拟加密与提交流程，不会向服务器上传任何数据。\n')
        env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1', PYTHONUTF8='1')
        try:
            PROC = subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            try:
                threading.Thread(target=read_process, args=(PROC, dry), daemon=True).start()
            except RuntimeError:
                PROC.kill()
                PROC.communicate()
                PROC = None
                raise
            JOB_ACTIVE, JOB_STARTED_MONO = True, time.monotonic()
        except Exception:
            STATUS = '启动失败'
            LOG.close()
            LOG = None
            raise
    return {**runtime(), 'command': COMMAND, 'runtime_command': command,
            'cwd': str(ROOT), 'interaction_summary': command_preview(settings, dry)['interaction_summary']}


def read_process(process, dry):
    global PROC, STATUS, EXIT_CODE, WAITING, LOG, JOB_ACTIVE, JOB_DRY, JOB_STARTED_MONO
    global PROGRESS_FROZEN_AGE
    import codecs
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    tail = ''
    failed_business = False
    code = None
    try:
        while True:
            chunk = os.read(process.stdout.fileno(), 4096)
            if not chunk:
                break
            text = decoder.decode(chunk)
            tail = (tail + text)[-4000:]
            if any(marker in tail for marker in ('[业务拒绝]', '[失败]', '[停止]', '[人脸停止]', '[踩点预检拒绝]', '[dry-run 停止门]')):
                failed_business = True
            emit(text)
        rest = decoder.decode(b'', final=True)
        if rest:
            emit(rest)
        code = process.wait()
    except (OSError, ValueError) as exc:
        emit('\n[终端错误] ' + str(exc) + '\n')
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        code = process.wait()
        failed_business = True
    finally:
        with LOCK:
            if (STOP_REQUESTED or code or failed_business) and PROGRESS_UPDATED_MONO is not None:
                PROGRESS_FROZEN_AGE = max(0, time.monotonic() - PROGRESS_UPDATED_MONO)
            EXIT_CODE = code
            WAITING = False
            JOB_ACTIVE = JOB_DRY = False
            JOB_STARTED_MONO = None
            PROC = None
            STATUS = ('已停止' if STOP_REQUESTED else
                      '离线流程通过 / 路线未通过' if dry and code == DRY_ROUTE_REJECTED else
                      '离线流程通过 / 路线未核对' if dry and code == DRY_ROUTE_UNCHECKED else
                      '执行失败 / 请查看日志' if code or failed_business else
                      '离线流程与路线校验均通过' if dry else '进程已结束 / 请核对终端结果')
            emit('\n[进程结束] 退出码 ' + str(code) + ' · ' + STATUS + '\n')
            if LOG:
                finished_log, LOG = LOG, None
                try:
                    finished_log.close()
                except OSError:
                    emit('[启动器] 日志文件关闭失败。\n')
        process.stdout.close()
        process.stdin.close()


def stop():
    global STOP_REQUESTED, STATUS
    with LOCK:
        if PREFLIGHT_ACTIVE:
            STOP_REQUESTED = True
            STATUS = '正在取消启动'
            return runtime()
        if not JOB_ACTIVE or PROC is None or PROC.poll() is not None:
            process = None
            terminal = TERMINAL if TERMINAL is not None and TERMINAL.busy else None
        else:
            STOP_REQUESTED = True
            STATUS = '停止中'
            process = PROC
            terminal = None
            emit('\n[停止] 正在终止任务；不会发送额外 finish 请求。\n')
    if terminal is not None:
        terminal.stop()
    elif process is not None:
        if os.name == 'nt':
            result = subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True,
                                    creationflags=subprocess.CREATE_NO_WINDOW, timeout=15)
            if result.returncode and process.poll() is None:
                process.terminate()
        else:
            process.terminate()
    with LOCK:
        return runtime()


def preview(path):
    path = resolve(path)
    if not path.is_file():
        raise ValueError('文件不存在：' + str(path))
    size = path.stat().st_size
    result = {'path': str(path), 'name': path.name, 'size': size}
    suffix = path.suffix.lower()
    if suffix in ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp'):
        if size > 15 * 1024 * 1024:
            raise ValueError('图片超过 15 MB，请用系统图片查看器打开')
        result.update(kind='image', data_url='data:' + (mimetypes.guess_type(path.name)[0] or 'image/jpeg') + ';base64,' + base64.b64encode(path.read_bytes()).decode('ascii'))
    elif suffix in ('.json', '.ini', '.txt', '.md', '.log', '.py'):
        if size > 3 * 1024 * 1024:
            raise ValueError('文本超过 3 MB，请用系统编辑器打开')
        text = path.read_text(encoding='utf-8-sig', errors='replace')
        if suffix == '.json':
            text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        result.update(kind='text', text=text)
    elif suffix in ('.mp4', '.mov', '.avi', '.mkv'):
        result.update(kind='video', text='当前工作台仅支持静态照片人脸核验。')
    else:
        result.update(kind='other', text='此格式仅展示文件信息。')
    return result


def choose(kind):
    if kind not in ('photo', 'detection', 'video', 'python', 'folder'):
        raise ValueError('文件选择类型无效')
    # Each dialog owns its Tk main thread in a short-lived process.
    code = '''import tkinter as tk, json, sys
from tkinter import filedialog
root=tk.Tk(); root.withdraw(); root.attributes('-topmost',True)
kind=sys.argv[1]
types={'photo':[('图片','*.jpg *.jpeg *.png *.webp *.bmp')], 'detection':[('JSON','*.json')], 'video':[('视频','*.mp4 *.mov *.avi *.mkv')], 'python':[('Python','python*.exe pypy*.exe')]}
path=filedialog.askdirectory(title='选择路线文件夹',initialdir=sys.argv[2],parent=root) if kind=='folder' else filedialog.askopenfilename(title='选择文件',initialdir=sys.argv[2],filetypes=types[kind]+[('所有文件','*.*')],parent=root)
print(json.dumps({'path':path},ensure_ascii=True)); root.destroy()
'''
    proc = subprocess.run([sys.executable, '-c', code, kind, str(PROJECT)], capture_output=True,
                          encoding='utf-8', errors='replace', timeout=600,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if proc.returncode:
        raise ValueError('文件选择器未能打开，可直接粘贴绝对路径。' + proc.stderr[-300:])
    return json.loads(proc.stdout)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, value, code=200, content_type='application/json; charset=utf-8'):
        raw = json.dumps(value, ensure_ascii=False).encode('utf-8') if content_type.startswith('application/json') else value
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https://server.arcgisonline.com https://*.arcgisonline.com https://webrd01.is.autonavi.com https://webrd02.is.autonavi.com https://webrd03.is.autonavi.com https://webrd04.is.autonavi.com https://webst01.is.autonavi.com https://webst02.is.autonavi.com https://webst03.is.autonavi.com https://webst04.is.autonavi.com https://tile.openstreetmap.org; connect-src 'self'; frame-ancestors 'none'")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    @staticmethod
    def _content_type(path):
        suffix = path.suffix.lower()
        if suffix == '.js':
            return 'text/javascript; charset=utf-8'
        if suffix == '.css':
            return 'text/css; charset=utf-8'
        return 'text/plain; charset=utf-8'

    @staticmethod
    def _resolve_static(static_name):
        if not static_name.startswith('/') or '\\' in static_name or '\x00' in static_name:
            return None
        if static_name == '/capture.js' or static_name in (
                '/assets/leaflet/leaflet.js', '/assets/leaflet/leaflet.css', '/assets/leaflet/LICENSE'):
            candidate = (APP / static_name[1:]).resolve()
            return candidate if candidate.is_relative_to(APP) else None
        allowed_dirs = {
            '/styles/': (APP / 'styles', {'.css'}),
            '/ui/': (APP / 'ui', {'.js'}),
        }
        for prefix, (base_dir, allowed_exts) in allowed_dirs.items():
            if static_name.startswith(prefix):
                rel = static_name[len(prefix):]
                if not rel or rel.startswith('/'):
                    return None
                try:
                    candidate = (base_dir / rel).resolve()
                except (OSError, RuntimeError, ValueError):
                    return None
                if (candidate.is_relative_to(APP) and candidate.is_relative_to(base_dir.resolve())
                        and candidate.suffix.lower() in allowed_exts):
                    return candidate
                return None
        return None

    def local_request(self):
        host = '127.0.0.1:' + str(self.server.server_port)
        origin = self.headers.get('Origin')
        return self.headers.get('Host') == host and (not origin or origin == 'http://' + host)

    @staticmethod
    def valid_key(value):
        return value.isascii() and secrets.compare_digest(value, KEY)

    def authorized(self):
        return self.local_request() and self.valid_key(self.headers.get('X-Launcher-Key', ''))

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/':
            supplied = parse_qs(parsed.query).get('key', [''])[0]
            if not self.local_request() or (supplied and not self.valid_key(supplied)):
                self.reply({'error': '请双击 start.cmd 打开本地工作台'}, 403)
                return
            if not supplied:
                html = '''<!doctype html><meta charset="utf-8"><title>YunTrail</title>
<p>请双击 start.cmd 打开本地工作台。</p>
<script>
try {
  const key = sessionStorage.getItem('yuntrail-session');
  if (key) location.replace('/?key=' + encodeURIComponent(key) + location.hash);
} catch (_) {}
</script>'''
                self.reply(html.encode('utf-8'), content_type='text/html; charset=utf-8')
                return
            html = (APP / 'index.html').read_text(encoding='utf-8').replace('__LAUNCHER_KEY__', KEY).replace('__THEME__', ui_state()['theme'])
            self.reply(html.encode('utf-8'), content_type='text/html; charset=utf-8')
            return
        static_name = unquote(parsed.path)
        static_path = self._resolve_static(static_name)
        if static_path is not None:
            if static_path.is_file():
                kind = self._content_type(static_path)
                self.reply(static_path.read_bytes(), content_type=kind)
                return
            self.reply({'error': '静态资源不存在'}, 404)
            return
        if not self.authorized():
            self.reply({'error': '本地会话验证失败，请从启动器重新打开页面'}, 403)
            return
        try:
            if parsed.path == '/api/bootstrap':
                with LOCK:
                    result = bootstrap()
                self.reply(result)
            elif parsed.path == '/api/copy':
                copy_data = json.loads((APP / 'copy.json').read_text(encoding='utf-8'))
                self.reply(copy_data)
            elif parsed.path == '/api/environment':
                self.reply(environment_status())
            elif parsed.path == '/api/events':
                after = int(parse_qs(parsed.query).get('after', ['0'])[0])
                if after < 0:
                    raise ValueError('日志游标必须是非负整数。')
                with LOCK:
                    events = []
                    for item in EVENTS:
                        if item['id'] > after:
                            events.append(item)
                            if len(events) == 256:
                                break
                    dropped = max(0, events[0]['id'] - after - 1) if events else 0
                    result = {'events': events, 'dropped_events': dropped, **runtime()}
                self.reply(result)
            elif parsed.path == '/api/route-plan/export':
                plan_id = parse_qs(parsed.query).get('id', [''])[0]
                with LOCK:
                    text = CONFIG.read_text(encoding='utf-8-sig')
                    task_id = SETTINGS['selected_task_id']
                    route_ids = {item['route_id'] for item in route_collection(task_id, text)['routes']}
                    planner = RoutePlanner(DATA)
                    plan = planner.current(SETTINGS, text) if route_ids else None
                    if not plan or plan['id'] != plan_id or plan['source_route_id'] not in route_ids:
                        raise ValueError('本次路线快照不可用，请刷新后再导出。')
                    data = json.loads(Path(plan['path']).read_text(encoding='utf-8'))
                self.reply(data)
            elif parsed.path == '/api/health':
                with LOCK:
                    result = {'ok': True, 'running': running(), 'status': STATUS}
                self.reply(result)
            else:
                self.reply({'error': '接口不存在'}, 404)
        except Exception as exc:
            self.reply({'error': str(exc)}, 400)

    def do_POST(self):
        global SHUTTING_DOWN
        if not self.authorized():
            self.reply({'error': '本地会话验证失败'}, 403)
            return
        try:
            size = int(self.headers.get('Content-Length', 0))
            if size < 0 or size > 32 * 1024 * 1024:
                raise ValueError('请求过大')
            body = json.loads(self.rfile.read(size) or b'{}')
            if not isinstance(body, dict):
                raise ValueError('请求内容必须为 JSON 对象。')
            path = urlparse(self.path).path
            if path == '/api/environment/check':
                result = environment_check(body)
            elif path == '/api/environment/install':
                result = environment_install(body)
            elif path == '/api/save':
                with LOCK:
                    save(body)
                    result = bootstrap()
            elif path == '/api/ui-state':
                result = save_ui(body)
            elif path == '/api/auth/login':
                result = account_operation('login', body)
            elif path in ('/api/account/areas', '/api/account/tasks'):
                result = account_operation('tasks', body)
            elif path == '/api/account/select-task':
                result = account_operation('select-task', body)
            elif path.startswith('/api/history/'):
                result = account_operation(path.rsplit('/', 1)[-1], body)
            elif path == '/api/routes':
                if 'task_dir' in body or 'path' in body:
                    raise ValueError('路线集合只能使用当前任务 ID 查询，不能指定文件路径。')
                result = route_operation('list', body)
            elif path in ('/api/routes/rename', '/api/routes/delete', '/api/routes/undo', '/api/routes/export'):
                result = route_operation(path.rsplit('/', 1)[-1], body)
            elif path == '/api/route/prepare':
                result = prepare_route(body)
            elif path == '/api/route/edit':
                result = edit_route(body)
            elif path == '/api/route/restore':
                result = edit_route(body, restore=True)
            elif path == '/api/checkpoints/refresh':
                result = refresh_checkpoints(body)
            elif path == '/api/photo/prepare':
                result = prepare_photo(body)
            elif path in ('/api/import-routes', '/api/routes/import'):
                result = import_routes(body)
            elif path == '/api/command-preview':
                result = command_preview(body.get('settings', SETTINGS), bool(body.get('dry_run', False)))
            elif path == '/api/terminal':
                result = terminal_command(body.get('text', ''))
            elif path == '/api/preview':
                result = preview(body['path'])
            elif path == '/api/choose':
                result = choose(body['kind'])
            elif path == '/api/run':
                result = start_run(body)
            elif path == '/api/stop':
                result = stop()
            elif path == '/api/input':
                result = process_input(body.get('text', ''))
            elif path == '/api/shutdown':
                with LOCK:
                    if ENV_INSTALL_ACTIVE:
                        raise RuntimeError('隔离环境安装完成后才能关闭启动器。')
                    SHUTTING_DOWN = True
                try:
                    stop()
                    if TERMINAL is not None:
                        TERMINAL.stop()
                except Exception:
                    with LOCK:
                        SHUTTING_DOWN = False
                    raise
                result = {'ok': True}
                threading.Thread(target=SERVER.shutdown, daemon=True).start()
            else:
                self.reply({'error': '接口不存在'}, 404)
                return
            self.reply(result)
        except AccountRequestError as exc:
            self.reply({'error': str(exc), 'error_kind': exc.kind,
                        'upstream_code': exc.code, 'endpoint': exc.route}, 400)
        except RuntimeError as exc:
            self.reply({'error': str(exc)}, 409)
        except Exception as exc:
            self.reply({'error': str(exc)}, 400)


def main():
    DATA.mkdir(exist_ok=True)
    # A second launcher must not overwrite the active session or share its data files.
    with (DATA / 'session.lock').open('a+b') as lock:
        try:
            if os.name == 'nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            print('无法获取工作台会话锁：', exc)
            return
        serve_local()


def serve_local():
    global SETTINGS, SERVER, SHUTTING_DOWN
    if not CONFIG.exists():
        template = CONFIG.with_name('config.example.ini')
        atomic_write(CONFIG, template.read_text(encoding='utf-8-sig'))
    for error in COLLECTIONS.finalize_deletions():
        emit(f'[路线收藏] {error}\n')
        print('路线收藏维护失败：', error)
    settings_path = DATA / 'settings.json'
    SETTINGS = default_settings()
    if settings_path.exists():
        try:
            saved = json.loads(settings_path.read_text(encoding='utf-8-sig'))
            SETTINGS = restore_settings(saved, CONFIG.read_text(encoding='utf-8-sig'))
            if saved != SETTINGS:
                atomic_write(settings_path, json.dumps(SETTINGS, ensure_ascii=False, indent=2))
        except (OSError, ValueError, TypeError) as exc:
            print('保存的界面设置无法读取或更新：', exc)
    else:
        atomic_write(settings_path, json.dumps(SETTINGS, ensure_ascii=False, indent=2))
    SERVER = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    SERVER.daemon_threads = True
    url = 'http://127.0.0.1:' + str(SERVER.server_port) + '/?key=' + KEY
    active = {'pid': os.getpid(), 'url': url, 'key': KEY, 'port': SERVER.server_port}
    atomic_write(DATA / 'active.json', json.dumps(active))
    print('YunTrail · 本地工作台已启动（仅监听本机）。')
    print('工作目录：', PROJECT)
    print('关闭网页不会中断后台运行，彻底退出请点击「运行环境」里的「安全退出程序」。')
    try:
        if '--no-browser' not in sys.argv:
            try:
                webbrowser.open(url)
            except webbrowser.Error as exc:
                print('无法打开默认浏览器：', exc)
        SERVER.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        with LOCK:
            SHUTTING_DOWN = True
        try:
            stop()
            if TERMINAL is not None:
                TERMINAL.stop()
            for error in COLLECTIONS.finalize_deletions():
                print('路线收藏维护失败：', error)
        finally:
            SERVER.server_close()
            try:
                if json.loads((DATA / 'active.json').read_text())['pid'] == os.getpid():
                    (DATA / 'active.json').unlink()
            except (OSError, ValueError, TypeError, KeyError):
                pass


if __name__ == '__main__':
    main()
