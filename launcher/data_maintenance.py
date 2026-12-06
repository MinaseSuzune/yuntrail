"""Portable, allow-listed backups and explicit local data cleanup."""
from configparser import ConfigParser, Error as ConfigError
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile
import threading
import zipfile


_FORMAT = "yuntrail-local-data"
_VERSION = 1
_MANIFEST = "manifest.json"
_PLAN_ID = re.compile(r"^[a-f0-9]{32}$")
_HASH = re.compile(r"^[a-f0-9]{64}$")
_MAX_MANIFEST_BYTES = 2 * 1024 * 1024
_MAX_TEXT_MEMBER_BYTES = 2 * 1024 * 1024
_MAX_MEMBER_BYTES = 1024 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 4 * 1024 * 1024 * 1024
MAX_BACKUP_UPLOAD_BYTES = _MAX_ARCHIVE_BYTES + _MAX_MANIFEST_BYTES + 64 * 1024 * 1024
_MAX_MEMBERS = 100_000
_SECRET_KEYS = {
    "appsecret", "cipherkey", "cipherkeyencrypted", "deviceid", "devicename",
    "mapkey", "md5key", "password", "privatekey", "sign", "token", "username", "uuid",
}
_SECRET_PARTS = ("password", "secret", "token", "privatekey", "cipherkey",
                 "apikey", "accesskey", "credential")
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                     *(f"LPT{i}" for i in range(1, 10))}
_REPLACEABLE_FILES = {
    "data/settings.json", "data/ui.json", "data/current_route_plan.json",
    "config/config.ini",
}
_CLEANUP_CATEGORIES = {"old_plans", "runs", "config_backups"}


def _is_secret_key(name):
    key = name.casefold().replace("-", "").replace("_", "")
    return key in _SECRET_KEYS or any(part in key for part in _SECRET_PARTS)


def _parse_ini(raw):
    parser = ConfigParser(interpolation=None)
    try:
        parser.read_string(raw.decode("utf-8-sig"))
    except (ConfigError, UnicodeError, ValueError):
        raise ValueError("配置文件无法安全读取。") from None
    return parser


def _encode_ini(parser):
    output = io.StringIO()
    parser.write(output)
    return output.getvalue().encode("utf-8")


def _without_credentials(raw):
    parser = _parse_ini(raw)
    for section in (parser.default_section, *parser.sections()):
        for key in list(parser[section]):
            if _is_secret_key(key):
                parser.remove_option(section, key)
    return _encode_ini(parser)


def _merge_without_credentials(backup, local):
    restored = _parse_ini(_without_credentials(backup))
    if local is None:
        return _encode_ini(restored)
    existing = _parse_ini(local)
    # An existing Token belongs to the endpoint it was saved for.
    for key in ("school_host", "yun_host", "school_id"):
        if restored.get("Yun", key, fallback="") != existing.get("Yun", key, fallback=""):
            return _encode_ini(restored)
    for section in (existing.default_section, *existing.sections()):
        if section != existing.default_section and not restored.has_section(section):
            restored.add_section(section)
        for key, value in existing[section].items():
            if _is_secret_key(key):
                restored.set(section, key, value)
    return _encode_ini(restored)


def _safe_component(value):
    return (isinstance(value, str) and 0 < len(value) <= 255 and
            value not in (".", "..") and not value.endswith((".", " ")) and
            not any(ord(char) < 32 or char in '<>:"/\\|?*' for char in value) and
            value.split(".", 1)[0].upper() not in _WINDOWS_RESERVED)


def _allowed_member(name):
    if not isinstance(name, str) or not name or len(name) > 1024 or "\\" in name or "\x00" in name:
        return False
    parts = name.split("/")
    if any(not _safe_component(part) for part in parts):
        return False
    if name == "config/config.ini":
        return True
    if name.startswith("data/"):
        parts = parts[1:]
        if parts in (["settings.json"], ["ui.json"], ["current_route_plan.json"]):
            return True
        if len(parts) == 2 and parts[0] == "config_backups" and parts[1].lower().endswith(".ini"):
            return True
        if len(parts) == 3 and parts[0] == "route_plans" and _PLAN_ID.fullmatch(parts[1]):
            return parts[2] == "meta.json"
        if (len(parts) == 4 and parts[0] == "route_plans" and _PLAN_ID.fullmatch(parts[1]) and
                parts[2] == "task" and parts[3] == "route.json"):
            return True
        if len(parts) == 4 and parts[0] == "route_collections" and _HASH.fullmatch(parts[1]):
            if parts[2] == "content":
                return (_HASH.fullmatch(Path(parts[3]).stem) and
                        parts[3].endswith(".json"))
            return (_HASH.fullmatch(parts[2]) and
                    parts[3] in ("collection.json", "preferences.json"))
        if len(parts) == 5 and parts[0] == "route_collections" and _HASH.fullmatch(parts[1]):
            return (_HASH.fullmatch(parts[2]) and parts[3] == "routes" and
                    _PLAN_ID.fullmatch(Path(parts[4]).stem) and parts[4].endswith(".json"))
        if len(parts) == 3 and parts[0] == "media" and _PLAN_ID.fullmatch(parts[1]):
            return _safe_component(parts[2])
        return False
    return (len(parts) == 4 and parts[:3] == ["core", "route_library", "unbound"] and
            parts[3].lower().endswith(".json"))


