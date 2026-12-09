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
                            generate_distance_route, humanize_original_route)
from route_humanizer import DEFAULT_ROUTE_PROFILE, normalize_route_profile
from core.route_validation import validate_route_data
from route_collections import RouteCollections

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


def _legacy_inputs(settings, config_text, *, folder_override=None):
    conf = configparser.ConfigParser(interpolation=None)
    conf.read_string(config_text)
    folder = Path(folder_override or settings['task_dir']).resolve()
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
    route_profile = normalize_route_profile(settings.get('route_profile', DEFAULT_ROUTE_PROFILE))
    distance_min_km = float(settings.get('distance_min_km', _DEFAULT_DISTANCE_MIN_KM))
    distance_max_km = float(settings.get('distance_max_km', _DEFAULT_DISTANCE_MAX_KM))
    if (not math.isfinite(distance_min_km) or not math.isfinite(distance_max_km) or
            distance_min_km <= 0 or distance_max_km <= 0 or
            distance_min_km > distance_max_km):
        raise ValueError('最小、最大里程都需要大于零，且最小值不能超过最大值')
    identity = {'mode': settings['mode'], 'folder': str(folder),
                'selected_route_id': str(settings.get('selected_route_id', '')) if 'selected_route_id' in settings else int(settings.get('route_index', -1)), 'randomize': bool(settings['randomize']),
                'route_strategy': route_strategy, 'route_profile': route_profile,
                'distance_min_km': distance_min_km, 'distance_max_km': distance_max_km,
                'task_id': str(settings.get('selected_task_id') or conf.get('Run', 'task_id', fallback='')),
                'school': dict(conf.items('Yun')) if conf.has_section('Yun') else {},
                'run': run, 'assets': assets}
    fingerprint = sha(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode('utf-8'))
    return fingerprint, assets, conf


def _collection_source(source, settings):
    if not isinstance(source, dict):
        raise ValueError('收藏路线来源无效')
    route_id = source.get('route_id')
    name = source.get('name')
    raw = source.get('raw')
    if (not isinstance(route_id, str) or not re.fullmatch(r'[a-f0-9]{32}', route_id) or
            not isinstance(name, str) or not isinstance(raw, bytes)):
        raise ValueError('收藏路线来源无效')
    content_id = sha(raw)
    if source.get('content_sha256') != content_id:
        raise ValueError('收藏路线原始内容校验失败')
    selected = str(settings.get('selected_route_id') or '')
    if selected and selected != route_id:
        raise ValueError('当前选中路线与预览来源不一致')
    return {'path': 'collection:' + route_id, 'name': name,
            'route_id': route_id, 'sha256': content_id,
            'content_sha256': content_id, 'raw': raw, 'kind': 'collection'}


