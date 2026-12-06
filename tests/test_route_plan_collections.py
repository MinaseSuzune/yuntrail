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
from route_plan import RoutePlanner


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


def config_text(name='测试学校', edition='3.6.7'):
    return f'''[Yun]
yun_host = https://sports.test:8085/api
school_host = http://school.test:9008/m-api
school_id = school-42
school_name = {name}
platform = android
app_edition = {edition}

[Run]
task_id = task-7
table_position_jitter_m = 0
table_duration_jitter_ratio = 0
table_cadence_jitter_spm = 0
split_count = 10
strides = 0.8
'''


def settings(task_dir, route_id):
    return {'mode': 'table', 'randomize': False, 'route_strategy': 'original',
            'distance_min_km': 1.5, 'distance_max_km': 5.0,
            'selected_task_id': 'task-7', 'selected_route_id': route_id,
            'route_index': -1, 'task_dir': str(task_dir)}


class RoutePlanCollectionsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.collections = RouteCollections(root / 'launcher-data')
        self.config = config_text()
        self.scope = self.collections.scope_for(self.config)
        self.task_id = 'task-7'
        self.planner = RoutePlanner(root / 'launcher-data')
        self.unused_task_dir = root / 'not-materialized'

    def import_route(self, name, offset):
        return self.collections.import_routes(self.scope, self.task_id, [
            {'name': name, 'content': route_data(offset)}
        ])['imported'][0]['route_id']

    def resolver(self, route_id):
        return self.collections.get_route(self.scope, self.task_id, route_id)

    def test_collection_preview_uses_raw_blob_and_survives_other_page_generation(self):
        first_id = self.import_route('first.json', 0)
        first_source = self.collections.select_route(self.scope, self.task_id, first_id)
        first_settings = settings(self.unused_task_dir, first_id)

        first_plan = self.planner.generate(first_settings, self.config, route_source=first_source)
        self.assertFalse(self.unused_task_dir.exists())

        second_id = self.import_route('second.json', 0.2)
        second_source = self.collections.select_route(self.scope, self.task_id, second_id)
        second_plan = self.planner.generate(settings(self.unused_task_dir, second_id),
                                            self.config, route_source=second_source)
        self.assertNotEqual(first_plan['id'], second_plan['id'])
        self.assertEqual(self.planner._pointer_id(), second_plan['id'])

        validated = self.planner.validate(first_plan['id'], first_settings, self.config,
                                          source_resolver=self.resolver)
        self.assertEqual(validated['source_route_id'], first_id)
        self.assertTrue((self.planner.root / first_plan['id'] / 'meta.json').is_file())

    def test_preview_is_stable_across_route_rename_and_school_display_changes(self):
        route_id = self.import_route('before.json', 0)
        source = self.collections.select_route(self.scope, self.task_id, route_id)
        route_settings = settings(self.unused_task_dir, route_id)
        plan = self.planner.generate(route_settings, self.config, route_source=source)
        self.collections.rename(self.scope, self.task_id, route_id, 'after.json')

        validated = self.planner.validate(
            plan['id'], route_settings, config_text('已改名的学校', '9.9.9'),
            source_resolver=self.resolver)

        self.assertEqual(validated['id'], plan['id'])

    def test_selected_json_preview_reads_only_the_selected_file(self):
        directory = Path(self.temp.name) / 'json-routes'
        directory.mkdir()
        selected = directory / 'chosen.json'
        unrelated = directory / 'not-selected.json'
        selected.write_text(json.dumps(route_data()), encoding='utf-8')
        unrelated.write_text(json.dumps(route_data(0.4)), encoding='utf-8')
        route_settings = settings(directory, 'chosen')
        original_read = Path.read_bytes
        reads = []

        def track_read(path):
            if path in (selected, unrelated):
                reads.append(path.name)
            return original_read(path)

        with patch.object(Path, 'read_bytes', track_read):
            plan = self.planner.generate(route_settings, self.config)
            self.planner.validate(plan['id'], route_settings, self.config)

        self.assertIn('chosen.json', reads)
        self.assertNotIn('not-selected.json', reads)

    def test_edit_and_restore_use_plan_ids_not_the_global_current_pointer(self):
        first_id = self.import_route('first.json', 0)
        first_source = self.collections.select_route(self.scope, self.task_id, first_id)
        first_settings = settings(self.unused_task_dir, first_id)
        base = self.planner.generate(first_settings, self.config, route_source=first_source)

        second_id = self.import_route('second.json', 0.2)
        self.planner.generate(settings(self.unused_task_dir, second_id), self.config,
                              route_source=self.collections.select_route(self.scope, self.task_id, second_id))
        edited = self.planner.edit(base['id'], base['prepared']['points'], first_settings,
                                   self.config, source_resolver=self.resolver)
        restored = self.planner.restore(edited['id'], first_settings, self.config,
                                        source_resolver=self.resolver)

        self.assertEqual(edited['parent_id'], base['id'])
        self.assertEqual(restored['root_id'], base['id'])
        self.assertEqual(self.planner.validate(base['id'], first_settings, self.config,
                                               source_resolver=self.resolver)['id'], base['id'])

    @unittest.skipUnless(os.name == 'nt', 'Windows long-path behavior')
    def test_snapshot_storage_remains_usable_beyond_legacy_path_length(self):
        directory = Path('\\\\?\\' + self.temp.name)
        for index in range(12):
            directory /= f'long-directory-{index:02d}-abcdefghijk'
        directory.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, Path('\\\\?\\' + self.temp.name))
        data_root = directory / 'launcher-data'
        collections = RouteCollections(data_root)
        scope = collections.scope_for(self.config)
        route_id = collections.import_routes(scope, self.task_id, [
            {'name': 'long.json', 'content': route_data()}
        ])['imported'][0]['route_id']
        planner = RoutePlanner(data_root)
        route_settings = settings(directory / 'not-materialized', route_id)

        plan = planner.generate(route_settings, self.config,
                                route_source=collections.select_route(scope, self.task_id, route_id))
        validated = planner.validate(
            plan['id'], route_settings, self.config,
            source_resolver=lambda selected: collections.get_route(scope, self.task_id, selected))

        self.assertGreater(len(validated['path']), 260)
        self.assertTrue(Path(validated['path']).is_file())


if __name__ == '__main__':
    unittest.main()