def _is_link_or_junction(path):
    path = Path(path)
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction) and is_junction():
        return True
    try:
        attributes = path.lstat().st_file_attributes
    except (AttributeError, OSError):
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _walk_files(path):
    """Yield regular files without following symlinks or directory junctions."""
    path = Path(path)
    if _is_link_or_junction(path) or not path.exists():
        return
    if path.is_file():
        yield path
        return
    if not path.is_dir():
        return
    try:
        with os.scandir(path) as entries:
            children = sorted(entries, key=lambda item: item.name.casefold())
    except OSError:
        return
    for child in children:
        child_path = Path(child.path)
        if _is_link_or_junction(child_path):
            continue
        if child.is_dir(follow_symlinks=False):
            yield from _walk_files(child_path)
        elif child.is_file(follow_symlinks=False):
            yield child_path


def _tree_has_link(path):
    pending = [Path(path)]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                children = list(entries)
        except OSError:
            continue
        for child in children:
            child_path = Path(child.path)
            if _is_link_or_junction(child_path):
                return True
            if child.is_dir(follow_symlinks=False):
                pending.append(child_path)
    return False


def _sha256_file(path):
    digest = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as stream:
        while True:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _read_member_limited(archive, name, limit):
    result = bytearray()
    with archive.open(name, "r") as source:
        while True:
            chunk = source.read(min(1024 * 1024, limit + 1 - len(result)))
            if not chunk:
                break
            result.extend(chunk)
            if len(result) > limit:
                raise ValueError("备份中的文本文件超过安全上限。")
    return bytes(result)


def _is_under(path, base):
    try:
        Path(path).resolve().relative_to(Path(base).resolve())
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def _plain_path(path):
    value = str(path)
    if value.startswith("\\\\?\\UNC\\"):
        return "\\\\" + value[8:]
    if value.startswith("\\\\?\\"):
        return value[4:]
    return value


def _extended_path(path):
    resolved = Path(path).resolve()
    if os.name != "nt":
        return resolved
    value = str(resolved)
    if value.startswith("\\\\?\\"):
        return resolved
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def _rebase_path(value, source_root, target_root):
    if not isinstance(value, str) or not value:
        return value
    candidate = Path(_plain_path(value))
    if not candidate.is_absolute():
        return value
    try:
        relative = candidate.resolve(strict=False).relative_to(Path(_plain_path(source_root)).resolve(strict=False))
    except (OSError, ValueError, RuntimeError):
        return value
    return str(Path(_plain_path(target_root)).resolve(strict=False) / relative)


def _rewrite_json_paths(raw, source_root, target_root, *, settings=False):
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError) as exc:
        raise ValueError("备份中的设置或路线方案 JSON 格式无效。") from exc
    if settings:
        if not isinstance(value, dict):
            raise ValueError("备份中的设置必须是 JSON 对象。")
        for key in ("interpreter", "task_dir", "face_photo", "face_detection", "face_video"):
            if key in value:
                value[key] = _rebase_path(value[key], source_root, target_root)
    else:
        def rebase(item):
            if isinstance(item, dict):
                return {key: rebase(child) for key, child in item.items()}
            if isinstance(item, list):
                return [rebase(child) for child in item]
            if isinstance(item, str):
                return _rebase_path(item, source_root, target_root)
            return item
        value = rebase(value)
    return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")


