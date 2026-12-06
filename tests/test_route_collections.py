import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'launcher'))

from route_collections import RouteCollections


def route_data(offset=0):
    return {'data': {
        'duration': 20, 'recordMileage': 0.1 + offset, 'recodeCadence': 180,
        'recodePace': 3.3, 'recodeDislikes': 0, 'manageList': [],
        'pointsList': [
            {'point': '116.0000,39.0000', 'runTime': 0, 'runMileage': 0,
             'runStep': 0, 'speed': 0},
            {'point': '116.0005,39.0000', 'runTime': 10, 'runMileage': 0.05,
             'runStep': 15, 'speed': 1},
            {'point': '116.0010,39.0000', 'runTime': 20, 'runMileage': 0.1,
             'runStep': 30, 'speed': 1},
        ],
    }}


def config_text(*, name='测试学校', edition='3.6.7', host='http://school.test:9008/m-api',
                platform='android'):
    return f'''[Yun]
yun_host = https://sports.test:8085/api
school_host = {host}
school_id = school-42
school_name = {name}
platform = {platform}
app_edition = {edition}

[Run]
task_id = task-7
table_position_jitter_m = 0
table_duration_jitter_ratio = 0
table_cadence_jitter_spm = 0
'''


class RouteCollectionsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.collections = RouteCollections(Path(self.temp.name) / 'launcher-data')
        self.config = config_text()
        self.scope = self.collections.scope_for(self.config)
        self.task_id = 'task-7'

    def import_route(self, scope, name, data):
        return self.collections.import_routes(scope, self.task_id, [
            {'name': name, 'content': data, 'provenance': {'source': 'test'}}
        ])['imported'][0]

    def test_importing_the_same_source_twice_keeps_one_favorite(self):
        data = route_data()
        first = self.import_route(self.scope, 'first.json', data)
        duplicate = self.import_route(self.scope, 'renamed-copy.json', data)

        self.assertFalse(first['duplicate'])
        self.assertTrue(duplicate['duplicate'])
        self.assertEqual(first['route_id'], duplicate['route_id'])
        self.assertEqual([item['name'] for item in self.collections.list(self.scope, self.task_id)['routes']],
                         ['first.json'])

    def test_list_does_not_delete_unregistered_route_files(self):
        item = self.import_route(self.scope, 'kept.json', route_data())
        directory = self.collections.routes_dir(self.scope, self.task_id)
        directory.mkdir(parents=True, exist_ok=True)
        unrelated = directory / 'unregistered.json'
        unrelated.write_text('{"keep": true}', encoding='utf-8')

        self.collections.list(self.scope, self.task_id)

        self.assertEqual(unrelated.read_text(encoding='utf-8'), '{"keep": true}')
        self.assertFalse((directory / (item['route_id'] + '.json')).exists())

    def test_path_for_materializes_only_the_requested_route(self):
        item = self.import_route(self.scope, 'kept.json', route_data())
        directory = self.collections.routes_dir(self.scope, self.task_id)
        directory.mkdir(parents=True, exist_ok=True)
        unrelated = directory / 'unregistered.json'
        unrelated.write_text('{"keep": true}', encoding='utf-8')

        path = self.collections.path_for(self.scope, self.task_id, item['route_id'])

        self.assertTrue(path.is_file())
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), route_data())
        self.assertTrue(unrelated.exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows long-path behavior')
    def test_windows_long_paths_remain_usable(self):
        directory = Path('\\\\?\\' + self.temp.name)
        for index in range(12):
            directory /= f'long-directory-{index:02d}-abcdefghijk'
        directory.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, Path('\\\\?\\' + self.temp.name))
        collections = RouteCollections(directory / 'data')
        scope = collections.scope_for(self.config)
        item = collections.import_routes(scope, self.task_id, [
            {'name': 'long-path.json', 'content': route_data()}
        ])['imported'][0]

        path = collections.path_for(scope, self.task_id, item['route_id'])

        self.assertGreater(len(str(path)), 260)
        self.assertTrue(path.is_file())
        self.assertEqual(len(collections.list(scope, self.task_id)['routes']), 1)

    def test_random_select_reads_only_the_chosen_blob(self):
        first = self.import_route(self.scope, 'first.json', route_data())
        second = self.import_route(self.scope, 'second.json', route_data(offset=0.2))
        original_read = self.collections._read_blob

        with patch.object(self.collections, '_read_blob', wraps=original_read) as read_blob:
            with patch('route_collections.secrets.choice', side_effect=lambda records: records[-1]):
                chosen = self.collections.select_route(self.scope, self.task_id)

        self.assertEqual(chosen['route_id'], second['route_id'])
        self.assertNotEqual(chosen['route_id'], first['route_id'])
        self.assertEqual(read_blob.call_count, 1)
        self.assertEqual(chosen['raw'], original_read(self.scope, chosen['content_sha256']))

    def test_delete_undo_and_failed_mutations_leave_consistent_manifest(self):
        item = self.import_route(self.scope, 'undo.json', route_data())
        deleted = self.collections.delete(self.scope, self.task_id, [item['route_id']])
        operation_id = deleted['operation_id']

        with patch.object(self.collections, '_write_manifest', side_effect=OSError('synthetic write failure')):
            with self.assertRaises(OSError):
                self.collections.undo(self.scope, self.task_id, operation_id)

        pending = self.collections.list(self.scope, self.task_id)
        self.assertEqual(pending['routes'], [])
        self.assertEqual(pending['pending_deletions'][0]['operation_id'], operation_id)
        restored = self.collections.undo(self.scope, self.task_id, operation_id)
        self.assertEqual([route['route_id'] for route in restored['routes']], [item['route_id']])

    def test_import_write_failure_does_not_publish_partial_routes(self):
        self.import_route(self.scope, 'existing.json', route_data())

        with patch.object(self.collections, '_write_manifest', side_effect=OSError('synthetic write failure')):
            with self.assertRaises(OSError):
                self.import_route(self.scope, 'uncommitted.json', route_data(offset=0.4))

        self.assertEqual(len(self.collections.list(self.scope, self.task_id)['routes']), 1)

    def test_rename_read_failure_does_not_commit_a_partial_change(self):
        item = self.import_route(self.scope, 'before.json', route_data())
        manifest_path = self.collections._manifest_path(self.scope, self.task_id)
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        content_id = manifest['routes'][0]['content_sha256']
        self.collections._blob_path(self.scope, content_id).write_bytes(b'corrupt blob')

        with self.assertRaises(ValueError):
            self.collections.rename(self.scope, self.task_id, item['route_id'], 'after.json')

        saved = json.loads(manifest_path.read_text(encoding='utf-8'))
        self.assertEqual(saved['routes'][0]['name'], 'before.json')

    def test_stable_scope_migrates_and_merges_old_routes_preferences_and_undo(self):
        old_config = config_text()
        new_config = config_text(name='改名后的学校', edition='9.9.9',
                                 host='https://school.test:9008/v3', platform='ios')
        stable_scope = self.collections.account_scope(old_config)
        self.assertEqual(stable_scope, self.collections.account_scope(new_config))
        legacy_scope = self.collections.legacy_account_scope(old_config)

        old_active = self.import_route(legacy_scope, 'old-active.json', route_data())
        old_pending = self.import_route(legacy_scope, 'old-pending.json', route_data(offset=0.3))
        old_delete = self.collections.delete(self.collections.legacy_account_scope(old_config),
                                             self.task_id, [old_pending['route_id']])
        self.collections.set_preferences(legacy_scope, self.task_id, old_active['route_id'])
        new_route = self.import_route(stable_scope, 'new-route.json', route_data(offset=0.6))
        old_manifest_before = self.collections._manifest_path(legacy_scope, self.task_id).read_bytes()

        self.collections._migrated_scopes.clear()
        self.assertEqual(self.collections.scope_for(old_config), stable_scope)
        self.assertEqual(self.collections.scope_for(new_config), stable_scope)
        merged = self.collections.list(stable_scope, self.task_id)
        self.assertEqual({route['route_id'] for route in merged['routes']},
                         {old_active['route_id'], new_route['route_id']})
        self.assertEqual(merged['pending_deletions'][0]['operation_id'], old_delete['operation_id'])
        self.assertEqual(self.collections.get_preferences(stable_scope, self.task_id)['selected_route_id'],
                         old_active['route_id'])
        self.assertEqual(self.collections._manifest_path(legacy_scope, self.task_id).read_bytes(),
                         old_manifest_before)
        restored = self.collections.undo(stable_scope, self.task_id, old_delete['operation_id'])
        self.assertIn(old_pending['route_id'], {route['route_id'] for route in restored['routes']})

    def test_scope_migration_imports_legacy_json_without_overwriting_it(self):
        legacy_scope = self.collections.legacy_account_scope(self.config)
        task_hash = self.collections._task_root(legacy_scope, self.task_id).name
        legacy_task = self.collections._scope_root(legacy_scope) / task_hash
        route_id = 'a' * 32
        route_path = legacy_task / 'routes' / (route_id + '.json')
        raw = json.dumps(route_data(), ensure_ascii=False).encode('utf-8')
        route_path.parent.mkdir(parents=True)
        route_path.write_bytes(raw)
        (legacy_task / 'preferences.json').write_text(
            json.dumps({'selected_route_id': route_id}), encoding='utf-8')

        self.collections._migrated_scopes.clear()
        scope = self.collections.scope_for(self.config)
        migrated = self.collections.get_route(scope, self.task_id, route_id)

        self.assertEqual(migrated['raw'], raw)
        self.assertEqual(self.collections.get_preferences(scope, self.task_id)['selected_route_id'], route_id)
        self.assertEqual(route_path.read_bytes(), raw)

    def test_migration_keeps_conflicting_route_ids_without_overwriting_either_blob(self):
        legacy_scope = self.collections.legacy_account_scope(self.config)
        stable_scope = self.collections.account_scope(self.config)
        legacy_route = self.import_route(legacy_scope, 'legacy.json', route_data())
        route_id = legacy_route['route_id']
        stable_raw = json.dumps(route_data(offset=0.5), ensure_ascii=False,
                                sort_keys=True, separators=(',', ':')).encode('utf-8')
        stable_content_id = self.collections._write_blob(stable_scope, stable_raw)
        self.collections._write_manifest(stable_scope, self.task_id, {
            'version': 1,
            'routes': [{'route_id': route_id, 'name': 'stable.json',
                        'content_sha256': stable_content_id}],
            'pending_deletions': [],
        })
        self.collections.set_preferences(legacy_scope, self.task_id, route_id)
        self.collections._migrated_scopes.clear()

        scope = self.collections.scope_for(self.config)
        routes = self.collections.list(scope, self.task_id)['routes']
        legacy_copy = next(route for route in routes if route['name'] == 'legacy.json')
        stable_copy = next(route for route in routes if route['name'] == 'stable.json')

        self.assertNotEqual(legacy_copy['route_id'], stable_copy['route_id'])
        self.assertEqual(self.collections.get_route(scope, self.task_id,
                                                   legacy_copy['route_id'])['raw'],
                         self.collections._read_blob(legacy_scope,
                                                     self.collections._read_manifest(legacy_scope,
                                                                                     self.task_id)['routes'][0]['content_sha256']))
        self.assertEqual(self.collections.get_route(scope, self.task_id,
                                                   stable_copy['route_id'])['raw'], stable_raw)
        self.assertEqual(self.collections.get_preferences(scope, self.task_id)['selected_route_id'],
                         legacy_copy['route_id'])


if __name__ == '__main__':
    unittest.main()
