"""Generate immutable route plans without running execution requests."""
import configparser
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import secrets
import shutil
import sys
import threading
from datetime import datetime, timezone
from route_geometry import (RouteGeometryError, edit_task_coordinates,
                            generate_distance_route)
from core.route_validation import validate_route_data

CODE_ROOT = Path(__file__).resolve().parent.parent
_DRIFT = None
_PLAN_LOCK = threading.RLock()
_DEFAULT_DISTANCE_MIN_KM = 1.5
_DEFAULT_DISTANCE_MAX_KM = 5.0


def drift_function():
    global _DRIFT
    if _DRIFT is None:
        if str(CODE_ROOT) not in sys.path:
            sys.path.insert(0, str(CODE_ROOT))
        from core.drift import add_drift
        _DRIFT = add_drift
    return _DRIFT


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def inputs(settings, config_text):
    conf = configparser.ConfigParser(interpolation=None)
    conf.read_string(config_text)
    folder = Path(settings['task_dir']).resolve()
    if not folder.is_dir():
        raise ValueError('路线文件夹不存在')
    files = sorted(folder.iterdir(), key=lambda p: p.name)
    if not files or any(not p.is_file() or p.suffix.lower() != '.json' for p in files):
        raise ValueError('路线文件夹必须只包含打表 JSON 文件')
    assets = []
    for path in files:
        if path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError('路线文件过大：' + path.name)
        raw = path.read_bytes()
        assets.append({'path': str(path), 'name': path.name, 'sha256': sha(raw)})
    run = dict(conf.items('Run'))
    route_strategy = settings.get('route_strategy', 'original')
    if route_strategy not in ('original', 'distance'):
        raise ValueError('路线策略必须是 original 或 distance')
    distance_min_km = float(settings.get('distance_min_km', _DEFAULT_DISTANCE_MIN_KM))
    distance_max_km = float(settings.get('distance_max_km', _DEFAULT_DISTANCE_MAX_KM))
    if (not math.isfinite(distance_min_km) or not math.isfinite(distance_max_km) or
            distance_min_km <= 0 or distance_max_km <= 0 or
            distance_min_km > distance_max_km):
        raise ValueError('最小、最大里程都需要大于零，且最小值不能超过最大值')
    identity = {'mode': settings['mode'], 'folder': str(folder),
                'selected_route_id': str(settings.get('selected_route_id', '')) if 'selected_route_id' in settings else int(settings.get('route_index', -1)), 'randomize': bool(settings['randomize']),
                'route_strategy': route_strategy,
                'distance_min_km': distance_min_km, 'distance_max_km': distance_max_km,
                'task_id': str(settings.get('selected_task_id') or conf.get('Run', 'task_id', fallback='')),
                'school': dict(conf.items('Yun')) if conf.has_section('Yun') else {},
                'run': run, 'assets': assets}
    fingerprint = sha(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode('utf-8'))
    return fingerprint, assets, conf


def summary(data):
    body = data['data']
    points = body['pointsList']
    coords = [list(map(float, p['point'].split(','))) for p in points]
    if not all(len(p) == 2 and all(math.isfinite(v) for v in p) for p in coords):
        raise ValueError('路线坐标无效')
    return {'points': coords, 'point_count': len(coords), 'distance_km': float(body['recordMileage']),
            'duration': float(body['duration']), 'cadence': float(body['recodeCadence']),
            'pace': float(body['recodePace']),
            'point_times': [float(p.get('runTime', 0)) for p in points],
            'point_mileage': [float(p.get('runMileage', 0)) for p in points],
            'point_steps': [float(p.get('runStep', 0)) for p in points]}