class DataMaintenance:
    """Manage only known local user-data paths; runtime, logs, and caches stay out of backups."""

    def __init__(self, data_root, config_path=None, *, is_running=None, validate_config=None, validate_settings=None):
        raw_data_root = Path(data_root)
        if _is_link_or_junction(raw_data_root):
            raise ValueError("数据目录不能是符号链接。")
        self.data_root = _extended_path(raw_data_root)
        self.project_root = self.data_root.parent
        raw_config_path = Path(config_path) if config_path is not None else self.project_root / "core" / "config.ini"
        if _is_link_or_junction(raw_config_path):
            raise ValueError("配置文件不能是符号链接。")
        self.config_path = _extended_path(raw_config_path)
        if not _is_under(self.config_path, self.project_root):
            raise ValueError("配置文件必须位于项目目录中。")
        self.route_library = self.config_path.parent / "route_library" / "unbound"
        self.is_running = is_running or (lambda: False)
        self.validate_config = validate_config
        self.validate_settings = validate_settings
        self.lock = threading.RLock()

    def _inventory_roots(self):
        return [
            ("configuration", "配置与偏好", [self.data_root / "settings.json",
                self.data_root / "ui.json", self.config_path], True, True),
            ("route_collections", "路线收藏", [self.data_root / "route_collections",
                self.route_library], True, False),
            ("route_plans", "路线方案快照", [self.data_root / "route_plans",
                self.data_root / "current_route_plan.json"], True, False),
            ("config_backups", "旧配置备份", [self.data_root / "config_backups"], True, True),
            ("runs", "运行记录与日志", [self.data_root / "runs"], False, False),
            ("media", "照片素材", [self.data_root / "media"], False, True),
            ("runtime", "Python 隔离环境", [self.data_root / "runtime-venv",
                self.project_root / ".venv", self.config_path.parent / ".venv"], False, False),
            ("cache_and_logs", "缓存与启动日志", [self.data_root / "task_catalog.json",
                self.data_root / "checkpoint_state.json", self.data_root / "server.log"], False, False),
        ]

    def inventory(self):
        with self.lock:
            categories = []
            for category_id, label, roots, backup_default, sensitive in self._inventory_roots():
                files = 0
                size = 0
                for root in roots:
                    for path in _walk_files(root):
                        try:
                            size += path.stat().st_size
                            files += 1
                        except OSError:
                            continue
                categories.append({"id": category_id, "label": label, "files": files,
                                   "bytes": size, "included_by_default": backup_default,
                                   "sensitive": sensitive})
            return {"categories": categories,
                    "total_bytes": sum(category["bytes"] for category in categories)}

    def _backup_sources(self, include_media):
        sources = []
        for name in ("settings.json", "ui.json"):
            path = self.data_root / name
            if path.is_file() and not path.is_symlink():
                sources.append(("data/" + name, path, "raw"))
        pointer = self.data_root / "current_route_plan.json"
        if pointer.is_file() and not pointer.is_symlink():
            sources.append(("data/current_route_plan.json", pointer, "raw"))
        for root, prefix in ((self.data_root / "route_plans", "data/route_plans"),
                             (self.data_root / "route_collections", "data/route_collections"),
                             (self.route_library, "core/route_library/unbound")):
            for path in _walk_files(root):
                try:
                    name = prefix + "/" + path.relative_to(root).as_posix()
                except ValueError:
                    continue
                if _allowed_member(name):
                    sources.append((name, path, "raw"))
        backup_root = self.data_root / "config_backups"
        if backup_root.is_dir() and not backup_root.is_symlink():
            for path in _walk_files(backup_root):
                if path.parent == backup_root and path.suffix.lower() == ".ini":
                    sources.append(("data/config_backups/" + path.name, path, "ini"))
        if self.config_path.is_file() and not self.config_path.is_symlink():
            sources.append(("config/config.ini", self.config_path, "ini"))
        if include_media:
            media_root = self.data_root / "media"
            for path in _walk_files(media_root):
                try:
                    name = "data/media/" + path.relative_to(media_root).as_posix()
                except ValueError:
                    continue
                if _allowed_member(name):
                    sources.append((name, path, "raw"))
        return sorted(sources, key=lambda item: item[0].casefold())

    def create_backup(self, *, include_credentials=False, include_media=False):
        if type(include_credentials) is not bool or type(include_media) is not bool:
            raise ValueError("凭证与媒体选项必须是布尔值。")
        with self.lock:
            stream = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024, mode="w+b")
            manifest = {
                "format": _FORMAT,
                "version": _VERSION,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "source_data_root": _plain_path(self.data_root),
                "source_project_root": _plain_path(self.project_root),
                "options": {"credentials": include_credentials, "media": include_media},
                "files": {},
            }
            try:
                backup_total = 0
                with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED,
                                     compresslevel=6, allowZip64=True) as archive:
                    for name, path, kind in self._backup_sources(include_media):
                        if not _allowed_member(name) or name in manifest["files"]:
                            raise ValueError("本地数据中包含不受支持或重复的备份路径。")
                        if path.stat().st_size > _MAX_MEMBER_BYTES:
                            raise ValueError("本地单个文件超过备份安全上限。")
                        info = {"size": 0, "sha256": ""}
                        digest = hashlib.sha256()
                        payload = None
                        if kind == "ini" and not include_credentials:
                            payload = _without_credentials(path.read_bytes())
                        elif name == "data/settings.json" and not include_media:
                            try:
                                settings = json.loads(path.read_text(encoding="utf-8-sig"))
                            except (OSError, ValueError) as exc:
                                raise ValueError("设置文件无法安全备份。") from exc
                            if not isinstance(settings, dict):
                                raise ValueError("设置文件不是 JSON 对象，无法安全备份。")
                            for key in ("face_photo", "face_detection", "face_video"):
                                settings.pop(key, None)
                            if "use_face" in settings:
                                settings["use_face"] = False
                            payload = json.dumps(settings, ensure_ascii=False, indent=2).encode("utf-8")
                        if payload is not None:
                            chunks = (payload,)
                            with archive.open(name, "w", force_zip64=True) as target:
                                for chunk in chunks:
                                    if len(chunk) > _MAX_MEMBER_BYTES:
                                        raise ValueError("本地单个文件超过备份安全上限。")
                                    target.write(chunk)
                                    info["size"] += len(chunk)
                                    digest.update(chunk)
                        else:
                            with path.open("rb") as source, archive.open(name, "w", force_zip64=True) as target:
                                while True:
                                    chunk = source.read(1024 * 1024)
                                    if not chunk:
                                        break
                                    if (info["size"] + len(chunk) > _MAX_MEMBER_BYTES or
                                            backup_total + info["size"] + len(chunk) > _MAX_ARCHIVE_BYTES):
                                        raise ValueError("本地数据总大小超过备份安全上限。")
                                    target.write(chunk)
                                    info["size"] += len(chunk)
                                    digest.update(chunk)
                        info["sha256"] = digest.hexdigest()
                        manifest["files"][name] = info
                        backup_total += info["size"]
                        if info["size"] > _MAX_MEMBER_BYTES:
                            raise ValueError("本地单个文件超过备份安全上限。")
                        if backup_total > _MAX_ARCHIVE_BYTES:
                            raise ValueError("本地数据总大小超过备份安全上限。")
                        if len(manifest["files"]) > _MAX_MEMBERS:
                            raise ValueError("本地文件数量超过备份安全上限。")
                    encoded_manifest = json.dumps(manifest, ensure_ascii=False,
                                                  sort_keys=True, separators=(",", ":"))
                    if len(encoded_manifest.encode("utf-8")) > _MAX_MANIFEST_BYTES:
                        raise ValueError("本地资料索引过大，无法生成可验证的备份。")
                    archive.writestr(_MANIFEST, encoded_manifest)
                stream.seek(0)
                return stream
            except Exception:
                stream.close()
                raise

    def _read_backup(self, stream):
        if not hasattr(stream, "seek") or not hasattr(stream, "read"):
            raise ValueError("备份必须是可定位的 ZIP 数据流。")
        try:
            stream.seek(0, os.SEEK_END)
            if stream.tell() > MAX_BACKUP_UPLOAD_BYTES:
                raise ValueError("备份 ZIP 文件超过安全上限。")
            stream.seek(0)
            with zipfile.ZipFile(stream, "r") as archive:
                infos = archive.infolist()
                if len(infos) > _MAX_MEMBERS + 1:
                    raise ValueError("备份文件数量过多。")
                names = set()
                folded = set()
                infos_by_name = {}
                total_size = 0
                for info in infos:
                    name = info.filename
                    if name in names or name.casefold() in folded:
                        raise ValueError("备份包含重复路径。")
                    names.add(name)
                    folded.add(name.casefold())
                    infos_by_name[name] = info
                    mode = (info.external_attr >> 16) & 0xFFFF
                    file_type = stat.S_IFMT(mode)
                    if (stat.S_ISLNK(mode) or (file_type and not stat.S_ISREG(mode)) or
                            info.is_dir() or info.flag_bits & 0x1):
                        raise ValueError("备份包含不支持的目录、链接或加密成员。")
                    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        raise ValueError("备份使用了不支持的压缩格式。")
                    if name != _MANIFEST and not _allowed_member(name):
                        raise ValueError("备份包含白名单以外的路径。")
                    if name != _MANIFEST and info.file_size > _MAX_MEMBER_BYTES:
                        raise ValueError("备份单个文件超过安全上限。")
                    if (name in _REPLACEABLE_FILES or name == "data/current_route_plan.json" or
                            name.endswith("/meta.json") or name.endswith("/collection.json") or
                            name.endswith("/preferences.json") or name.endswith("/result.json") or
                            name.startswith("data/config_backups/")):
                        if info.file_size > _MAX_TEXT_MEMBER_BYTES:
                            raise ValueError("备份中的设置或索引文件超过安全上限。")
                    total_size += info.file_size
                    if total_size > _MAX_ARCHIVE_BYTES:
                        raise ValueError("备份解压后的总大小超过安全上限。")
                if _MANIFEST not in names:
                    raise ValueError("备份缺少格式清单。")
                manifest_info = next(info for info in infos if info.filename == _MANIFEST)
                if manifest_info.file_size > _MAX_MANIFEST_BYTES:
                    raise ValueError("备份格式清单过大。")
                try:
                    manifest = json.loads(_read_member_limited(archive, _MANIFEST,
                                                 _MAX_MANIFEST_BYTES).decode("utf-8"))
                except (UnicodeError, ValueError, zipfile.BadZipFile) as exc:
                    raise ValueError("备份格式清单无效。") from exc
                if (not isinstance(manifest, dict) or manifest.get("format") != _FORMAT or
                        manifest.get("version") != _VERSION):
                    raise ValueError("备份格式或版本不受支持。")
                options = manifest.get("options")
                files = manifest.get("files")
                source_data_root = manifest.get("source_data_root")
                source_project_root = manifest.get("source_project_root")
                if (not isinstance(options, dict) or type(options.get("credentials")) is not bool or
                        type(options.get("media")) is not bool or not isinstance(files, dict) or
                        not isinstance(source_data_root, str) or not Path(source_data_root).is_absolute() or
                        not isinstance(source_project_root, str) or not Path(source_project_root).is_absolute()):
                    raise ValueError("备份格式清单字段无效。")
                if set(files) != names - {_MANIFEST}:
                    raise ValueError("备份清单与 ZIP 成员不一致。")
                actual_total = 0
                for name, record in files.items():
                    if (not _allowed_member(name) or not isinstance(record, dict) or
                            type(record.get("size")) is not int or record["size"] < 0 or
                            not isinstance(record.get("sha256"), str) or
                            not _HASH.fullmatch(record["sha256"])):
                        raise ValueError("备份文件记录无效。")
                    info = infos_by_name[name]
                    if info.file_size != record["size"]:
                        raise ValueError("备份文件大小与清单不一致。")
                    digest = hashlib.sha256()
                    size = 0
                    with archive.open(info, "r") as member:
                        while True:
                            chunk = member.read(1024 * 1024)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > record["size"] or size > _MAX_MEMBER_BYTES:
                                raise ValueError("备份文件解压大小超出声明或安全上限。")
                            digest.update(chunk)
                    actual_total += size
                    if actual_total > _MAX_ARCHIVE_BYTES:
                        raise ValueError("备份解压后的总大小超过安全上限。")
                    if size != record["size"] or digest.hexdigest() != record["sha256"]:
                        raise ValueError("备份文件校验失败。")
                self._validate_data_structure(archive, manifest)
                return manifest
        except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
            raise ValueError("无法读取备份 ZIP 文件。") from exc
        finally:
            try:
                stream.seek(0)
            except (AttributeError, OSError):
                pass

    def _validate_data_structure(self, archive, manifest):
        files = manifest["files"]
        for name, record in files.items():
            if name.startswith("data/route_collections/") and "/content/" in name:
                expected = Path(name).stem
                if record["sha256"] != expected:
                    raise ValueError("收藏路线内容编号与内容校验值不一致。")
        plan_ids = {name.split("/")[2] for name in files if name.startswith("data/route_plans/")}
        for plan_id in plan_ids:
            meta_name = f"data/route_plans/{plan_id}/meta.json"
            route_name = f"data/route_plans/{plan_id}/task/route.json"
            if meta_name not in files or route_name not in files:
                raise ValueError("路线方案快照缺少必要文件。")
            try:
                meta = json.loads(_read_member_limited(archive, meta_name,
                                         _MAX_TEXT_MEMBER_BYTES).decode("utf-8-sig"))
            except (UnicodeError, ValueError, KeyError) as exc:
                raise ValueError("路线方案元数据无效。") from exc
            if (not isinstance(meta, dict) or meta.get("id") != plan_id or
                    meta.get("sha256") != files[route_name]["sha256"]):
                raise ValueError("路线方案内容与元数据不匹配。")
        pointer_name = "data/current_route_plan.json"
        if pointer_name in files:
            try:
                pointer = json.loads(_read_member_limited(archive, pointer_name,
                                            _MAX_TEXT_MEMBER_BYTES).decode("utf-8-sig"))
            except (UnicodeError, ValueError) as exc:
                raise ValueError("当前路线方案指针无效。") from exc
            if (not isinstance(pointer, dict) or not isinstance(pointer.get("id"), str) or
                    pointer["id"] not in plan_ids):
                raise ValueError("当前路线方案指针没有对应快照。")

    def validate_backup(self, stream):
        manifest = self._read_backup(stream)
        total = sum(record["size"] for record in manifest["files"].values())
        categories = set()
        for name in manifest["files"]:
            if name.startswith("data/"):
                categories.add(name.split("/")[1])
            elif name == "config/config.ini":
                categories.add("configuration")
            elif name.startswith("core/route_library/unbound/"):
                categories.add("route_library")
        return {"valid": True, "files": len(manifest["files"]), "bytes": total,
                "credentials": manifest["options"]["credentials"],
                "media": manifest["options"]["media"],
                "categories": sorted(categories)}

    def _destination(self, name):
        parts = name.split("/")
        if parts[0] == "config":
            return self.config_path
        if parts[:3] == ["core", "route_library", "unbound"]:
            return self.route_library.joinpath(*parts[3:])
        if parts[0] == "data":
            return self.data_root.joinpath(*parts[1:])
        raise ValueError("备份目标路径无效。")

    @staticmethod
    def _assert_no_links(path, stop):
        path = Path(path)
        stop = Path(stop)
        current = path
        while True:
            if current.exists() or _is_link_or_junction(current):
                if _is_link_or_junction(current):
                    raise ValueError("恢复目标路径包含符号链接或目录联接，已停止以保护本地资料。")
            if current == stop:
                break
            if current.parent == current:
                raise ValueError("恢复目标路径不在项目目录内。")
            current = current.parent

    @staticmethod
    def _atomic_write(path, raw):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + "." + secrets.token_hex(8) + ".tmp")
        try:
            with temp.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            try:
                temp.unlink()
            except FileNotFoundError:
                pass

    def _prepare_restore_files(self, archive, manifest, include_credentials, include_media, stage_root):
        replacements = []
        unchanged = []
        conflicts = []
        source_project = manifest["source_project_root"]
        for index, name in enumerate(manifest["files"]):
            if name.startswith("data/media/") and not include_media:
                continue
            if name.startswith("data/media/") and not manifest["options"]["media"]:
                continue
            target = self._destination(name)
            allowed_roots = (self.data_root, self.config_path.parent.parent.resolve())
            if not any(_is_under(target, root) for root in allowed_roots):
                raise ValueError("恢复目标路径超出了项目目录。")
            self._assert_no_links(target.parent, self.project_root)
            if _is_link_or_junction(target):
                raise ValueError("恢复目标文件是符号链接或目录联接，已停止以保护本地资料。")
            stage_file = stage_root / f"{index:06d}"
            transformed = (name == "config/config.ini" or name == "data/settings.json" or
                           (name.startswith("data/config_backups/") and not
                            (include_credentials and manifest["options"]["credentials"])) or
                           (name.startswith("data/route_plans/") and name.endswith("/meta.json")) or
                           (name.startswith("data/media/") and name.endswith("/result.json")))
            if transformed:
                raw = _read_member_limited(archive, name, _MAX_TEXT_MEMBER_BYTES)
                if hashlib.sha256(raw).hexdigest() != manifest["files"][name]["sha256"]:
                    raise ValueError("备份文件在恢复期间发生变化。")
                if name == "config/config.ini":
                    if not (include_credentials and manifest["options"]["credentials"]):
                        local = (self.config_path.read_bytes()
                                 if self.config_path.is_file() and not self.config_path.is_symlink() else None)
                        raw = _merge_without_credentials(raw, local)
                    if self.validate_config is not None:
                        self.validate_config(raw.decode("utf-8-sig"))
                elif name.startswith("data/config_backups/"):
                    raw = _without_credentials(raw)
                elif name == "data/settings.json":
                    raw = _rewrite_json_paths(raw, source_project, self.project_root, settings=True)
                    if not include_media:
                        try:
                            settings = json.loads(raw.decode("utf-8"))
                        except ValueError:
                            raise ValueError("备份中的设置格式无效。") from None
                        local = {}
                        local_path = self.data_root / "settings.json"
                        if local_path.is_file() and not local_path.is_symlink():
                            try:
                                local = json.loads(local_path.read_text(encoding="utf-8-sig"))
                            except (OSError, ValueError):
                                local = {}
                        for key in ("face_photo", "face_detection", "face_video", "use_face"):
                            settings[key] = local.get(key, "" if key != "use_face" else False)
                        raw = json.dumps(settings, ensure_ascii=False, indent=2).encode("utf-8")
                    if self.validate_settings is not None:
                        self.validate_settings(json.loads(raw))
                else:
                    raw = _rewrite_json_paths(raw, source_project, self.project_root)
                with stage_file.open("xb") as output:
                    output.write(raw)
            else:
                digest = hashlib.sha256()
                size = 0
                expected = manifest["files"][name]
                with archive.open(name, "r") as source, stage_file.open("xb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > expected["size"] or size > _MAX_MEMBER_BYTES:
                            raise ValueError("备份文件在恢复期间超过安全上限。")
                        digest.update(chunk)
                        output.write(chunk)
                if size != expected["size"] or digest.hexdigest() != expected["sha256"]:
                    raise ValueError("备份文件在恢复期间发生变化。")
            _, staged_hash = _sha256_file(stage_file)
            existed = target.exists()
            if existed:
                if not target.is_file():
                    conflicts.append(name)
                    stage_file.unlink()
                    continue
                try:
                    existing_hash = _sha256_file(target)[1]
                    if (existing_hash != staged_hash and transformed and name not in _REPLACEABLE_FILES
                            and target.stat().st_size <= _MAX_TEXT_MEMBER_BYTES):
                        # Compare the same representation without replacing the original file.
                        existing = target.read_bytes()
                        if name.startswith("data/config_backups/"):
                            existing = _without_credentials(existing)
                        else:
                            existing = _rewrite_json_paths(existing, self.project_root, self.project_root)
                        existing_hash = hashlib.sha256(existing).hexdigest()
                except (OSError, ValueError):
                    conflicts.append(name)
                    stage_file.unlink()
                    continue
                if existing_hash == staged_hash:
                    unchanged.append(name)
                    stage_file.unlink()
                elif name in _REPLACEABLE_FILES:
                    replacements.append((name, stage_file, target, True))
                else:
                    conflicts.append(name)
                    stage_file.unlink()
            else:
                replacements.append((name, stage_file, target, False))
        if conflicts:
            raise ValueError("恢复会覆盖不同的本地路线、收藏或媒体资料，已整批停止：" + ", ".join(conflicts[:8]))
        return replacements, unchanged

    def restore_backup(self, stream, *, include_credentials=False, include_media=False, confirm=False):
        if type(confirm) is not bool or confirm is not True:
            raise ValueError("恢复前必须显式确认。")
        if type(include_credentials) is not bool or type(include_media) is not bool:
            raise ValueError("凭证与媒体选项必须是布尔值。")
        with self.lock:
            if self.is_running():
                raise RuntimeError("任务或其他操作运行期间不能恢复资料。")
            manifest = self._read_backup(stream)
            if include_credentials and not manifest["options"]["credentials"]:
                raise ValueError("这份备份没有包含凭证。")
            if include_media and not manifest["options"]["media"]:
                include_media = False
            self.project_root.mkdir(parents=True, exist_ok=True)
            stage_root = Path(tempfile.mkdtemp(prefix=".yuntrail-restore-", dir=self.project_root))
            try:
                stream.seek(0)
                with zipfile.ZipFile(stream, "r") as archive:
                    replacements, unchanged = self._prepare_restore_files(
                        archive, manifest, include_credentials, include_media, stage_root)
                safety_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + secrets.token_hex(4)
                safety_root = self.data_root / "restore_safety" / safety_id
                old_values = {}
                self._assert_no_links(safety_root, self.project_root)
                for name, _, target, existed in replacements:
                    if existed:
                        try:
                            old_values[name] = target.read_bytes()
                        except OSError as exc:
                            raise ValueError("无法为本机旧设置创建恢复保护副本。") from exc
                for name, _, target, existed in replacements:
                    if existed and name in _REPLACEABLE_FILES:
                        backup = safety_root / ("config/config.ini" if name == "config/config.ini" else name)
                        self._atomic_write(backup, old_values[name])
                committed = []
                created_directories = []
                try:
                    for name, stage_file, target, existed in replacements:
                        missing = []
                        parent = target.parent
                        while parent != self.project_root and not parent.exists():
                            missing.append(parent)
                            parent = parent.parent
                        created_directories.extend(missing)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        self._assert_no_links(target.parent, self.project_root)
                        if _is_link_or_junction(target) or target.exists() != existed:
                            raise RuntimeError("恢复期间本地资料发生变化，请重新预检。")
                        if existed and _sha256_file(target)[1] != hashlib.sha256(old_values[name]).hexdigest():
                            raise RuntimeError("恢复期间本地资料发生变化，请重新预检。")
                        os.replace(stage_file, target)
                        committed.append((name, target, existed))
                except Exception as exc:
                    rollback_errors = []
                    for name, target, existed in reversed(committed):
                        try:
                            if existed:
                                self._atomic_write(target, old_values[name])
                            else:
                                target.unlink(missing_ok=True)
                        except Exception as rollback_exc:
                            rollback_errors.append(str(rollback_exc))
                    for directory in sorted(set(created_directories), key=lambda item: len(str(item)), reverse=True):
                        try:
                            directory.rmdir()
                        except OSError:
                            pass
                    if rollback_errors:
                        raise RuntimeError("恢复失败且自动回滚未能完全完成；本机保护副本保存在 restore_safety。") from exc
                    raise RuntimeError("恢复失败，已回滚本次写入。") from exc
                return {"restored_files": len(committed), "unchanged_files": len(unchanged),
                        "safety_backup_id": safety_id if old_values else None,
                        "server_reload_required": True,
                        "refresh": ["bootstrap", "config", "settings", "routes", "route_plan"]}
            finally:
                shutil.rmtree(stage_root, ignore_errors=True)

    def _protected_plans(self):
        pointer = self.data_root / "current_route_plan.json"
        if _is_link_or_junction(pointer):
            return set()
        try:
            current = json.loads(pointer.read_text(encoding="utf-8-sig")).get("id")
        except (OSError, ValueError, AttributeError):
            return set()
        if not isinstance(current, str) or not _PLAN_ID.fullmatch(current):
            return set()
        protected = set()
        pending = [current]
        while pending:
            plan_id = pending.pop()
            if plan_id in protected:
                continue
            protected.add(plan_id)
            plan_folder = self.data_root / "route_plans" / plan_id
            meta_path = self.data_root / "route_plans" / plan_id / "meta.json"
            if _is_link_or_junction(plan_folder) or _is_link_or_junction(meta_path):
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            for parent in (meta.get("parent_id"), meta.get("root_id")):
                if isinstance(parent, str) and _PLAN_ID.fullmatch(parent) and parent not in protected:
                    pending.append(parent)
        return protected

    @staticmethod
    def _remove_tree(path):
        path = Path(path)
        if _is_link_or_junction(path) or not path.is_dir() or _tree_has_link(path):
            return 0
        removed = sum(1 for _ in _walk_files(path))
        shutil.rmtree(path)
        return removed

    def cleanup(self, categories, *, confirm=False):
        if type(confirm) is not bool or confirm is not True:
            raise ValueError("清理前必须显式确认。")
        if (not isinstance(categories, list) or not categories or
                any(not isinstance(item, str) or item not in _CLEANUP_CATEGORIES for item in categories) or
                len(set(categories)) != len(categories)):
            raise ValueError("请选择不重复的有效清理类别。")
        with self.lock:
            if self.is_running():
                raise RuntimeError("任务或其他操作运行期间不能清理本地资料。")
            removed = {category: 0 for category in categories}
            plan_targets = []
            run_targets = []
            backup_targets = []
            if "old_plans" in categories:
                protected = self._protected_plans()
                root = self.data_root / "route_plans"
                if root.is_dir() and not _is_link_or_junction(root):
                    for path in list(root.iterdir()):
                        if (_PLAN_ID.fullmatch(path.name) and path.name not in protected and
                                path.is_dir() and not _is_link_or_junction(path)):
                            plan_targets.append(path)
            if "runs" in categories:
                root = self.data_root / "runs"
                if root.is_dir() and not _is_link_or_junction(root):
                    for path in list(root.iterdir()):
                        if (re.fullmatch(r"\d{8}-\d{6}-\d{6}", path.name) and
                                path.is_dir() and not _is_link_or_junction(path)):
                            run_targets.append(path)
            if "config_backups" in categories:
                root = self.data_root / "config_backups"
                if root.is_dir() and not _is_link_or_junction(root):
                    for path in list(root.iterdir()):
                        if path.is_file() and not _is_link_or_junction(path) and path.suffix.lower() == ".ini":
                            backup_targets.append(path)
            if any(_tree_has_link(path) for path in plan_targets + run_targets):
                raise ValueError("清理目标包含符号链接或目录联接，已保留全部资料。")
            for path in plan_targets:
                removed["old_plans"] += self._remove_tree(path)
            for path in run_targets:
                removed["runs"] += self._remove_tree(path)
            for path in backup_targets:
                path.unlink()
                removed["config_backups"] += 1
            return {"removed": removed, "protected_plan_ids": sorted(self._protected_plans()),
                    "refresh": ["data_inventory"]}
