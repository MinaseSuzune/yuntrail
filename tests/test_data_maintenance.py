import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "launcher"))

from data_maintenance import DataMaintenance


def make_project(parent, name):
    root = Path(parent) / name
    data = root / ".launcher"
    config = root / "core" / "config.ini"
    data.mkdir(parents=True)
    config.parent.mkdir(parents=True)
    return root, data, config


def config_text(token, password, distance):
    return (
        "[Yun]\n"
        "school_host = https://school.example\n"
        "privatekey = synthetic-private-key\n"
        "cipherkey = synthetic-cipher-key\n"
        "[User]\n"
        f"token = {token}\n"
        "device_id = synthetic-device\n"
        "[Login]\n"
        "username = synthetic-user\n"
        f"password = {password}\n"
        "[Run]\n"
        f"min_distance = {distance}\n"
    )


def add_plan(data, plan_id, *, parent_id=None, root_id=None, project_root=None):
    task = json.dumps({"data": {"plan": plan_id}}, separators=(",", ":")).encode("utf-8")
    folder = data / "route_plans" / plan_id
    (folder / "task").mkdir(parents=True)
    (folder / "task" / "route.json").write_bytes(task)
    (folder / "meta.json").write_text(json.dumps({
        "id": plan_id,
        "sha256": hashlib.sha256(task).hexdigest(),
        "parent_id": parent_id,
        "root_id": root_id or plan_id,
        "path": str(folder / "task" / "route.json"),
        "source_path": str(data / "route_collections" / "source.json"),
    }), encoding="utf-8")


def add_route_collection(data):
    scope = "a" * 64
    task = "b" * 64
    route_id = "c" * 32
    content = b'{"data":{"route":"synthetic"}}'
    content_id = hashlib.sha256(content).hexdigest()
    scope_root = data / "route_collections" / scope
    task_root = scope_root / task
    (scope_root / "content").mkdir(parents=True)
    (task_root / "routes").mkdir(parents=True)
    (scope_root / "content" / (content_id + ".json")).write_bytes(content)
    (task_root / "collection.json").write_text(json.dumps({
        "version": 1,
        "routes": [{"route_id": route_id, "name": "synthetic", "content_sha256": content_id}],
        "pending_deletions": [],
    }), encoding="utf-8")
    (task_root / "preferences.json").write_text(json.dumps({"selected_route_id": route_id}), encoding="utf-8")
    (task_root / "routes" / (route_id + ".json")).write_bytes(content)


