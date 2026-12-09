from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "package_release.py"
SCRIPT_DEFINITIONS = runpy.run_path(str(SCRIPT), run_name="release_package_definitions")
ALLOWLIST = SCRIPT_DEFINITIONS["ALLOWLIST"]

SAFE_CONFIG_EXAMPLE = """\
[Yun]
publickey = synthetic-public

[User]
token =
device_id =
map_key =
device_name =
utc =
uuid =
sign =
sys_edition =
sys_version =

[Login]
username =
password =
"""

RUNTIME_MANIFEST = json.dumps({
    "schema_version": 1,
    "runtime": {
        "installer_url": "https://downloads.example.test/python.exe",
        "installer_sha256": "a" * 64,
        "authenticode_signer_subject_contains": "Example",
        "authenticode_required_status": "Valid",
        "installer_file": "python.exe",
        "minimum_compatible_version": "3.10.0",
        "maximum_compatible_version_exclusive": "3.14.0",
        "python_version": "3.13.17",
        "required_stdlib_imports": ["tkinter", "venv", "ssl"],
    }
})


class ReleasePackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.repo = Path(self.temporary.name) / "synthetic-repo"
        self.repo.mkdir()
        self._create_synthetic_repo()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(result.returncode, 0, result.stderr.strip())
        return result.stdout.strip()

    def _create_synthetic_repo(self) -> None:
        self._git("init", "-q")
        self._git("config", "user.name", "Release Test")
        self._git("config", "user.email", "release-test@example.test")
        for relative in ALLOWLIST:
            target = self.repo / Path(relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            if relative == "core/config.example.ini":
                content = SAFE_CONFIG_EXAMPLE.encode("utf-8")
            elif relative == "launcher/runtime.json":
                content = RUNTIME_MANIFEST.encode("utf-8")
            elif relative in ("launcher/bootstrap.ps1", "launcher/ui/connection_state.js"):
                content = (ROOT / relative).read_bytes()
            else:
                content = f"synthetic release fixture: {relative}\n".encode("utf-8")
            target.write_bytes(content)

        forbidden_fixtures = {
            ".launcher/settings.json": b"synthetic private settings",
            "core/config.ini": b"synthetic private account config",
            "core/route_library/private-route.json": b"synthetic route",
            "logs/app.log": b"synthetic log",
            "photos/private-photo.jpg": b"synthetic photo",
            "private/credentials.json": b"synthetic private data",
        }
        for relative, content in forbidden_fixtures.items():
            target = self.repo / Path(relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        self._git("add", "-A")
        self._git("commit", "-qm", "synthetic release source")
        self.commit = self._git("rev-parse", "HEAD")
        self._git("tag", "v1.2.3", self.commit)

    def _package(
        self,
        tag: str = "v1.2.3",
        filename: str = "YunTrail_1.2.3_windows_x64.zip",
        commit: str | None = None,
    ):
        output = self.repo / "assets" / filename
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--repo", str(self.repo),
                "--commit", commit or self.commit,
                "--tag", tag,
                "--output", str(output),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        return result, output

    def test_package_is_allowlisted_safe_and_reproducible(self) -> None:
        result, output = self._package()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.name, "YunTrail_1.2.3_windows_x64.zip")
        with zipfile.ZipFile(output) as archive:
            files = {name.removeprefix("YunTrail/") for name in archive.namelist()
                     if not name.endswith("/")}
            self.assertEqual(files, set(ALLOWLIST))
            connection_module = archive.read("YunTrail/launcher/ui/connection_state.js").decode("utf-8")
            self.assertEqual(connection_module.replace("\r\n", "\n"),
                             (ROOT / "launcher/ui/connection_state.js").read_text(encoding="utf-8"))
            self.assertNotIn("core/config.ini", files)
            self.assertFalse(any(name.startswith(".launcher/") for name in files))
            self.assertFalse(any("/route_library/" in name for name in files))
            self.assertFalse(any("/photos/" in name or "/logs/" in name for name in files))
            config_example = archive.read("YunTrail/core/config.example.ini").decode("utf-8")
            self.assertIn("token =", config_example)
            self.assertIn("username =", config_example)

        first_archive = output.read_bytes()
        output.unlink()
        result, _ = self._package()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_bytes(), first_archive)

    def test_tag_and_asset_name_must_match(self) -> None:
        result, output = self._package(tag="v9.9.9", filename="YunTrail_9.9.9_windows_x64.zip")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(output.exists())

        result, output = self._package(filename="YunTrail_9.9.9_windows_x64.zip")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(output.exists())

        self._git("commit", "--allow-empty", "-qm", "tag target differs")
        tagged_commit = self._git("rev-parse", "HEAD")
        self._git("tag", "v2.0.0", tagged_commit)
        result, output = self._package(
            tag="v2.0.0",
            filename="YunTrail_2.0.0_windows_x64.zip",
            commit=self.commit,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(output.exists())

    def test_nonempty_user_field_in_example_is_rejected(self) -> None:
        example = self.repo / "core" / "config.example.ini"
        example.write_text(SAFE_CONFIG_EXAMPLE.replace("token =\n", "token = synthetic-token\n"),
                          encoding="utf-8")
        self._git("add", "core/config.example.ini")
        self._git("commit", "-qm", "unsafe synthetic example")
        unsafe_commit = self._git("rev-parse", "HEAD")
        self._git("tag", "v1.2.4", unsafe_commit)

        result, output = self._package(
            tag="v1.2.4",
            filename="YunTrail_1.2.4_windows_x64.zip",
            commit=unsafe_commit,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("User.token", result.stderr)
        self.assertFalse(output.exists())

    @unittest.skipUnless(os.name == "nt", "Windows bootstrap smoke test")
    def test_extracted_archive_passes_bootstrap_self_test(self) -> None:
        result, output = self._package()
        self.assertEqual(result.returncode, 0, result.stderr)
        extract_root = self.repo / "extracted"
        with zipfile.ZipFile(output) as archive:
            archive.extractall(extract_root)

        bootstrap = extract_root / "YunTrail" / "launcher" / "bootstrap.ps1"
        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        self.assertIsNotNone(powershell)
        smoke = subprocess.run(
            [
                powershell,
                "-NoLogo",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(bootstrap),
                "-SelfTest",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(smoke.returncode, 0, smoke.stderr)
        self.assertIn("Self-test passed:", smoke.stdout)


if __name__ == "__main__":
    unittest.main()
