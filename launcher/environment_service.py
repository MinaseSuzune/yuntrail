"""Read-only environment inspection and explicit, isolated dependency setup.

This module deliberately uses only the standard library so the launcher can
inspect and repair its backend before the application dependencies exist.
"""
from __future__ import annotations

import copy
import importlib.metadata
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid


class EnvironmentError(ValueError):
    """A safe, user-presentable environment error."""


class _InstallCancelled(Exception):
    """Stop an installation without presenting cancellation as a failure."""


MIRRORS = {
    'tuna': {'id': 'tuna', 'label': '清华大学镜像', 'url': 'https://pypi.tuna.tsinghua.edu.cn/simple'},
    'aliyun': {'id': 'aliyun', 'label': '阿里云镜像', 'url': 'https://mirrors.aliyun.com/pypi/simple/'},
    'official': {'id': 'official', 'label': 'Python 官方源', 'url': 'https://pypi.org/simple'},
}

# Package names, import names, and installation constraints are fixed in code.
# requirements.txt is still read and reported as a source, but it cannot add a
# package, pip option, local path, or URL to an installation command.
PACKAGE_POLICY = {
    'requests': {'import_name': 'requests', 'required': True, 'install': 'requests',
                 'role': '用于向学校服务器发送网络请求'},
    'gmssl': {'import_name': 'gmssl', 'required': True, 'install': 'gmssl==3.2.2',
              'role': '用于处理数据加密与签名（固定 3.2.2 版本）'},
    'pillow': {'import_name': 'PIL', 'required': True, 'install': 'pillow',
               'role': '用于读取与裁剪人脸照片'},
}

# photo_tool.py prefers compatible environment installs and falls back to its
# bundled cp311 binaries. These names are fixed; the request can never provide
# a package name or a pip argument.
PHOTO_INSTALLS = ('numpy', 'opencv-python-headless')

SOURCE_IMPORTS = {
    'requests': ('protocol.py', 'engine.py'),
    'gmssl': ('protocol.py', 'engine.py'),
    'pillow': ('launcher/photo_tool.py', 'face_guard.py'),
}

_PHOTO_PAIR_PROBE_HELPER = r'''
import importlib
import importlib.metadata
import os

def _distribution_version(distribution):
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None

def _is_under(path, parent):
    if not path or not parent:
        return False
    try:
        resolved_parent = os.path.normcase(os.path.abspath(parent))
        resolved_path = os.path.normcase(os.path.abspath(path))
        return os.path.commonpath((resolved_parent, resolved_path)) == resolved_parent
    except (OSError, ValueError):
        return False

def _photo_module(module_name, distribution, vendor_root=None):
    distribution_version = None if vendor_root else _distribution_version(distribution)
    try:
        module = importlib.import_module(module_name)
        location = getattr(module, '__file__', None)
        if vendor_root and not _is_under(location, vendor_root):
            raise ImportError('module did not resolve from launcher/vendor')
        version = getattr(module, '__version__', None) or distribution_version
        return {'module': module, 'imported': True,
                'version': str(version) if version else None,
                'location': location,
                'distribution_installed': bool(distribution_version),
                'error': None}
    except Exception as exc:
        return {'module': None, 'imported': False,
                'version': str(distribution_version) if distribution_version else None,
                'location': None,
                'distribution_installed': bool(distribution_version),
                'error': type(exc).__name__ + ': ' + str(exc)[:240]}

def _photo_pair_records(vendor_root=None):
    cv2 = _photo_module('cv2', 'opencv-python-headless', vendor_root)
    numpy = _photo_module('numpy', 'numpy', vendor_root)
    issues = []
    if not cv2['imported']:
        issues.append('cv2: ' + (cv2['error'] or 'import failed'))
    if not numpy['imported']:
        issues.append('numpy: ' + (numpy['error'] or 'import failed'))
    if cv2['imported']:
        for attribute in ('FaceDetectorYN', 'cvtColor'):
            if not callable(getattr(cv2['module'], attribute, None)):
                issues.append('cv2 is missing ' + attribute)
        if getattr(cv2['module'], 'COLOR_RGB2BGR', None) is None:
            issues.append('cv2 is missing COLOR_RGB2BGR')
    if numpy['imported']:
        for attribute in ('asarray', 'zeros'):
            if not callable(getattr(numpy['module'], attribute, None)):
                issues.append('numpy is missing ' + attribute)
        if getattr(numpy['module'], 'uint8', None) is None:
            issues.append('numpy is missing uint8')
    if cv2['imported'] and numpy['imported'] and not issues:
        try:
            probe = numpy['module'].zeros((1, 1, 3), dtype=numpy['module'].uint8)
            converted = cv2['module'].cvtColor(probe, cv2['module'].COLOR_RGB2BGR)
            if converted is None:
                raise RuntimeError('cvtColor returned no image')
        except Exception as exc:
            issues.append('OpenCV/NumPy operation failed: ' + type(exc).__name__ + ': ' + str(exc)[:200])
    compatible = not issues
    pair_error = '; '.join(issues) if issues else None
    pair_name = 'photo-pair (bundled)' if vendor_root else 'photo-pair (environment)'
    cv2_name = 'opencv-python-headless (bundled)' if vendor_root else 'opencv-python-headless (environment)'
    numpy_name = 'numpy (bundled)' if vendor_root else 'numpy (environment)'
    pair = {'installed': compatible, 'api_compatible': compatible,
            'any_imported': bool(cv2['imported'] or numpy['imported']),
            'error': pair_error}
    records = {
        pair_name: pair,
        cv2_name: {'installed': compatible, 'imported': cv2['imported'],
                   'api_compatible': compatible, 'distribution_installed': cv2['distribution_installed'],
                   'version': cv2['version'], 'location': cv2['location'],
                   'error': cv2['error'] or pair_error},
        numpy_name: {'installed': compatible, 'imported': numpy['imported'],
                     'api_compatible': compatible, 'distribution_installed': numpy['distribution_installed'],
                     'version': numpy['version'], 'location': numpy['location'],
                     'error': numpy['error'] or pair_error},
    }
    return records
'''