def make_source(parent, name="source"):
    root, data, config = make_project(parent, name)
    settings = {
        "interpreter": str(data / "runtime-venv" / "Scripts" / "python.exe"),
        "task_dir": str(data / "route_collections" / ("a" * 64) / ("b" * 64) / "routes"),
        "face_photo": str(data / "media" / ("d" * 32) / "original_input.bin"),
        "face_detection": str(data / "media" / ("d" * 32) / "result.json"),
        "face_video": "",
        "use_face": True,
    }
    (data / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    (data / "ui.json").write_text('{"theme":"paper"}', encoding="utf-8")
    config.write_text(config_text("source-token", "source-password", 1.8), encoding="utf-8")
    add_route_collection(data)
    root_id, parent_id, current_id = "1" * 32, "2" * 32, "3" * 32
    add_plan(data, root_id)
    add_plan(data, parent_id, parent_id=root_id, root_id=root_id)
    add_plan(data, current_id, parent_id=parent_id, root_id=root_id)
    (data / "current_route_plan.json").write_text(json.dumps({"id": current_id}), encoding="utf-8")
    media = data / "media" / ("d" * 32)
    media.mkdir(parents=True)
    (media / "original_input.bin").write_bytes(b"synthetic-image-bytes")
    (media / "result.json").write_text(json.dumps({
        "photo_path": str(media / "cropped.jpg"),
        "detection_path": str(media / "detection.json"),
    }), encoding="utf-8")
    (data / "config_backups").mkdir()
    (data / "config_backups" / "old.ini").write_text(config_text("old-token", "old-password", 1.1), encoding="utf-8")
    (data / "runtime-venv").mkdir()
    (data / "runtime-venv" / "python.exe").write_bytes(b"synthetic-runtime")
    (data / "server.log").write_text("synthetic log secret", encoding="utf-8")
    (data / "active.json").write_text('{"key":"synthetic-live-key"}', encoding="utf-8")
    run = data / "runs" / "20261205-120000-123456"
    run.mkdir(parents=True)
    (run / "terminal.log").write_text("synthetic run log", encoding="utf-8")
    return root, data, config


class DataMaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="yt-")
        self.addCleanup(self.temp.cleanup)

    def test_default_backup_is_allow_listed_and_redacts_credentials_and_media(self):
        root, data, config = make_source(self.temp.name)
        service = DataMaintenance(data, config)
        backup = service.create_backup()
        self.addCleanup(backup.close)

        with zipfile.ZipFile(backup) as archive:
            names = set(archive.namelist())
            self.assertIn("data/route_collections/" + "a" * 64 + "/" + "b" * 64 + "/collection.json", names)
            self.assertIn("data/current_route_plan.json", names)
            self.assertNotIn("data/media/" + "d" * 32 + "/original_input.bin", names)
            self.assertFalse(any("runtime-venv" in name or name.endswith(".log") or "runs/" in name for name in names))
            self.assertNotIn("data/active.json", names)
            config_bytes = archive.read("config/config.ini")
            backup_config = archive.read("data/config_backups/old.ini")
            backup_settings = archive.read("data/settings.json")
        for raw in (config_bytes, backup_config):
            self.assertNotIn(b"source-token", raw)
            self.assertNotIn(b"source-password", raw)
            self.assertNotIn(b"synthetic-private-key", raw)
        self.assertNotIn(b"face_photo", backup_settings)
        self.assertNotIn(b"/media/", backup_settings)
        self.assertTrue(service.validate_backup(backup)["valid"])
        self.assertTrue(root.is_dir())

    def test_restore_recognizes_same_metadata_and_preserves_redacted_local_backups(self):
        _, data, config = make_source(self.temp.name)
        service = DataMaintenance(data, config)
        old_config = data / "config_backups" / "old.ini"
        meta = data / "route_plans" / ("3" * 32) / "meta.json"
        preserved = {path: path.read_bytes() for path in (old_config, meta)}
        with service.create_backup() as archive:
            result = service.restore_backup(archive, confirm=True)
        self.assertGreater(result["unchanged_files"], 1)
        for path, expected in preserved.items():
            self.assertEqual(path.read_bytes(), expected)

    def test_explicit_backup_and_restore_rebase_paths_preserve_local_secrets_and_media(self):
        source_root, source_data, source_config = make_source(self.temp.name)
        source = DataMaintenance(source_data, source_config)
        backup = source.create_backup(include_credentials=True, include_media=True)
        self.addCleanup(backup.close)
        checked = source.validate_backup(backup)
        self.assertTrue(checked["credentials"])
        self.assertTrue(checked["media"])

        target_root, target_data, target_config = make_project(self.temp.name, "target")
        local_settings = {"face_photo": "local-photo", "face_detection": "local-detection",
                          "face_video": "local-video", "use_face": True}
        (target_data / "settings.json").write_text(json.dumps(local_settings), encoding="utf-8")
        target_config.write_text(config_text("target-token", "target-password", 1.2), encoding="utf-8")
        local_media = target_data / "media" / ("e" * 32)
        local_media.mkdir(parents=True)
        (local_media / "keep.bin").write_bytes(b"keep-local-media")
        target = DataMaintenance(target_data, target_config)

        result = target.restore_backup(backup, confirm=True, include_credentials=True, include_media=True)

        config = target_config.read_text(encoding="utf-8")
        self.assertIn("source-token", config)
        self.assertIn("source-password", config)
        self.assertIn("synthetic-private-key", config)
        settings = json.loads((target_data / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["task_dir"], str(target_data / "route_collections" / ("a" * 64) / ("b" * 64) / "routes"))
        self.assertEqual(settings["face_photo"], str(target_data / "media" / ("d" * 32) / "original_input.bin"))
        self.assertTrue((target_data / "media" / ("d" * 32) / "original_input.bin").is_file())
        self.assertTrue((target_data / "media" / ("e" * 32) / "keep.bin").is_file())
        media_result = json.loads((target_data / "media" / ("d" * 32) / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(media_result["photo_path"], str(target_data / "media" / ("d" * 32) / "cropped.jpg"))
        plan_meta = json.loads((target_data / "route_plans" / ("3" * 32) / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(plan_meta["path"], str(target_data / "route_plans" / ("3" * 32) / "task" / "route.json"))
        self.assertTrue(result["server_reload_required"])
        self.assertEqual(result["refresh"], ["bootstrap", "config", "settings", "routes", "route_plan"])
        safety = target_data / "restore_safety" / result["safety_backup_id"]
        self.assertIn("target-token", (safety / "config" / "config.ini").read_text(encoding="utf-8"))

    def test_unselected_credentials_and_media_are_not_applied_from_explicit_archive(self):
        _, source_data, source_config = make_source(self.temp.name)
        source = DataMaintenance(source_data, source_config)
        backup = source.create_backup(include_credentials=True, include_media=True)
        self.addCleanup(backup.close)
        _, target_data, target_config = make_project(self.temp.name, "target-no-secrets")
        target_config.write_text(config_text("target-token", "target-password", 1.2), encoding="utf-8")
        (target_data / "settings.json").write_text(json.dumps({"face_photo": "local-photo", "use_face": True}), encoding="utf-8")
        target_media = target_data / "media"
        target_media.mkdir()
        target = DataMaintenance(target_data, target_config)

        target.restore_backup(backup, confirm=True, include_credentials=False, include_media=False)

        config = target_config.read_text(encoding="utf-8")
        self.assertIn("target-token", config)
        self.assertIn("target-password", config)
        self.assertNotIn("source-token", config)
        self.assertEqual(list(target_media.iterdir()), [])
        settings = json.loads((target_data / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["face_photo"], "local-photo")
        self.assertTrue(settings["use_face"])

    def test_conflicting_route_data_rejects_restore_without_partial_writes(self):
        _, source_data, source_config = make_source(self.temp.name)
        backup = DataMaintenance(source_data, source_config).create_backup()
        self.addCleanup(backup.close)
        _, target_data, target_config = make_project(self.temp.name, "target-conflict")
        original_config = config_text("target-token", "target-password", 1.2)
        target_config.write_text(original_config, encoding="utf-8")
        original_settings = '{"local":true}'
        (target_data / "settings.json").write_text(original_settings, encoding="utf-8")
        collection = target_data / "route_collections" / ("a" * 64) / ("b" * 64)
        collection.mkdir(parents=True)
        (collection / "collection.json").write_text('{"different":true}', encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "整批停止"):
            DataMaintenance(target_data, target_config).restore_backup(backup, confirm=True)

        self.assertEqual(target_config.read_text(encoding="utf-8"), original_config)
        self.assertEqual((target_data / "settings.json").read_text(encoding="utf-8"), original_settings)
        self.assertFalse((target_data / "restore_safety").exists())

    def test_commit_failure_rolls_back_already_replaced_configuration(self):
        _, source_data, source_config = make_source(self.temp.name)
        backup = DataMaintenance(source_data, source_config).create_backup()
        self.addCleanup(backup.close)
        _, target_data, target_config = make_project(self.temp.name, "target-rollback")
        original_config = config_text("target-token", "target-password", 1.2)
        target_config.write_text(original_config, encoding="utf-8")
        original_settings = '{"local":true}'
        (target_data / "settings.json").write_text(original_settings, encoding="utf-8")
        target = DataMaintenance(target_data, target_config)
        actual_replace = os.replace
        failed = False

        def fail_once_for_route(source, destination):
            nonlocal failed
            if not failed and Path(destination).name == "route.json":
                failed = True
                raise OSError("synthetic commit failure")
            return actual_replace(source, destination)

        with patch("data_maintenance.os.replace", side_effect=fail_once_for_route):
            with self.assertRaisesRegex(RuntimeError, "已回滚"):
                target.restore_backup(backup, confirm=True)

        self.assertTrue(failed)
        self.assertEqual(target_config.read_text(encoding="utf-8"), original_config)
        self.assertEqual((target_data / "settings.json").read_text(encoding="utf-8"), original_settings)
        self.assertFalse((target_data / "route_plans").exists())

    def test_cleanup_requires_confirmation_and_preserves_current_lineage(self):
        _, data, config = make_source(self.temp.name)
        orphan = "4" * 32
        add_plan(data, orphan)
        root = data / "runs" / "20260101-000000-000000"
        root.mkdir(parents=True)
        (root / "settings.json").write_text("{}", encoding="utf-8")
        (data / "config_backups" / "old.ini").write_text("[Run]\n", encoding="utf-8")
        (data / "config_backups" / "keep.txt").write_text("not a config backup", encoding="utf-8")
        service = DataMaintenance(data, config)

        with self.assertRaisesRegex(ValueError, "显式确认"):
            service.cleanup(["old_plans"], confirm=False)
        with self.assertRaisesRegex(ValueError, "有效清理类别"):
            service.cleanup(["media"], confirm=True)
        self.assertTrue((data / "route_plans" / orphan).is_dir())

        result = service.cleanup(["old_plans", "runs", "config_backups"], confirm=True)

        self.assertEqual(set(result["protected_plan_ids"]), {"1" * 32, "2" * 32, "3" * 32})
        for plan_id in result["protected_plan_ids"]:
            self.assertTrue((data / "route_plans" / plan_id).is_dir())
        self.assertFalse((data / "route_plans" / orphan).exists())
        self.assertFalse(root.exists())
        self.assertFalse((data / "config_backups" / "old.ini").exists())
        self.assertTrue((data / "config_backups" / "keep.txt").is_file())
        self.assertTrue((data / "media" / ("d" * 32) / "original_input.bin").is_file())

    def test_restore_and_cleanup_are_blocked_while_task_is_active(self):
        _, data, config = make_source(self.temp.name)
        backup = DataMaintenance(data, config).create_backup()
        self.addCleanup(backup.close)
        active = DataMaintenance(data, config, is_running=lambda: True)
        with self.assertRaisesRegex(RuntimeError, "运行期间"):
            active.restore_backup(backup, confirm=True)
        with self.assertRaisesRegex(RuntimeError, "运行期间"):
            active.cleanup(["runs"], confirm=True)

    def test_zip_path_traversal_is_rejected_before_restore(self):
        root = Path(self.temp.name).resolve()
        manifest = {
            "format": "yuntrail-local-data", "version": 1,
            "source_data_root": str(root / ".launcher"),
            "source_project_root": str(root),
            "options": {"credentials": False, "media": False},
            "files": {"../../outside.txt": {"size": 1, "sha256": hashlib.sha256(b"x").hexdigest()}},
        }
        malicious = io.BytesIO()
        with zipfile.ZipFile(malicious, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("../../outside.txt", b"x")
            archive.writestr("manifest.json", json.dumps(manifest))
        malicious.seek(0)
        _, data, config = make_project(self.temp.name, "zip-target")

        with self.assertRaisesRegex(ValueError, "白名单"):
            DataMaintenance(data, config).validate_backup(malicious)

    def test_changed_zip_member_fails_hash_validation(self):
        _, data, config = make_source(self.temp.name)
        service = DataMaintenance(data, config)
        backup = service.create_backup()
        self.addCleanup(backup.close)
        changed = io.BytesIO()
        with zipfile.ZipFile(backup, "r") as original, zipfile.ZipFile(changed, "w") as edited:
            for name in original.namelist():
                payload = original.read(name)
                if name == "data/ui.json":
                    payload = payload.replace(b"paper", b"other")
                edited.writestr(name, payload)
        changed.seek(0)

        with self.assertRaisesRegex(ValueError, "校验失败"):
            service.validate_backup(changed)

    def test_inventory_reports_sizes_without_mutating_files(self):
        _, data, config = make_source(self.temp.name)
        before = (data / "settings.json").read_bytes()
        inventory = DataMaintenance(data, config).inventory()
        categories = {item["id"]: item for item in inventory["categories"]}

        self.assertGreater(categories["configuration"]["bytes"], 0)
        self.assertGreater(categories["route_collections"]["bytes"], 0)
        self.assertGreater(categories["media"]["bytes"], 0)
        self.assertGreater(categories["runs"]["bytes"], 0)
        self.assertEqual(inventory["total_bytes"], sum(item["bytes"] for item in inventory["categories"]))
        self.assertEqual((data / "settings.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
