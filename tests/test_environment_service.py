import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'launcher'))

import environment_service


class EnvironmentServiceTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        (self.root / 'launcher').mkdir()
        (self.root / 'core').mkdir()
        (self.root / 'core' / 'requirements.txt').write_text(
            'requests\ngmssl==3.2.2\npillow\n', encoding='utf-8')
        self.service = environment_service.EnvironmentService(self.root)
        self.write_runtime_manifest()

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_runtime_manifest(self, *, minimum='3.10.0', maximum='3.14.0',
                               pinned='3.13.17', imports=None, schema=1):
        manifest = {
            'schema_version': schema,
            'runtime': {
                'minimum_compatible_version': minimum,
                'maximum_compatible_version_exclusive': maximum,
                'python_version': pinned,
                'required_stdlib_imports': imports or ['tkinter', 'venv', 'ssl'],
            },
        }
        (self.root / 'launcher' / 'runtime.json').write_text(
            json.dumps(manifest), encoding='utf-8')

    def wait_for_install(self, install_id, phase):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.service.install_status()
            if status['install_id'] == install_id and status['phase'] == phase and not status['running']:
                return status
            time.sleep(.01)
        self.fail('installation did not reach phase ' + phase)

    def test_check_uses_runtime_manifest_version_and_import_requirements(self):
        self.write_runtime_manifest(minimum='99.0.0', maximum='100.0.0', pinned='99.0.0',
                                    imports=['sys', 'missing_test_stdlib_module'])

        status = self.service.check(sys.executable, force=True)

        self.assertFalse(status['runtime_ready'])
        self.assertFalse(status['runtime_compatible'])
        self.assertEqual(status['required_stdlib_imports'], ['sys', 'missing_test_stdlib_module'])
        self.assertEqual(status['missing_stdlib_imports'], ['missing_test_stdlib_module'])
        self.assertFalse(status['ok'])

    def test_runtime_version_minimum_is_inclusive_and_maximum_is_exclusive(self):
        current = '.'.join(str(part) for part in sys.version_info[:3])
        self.write_runtime_manifest(minimum=current, maximum='99.0.0', pinned=current, imports=['sys'])
        supported = self.service.check(sys.executable, force=True)
        self.assertTrue(supported['runtime_ready'])
        self.assertTrue(supported['runtime_compatible'])

        self.write_runtime_manifest(minimum='0.0.0', maximum=current, pinned='0.1.0', imports=['sys'])
        unsupported = self.service.check(sys.executable, force=True)
        self.assertFalse(unsupported['runtime_ready'])
        self.assertFalse(unsupported['runtime_compatible'])
        self.assertEqual(unsupported['missing_stdlib_imports'], [])

    def test_runtime_manifest_rejects_unsupported_schema_and_invalid_ranges(self):
        self.write_runtime_manifest(schema=2)
        with self.assertRaises(environment_service.EnvironmentError):
            self.service._runtime_requirements()

        self.write_runtime_manifest(minimum='3.14.0', maximum='3.14.0', pinned='3.14.0')
        with self.assertRaises(environment_service.EnvironmentError):
            self.service._runtime_requirements()

    def test_cancel_terminates_the_active_child_process(self):
        install_id = 'simulated-child'
        self.service._install = {
            **self.service._empty_install(),
            'running': True,
            'install_id': install_id,
            'cancellable': True,
        }
        result = {}

        def run_child():
            try:
                self.service._run_install_process(
                    install_id,
                    [sys.executable, '-c', 'import time; time.sleep(30)'],
                    timeout=60,
                    record_output=False,
                )
            except BaseException as exc:
                result['error'] = exc

        worker = threading.Thread(target=run_child)
        worker.start()
        deadline = time.monotonic() + 5
        while self.service._install_process is None and time.monotonic() < deadline:
            time.sleep(.01)

        stale_cancel = self.service.cancel_install('stale-id')
        self.assertFalse(stale_cancel['accepted'])
        cancelled = self.service.cancel_install(install_id)
        worker.join(5)

        self.assertTrue(cancelled['accepted'])
        self.assertFalse(worker.is_alive())
        self.assertIsInstance(result.get('error'), environment_service._InstallCancelled)
        self.assertTrue(cancelled['install']['cancel_requested'])

    def test_cancelled_setup_keeps_selected_interpreter_and_can_be_retried(self):
        base = Path(sys.executable).resolve()
        state = {'block_venv': True, 'pip_ready': False}
        entered_staging = threading.Event()
        selected = {'interpreter': str(base)}
        completions = []

        def fake_check(interpreter, force=False, _install_id=None):
            target = self.service._runtime_interpreter()
            is_target = Path(interpreter).resolve() == target.resolve()
            ready = is_target and state['pip_ready']
            missing = [] if ready else ['requests', 'gmssl', 'pillow']
            return {
                'runtime_ready': True,
                'runtime_issues': [],
                'required_ready': ready,
                'photo_ready': False,
                'photo_missing': ['pillow', 'opencv-python-headless', 'numpy'],
                'missing_required': missing,
                'packages': [
                    {'id': name, 'installed': ready, 'distribution_installed': False}
                    for name in ('requests', 'gmssl', 'pillow')
                ],
            }

        def fake_process(install_id, command, timeout, **kwargs):
            if 'venv' in command:
                stage = Path(command[-1])
                executable = (stage / 'Scripts' / 'python.exe' if environment_service.os.name == 'nt'
                              else stage / 'bin' / 'python')
                executable.parent.mkdir(parents=True)
                executable.write_text('synthetic interpreter', encoding='utf-8')
                if state['block_venv']:
                    state['block_venv'] = False
                    entered_staging.set()
                    if not self.service._install_cancel.wait(5):
                        raise AssertionError('test cancellation did not reach the worker')
                    raise environment_service._InstallCancelled()
                return 0, 'synthetic venv created', ''
            if 'pip' in command:
                state['pip_ready'] = True
                return 0, 'synthetic dependencies installed', ''
            raise AssertionError('unexpected simulated command')

        self.service.check = fake_check
        self.service._run_install_process = fake_process

        def on_complete(success, interpreter, error):
            completions.append((success, interpreter, error))
            if success:
                selected['interpreter'] = interpreter

        first = self.service.start_install(interpreter=str(base), on_complete=on_complete)
        self.assertTrue(entered_staging.wait(5))
        cancel_result = self.service.cancel_install(first['install_id'])
        first_status = self.wait_for_install(first['install_id'], 'cancelled')

        self.assertTrue(cancel_result['accepted'])
        self.assertEqual(selected['interpreter'], str(base))
        self.assertFalse((self.root / '.launcher' / 'runtime-venv').exists())
        self.assertFalse(list((self.root / '.launcher').glob('.runtime-venv-*.tmp')))
        self.assertEqual(completions[0][0], False)
        self.assertTrue(first_status['cancel_requested'])
        self.assertFalse(first_status['cancellable'])

        state['pip_ready'] = False
        second = self.service.start_install(interpreter=str(base), on_complete=on_complete)
        second_status = self.wait_for_install(second['install_id'], 'complete')

        self.assertEqual(len(completions), 2)
        self.assertTrue(completions[1][0])
        self.assertEqual(selected['interpreter'], str(self.service._runtime_interpreter().resolve()))
        self.assertFalse(second_status['cancel_requested'])
        self.assertFalse(second_status['cancellable'])


if __name__ == '__main__':
    unittest.main()