def inputs(settings, config_text, *, route_source=None, source_path=None, rng=None):
    conf = configparser.ConfigParser(interpolation=None)
    conf.read_string(config_text)
    if route_source is not None:
        source = _collection_source(route_source, settings)
        folder = None
    else:
        folder = Path(settings['task_dir']).expanduser().resolve()
        if not folder.is_dir():
            raise ValueError('路线文件夹不存在')
        files = sorted(folder.iterdir(), key=lambda path: path.name)
        if not files or any(not path.is_file() or path.suffix.lower() != '.json' for path in files):
            raise ValueError('路线文件夹必须只包含打表 JSON 文件')
        if source_path is not None:
            path = Path(source_path).expanduser().resolve()
            if not path.is_relative_to(folder):
                raise ValueError('路线来源路径无效')
            index = next((i for i, candidate in enumerate(files) if candidate.resolve() == path), -1)
        else:
            selected = str(settings.get('selected_route_id') or '')
            if 'selected_route_id' in settings:
                index = next((i for i, path in enumerate(files) if path.stem == selected), -2) if selected else -1
            else:
                index = int(settings.get('route_index', -1))
            if index == -1:
                chooser = rng or random.SystemRandom()
                index = chooser.randrange(len(files))
        if index < 0 or index >= len(files):
            raise ValueError('选择的路线不存在')
        path = files[index]
        if path.stat().st_size > 20 * 1024 * 1024:
            raise ValueError('路线文件过大：' + path.name)
        raw = path.read_bytes()
        source = {'path': str(path), 'name': path.name, 'route_id': path.stem,
                  'sha256': sha(raw), 'content_sha256': sha(raw), 'raw': raw,
                  'kind': 'file', 'index': index}

    run = dict(conf.items('Run'))
    route_strategy = settings.get('route_strategy', 'original')
    if route_strategy not in ('original', 'distance'):
        raise ValueError('路线策略必须是 original 或 distance')
    route_profile = normalize_route_profile(settings.get('route_profile', DEFAULT_ROUTE_PROFILE))
    distance_min_km = float(settings.get('distance_min_km', _DEFAULT_DISTANCE_MIN_KM))
    distance_max_km = float(settings.get('distance_max_km', _DEFAULT_DISTANCE_MAX_KM))
    if (not math.isfinite(distance_min_km) or not math.isfinite(distance_max_km) or
            distance_min_km <= 0 or distance_max_km <= 0 or
            distance_min_km > distance_max_km):
        raise ValueError('最小、最大里程都需要大于零，且最小值不能超过最大值')
    source_identity = {'kind': source['kind'], 'route_id': source['route_id'],
                       'sha256': source['sha256']}
    if source['kind'] == 'file':
        source_identity['name'] = source['name']
    identity = {'mode': settings['mode'], 'folder': str(folder) if folder is not None else None,
                'selected_route_id': str(settings.get('selected_route_id', '')),
                'randomize': bool(settings['randomize']), 'route_strategy': route_strategy,
                'route_profile': route_profile,
                'distance_min_km': distance_min_km, 'distance_max_km': distance_max_km,
                'task_id': str(settings.get('selected_task_id') or conf.get('Run', 'task_id', fallback='')),
                'school_scope': RouteCollections.account_scope(config_text),
                'run': run, 'source': source_identity}
    fingerprint = sha(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode('utf-8'))
    return fingerprint, [source], conf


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
        base = os.path.abspath(os.path.expanduser(os.fspath(data_root)))
        if os.name == 'nt' and not base.startswith('\\\\?\\'):
            base = '\\\\?\\UNC\\' + base[2:] if base.startswith('\\\\') else '\\\\?\\' + base
        data_root = Path(base).resolve()
        self.root = data_root / 'route_plans'
        self.pointer = data_root / 'current_route_plan.json'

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

    def build_candidate(self, settings, config_text, route_source=None, checkpoint_task=None):
        """Synthesize a candidate (task, plan) pair in memory without persisting it yet."""
        if settings['mode'] != 'table':
            raise ValueError('本次路线预览只适用于打表模式')
        seed = secrets.randbits(64)
        rng = random.Random(seed)
        fingerprint, assets, conf = inputs(settings, config_text,
                                           route_source=route_source, rng=rng)
        source = assets[0]
        raw = source['raw']
        original = json.loads(raw.decode('utf-8-sig'))
        validate_route_data(original)
        route_strategy = settings.get('route_strategy', 'original')
        route_profile = normalize_route_profile(settings.get('route_profile', DEFAULT_ROUTE_PROFILE))
        randomize = bool(settings['randomize'])
        pos_jitter = conf.getfloat('Run', 'table_position_jitter_m', fallback=.8)
        dur_jitter = conf.getfloat('Run', 'table_duration_jitter_ratio', fallback=.03)
        cad_jitter = conf.getfloat('Run', 'table_cadence_jitter_spm', fallback=4)
        task, geometry = original, {'strategy': route_strategy, 'profile': route_profile}
        if route_strategy == 'distance':
            min_km = float(settings.get('distance_min_km', _DEFAULT_DISTANCE_MIN_KM))
            max_km = float(settings.get('distance_max_km', _DEFAULT_DISTANCE_MAX_KM))
            margin = min(0.005, max(0.0, (max_km - min_km) / 2.0))
            low, high = min_km + margin, max_km - margin
            target_km = rng.uniform(low, high) if high > low else low
            task, geometry = generate_distance_route(
                original, target_km,
                max_offset_m=(pos_jitter if randomize else 0.0),
                rng=rng,
                duration_jitter_ratio=(dur_jitter if randomize else 0.0),
                cadence_jitter_spm=(cad_jitter if randomize else 0.0),
                profile=route_profile,
                randomize=randomize,
                target_range_km=(min_km, max_km),
                checkpoint_task=checkpoint_task)
            actual_km = float(task['data']['recordMileage'])
            if actual_km < min_km - 1e-6 or actual_km > max_km + 1e-6:
                raise ValueError('生成后的路线里程超出所选范围，请重新生成')
        elif randomize:
            task, geometry = humanize_original_route(
                original,
                max_offset_m=pos_jitter,
                rng=rng,
                duration_jitter_ratio=dur_jitter,
                cadence_jitter_spm=cad_jitter,
                profile=route_profile,
                randomize=True,
                checkpoint_task=checkpoint_task)
        original_summary, prepared = summary(original), summary(task)
        plan_id = secrets.token_hex(16)
        plan = {'id': plan_id, 'created_at': datetime.now(timezone.utc).isoformat(),
                'seed': str(seed), 'fingerprint': fingerprint, 'fingerprint_version': 2,
                'source_kind': source['kind'], 'source_content_sha256': source['content_sha256'],
                'source_name': source['name'], 'source_route_id': source['route_id'],
                'source_task_id': str(settings.get('selected_task_id') or conf.get('Run', 'task_id', fallback='')),
                'source_index': source.get('index', 0),
                'source_path': source['path'], 'original': original_summary,
                'prepared': prepared, 'randomize': randomize,
                'strategy': route_strategy, 'profile': route_profile, 'geometry': geometry,
                'revision': 1, 'parent_id': None, 'root_id': plan_id,
                'edited': False,
                'randomization': (task['data'].get('_randomization', {})
                                  if randomize and route_strategy == 'original'
                                  else ({'profile': route_profile,
                                         'durationFactor': geometry.get('duration_factor'),
                                         'cadence': geometry.get('cadence'),
                                         'maxOffsetM': geometry.get('max_offset_m'),
                                         'paceStyle': geometry.get('pace_style')}
                                        if randomize and route_strategy == 'distance' else {}))}
        return task, plan

    def commit_candidate(self, task, plan):
        with _PLAN_LOCK:
            return self._save_new_plan(task, plan)

    def generate(self, settings, config_text, route_source=None, checkpoint_task=None):
        with _PLAN_LOCK:
            task, plan = self.build_candidate(
                settings, config_text, route_source=route_source,
                checkpoint_task=checkpoint_task)
            return self._save_new_plan(task, plan)

    def validate(self, plan_id, settings, config_text, source_resolver=None):
        folder = self._folder(plan_id)
        try:
            plan = json.loads((folder / 'meta.json').read_text(encoding='utf-8'))
            if not isinstance(plan, dict) or plan.get('id') != plan_id:
                raise ValueError('路线快照编号不匹配')
            if settings is not None:
                if plan.get('fingerprint_version') == 2:
                    if plan.get('source_kind') == 'collection':
                        if not callable(source_resolver):
                            raise ValueError('收藏路线来源不可用，请刷新路线预览')
                        route_source = source_resolver(plan.get('source_route_id'))
                        fingerprint, _, _ = inputs(settings, config_text,
                                                   route_source=route_source)
                    elif plan.get('source_kind') == 'file':
                        fingerprint, _, _ = inputs(settings, config_text,
                                                   source_path=plan['source_path'])
                    else:
                        raise ValueError('路线预览来源无效')
                else:
                    legacy_folder = None
                    source_path = plan.get('source_path')
                    if isinstance(source_path, str):
                        candidate = Path(source_path).expanduser().resolve()
                        current_folder = Path(settings['task_dir']).expanduser().resolve()
                        collection_root = (self.root.parent / 'route_collections').resolve()
                        candidate_folder = candidate.parent
                        if (candidate_folder == current_folder or
                                candidate_folder.is_relative_to(collection_root)):
                            legacy_folder = candidate_folder
                    fingerprint, _, _ = _legacy_inputs(settings, config_text,
                                                       folder_override=legacy_folder)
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

    def current(self, settings, config_text, source_resolver=None):
        with _PLAN_LOCK:
            plan_id = self._pointer_id()
            if not plan_id:
                return None
            try:
                return self.validate(plan_id, settings, config_text, source_resolver)
            except (OSError, ValueError, KeyError):
                return None

    def edit(self, base_id, coordinates, settings, config_text, source_resolver=None):
        """Save coordinate edits as a new immutable plan version.

        A later preview does not invalidate this plan ID. Timing and steps are
        recalculated from the source pace/cadence profile without random drift.
        """
        with _PLAN_LOCK:
            base = self.validate(base_id, settings, config_text, source_resolver)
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

    def restore(self, base_id, settings, config_text, source_resolver=None):
        """Create a new version from the initially generated root snapshot."""
        with _PLAN_LOCK:
            base = self.validate(base_id, settings, config_text, source_resolver)
            root_id = base.get('root_id') or base_id
            root = self.validate(root_id, settings, config_text, source_resolver)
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
