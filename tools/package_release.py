#!/usr/bin/env python3
"""Build a repeatable Windows ZIP from one explicitly tagged Git commit."""
from __future__ import annotations

import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import sys
import tempfile
import zipfile


REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_ROOT = "YunTrail"

# Exact portable runtime and help files. Never glob the working tree.
ALLOWLIST = (
    "LICENSE",
    "README.md",
    "USAGE.md",
    "core/__init__.py",
    "core/checkpoint.py",
    "core/config.example.ini",
    "core/drift.py",
    "core/engine.py",
    "core/face_guard.py",
    "core/protocol.py",
    "core/requirements-photo.txt",
    "core/requirements.txt",
    "core/route_validation.py",
    "core/run_events.py",
    "core/transport_policy.py",
    "docs/images/history-import.png",
    "docs/images/home.png",
    "launcher/account_service.py",
    "launcher/assets/leaflet/LICENSE",
    "launcher/assets/leaflet/leaflet.css",
    "launcher/assets/leaflet/leaflet.js",
    "launcher/bootstrap.ps1",
    "launcher/capture.js",
    "launcher/copy.json",
    "launcher/data_maintenance.py",
    "launcher/environment_service.py",
    "launcher/index.html",
    "launcher/login.html",
    "launcher/models/LICENSE",
    "launcher/models/face_detection_yunet_2023mar.onnx",
    "launcher/offline_face_home.json",
    "launcher/offline_plain_home.json",
    "launcher/panel_auth.py",
    "launcher/photo_tool.py",
    "launcher/route_collections.py",
    "launcher/route_geometry.py",
    "launcher/route_humanizer.py",
    "launcher/route_plan.py",
    "launcher/run_state.py",
    "launcher/runtime.json",
    "launcher/server.py",
    "launcher/start.py",
    "launcher/styles/atelier.css",
    "launcher/terminal.py",
    "launcher/ui/atelier.js",
    "launcher/ui/connection_state.js",
    "launcher/ui/history_view.js",
    "launcher/ui/run_view.js",
    "start.cmd",
)

REQUIRED_FILES = frozenset({
    "core/config.example.ini",
    "core/requirements.txt",
    "launcher/bootstrap.ps1",
    "launcher/runtime.json",
    "launcher/server.py",
    "launcher/start.py",
    "start.cmd",
})
FORBIDDEN_PATH_COMPONENTS = frozenset({
    ".launcher",
    "logs",
    "photos",
    "private",
    "route_library",
})
FORBIDDEN_SUFFIXES = frozenset({".bak", ".backup", ".fit", ".gpx", ".kml", ".log", ".tcx"})
USER_FIELDS_MUST_BE_EMPTY = {
    "User": (
        "token", "device_id", "map_key", "device_name", "utc", "uuid",
        "sign", "sys_edition", "sys_version",
    ),
    "Login": ("username", "password"),
}
TAG_PATTERN = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
OBJECT_ID_PATTERN = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")


class ReleaseError(Exception):
    """Raised when a release input or generated archive is unsafe or invalid."""


def run_git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ReleaseError(f"git {' '.join(args[:2])} failed: {detail}")
    return result.stdout


def is_forbidden_path(path: str) -> bool:
    normalized = PurePosixPath(path)
    parts = {part.lower() for part in normalized.parts}
    return (
        bool(parts & FORBIDDEN_PATH_COMPONENTS)
        or any(part.lower() == "config.ini" for part in normalized.parts)
        or normalized.suffix.lower() in FORBIDDEN_SUFFIXES
    )


def parse_tag(tag: str) -> tuple[str, str]:
    match = TAG_PATTERN.fullmatch(tag)
    if not match:
        raise ReleaseError("tag must use the exact vX.Y.Z format")
    version = ".".join(match.groups())
    return version, f"YunTrail_{version}_windows_x64.zip"


def resolve_commit(repo: Path, commit: str, tag: str) -> str:
    if not OBJECT_ID_PATTERN.fullmatch(commit):
        raise ReleaseError("--commit must be a full Git commit ID, not a branch or tag")
    resolved_commit = run_git(
        repo, "rev-parse", "--verify", f"{commit.lower()}^{{commit}}"
    ).decode("ascii").strip().lower()
    if resolved_commit != commit.lower():
        raise ReleaseError("--commit did not resolve to the exact supplied commit ID")
    tagged_commit = run_git(
        repo, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"
    ).decode("ascii").strip().lower()
    if tagged_commit != resolved_commit:
        raise ReleaseError(f"{tag} does not point to the supplied commit")
    return resolved_commit