class RoutePlanner:
    def __init__(self, data_root):
        self.root = Path(data_root) / 'route_plans'
        self.pointer = Path(data_root) / 'current_route_plan.json'

    def _folder(self, plan_id):
        if not isinstance(plan_id, str) or not re.fullmatch(r'[a-f0-9]{32}', plan_id):
            raise ValueError('本次路线编号无效，请刷新路线')
        folder = self.root / plan_id
        if not folder.resolve().is_relative_to(self.root.resolve()):
            raise ValueError('路线快照路径无效')
        return folder

    def _pointer_id(self):
        try:
            pointer = json.loads(self.pointer.read_text(encoding='utf-8'))
            plan_id = pointer['id']
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return plan_id if isinstance(plan_id, str) else None

    def _advance_pointer(self, plan_id):
        self.pointer.parent.mkdir(parents=True, exist_ok=True)
        temp = self.pointer.with_name(self.pointer.name + '.' + secrets.token_hex(8) + '.tmp')
        try:
            temp.write_text(json.dumps({'id': plan_id}), encoding='utf-8')
            os.replace(temp, self.pointer)
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass

    def _save_new_plan(self, task, plan):
        """Stage an immutable task/meta pair before exposing its pointer."""
        validate_route_data(task)
        plan_id = plan['id']
        folder = self._folder(plan_id)
        self.root.mkdir(parents=True, exist_ok=True)
        stage = self.root / (plan_id + '.stage.' + secrets.token_hex(8))
        encoded = json.dumps(task, ensure_ascii=False, indent=2).encode('utf-8')
        plan['path'] = str(folder / 'task' / 'route.json')
        plan['sha256'] = sha(encoded)
        try:
            (stage / 'task').mkdir(parents=True)
            (stage / 'task' / 'route.json').write_bytes(encoded)
            (stage / 'meta.json').write_text(json.dumps(plan, ensure_ascii=False), encoding='utf-8')
            if folder.exists():
                raise ValueError('路线快照编号冲突，请重试')
            os.replace(stage, folder)
        except Exception:
            shutil.rmtree(stage, ignore_errors=True)
            raise
        self._advance_pointer(plan_id)
        return plan

    def generate(self, settings, config_text):
        with _PLAN_LOCK:
            if settings['mode'] != 'table':
                raise ValueError('本次路线预览只适用于打表模式')
            fingerprint, assets, conf = inputs(settings, config_text)
            seed = secrets.randbits(64)
            rng = random.Random(seed)
            selected = str(settings.get('selected_route_id') or '')
            if 'selected_route_id' in settings:
                index = next((i for i,asset in enumerate(assets) if Path(asset['name']).stem == selected), -2) if selected else -1
            else:
                index = int(settings.get('route_index', -1))
            if index == -1:
                index = rng.randrange(len(assets))
            if index < 0 or index >= len(assets):
                raise ValueError('选择的路线不存在')
            source = assets[index]
            raw = Path(source['path']).read_bytes()
            if sha(raw) != source['sha256']:
                raise ValueError('模板刚刚发生变化，请再次刷新')
            original = json.loads(raw.decode('utf-8-sig'))
            validate_route_data(original)
            route_strategy = settings.get('route_strategy', 'original')
            task, geometry = original, {'strategy': route_strategy}
            if route_strategy == 'distance':
                min_km = float(settings.get('distance_min_km', _DEFAULT_DISTANCE_MIN_KM))
                max_km = float(settings.get('distance_max_km', _DEFAULT_DISTANCE_MAX_KM))
                # A 5 m interior margin keeps the serialized geometry inside
                # either chosen bound when the range has enough width.
                margin = min(0.005, max(0.0, (max_km - min_km) / 2.0))
                low, high = min_km + margin, max_km - margin
                target_km = rng.uniform(low, high) if high > low else low
                randomize = bool(settings['randomize'])
                task, geometry = generate_distance_route(
                    original, target_km,
                    max_offset_m=(conf.getfloat('Run', 'table_position_jitter_m', fallback=.8)
                                  if randomize else 0.0),
                    rng=rng,
                    duration_jitter_ratio=(conf.getfloat('Run', 'table_duration_jitter_ratio', fallback=.03)
                                           if randomize else 0.0),
                    cadence_jitter_spm=(conf.getfloat('Run', 'table_cadence_jitter_spm', fallback=4)
                                        if randomize else 0.0))
                actual_km = float(task['data']['recordMileage'])
                # Permit only floating point residue at a singleton range edge;
                # recordMileage remains the actual sum of the saved geometry.
                if actual_km < min_km - 1e-6 or actual_km > max_km + 1e-6:
                    raise ValueError('生成后的路线里程超出所选范围，请重新生成')
            elif settings['randomize']:
                task = drift_function()(original,
                    max_offset_m=conf.getfloat('Run', 'table_position_jitter_m', fallback=.8),
                    duration_jitter_ratio=conf.getfloat('Run', 'table_duration_jitter_ratio', fallback=.03),
                    cadence_jitter_spm=conf.getfloat('Run', 'table_cadence_jitter_spm', fallback=4), rng=rng)
            original_summary, prepared = summary(original), summary(task)
            plan_id = secrets.token_hex(16)
            plan = {'id': plan_id, 'created_at': datetime.now(timezone.utc).isoformat(),
                    'seed': str(seed), 'fingerprint': fingerprint,
                    'source_name': source['name'], 'source_route_id': Path(source['name']).stem, 'source_task_id': str(settings.get('selected_task_id') or conf.get('Run', 'task_id', fallback='')), 'source_index': index,
                    'source_path': source['path'], 'original': original_summary,
                    'prepared': prepared, 'randomize': bool(settings['randomize']),
                    'strategy': route_strategy, 'geometry': geometry,
                    'revision': 1, 'parent_id': None, 'root_id': plan_id,
                    'edited': False,
                    'randomization': task['data'].get('_randomization', {})
                                     if settings['randomize'] and route_strategy == 'original'
                                     else ({'durationFactor': geometry.get('duration_factor'),
                                            'cadence': geometry.get('cadence'),
                                            'maxOffsetM': geometry.get('max_offset_m')}
                                           if settings['randomize'] and route_strategy == 'distance' else {})}
            return self._save_new_plan(task, plan)

    def validate(self, plan_id, settings, config_text):
        folder = self._folder(plan_id)
        try:
            plan = json.loads((folder / 'meta.json').read_text(encoding='utf-8'))
            if settings is not None:
                fingerprint, _, _ = inputs(settings, config_text)
                if plan['fingerprint'] != fingerprint:
                    raise ValueError('路线或微调参数已有变动，请点击「刷新路线」重新生成')
            path = folder / 'task/route.json'
            if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
                raise ValueError('路线预览路径无效')
            if sha(path.read_bytes()) != plan['sha256']:
                raise ValueError('路线预览内容已有变动，请重新点击「刷新路线」')
            plan['path'] = str(path)
            return plan
        except (FileNotFoundError, KeyError, json.JSONDecodeError) as exc:
            raise ValueError('当前路线预览不可用，请点击「刷新路线」') from exc

    def current(self, settings, config_text):
        with _PLAN_LOCK:
            plan_id = self._pointer_id()
            if not plan_id:
                return None
            try:
                return self.validate(plan_id, settings, config_text)
            except (OSError, ValueError, KeyError):
                return None

    def edit(self, base_id, coordinates, settings, config_text):
        """Save coordinate edits as a new immutable plan version.

        ``base_id`` is a compare-and-swap token: a stale editor cannot replace a
        newer current plan. Timing and steps are recalculated from the source
        pace/cadence profile without applying random drift.
        """
        with _PLAN_LOCK:
            if self._pointer_id() != base_id:
                raise ValueError('路线版本已变化，请刷新后再保存编辑')
            base = self.validate(base_id, settings, config_text)
            source_task = json.loads(Path(base['path']).read_text(encoding='utf-8'))
            edited_task = edit_task_coordinates(source_task, coordinates)
            new_id = secrets.token_hex(16)
            plan = {key: value for key, value in base.items()
                    if key not in ('path', 'sha256', 'id', 'created_at', 'revision',
                                   'parent_id', 'root_id', 'edited', 'prepared', 'geometry')}
            plan.update({'id': new_id, 'created_at': datetime.now(timezone.utc).isoformat(),
                         'revision': int(base.get('revision', 1)) + 1,
                         'parent_id': base_id, 'root_id': base.get('root_id', base_id),
                         'edited': True, 'prepared': summary(edited_task),
                         'strategy': base.get('strategy', 'original'),
                         'geometry': {'strategy': 'manual_edit',
                                      'point_count': len(edited_task['data']['pointsList']),
                                      'distance_km': edited_task['data']['recordMileage'],
                                      'source_pace': edited_task['data']['recodePace'],
                                      'source_cadence': edited_task['data']['recodeCadence']}})
            return self._save_new_plan(edited_task, plan)

    def restore(self, base_id, settings, config_text):
        """Create a new version from the initially generated root snapshot."""
        with _PLAN_LOCK:
            if self._pointer_id() != base_id:
                raise ValueError('路线版本已变化，请刷新后再恢复')
            base = self.validate(base_id, settings, config_text)
            root_id = base.get('root_id') or base_id
            root = self.validate(root_id, settings, config_text)
            root_task = json.loads(Path(root['path']).read_text(encoding='utf-8'))
            new_id = secrets.token_hex(16)
            plan = {key: value for key, value in root.items()
                    if key not in ('path', 'sha256', 'id', 'created_at', 'revision',
                                   'parent_id', 'root_id', 'edited', 'restored_from')}
            plan.update({'id': new_id, 'created_at': datetime.now(timezone.utc).isoformat(),
                         'revision': int(base.get('revision', 1)) + 1,
                         'parent_id': base_id, 'root_id': root_id,
                         'edited': False, 'restored_from': base_id})
            return self._save_new_plan(root_task, plan)