_PROBE_CODE = r'''
import importlib
import importlib.metadata
import json
import sys

request = json.loads(sys.argv[1])
runtime = request['runtime']
actual_version = '.'.join(str(part) for part in sys.version_info[:3])
version_tuple = tuple(sys.version_info[:3])
minimum_version = tuple(int(part) for part in runtime['minimum_compatible_version'].split('.'))
maximum_version = tuple(int(part) for part in runtime['maximum_compatible_version_exclusive'].split('.'))
version_compatible = minimum_version <= version_tuple < maximum_version
missing_stdlib_imports = []
for module_name in runtime['required_stdlib_imports']:
    try:
        importlib.import_module(module_name)
    except Exception:
        missing_stdlib_imports.append(module_name)
runtime_issues = []
if not version_compatible:
    runtime_issues.append('Python ' + actual_version + ' is outside the supported version range')
if missing_stdlib_imports:
    runtime_issues.append('Missing standard-library imports: ' + ', '.join(missing_stdlib_imports))
result = {'executable': sys.executable, 'python_version': actual_version, 'packages': {},
          'runtime': {'compatible': version_compatible and not missing_stdlib_imports,
                      'version_compatible': version_compatible,
                      'minimum_compatible_version': runtime['minimum_compatible_version'],
                      'maximum_compatible_version_exclusive': runtime['maximum_compatible_version_exclusive'],
                      'required_stdlib_imports': runtime['required_stdlib_imports'],
                      'missing_stdlib_imports': missing_stdlib_imports,
                      'issues': runtime_issues}}

def _metadata_version(distribution):
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None

def _core_api_issue(name, imported):
    if name == 'requests':
        if not callable(getattr(imported, 'Session', None)):
            return 'requests.Session'
    elif name == 'gmssl':
        sm4 = importlib.import_module('gmssl.sm4')
        sm2 = importlib.import_module('gmssl.sm2')
        sm3 = importlib.import_module('gmssl.sm3')
        func = importlib.import_module('gmssl.func')
        required = (
            ('gmssl.sm4.CryptSM4', callable(getattr(sm4, 'CryptSM4', None))),
            ('gmssl.sm4.SM4_ENCRYPT', hasattr(sm4, 'SM4_ENCRYPT')),
            ('gmssl.sm4.SM4_DECRYPT', hasattr(sm4, 'SM4_DECRYPT')),
            ('gmssl.sm2.CryptSM2', callable(getattr(sm2, 'CryptSM2', None))),
            ('gmssl.sm3.sm3_hash', callable(getattr(sm3, 'sm3_hash', None))),
            ('gmssl.sm3.sm3_kdf', callable(getattr(sm3, 'sm3_kdf', None))),
            ('gmssl.func.random_hex', callable(getattr(func, 'random_hex', None))),
        )
        missing = [label for label, available in required if not available]
        if missing:
            return ', '.join(missing)
    elif name == 'pillow':
        image = importlib.import_module('PIL.Image')
        draw = importlib.import_module('PIL.ImageDraw')
        ops = importlib.import_module('PIL.ImageOps')
        if not (hasattr(image, 'Image') and callable(getattr(image, 'open', None))
                and callable(getattr(image, 'new', None))
                and hasattr(getattr(image, 'Resampling', None), 'LANCZOS')
                and callable(getattr(draw, 'Draw', None))
                and callable(getattr(ops, 'exif_transpose', None))):
            return 'PIL.Image/PIL.ImageDraw/PIL.ImageOps APIs'
        probe = image.new('RGB', (1, 1))
        probe.resize((1, 1), image.Resampling.LANCZOS)
        draw.Draw(probe).point((0, 0))
        ops.exif_transpose(probe)
    return None

''' + _PHOTO_PAIR_PROBE_HELPER + r'''
for item in request['packages']:
    name = item['name']
    mode = item.get('mode', 'import')
    if mode == 'photo_pair':
        result['packages'].update(_photo_pair_records())
        continue
    distribution = item.get('distribution', name)
    distribution_version = _metadata_version(distribution)
    try:
        imported = importlib.import_module(item['module'])
        module_version = getattr(imported, '__version__', None)
        version = str(module_version or distribution_version) if (module_version or distribution_version) else None
        issue = _core_api_issue(name, imported)
        expected = item.get('expected_version')
        actual_version = distribution_version or (str(module_version) if module_version else None)
        version_ok = not expected or actual_version == expected
        compatible = issue is None and version_ok
        record = {'installed': compatible, 'version': version,
                  'distribution_installed': bool(distribution_version),
                  'api_compatible': issue is None,
                  'location': getattr(imported, '__file__', None)}
        if issue:
            record['error'] = 'Missing or incompatible API: ' + issue
        elif not version_ok:
            record['error'] = 'Requires version ' + expected
        result['packages'][name] = record
    except Exception as exc:
        result['packages'][name] = {
            'installed': False,
            'version': str(distribution_version) if distribution_version else None,
            'distribution_installed': bool(distribution_version),
            'api_compatible': False,
            'error': type(exc).__name__ + ': ' + str(exc)[:240],
        }

print(json.dumps(result, ensure_ascii=False))
'''