def verify_allowlist_in_commit(repo: Path, commit: str) -> None:
    if len(ALLOWLIST) != len(set(ALLOWLIST)):
        raise ReleaseError("internal allowlist contains duplicate paths")
    for path in ALLOWLIST:
        if is_forbidden_path(path):
            raise ReleaseError(f"internal allowlist contains forbidden path: {path}")

    records = run_git(
        repo, "ls-tree", "-r", "-z", "--full-tree", commit, "--", *ALLOWLIST
    ).split(b"\0")
    found: set[str] = set()
    for record in records:
        if not record:
            continue
        header, raw_path = record.split(b"\t", 1)
        mode, object_type, _object_id = header.decode("ascii").split()
        path = raw_path.decode("utf-8")
        if mode not in {"100644", "100755"} or object_type != "blob":
            raise ReleaseError(f"allowlisted path is not a regular file: {path}")
        found.add(path)

    expected = set(ALLOWLIST)
    if found != expected:
        missing = ", ".join(sorted(expected - found))
        extra = ", ".join(sorted(found - expected))
        details = []
        if missing:
            details.append(f"missing: {missing}")
        if extra:
            details.append(f"unexpected: {extra}")
        raise ReleaseError("commit does not match release allowlist (" + "; ".join(details) + ")")


def validate_safe_example(data: bytes) -> None:
    parser = configparser.RawConfigParser(interpolation=None)
    try:
        parser.read_string(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, configparser.Error) as exc:
        raise ReleaseError("core/config.example.ini is not a valid UTF-8 INI example") from exc

    for section, keys in USER_FIELDS_MUST_BE_EMPTY.items():
        if not parser.has_section(section):
            raise ReleaseError(f"safe config example is missing [{section}]")
        for key in keys:
            if not parser.has_option(section, key) or parser.get(section, key).strip():
                raise ReleaseError(f"safe config example has a non-empty user field: {section}.{key}")
        for key, value in parser.items(section):
            if value.strip():
                raise ReleaseError(f"safe config example has a non-empty user field: {section}.{key}")


def validate_runtime_manifest(data: bytes) -> None:
    try:
        manifest = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReleaseError("launcher/runtime.json is not a valid runtime manifest") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise ReleaseError("launcher/runtime.json has an unsupported schema version")
    runtime = manifest.get("runtime") if isinstance(manifest, dict) else None
    if not isinstance(runtime, dict):
        raise ReleaseError("launcher/runtime.json is not a valid runtime manifest")

    required = (
        "installer_url",
        "installer_sha256",
        "authenticode_signer_subject_contains",
        "authenticode_required_status",
        "installer_file",
        "minimum_compatible_version",
        "maximum_compatible_version_exclusive",
        "python_version",
    )
    if any(not isinstance(runtime.get(key), str) or not runtime[key].strip() for key in required):
        raise ReleaseError("launcher/runtime.json is missing required installer fields")
    if not re.fullmatch(r"[0-9a-fA-F]{64}", runtime["installer_sha256"]):
        raise ReleaseError("launcher/runtime.json has an invalid installer SHA-256")
    version_values = []
    for key in (
        "minimum_compatible_version",
        "maximum_compatible_version_exclusive",
        "python_version",
    ):
        value = runtime[key]
        if not re.fullmatch(r"\d+\.\d+\.\d+", value):
            raise ReleaseError(f"launcher/runtime.json has an invalid {key}")
        version_values.append(tuple(int(part) for part in value.split(".")))
    minimum, maximum, pinned = version_values
    if minimum[0] != maximum[0] or not minimum < maximum or not minimum <= pinned < maximum:
        raise ReleaseError("launcher/runtime.json has inconsistent Python compatibility versions")
    imports = runtime.get("required_stdlib_imports")
    module_pattern = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
    if (
        not isinstance(imports, list)
        or not imports
        or any(not isinstance(name, str) or not module_pattern.fullmatch(name) for name in imports)
    ):
        raise ReleaseError("launcher/runtime.json has invalid required standard-library imports")


