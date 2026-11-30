"""Account-scoped, task-scoped favorite route collections.

Collection selectors are opaque task/route/operation IDs. Filesystem paths are
computed only inside this module and are never part of the public API.
"""
from collections import OrderedDict
from configparser import ConfigParser
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import threading


_ROUTE_ID = re.compile(r"^[a-f0-9]{32}$")
_CONTENT_ID = re.compile(r"^[a-f0-9]{64}$")
_OPERATION_ID = re.compile(r"^[a-f0-9]{32}$")


class RouteManifestError(ValueError):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


class RouteCollections:
    """Persist route favorites and undo metadata below the launcher's data root."""

    def __init__(self, data_root):
        base = str((Path(data_root) / "route_collections").resolve())
        # School/task identities deliberately use full hashes. Windows' legacy
        # 260-character limit must not make imports fail in a nested release.
        if os.name == "nt" and not base.startswith("\\\\?\\"):
            base = "\\\\?\\UNC\\" + base[2:] if base.startswith("\\\\") else "\\\\?\\" + base
        self.root = Path(base)
        self.lock = threading.RLock()
        self._summaries = OrderedDict()

    @staticmethod
    def account_scope(config_text):
        parser = ConfigParser(interpolation=None)
        parser.read_string(config_text)
        # Collections belong to the school/service deployment, not a login
        # token or device session. Refreshing credentials therefore keeps the
        # same task favorites available.
        stable_keys = ("yun_host", "school_host", "school_id", "school_name", "platform", "app_edition")
        section = parser["Yun"] if parser.has_section("Yun") else {}
        identity = {key: str(section.get(key, "")).strip() for key in stable_keys}
        return hashlib.sha256(_canonical(identity)).hexdigest()

    @staticmethod
    def _task_id(task_id):
        if not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 128:
            raise ValueError("请选择有效的服务器任务。")
        if any(ord(char) < 32 for char in task_id):
            raise ValueError("服务器任务编号无效。")
        return task_id.strip()

    def _scope_root(self, scope):
        if not isinstance(scope, str) or not _CONTENT_ID.fullmatch(scope):
            raise ValueError("账号收藏范围无效。")
        return self.root / scope

    def _task_root(self, scope, task_id):
        task_id = self._task_id(task_id)
        root = self._scope_root(scope)
        return root / hashlib.sha256(task_id.encode("utf-8")).hexdigest()

    def routes_dir(self, scope, task_id):
        """Internal materialized directory consumed by the route planner."""
        return self._task_root(scope, task_id) / "routes"

    def _manifest_path(self, scope, task_id):
        return self._task_root(scope, task_id) / "collection.json"

    def _blob_path(self, scope, content_id):
        if not _CONTENT_ID.fullmatch(str(content_id)):
            raise ValueError("路线内容编号无效。")
        return self._scope_root(scope) / "content" / (content_id + ".json")

    def _ensure_inside(self, path, base):
        resolved_base = Path(base).resolve()
        resolved = Path(path).resolve()
        if not resolved.is_relative_to(resolved_base):
            raise ValueError("收藏路线存储路径无效。")
        return resolved

    @staticmethod
    def _atomic_write(path, raw):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("收藏路线存储不能经过符号链接。")
        temp = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
        try:
            temp.write_bytes(raw)
            os.replace(temp, path)
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass

    def _read_manifest(self, scope, task_id):
        path = self._manifest_path(scope, task_id)
        if not path.exists() and not path.is_symlink():
            route_dir = self.routes_dir(scope, task_id)
            if route_dir.is_dir() and any(route_dir.iterdir()):
                raise RouteManifestError(f"收藏路线清单缺失，已保留原路线文件。{path}")
            return {"version": 1, "routes": [], "pending_deletions": []}
        return self._load_manifest(path, self._scope_root(scope))

    def _load_manifest(self, path, scope_root):
        try:
            if path.is_symlink():
                raise ValueError("收藏路线清单不能是符号链接。")
            self._ensure_inside(path, scope_root)
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RuntimeError) as exc:
            raise RouteManifestError(f"无法读取收藏路线清单，已保留原文件。{path}") from exc
        if (not isinstance(value, dict) or value.get("version") != 1 or
                not isinstance(value.get("routes"), list) or
                not isinstance(value.get("pending_deletions"), list)):
            raise RouteManifestError(f"收藏路线清单格式无效，已保留原文件。{path}")
        records = list(value["routes"])
        for operation in value["pending_deletions"]:
            if (not isinstance(operation, dict) or
                    not isinstance(operation.get("operation_id"), str) or not _OPERATION_ID.fullmatch(operation["operation_id"]) or
                    not isinstance(operation.get("routes"), list)):
                raise RouteManifestError(f"收藏路线清单的删除记录无效。{path}")
            records.extend(operation["routes"])
        for record in records:
            if (not isinstance(record, dict) or
                    not isinstance(record.get("name"), str) or
                    not isinstance(record.get("route_id"), str) or not _ROUTE_ID.fullmatch(record["route_id"]) or
                    not isinstance(record.get("content_sha256"), str) or not _CONTENT_ID.fullmatch(record["content_sha256"])):
                raise RouteManifestError(f"收藏路线清单的路线记录无效。{path}")
        return value

    def _write_manifest(self, scope, task_id, value):
        path = self._manifest_path(scope, task_id)
        self._ensure_inside(path, self._scope_root(scope))
        self._atomic_write(path, json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8"))

    def _read_blob(self, scope, content_id):
        path = self._blob_path(scope, content_id)
        self._ensure_inside(path, self._scope_root(scope))
        if not path.is_file() or path.is_symlink():
            raise ValueError("收藏路线内容缺失，无法继续操作。")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != content_id:
            raise ValueError("收藏路线内容校验失败。")
        return raw

    def _write_blob(self, scope, raw):
        content_id = hashlib.sha256(raw).hexdigest()
        path = self._blob_path(scope, content_id)
        self._ensure_inside(path, self._scope_root(scope))
        if not path.exists():
            self._atomic_write(path, raw)
        elif path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != content_id:
            raise ValueError("收藏路线内容地址发生冲突。")
        return content_id

    def _route_summary(self, scope, content_id):
        path = self._blob_path(scope, content_id)
        self._ensure_inside(path, self._scope_root(scope))
        if path.is_symlink() or not path.is_file():
            raise ValueError("收藏路线内容缺失，无法继续操作。")
        stat = path.stat()
        signature = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        cached = self._summaries.get(path)
        if cached is not None and cached[0] == signature:
            self._summaries.move_to_end(path)
            return cached[1]

        raw = self._read_blob(scope, content_id)
        try:
            body = json.loads(raw.decode("utf-8-sig"))["data"]
            points = body.get("pointsList", [])
            count = len(points)
            indices = [i * (count - 1) // 63 for i in range(64)] if count > 64 else range(count)
            preview = [list(map(float, points[i]["point"].split(","))) for i in indices]
            summary = {"distance_km": body.get("recordMileage"), "duration": body.get("duration"),
                       "pace": body.get("recodePace"), "cadence": body.get("recodeCadence"),
                       "point_count": count, "preview_points": preview}
        except (ValueError, KeyError, TypeError, AttributeError):
            summary = {"point_count": 0, "preview_points": []}
        self._summaries[path] = (signature, summary)
        self._summaries.move_to_end(path)
        if len(self._summaries) > 256:
            self._summaries.popitem(last=False)
        return summary

    def _materialize(self, scope, task_id, records):
        directory = self.routes_dir(scope, task_id)
        self._ensure_inside(directory, self._scope_root(scope))
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink():
            raise ValueError("收藏路线目录不能是符号链接。")
        wanted = {record["route_id"] + ".json" for record in records}
        for path in directory.iterdir():
            if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".json":
                raise ValueError("收藏路线目录中包含无效文件。")
            if path.name not in wanted:
                path.unlink()
        for record in records:
            route_id = record.get("route_id")
            if not isinstance(route_id, str) or not _ROUTE_ID.fullmatch(route_id):
                raise ValueError("收藏路线编号无效。")
            path = directory / (route_id + ".json")
            if not path.exists():
                self._atomic_write(path, self._read_blob(scope, record["content_sha256"]))

    @staticmethod
    def _find_route(manifest, route_id):
        for record in manifest["routes"]:
            if record.get("route_id") == route_id:
                return record
        raise ValueError("这条路线已不存在或不属于当前任务。")

    def list(self, scope, task_id):
        task_id = self._task_id(task_id)
        with self.lock:
            manifest = self._read_manifest(scope, task_id)
            self._materialize(scope, task_id, manifest["routes"])
            results = []
            for record in manifest["routes"]:
                summary = self._route_summary(scope, record["content_sha256"])
                results.append({"route_id": record["route_id"], "id": record["route_id"],
                                "name": record["name"], "display_name": record["name"],
                                **summary, "provenance": dict(record.get("provenance") or {}),
                                "path": str(self.routes_dir(scope, task_id) / (record["route_id"] + ".json"))})
            pending = [{"id": op["operation_id"], "operation_id": op["operation_id"],
                        "label": op.get("label", "删除的路线"), "count": len(op.get("routes", [])),
                        "created_at": op.get("created_at")}
                       for op in manifest["pending_deletions"]]
            return {"task_id": task_id, "routes": results, "pending_deletions": pending}

    def import_routes(self, scope, task_id, entries):
        task_id = self._task_id(task_id)
        if not isinstance(entries, list) or not entries or len(entries) > 30:
            raise ValueError("每次请选择 1–30 个路线 JSON 文件。")
        with self.lock:
            manifest = self._read_manifest(scope, task_id)
            existing = {record["content_sha256"]: record for record in manifest["routes"]}
            imported, duplicates = [], []
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("路线导入条目无效。")
                name = str(entry.get("name") or "路线").strip()[:160] or "路线"
                content = entry.get("content")
                if isinstance(content, dict):
                    raw = _canonical(content)
                elif isinstance(content, str):
                    try:
                        raw = _canonical(json.loads(content))
                    except ValueError as exc:
                        raise ValueError(name + " 不是有效的 JSON。") from exc
                else:
                    raise ValueError(name + " 缺少路线内容。")
                if len(raw) > 8 * 1024 * 1024:
                    raise ValueError(name + " 超过 8 MB。")
                content_id = hashlib.sha256(raw).hexdigest()
                duplicate = existing.get(content_id)
                if duplicate:
                    imported.append({"route_id": duplicate["route_id"], "name": duplicate["name"], "duplicate": True})
                    duplicates.append(duplicate["route_id"])
                    continue
                content_id = self._write_blob(scope, raw)
                route_id = secrets.token_hex(16)
                provenance = entry.get("provenance")
                if not isinstance(provenance, dict):
                    provenance = {"source": str(provenance or "file")[:64]}
                else:
                    provenance = {str(key)[:48]: str(value)[:160] for key, value in provenance.items()
                                  if isinstance(key, str) and isinstance(value, (str, int, float, bool))}
                record = {"route_id": route_id, "name": name, "content_sha256": content_id,
                          "created_at": _now(), "provenance": provenance}
                manifest["routes"].append(record)
                existing[content_id] = record
                imported.append({"route_id": route_id, "name": name, "duplicate": False})
            self._write_manifest(scope, task_id, manifest)
            self._materialize(scope, task_id, manifest["routes"])
            return {"task_id": task_id, "imported": imported, "duplicates": duplicates,
                    "routes": self.list(scope, task_id)["routes"]}

    def rename(self, scope, task_id, route_id, name):
        task_id = self._task_id(task_id)
        if not isinstance(route_id, str) or not _ROUTE_ID.fullmatch(route_id):
            raise ValueError("路线编号无效。")
        if not isinstance(name, str):
            raise ValueError("路线名称无效。")
        name = name.strip()
        if not name or len(name) > 160 or any(ord(char) < 32 for char in name):
            raise ValueError("路线名称需为 1–160 个字符。")
        with self.lock:
            manifest = self._read_manifest(scope, task_id)
            self._find_route(manifest, route_id)["name"] = name
            self._write_manifest(scope, task_id, manifest)
            return self.list(scope, task_id)

    def delete(self, scope, task_id, route_ids):
        task_id = self._task_id(task_id)
        if (not isinstance(route_ids, list) or not route_ids or len(route_ids) > 100 or
                any(not isinstance(route_id, str) or not _ROUTE_ID.fullmatch(route_id) for route_id in route_ids)):
            raise ValueError("请选择 1–100 条有效路线。")
        if len(set(route_ids)) != len(route_ids):
            raise ValueError("删除列表包含重复路线。")
        with self.lock:
            manifest = self._read_manifest(scope, task_id)
            selected = [self._find_route(manifest, route_id) for route_id in route_ids]
            removed = {record["route_id"] for record in selected}
            manifest["routes"] = [record for record in manifest["routes"] if record["route_id"] not in removed]
            operation_id = secrets.token_hex(16)
            manifest["pending_deletions"].append({"operation_id": operation_id, "created_at": _now(),
                                                   "label": "删除的路线", "routes": selected})
            self._write_manifest(scope, task_id, manifest)
            self._materialize(scope, task_id, manifest["routes"])
            return {**self.list(scope, task_id), "operation_id": operation_id}

    def undo(self, scope, task_id, operation_id):
        task_id = self._task_id(task_id)
        if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
            raise ValueError("撤销编号无效。")
        with self.lock:
            manifest = self._read_manifest(scope, task_id)
            index = next((i for i, op in enumerate(manifest["pending_deletions"])
                          if op.get("operation_id") == operation_id), None)
            if index is None:
                raise ValueError("这项删除已撤销或不属于当前任务。")
            op = manifest["pending_deletions"][index]
            active_ids = {record["route_id"] for record in manifest["routes"]}
            if any(record.get("route_id") in active_ids for record in op.get("routes", [])):
                raise ValueError("无法撤销：路线编号已被占用。")
            for record in op.get("routes", []):
                self._read_blob(scope, record["content_sha256"])
            manifest["routes"].extend(op.get("routes", []))
            del manifest["pending_deletions"][index]
            self._write_manifest(scope, task_id, manifest)
            self._materialize(scope, task_id, manifest["routes"])
            return self.list(scope, task_id)

    def export(self, scope, task_id, route_ids):
        task_id = self._task_id(task_id)
        if not isinstance(route_ids, list) or not route_ids or len(route_ids) > 100:
            raise ValueError("请选择 1–100 条有效路线。")
        if len(set(route_ids)) != len(route_ids):
            raise ValueError("导出列表包含重复路线。")
        with self.lock:
            manifest = self._read_manifest(scope, task_id)
            results = {}
            for route_id in route_ids:
                record = self._find_route(manifest, route_id)
                results[route_id] = {"name": record["name"],
                                     "content": json.loads(self._read_blob(scope, record["content_sha256"]).decode("utf-8")),
                                     "provenance": dict(record.get("provenance") or {})}
            return {"task_id": task_id, "routes": results}

    def get_preferences(self, scope, task_id):
        task_id = self._task_id(task_id)
        path = self._task_root(scope, task_id) / "preferences.json"
        with self.lock:
            if not path.exists():
                return {"selected_route_id": ""}
            self._ensure_inside(path, self._scope_root(scope))
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return {"selected_route_id": ""}
            if not isinstance(value, dict):
                return {"selected_route_id": ""}
            route_id = value.get("selected_route_id", "")
            if not isinstance(route_id, str) or (route_id and len(route_id) > 256):
                route_id = ""
            return {"selected_route_id": route_id}

    def set_preferences(self, scope, task_id, selected_route_id=""):
        task_id = self._task_id(task_id)
        if not isinstance(selected_route_id, str) or len(selected_route_id) > 256:
            raise ValueError("路线选择无效。")
        path = self._task_root(scope, task_id) / "preferences.json"
        with self.lock:
            self._ensure_inside(path, self._scope_root(scope))
            self._atomic_write(path, _canonical({"selected_route_id": selected_route_id}))

    def path_for(self, scope, task_id, route_id):
        task_id = self._task_id(task_id)
        if not isinstance(route_id, str) or not _ROUTE_ID.fullmatch(route_id):
            raise ValueError("路线编号无效。")
        with self.lock:
            manifest = self._read_manifest(scope, task_id)
            self._find_route(manifest, route_id)
            path = self.routes_dir(scope, task_id) / (route_id + ".json")
            self._materialize(scope, task_id, manifest["routes"])
            self._ensure_inside(path, self._scope_root(scope))
            return path

    @staticmethod
    def _protected_ids(values):
        if not isinstance(values, (list, tuple, set, frozenset)):
            raise ValueError("受保护的路线内容编号无效。")
        protected = set(values)
        if any(not isinstance(value, str) or not _CONTENT_ID.fullmatch(value)
               for value in protected):
            raise ValueError("受保护的路线内容编号无效。")
        return protected

    def finalize_deletions(self, protected_content_ids=()):
        """Discard stale undo records and collect unreferenced route blobs."""
        return self._maintain(protected_content_ids, finalize=True)

    def cleanup(self, protected_content_ids=()):
        """Collect unreferenced route blobs while retaining pending undo records."""
        return self._maintain(protected_content_ids, finalize=False)

    def _maintain(self, protected_content_ids, *, finalize):
        protected = self._protected_ids(protected_content_ids)
        with self.lock:
            try:
                if self.root.is_symlink():
                    raise ValueError("收藏路线根目录不能是符号链接。")
                scopes = list(self.root.iterdir()) if self.root.exists() else []
            except (OSError, ValueError, RuntimeError) as exc:
                return [str(exc)]
            errors = []
            for scope_root in scopes:
                if _CONTENT_ID.fullmatch(scope_root.name):
                    try:
                        self._maintain_scope(scope_root, protected, finalize=finalize)
                    except (OSError, ValueError, RuntimeError) as exc:
                        errors.append(str(exc))
            return errors

    def _maintain_scope(self, scope_root, protected, *, finalize):
        if scope_root.is_symlink():
            raise ValueError(f"收藏路线目录不能是符号链接。{scope_root}")
        self._ensure_inside(scope_root, self.root)
        manifests = {}
        for task_root in scope_root.iterdir():
            if not _CONTENT_ID.fullmatch(task_root.name):
                continue
            self._ensure_inside(task_root, scope_root)
            if task_root.is_symlink():
                raise ValueError(f"收藏路线任务目录不能是符号链接。{task_root}")
            path = task_root / "collection.json"
            route_dir = task_root / "routes"
            if path.exists() or path.is_symlink():
                manifests[path] = self._load_manifest(path, scope_root)
            elif route_dir.exists() and any(route_dir.iterdir()):
                raise RouteManifestError(f"收藏路线清单缺失，已保留此学校的路线文件。{path}")

        # Every task in a school shares its content directory. An unreadable
        # manifest makes the complete set of references unknowable.
        referenced = set(protected)
        for path, manifest in manifests.items():
            if finalize and manifest["pending_deletions"]:
                manifest["pending_deletions"] = []
                self._atomic_write(path, _canonical(manifest))
            referenced.update(record["content_sha256"] for record in manifest["routes"])
            for pending in manifest["pending_deletions"]:
                referenced.update(record["content_sha256"] for record in pending["routes"])
            route_dir = path.parent / "routes"
            if route_dir.is_dir() and not route_dir.is_symlink():
                self._ensure_inside(route_dir, scope_root)
                active = {record["route_id"] + ".json" for record in manifest["routes"]}
                for route_file in route_dir.iterdir():
                    if (_ROUTE_ID.fullmatch(route_file.stem) and route_file.suffix == ".json" and
                            route_file.name not in active and route_file.is_file() and not route_file.is_symlink()):
                        route_file.unlink()
        blobs = scope_root / "content"
        if blobs.is_dir() and not blobs.is_symlink():
            self._ensure_inside(blobs, scope_root)
            for blob in blobs.glob("*.json"):
                if (_CONTENT_ID.fullmatch(blob.stem) and blob.stem not in referenced and
                        blob.is_file() and not blob.is_symlink()):
                    blob.unlink()