_VENDOR_PROBE_CODE = r'''
import json
import sys
request = json.loads(sys.argv[1])
sys.path.insert(0, request['vendor'])
result = {}
''' + _PHOTO_PAIR_PROBE_HELPER + r'''
result.update(_photo_pair_records(request['vendor']))
print(json.dumps(result, ensure_ascii=False))
'''
def _project_directory(root: Path) -> Path:
    return root / 'core' if (root / 'core').is_dir() else root


def _canonical_name(name: str) -> str:
    return re.sub(r'[-_.]+', '-', name).lower()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def default_interpreter(current: str | None = None) -> str:
    """Prefer the console interpreter paired with pythonw, when available."""
    candidate = Path(current or sys.executable).expanduser()
    if candidate.name.lower() == 'pythonw.exe':
        console = candidate.with_name('python.exe')
        if console.is_file():
            return str(console.resolve())
        discovered = shutil.which('python')
        if discovered:
            return str(Path(discovered).resolve())
    return str(candidate.resolve())


class EnvironmentService:
    def __init__(self, root: os.PathLike[str] | str):
        self.root = Path(root).resolve()
        self.app = self.root / 'launcher'
        self.project = _project_directory(self.root)
        self.data = self.root / '.launcher'
        self.vendor = self.app / 'vendor'
        self.requirements_file = self.project / 'requirements.txt'
        self.runtime_venv = self.data / 'runtime-venv'
        self._lock = threading.RLock()
        self._install = self._empty_install()
        self._thread: threading.Thread | None = None
        self._install_cancel = threading.Event()
        self._install_process: subprocess.Popen | None = None
        self._check_cache: dict[str, tuple[float, dict]] = {}
        self._check_events: dict[str, threading.Event] = {}
        self._check_errors: dict[str, str] = {}

    @staticmethod
    def _empty_install() -> dict:
        return {'running': False, 'install_id': None, 'group': None, 'phase': 'idle', 'message': '',
                'last_output': '', 'logs': [], 'returncode': None, 'started_at': None,
                'finished_at': None, 'error': None, 'required_ready': None, 'photo_ready': None,
                'photo_missing': [], 'verification': None, 'cancellable': False,
                'cancel_requested': False}

    def _requirement_rows(self) -> tuple[dict[str, dict], list[dict]]:
        if not self.requirements_file.is_file():
            raise EnvironmentError('发布包缺少 ' + self.project.name + '/requirements.txt。')
        parsed: dict[str, dict] = {}
        rows = []
        pattern = re.compile(r'^\s*([A-Za-z0-9][A-Za-z0-9_.-]*)(?:\s*(==\s*[A-Za-z0-9][A-Za-z0-9_.!+*-]*))?\s*$')
        for number, raw in enumerate(self.requirements_file.read_text(encoding='utf-8-sig').splitlines(), 1):
            text = raw.split('#', 1)[0].strip()
            if not text:
                continue
            match = pattern.fullmatch(text)
            if not match:
                raise EnvironmentError('requirements.txt 第 ' + str(number) + ' 行不是允许的固定包格式。')
            name = _canonical_name(match.group(1))
            policy = PACKAGE_POLICY.get(name)
            if policy is None:
                raise EnvironmentError('requirements.txt 中的包未列入启动器固定白名单：' + name)
            declared = name + (match.group(2).replace(' ', '') if match.group(2) else '')
            expected = policy['install'] or name
            if declared != expected:
                raise EnvironmentError(name + ' 的包约束与启动器固定规则不一致。')
            if name in parsed:
                raise EnvironmentError('requirements.txt 重复列出了包：' + name)
            parsed[name] = {'line': number, 'declared': text}
            rows.append({'name': name, 'line': number, 'declared': text})
        missing = [name for name, item in PACKAGE_POLICY.items()
                   if item['required'] and name not in parsed]
        if missing:
            raise EnvironmentError('requirements.txt 缺少必要依赖：' + ', '.join(missing))
        return parsed, rows

    def _runtime_requirements(self) -> dict:
        manifest_path = self.app / 'runtime.json'
        try:
            manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            raise EnvironmentError('无法读取 launcher/runtime.json 运行时清单。') from None
        if not isinstance(manifest, dict) or type(manifest.get('schema_version')) is not int or manifest['schema_version'] != 1:
            raise EnvironmentError('launcher/runtime.json 的清单版本不受支持。')
        runtime = manifest.get('runtime')
        if not isinstance(runtime, dict):
            raise EnvironmentError('launcher/runtime.json 缺少 runtime 配置。')
        version_pattern = re.compile(r'^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$')
        version_fields = ('minimum_compatible_version', 'maximum_compatible_version_exclusive', 'python_version')
        versions = {key: runtime.get(key) for key in version_fields}
        if any(not isinstance(value, str) or not version_pattern.fullmatch(value)
               for value in versions.values()):
            raise EnvironmentError('launcher/runtime.json 的 Python 版本格式无效。')
        minimum = tuple(int(part) for part in versions['minimum_compatible_version'].split('.'))
        maximum = tuple(int(part) for part in versions['maximum_compatible_version_exclusive'].split('.'))
        pinned = tuple(int(part) for part in versions['python_version'].split('.'))
        if not minimum < maximum or not minimum <= pinned < maximum:
            raise EnvironmentError('launcher/runtime.json 的 Python 兼容版本范围无效。')
        imports = runtime.get('required_stdlib_imports')
        import_pattern = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$')
        if (not isinstance(imports, list) or not imports
                or any(not isinstance(name, str) or not import_pattern.fullmatch(name) for name in imports)
                or len(set(imports)) != len(imports)):
            raise EnvironmentError('launcher/runtime.json 的标准库导入清单无效。')
        return {
            'minimum_compatible_version': versions['minimum_compatible_version'],
            'maximum_compatible_version_exclusive': versions['maximum_compatible_version_exclusive'],
            'required_stdlib_imports': imports,
        }

    def _resolve_interpreter(self, interpreter: str | os.PathLike[str] | None) -> Path:
        text = str(interpreter or default_interpreter()).strip()
        if not text:
            raise EnvironmentError('Python 解释器路径为空。')
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise EnvironmentError('请提供 Python 解释器的完整路径。')
        try:
            path = path.resolve(strict=True)
        except (OSError, RuntimeError):
            raise EnvironmentError('找不到 Python 解释器：' + text[:240]) from None
        if not path.is_file():
            raise EnvironmentError('所选 Python 路径不是文件。')
        name = path.name.lower()
        if not (name.startswith('python') or name.startswith('pypy')):
            raise EnvironmentError('请选择 python.exe 或 pypy.exe 解释器。')
        if os.name == 'nt' and path.suffix.lower() != '.exe':
            raise EnvironmentError('请选择 python.exe 或 pypy.exe 解释器。')
        if name == 'pythonw.exe':
            console = path.with_name('python.exe')
            if console.is_file():
                path = console.resolve()
        return path

    def _probe_specs(self, requirements: dict[str, dict]) -> list[dict]:
        specs = []
        for name, policy in PACKAGE_POLICY.items():
            if name not in requirements or not policy['required']:
                continue
            spec = {'name': name, 'module': policy['import_name'],
                    'distribution': name, 'mode': 'import'}
            if name == 'gmssl':
                spec['expected_version'] = '3.2.2'
            specs.append(spec)
        # photo_tool.py loads OpenCV and NumPy as one pair, so the probe checks
        # their APIs and a minimal operation together instead of mixing sources.
        specs.append({'name': 'photo-pair (environment)', 'mode': 'photo_pair'})
        return specs

    def _run_probe(self, executable: Path, code: str, request: dict, isolated: bool = False,
                   install_id: str | None = None) -> dict:
        flags = ['-B'] + (['-I'] if isolated else [])
        command = [str(executable), *flags, '-c', code, json.dumps(request, ensure_ascii=False)]
        if install_id:
            returncode, stdout, stderr = self._run_install_process(
                install_id, command, timeout=60, cwd=str(self.project), record_output=False,
                merge_stderr=False)
        else:
            completed = subprocess.run(
                command, cwd=str(self.project), stdin=subprocess.DEVNULL,
                capture_output=True, encoding='utf-8', errors='replace', timeout=60,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            returncode, stdout, stderr = completed.returncode, completed.stdout, completed.stderr
        if returncode:
            detail = (stderr or stdout or '').strip()[-600:]
            raise EnvironmentError('无法读取 Python 环境状态。' + (('\n' + detail) if detail else ''))
        try:
            return json.loads(stdout)
        except (ValueError, TypeError):
            raise EnvironmentError('Python 环境检查没有返回有效结果。') from None

    def _build_status(self, executable: Path, result: dict, vendor_status: dict,
                      requirement_rows: list[dict], requirements: dict[str, dict]) -> dict:
        by_name = dict(result.get('packages', {}))
        by_name.update(vendor_status)
        packages = []
        for name, policy in PACKAGE_POLICY.items():
            if not policy['required']:
                continue
            requirement = requirements.get(name)
            status = by_name.get(name, {})
            origins = []
            if requirement:
                origins.append({'file': self.project.name + '/requirements.txt', 'line': requirement['line']})
            for source_path in SOURCE_IMPORTS[name]:
                if source_path.startswith('launcher/'):
                    origins.append({'file': source_path})
                else:
                    origins.append({'file': self.project.name + '/' + source_path})
            packages.append({
                'id': name,
                'name': name,
                'import_name': policy['import_name'],
                'version': status.get('version'),
                'installed': bool(status.get('installed')),
                'distribution_installed': bool(status.get('distribution_installed')),
                'api_compatible': status.get('api_compatible'),
                'required': True,
                'group': policy.get('group', 'core'),
                'installable': bool(policy['install']),
                'source': 'environment',
                'requirement': requirement['declared'] if requirement else None,
                'requirement_line': requirement['line'] if requirement else None,
                'origins': origins,
                'explanation': policy['role'],
                'error': status.get('error'),
            })

        environment_pair = by_name.get('photo-pair (environment)', {})
        bundled_pair = by_name.get('photo-pair (bundled)', {})
        environment_cv2 = by_name.get('opencv-python-headless (environment)', {})
        environment_numpy = by_name.get('numpy (environment)', {})
        bundled_cv2 = by_name.get('opencv-python-headless (bundled)', {})
        bundled_numpy = by_name.get('numpy (bundled)', {})
        if environment_pair.get('installed'):
            photo_source = 'environment'
        elif bundled_pair.get('installed'):
            photo_source = 'vendor'
        elif environment_pair.get('any_imported'):
            photo_source = 'environment'
        elif bundled_pair.get('any_imported'):
            photo_source = 'vendor'
        else:
            photo_source = 'environment'
        selected_pair = environment_pair if photo_source == 'environment' else bundled_pair
        selected_modules = ((environment_cv2, environment_numpy) if photo_source == 'environment'
                            else (bundled_cv2, bundled_numpy))
        for package_id, name, import_name, status, vendor_path in (
            ('opencv-python-headless', 'opencv-python-headless', 'cv2', selected_modules[0], 'cv2'),
            ('numpy', 'numpy', 'numpy', selected_modules[1], 'numpy'),
        ):
            origins = ([{'file': 'launcher/vendor/' + vendor_path}, {'file': 'launcher/photo_tool.py'}]
                       if photo_source == 'vendor'
                       else [{'file': 'photo_tool.py runtime'}])
            packages.append({
                'id': package_id,
                'name': name,
                'import_name': import_name,
                'version': status.get('version'),
                'installed': bool(selected_pair.get('installed')),
                'distribution_installed': bool(status.get('distribution_installed')),
                'api_compatible': bool(selected_pair.get('api_compatible')),
                'required': False,
                'group': 'photo',
                'installable': True,
                'source': photo_source,
                'requirement': None,
                'requirement_line': None,
                'origins': origins,
                'explanation': '用于在本地识别人脸位置与关键点（无需人脸核验时可跳过）。',
                'error': None if selected_pair.get('installed') else (status.get('error') or selected_pair.get('error')),
            })

        pillow_ready = bool(by_name.get('pillow', {}).get('installed'))
        pair_ready = bool(selected_pair.get('installed'))
        photo_missing = []
        if not pillow_ready:
            photo_missing.append('pillow')
        if not pair_ready:
            photo_missing.extend(['opencv-python-headless', 'numpy'])
        photo_ready = not photo_missing
        missing_packages = [package['id'] for package in packages
                            if package['required'] and not package['installed']]
        runtime_status = result.get('runtime', {})
        runtime_compatible = bool(runtime_status.get('version_compatible'))
        missing_stdlib_imports = list(runtime_status.get('missing_stdlib_imports', []))
        runtime_ready = bool(runtime_status.get('compatible'))
        runtime_issues = list(runtime_status.get('issues', []))
        if not runtime_ready and not runtime_issues:
            runtime_issues.append('Python runtime did not pass compatibility checks')
        missing_required = [*missing_packages, *runtime_issues]
        required_ready = not missing_required
        photo_sources = ({'cv2': photo_source, 'numpy': photo_source} if pair_ready
                         else {'cv2': None, 'numpy': None})
        return {
            'ok': required_ready,
            'interpreter': str(executable),
            'python_version': result.get('python_version'),
            'runtime_ready': runtime_ready,
            'runtime_compatible': runtime_compatible,
            'required_stdlib_imports': list(runtime_status.get('required_stdlib_imports', [])),
            'missing_stdlib_imports': missing_stdlib_imports,
            'runtime_issues': runtime_issues,
            'checked_at': _utc_now(),
            'required_ready': required_ready,
            'photo_ready': photo_ready,
            'photo_missing': photo_missing,
            'vendor_photo_ready': bool(bundled_pair.get('installed')),
            'photo_sources': photo_sources,
            'missing_required': missing_required,
            'packages': packages,
            'requirements': requirement_rows,
            'install_target': str(self.runtime_venv),
            'mirrors': [dict(item) for item in MIRRORS.values()],
            'install': self.install_status(),
        }

    def check(self, interpreter: str | os.PathLike[str] | None = None, force: bool = False,
              _install_id: str | None = None) -> dict:
        '''Inspect one Python environment without changing it; cache briefly for UI polling.'''
        requirements, requirement_rows = self._requirement_rows()
        runtime_requirements = self._runtime_requirements()
        try:
            executable = self._resolve_interpreter(interpreter)
        except OSError as exc:
            raise EnvironmentError('无法启动所选 Python：' + str(exc)[:300]) from None
        key = str(executable)
        event = None
        wait_for = False
        with self._lock:
            event = self._check_events.get(key)
            if event is not None:
                wait_for = True
            else:
                cached = self._check_cache.get(key)
                if not force and cached and time.monotonic() - cached[0] < 5:
                    status = copy.deepcopy(cached[1])
                    status['install'] = self.install_status()
                    return status
                event = threading.Event()
                self._check_events[key] = event
                self._check_errors.pop(key, None)
        if wait_for:
            deadline = time.monotonic() + 65
            while not event.wait(.2):
                if _install_id:
                    self._raise_if_cancelled(_install_id)
                if time.monotonic() >= deadline:
                    raise EnvironmentError('另一个环境检查仍在运行，请稍后重试。')
            with self._lock:
                cached = self._check_cache.get(key)
                if cached:
                    status = copy.deepcopy(cached[1])
                    status['install'] = self.install_status()
                    return status
                raise EnvironmentError(self._check_errors.get(key, '环境检查失败。'))

        status = None
        failure = None
        try:
            request = {'packages': self._probe_specs(requirements), 'runtime': runtime_requirements}
            result = self._run_probe(executable, _PROBE_CODE, request, install_id=_install_id)
            vendor_result = self._run_probe(executable, _VENDOR_PROBE_CODE,
                                            {'vendor': str(self.vendor.resolve())}, isolated=True,
                                            install_id=_install_id)
            status = self._build_status(executable, result, vendor_result,
                                        requirement_rows, requirements)
        except subprocess.TimeoutExpired:
            failure = EnvironmentError('检查 Python 环境超时，请稍后重试。')
        except OSError as exc:
            failure = EnvironmentError('无法启动所选 Python：' + str(exc)[:300])
        except Exception as exc:
            failure = exc
        finally:
            with self._lock:
                if status is not None:
                    self._check_cache[key] = (time.monotonic(), copy.deepcopy(status))
                    self._check_errors.pop(key, None)
                else:
                    self._check_errors[key] = str(failure) if failure else '环境检查失败。'
                completed_event = self._check_events.pop(key, None)
                if completed_event:
                    completed_event.set()
        if failure is not None:
            if isinstance(failure, EnvironmentError):
                raise failure from None
            raise failure
        with self._lock:
            status['install'] = self.install_status()
        return status

    def install_status(self, *, include_logs=True) -> dict:
        with self._lock:
            status = dict(self._install)
            if include_logs:
                status['logs'] = list(self._install.get('logs', []))
            else:
                status.pop('logs', None)
            status['photo_missing'] = list(self._install.get('photo_missing', []))
            status['verification'] = copy.deepcopy(self._install.get('verification'))
            return status

    def cached_status(self, interpreter: str | os.PathLike[str] | None = None) -> dict | None:
        """Return the last inspection even when stale, for progress-only polling."""
        executable = self._resolve_interpreter(interpreter)
        with self._lock:
            cached = self._check_cache.get(str(executable))
            if not cached:
                return None
            status = copy.deepcopy(cached[1])
            status['install'] = self.install_status()
            return status

    def _set_install(self, **changes) -> None:
        with self._lock:
            line = changes.get('last_output')
            if line:
                logs = list(self._install.get('logs', []))
                logs.append(str(line)[-1000:])
                self._install['logs'] = logs[-100:]
            self._install.update(changes)

    def _raise_if_cancelled(self, install_id: str) -> None:
        with self._lock:
            cancelled = (self._install.get('install_id') != install_id
                         or self._install_cancel.is_set())
        if cancelled:
            raise _InstallCancelled()

    @staticmethod
    def _terminate_process(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        try:
            process.terminate()
        except OSError:
            pass
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)

    def _run_install_process(self, install_id: str, command: list[str], timeout: int,
                             *, cwd: str | None = None, env: dict | None = None,
                             record_output: bool = True,
                             merge_stderr: bool = True) -> tuple[int, str, str]:
        self._raise_if_cancelled(install_id)
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
            text=True, encoding='utf-8', errors='replace', bufsize=1,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        with self._lock:
            stale = self._install.get('install_id') != install_id
            if not stale:
                self._install_process = process
            cancelled = stale or self._install_cancel.is_set()
        if cancelled:
            self._terminate_process(process)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            raise _InstallCancelled()

        output_lines: list[str] = []
        error_lines: list[str] = []
        output_lock = threading.Lock()

        def collect_stream(stream, lines: list[str], log_output: bool = False) -> None:
            try:
                for line in stream:
                    message = line.rstrip()
                    if not message:
                        continue
                    with output_lock:
                        lines.append(message)
                        del lines[:-100]
                    if log_output and record_output:
                        self._set_install(last_output=message[-240:])
            except (OSError, ValueError):
                pass

        readers = [threading.Thread(target=collect_stream, args=(process.stdout, output_lines, True),
                                    name='environment-output', daemon=True)]
        if process.stderr is not None:
            readers.append(threading.Thread(target=collect_stream, args=(process.stderr, error_lines),
                                            name='environment-error-output', daemon=True))
        for reader in readers:
            reader.start()
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                self._raise_if_cancelled(install_id)
                if time.monotonic() >= deadline:
                    self._terminate_process(process)
                    raise EnvironmentError('依赖安装超过时限，已停止。')
                self._install_cancel.wait(.2)
            for reader in readers:
                reader.join(timeout=3)
            self._raise_if_cancelled(install_id)
            with output_lock:
                output = chr(10).join(output_lines)
                errors = chr(10).join(error_lines)
            return int(process.returncode or 0), output, errors
        finally:
            if process.poll() is None:
                self._terminate_process(process)
            for reader in readers:
                reader.join(timeout=1)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            with self._lock:
                if self._install_process is process:
                    self._install_process = None

    def cancel_install(self, install_id: str | None = None) -> dict:
        process = None
        accepted = False
        with self._lock:
            current_id = self._install.get('install_id')
            if (self._install.get('running') and self._install.get('cancellable')
                    and (install_id is None or install_id == current_id)):
                self._install_cancel.set()
                self._install.update(cancel_requested=True, cancellable=False,
                                     message='正在停止依赖安装…')
                process = self._install_process
                accepted = True
        if process is not None:
            self._terminate_process(process)
        return {'accepted': accepted, 'install': self.install_status()}

    def start_install(self, source: str = 'tuna', interpreter: str | None = None,
                      on_complete=None, group: str = 'core') -> dict:
        """Install one fixed dependency group into the copy-local runtime venv."""
        if source not in MIRRORS:
            raise EnvironmentError('软件源选项无效。')
        if group not in ('core', 'photo'):
            raise EnvironmentError('依赖分组无效。')
        executable = self._resolve_interpreter(interpreter)
        self._requirement_rows()
        with self._lock:
            if self._install.get('running'):
                raise EnvironmentError('依赖安装已经在进行中。')
            self._install_cancel = threading.Event()
            self._install_process = None
            self._install = {
                'running': True, 'install_id': uuid.uuid4().hex, 'group': group, 'phase': 'checking',
                'message': '正在检查当前 Python 环境', 'last_output': '', 'logs': [], 'returncode': None,
                'started_at': _utc_now(), 'finished_at': None, 'error': None,
                'required_ready': None, 'photo_ready': None, 'photo_missing': [], 'verification': None,
                'cancellable': True, 'cancel_requested': False,
            }
            install_id = self._install['install_id']
            self._thread = threading.Thread(
                target=self._install_worker,
                args=(install_id, executable, source, group, on_complete),
                name='environment-install', daemon=True)
            self._thread.start()
        return {'accepted': True, 'install_id': install_id, 'install': self.install_status()}

    def _runtime_interpreter(self) -> Path:
        target = self.runtime_venv
        data_root = self.data.resolve()
        if target.is_symlink() or (hasattr(target, 'is_junction') and target.is_junction()):
            raise EnvironmentError('隔离环境目录不能是链接。')
        if target.exists():
            resolved = target.resolve()
            if not resolved.is_relative_to(data_root):
                raise EnvironmentError('隔离环境目录必须位于 .launcher 内。')
        if os.name == 'nt':
            return target / 'Scripts' / 'python.exe'
        return target / 'bin' / 'python'

    def _install_args(self, status: dict, group: str) -> list[str]:
        by_id = {package['id']: package for package in status.get('packages', [])}
        args = []
        for name, policy in PACKAGE_POLICY.items():
            if policy['required'] and not by_id.get(name, {}).get('installed'):
                args.append(policy['install'])
        if group == 'photo':
            missing = set(status.get('photo_missing', []))
            if 'pillow' in missing:
                args.append(PACKAGE_POLICY['pillow']['install'])
            for name in PHOTO_INSTALLS:
                if name in missing:
                    args.append(name)
        return list(dict.fromkeys(arg for arg in args if arg))

    def _force_reinstall_needed(self, status: dict, package_args: list[str]) -> bool:
        by_id = {package['id']: package for package in status.get('packages', [])}
        selected_ids = {
            name for name, policy in PACKAGE_POLICY.items()
            if policy['install'] and policy['install'] in package_args
        }
        selected_ids.update(name for name in PHOTO_INSTALLS if name in package_args)
        return any(by_id.get(name, {}).get('distribution_installed')
                   and not by_id.get(name, {}).get('installed')
                   for name in selected_ids)

    def _install_worker(self, install_id: str, base: Path, source: str,
                        group: str, on_complete) -> None:
        success = False
        cancelled = False
        installed_interpreter = None
        error = None
        returncode = 1
        already_ready = False
        verification = None
        staging_venv = None
        try:
            self._raise_if_cancelled(install_id)
            current = self.check(str(base), force=True, _install_id=install_id)
            self._raise_if_cancelled(install_id)
            if not current.get('runtime_ready'):
                raise EnvironmentError('所选 Python 不符合运行时要求。' +
                                       (('\n' + '；'.join(current.get('runtime_issues', [])))
                                        if current.get('runtime_issues') else ''))
            group_ready = current['required_ready'] and (group == 'core' or current['photo_ready'])
            if group_ready:
                success = True
                already_ready = True
                verification = current
                installed_interpreter = str(base.resolve())
                returncode = 0
                return

            target = self._runtime_interpreter()
            if target.is_file():
                self._set_install(phase='checking', message='正在检查当前 Python 环境')
                target_status = self.check(str(target), force=True, _install_id=install_id)
                self._raise_if_cancelled(install_id)
                if not target_status.get('runtime_ready'):
                    raise EnvironmentError('已有隔离环境不符合运行时要求。' +
                                           (('\n' + '；'.join(target_status.get('runtime_issues', [])))
                                            if target_status.get('runtime_issues') else ''))
                target_group_ready = target_status['required_ready'] and (group == 'core' or target_status['photo_ready'])
                if target_group_ready:
                    success = True
                    installed_interpreter = str(target.resolve())
                    verification = target_status
                    returncode = 0
                    return
            else:
                if self.runtime_venv.exists():
                    # A partial or non-standard runtime may contain user data. Never
                    # run venv over it or remove it as a repair strategy.
                    raise EnvironmentError('隔离环境创建后没有找到 Python 解释器。')
                self.data.mkdir(parents=True, exist_ok=True)
                staging_venv = self.data / ('.runtime-venv-' + install_id + '.tmp')
                if staging_venv.exists():
                    raise EnvironmentError('隔离环境暂存目录已存在。')
                self._set_install(phase='creating-venv', message='正在创建副本内的隔离 Python 环境')
                creation_code, creation_output, _ = self._run_install_process(
                    install_id, [str(base), '-m', 'venv', str(staging_venv)],
                    timeout=300, cwd=str(self.root))
                if creation_code:
                    detail = creation_output.strip()[-900:]
                    raise EnvironmentError('创建隔离环境失败。' + ((chr(10) + detail) if detail else ''))
                stage_python = (staging_venv / 'Scripts' / 'python.exe' if os.name == 'nt'
                                else staging_venv / 'bin' / 'python')
                if not stage_python.is_file():
                    raise EnvironmentError('隔离环境创建后没有找到 Python 解释器。')
                self._raise_if_cancelled(install_id)
                staging_venv.rename(self.runtime_venv)
                staging_venv = None
                if not target.is_file():
                    raise EnvironmentError('隔离环境创建后没有找到 Python 解释器。')
                target_status = self.check(str(target), force=True, _install_id=install_id)
                self._raise_if_cancelled(install_id)
                if not target_status.get('runtime_ready'):
                    raise EnvironmentError('新建隔离环境不符合运行时要求。' +
                                           (('\n' + '；'.join(target_status.get('runtime_issues', [])))
                                            if target_status.get('runtime_issues') else ''))

            package_args = self._install_args(target_status, group)
            if not package_args:
                missing = target_status['missing_required'] or target_status.get('photo_missing', [])
                raise EnvironmentError('安装后仍有必要依赖不可用：' + ', '.join(missing))
            mirror = MIRRORS[source]
            install_options = ['--upgrade']
            if self._force_reinstall_needed(target_status, package_args):
                install_options.append('--force-reinstall')
            command = [str(target), '-m', 'pip', '--isolated', 'install', '--disable-pip-version-check',
                       '--no-input', *install_options, '--index-url', mirror['url'], *package_args]
            self._set_install(phase='installing', message='正在从' + mirror['label'] + '安装固定依赖')
            env = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith('PIP_') and key.upper() not in ('PYTHONPATH', 'PYTHONHOME')}
            env.update(PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK='1', PIP_NO_INPUT='1',
                       PYTHONUTF8='1', PYTHONUNBUFFERED='1')
            returncode, output, _ = self._run_install_process(
                install_id, command, timeout=3600, cwd=str(self.root), env=env)
            if returncode:
                detail = output[-900:]
                raise EnvironmentError('pip 安装失败。' + ((chr(10) + detail) if detail else ''))
            self._set_install(phase='verifying', message='正在验证隔离环境中的依赖')
            verification = self.check(str(target), force=True, _install_id=install_id)
            self._raise_if_cancelled(install_id)
            if not verification['required_ready']:
                raise EnvironmentError('安装后仍有必要依赖不可用：' + ', '.join(verification['missing_required']))
            if group == 'photo' and not verification['photo_ready']:
                raise EnvironmentError('安装后仍有必要依赖不可用：' + ', '.join(verification['photo_missing']))
            success = True
            installed_interpreter = str(target.resolve())
            returncode = 0
        except _InstallCancelled:
            cancelled = True
        except (EnvironmentError, subprocess.TimeoutExpired, OSError) as exc:
            error = str(exc)[:1200]
        except Exception as exc:  # keep asynchronous failures presentable
            error = '依赖安装遇到内部错误：' + type(exc).__name__ + ': ' + str(exc)[:500]
        finally:
            if staging_venv is not None:
                try:
                    data_root = self.data.resolve()
                    if staging_venv.is_symlink():
                        staging_venv.unlink()
                    elif (hasattr(staging_venv, 'is_junction') and staging_venv.is_junction()):
                        staging_venv.rmdir()
                    elif staging_venv.exists() and staging_venv.resolve().parent == data_root:
                        shutil.rmtree(staging_venv)
                except OSError:
                    pass
            with self._lock:
                if self._install.get('install_id') == install_id:
                    cancelled = cancelled or self._install_cancel.is_set()
                    self._install['cancellable'] = False
            if cancelled:
                success = False
                installed_interpreter = None
                error = '已取消依赖安装；当前 Python 选择保持不变，可重新尝试。'
                returncode = None
            summary = None
            if verification is not None:
                summary = {
                    'required_ready': bool(verification.get('required_ready')),
                    'photo_ready': bool(verification.get('photo_ready')),
                    'photo_missing': list(verification.get('photo_missing', [])),
                }
            if on_complete:
                try:
                    on_complete(success, installed_interpreter, error)
                except Exception as exc:
                    success = False
                    returncode = 1
                    error = '隔离环境已创建，但无法保存新的 Python 选择：' + str(exc)[:500]
            final_message = ('当前 Python 已满足必要依赖，无需安装。' if success and already_ready else
                             '隔离环境已就绪' if success else (error or '依赖安装失败'))
            self._set_install(running=False, phase='cancelled' if cancelled else 'complete' if success else 'failed',
                              message=final_message, returncode=returncode,
                              finished_at=_utc_now(), error=None if success or cancelled else error,
                              required_ready=summary['required_ready'] if summary else False,
                              photo_ready=summary['photo_ready'] if summary else False,
                              photo_missing=summary['photo_missing'] if summary else [],
                              verification=summary, cancellable=False,
                              cancel_requested=cancelled)