def validate_archive(path: Path) -> None:
    expected_files = set(ALLOWLIST)
    expected_directories: set[str] = set()
    for relative_path in ALLOWLIST:
        parts = PurePosixPath(relative_path).parts[:-1]
        for index in range(1, len(parts) + 1):
            expected_directories.add("/".join(parts[:index]))

    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise ReleaseError("generated ZIP could not be opened") from exc

    seen_entries: set[str] = set()
    found_files: set[str] = set()
    with archive:
        for info in archive.infolist():
            name = info.filename
            if "\\" in name or name.startswith("/"):
                raise ReleaseError(f"unsafe ZIP path: {name}")
            zip_path = PurePosixPath(name)
            if ".." in zip_path.parts or not zip_path.parts or zip_path.parts[0] != ARCHIVE_ROOT:
                raise ReleaseError(f"unsafe ZIP path: {name}")
            if name in seen_entries:
                raise ReleaseError(f"duplicate ZIP entry: {name}")
            seen_entries.add(name)

            relative = "/".join(zip_path.parts[1:])
            if not relative:
                if not info.is_dir():
                    raise ReleaseError("archive root is not a directory")
                continue
            if is_forbidden_path(relative):
                raise ReleaseError(f"forbidden path in ZIP: {relative}")

            if info.is_dir():
                if relative not in expected_directories:
                    raise ReleaseError(f"unexpected directory in ZIP: {relative}")
                continue

            if relative not in expected_files:
                raise ReleaseError(f"unexpected file in ZIP: {relative}")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise ReleaseError(f"symbolic link in ZIP: {relative}")
            found_files.add(relative)

        if found_files != expected_files:
            missing = ", ".join(sorted(expected_files - found_files))
            extra = ", ".join(sorted(found_files - expected_files))
            details = []
            if missing:
                details.append(f"missing: {missing}")
            if extra:
                details.append(f"unexpected: {extra}")
            raise ReleaseError("ZIP contents do not match allowlist (" + "; ".join(details) + ")")

        missing_required = REQUIRED_FILES - found_files
        if missing_required:
            raise ReleaseError("ZIP is missing runtime entry files: " + ", ".join(sorted(missing_required)))

        validate_safe_example(archive.read(f"{ARCHIVE_ROOT}/core/config.example.ini"))
        validate_runtime_manifest(archive.read(f"{ARCHIVE_ROOT}/launcher/runtime.json"))


def build_release(repo: Path, commit: str, tag: str, output: Path | None) -> Path:
    repo = repo.resolve()
    version, filename = parse_tag(tag)
    resolved_commit = resolve_commit(repo, commit, tag)
    verify_allowlist_in_commit(repo, resolved_commit)

    assets_dir = (repo / "assets").resolve()
    destination = output if output is not None else assets_dir / filename
    if not destination.is_absolute():
        destination = repo / destination
    destination = destination.resolve()
    if destination.parent != assets_dir or destination.name != filename:
        raise ReleaseError(f"output must be assets/{filename} inside the repository")
    if destination.exists():
        raise ReleaseError(f"refusing to overwrite existing asset: {destination}")
    assets_dir.mkdir(parents=True, exist_ok=True)

    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{filename}.", suffix=".tmp", dir=assets_dir
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as archive_file:
            result = subprocess.run(
                [
                    "git", "-C", str(repo), "archive", "--format=zip",
                    f"--prefix={ARCHIVE_ROOT}/", resolved_commit, "--", *ALLOWLIST,
                ],
                stdout=archive_file,
                stderr=subprocess.PIPE,
                check=False,
            )
        if result.returncode:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise ReleaseError(f"git archive failed: {detail}")
        validate_archive(temporary)
        try:
            os.link(temporary, destination)
        except FileExistsError as exc:
            raise ReleaseError(f"refusing to overwrite existing asset: {destination}") from exc
        except OSError as exc:
            raise ReleaseError(f"could not create asset without overwriting: {exc}") from exc
    finally:
        temporary.unlink(missing_ok=True)

    return destination


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True, help="full Git commit ID to package")
    parser.add_argument("--tag", required=True, help="matching release tag in vX.Y.Z form")
    parser.add_argument("--output", type=Path, help="defaults to assets/YunTrail_X.Y.Z_windows_x64.zip")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    try:
        artifact = build_release(args.repo, args.commit, args.tag, args.output)
    except (ReleaseError, OSError) as exc:
        print(f"release package failed: {exc}", file=sys.stderr)
        return 2

    digest = hashlib.sha256(artifact.read_bytes()).hexdigest()
    print(f"Created {artifact} from {args.tag} at {args.commit.lower()} (sha256 {digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
