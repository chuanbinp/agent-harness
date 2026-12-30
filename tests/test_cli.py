"""CLI configuration and installed browser-build behavior."""

from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from main import main
from sandbox import Sandbox


class CLITests(unittest.TestCase):
    def test_current_directory_and_inherited_credentials(self):
        with TemporaryDirectory() as directory:
            with (
                chdir(directory),
                patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key", "OPENROUTER_MODEL": "test/model"}),
                patch.object(sys, "argv", ["harness"]),
                patch("main.OpenAI") as client,
                patch("main.Sandbox") as box,
                patch("main.bind_tools"),
                patch("main.chat"),
                redirect_stdout(io.StringIO()),
            ):
                main()
                box.assert_called_once_with(".")
                self.assertEqual(client.call_args.kwargs["api_key"], "test-key")
                self.assertEqual(Sandbox(".").repo, Path(directory).resolve())
                self.assertEqual(Path.cwd(), Path(directory).resolve())

    def test_repo_and_model_overrides(self):
        with (
            patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}),
            patch.object(sys, "argv", ["harness", "--repo", "/other/project", "--model", "other/model"]),
            patch("main.OpenAI"), patch("main.Sandbox") as box,
            patch("main.bind_tools"), patch("main.chat") as chat,
            redirect_stdout(io.StringIO()),
        ):
            main()
        box.assert_called_once_with("/other/project")
        self.assertEqual(chat.call_args.args[1], "other/model")

    def test_uninstall_dispatches_without_api_credentials(self):
        with (
            patch.dict(os.environ, {"OPENROUTER_API_KEY": "", "OPENROUTER_MODEL": ""}),
            patch.object(sys, "argv", ["harness", "uninstall", "--purge", "--repo", "/project"]),
            patch("main.uninstall") as uninstall,
            patch("main.OpenAI") as client,
            patch("main.Sandbox") as box,
        ):
            main()
        uninstall.assert_called_once_with(["--purge", "--repo", "/project"])
        client.assert_not_called()
        box.assert_not_called()

    def test_missing_credentials_fail_before_sandbox_startup(self):
        with (
            patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}),
            patch.object(sys, "argv", ["harness"]),
            patch("main.Sandbox") as box,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as stopped,
        ):
            main()
        self.assertEqual(stopped.exception.code, 2)
        box.assert_not_called()


class BrowserBuildTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.assets = self.root / "installed assets"
        self.assets.mkdir()
        source = Path(__file__).resolve().parents[1] / "browser"
        for name in ("build.sh", "Dockerfile"):
            shutil.copyfile(source / name, self.assets / name)
        self.assets.chmod(0o555)
        self.addCleanup(lambda: self.assets.chmod(0o755))
        self.project = self.root / "target project"
        self.project.mkdir()
        binaries = self.root / "bin"
        binaries.mkdir()
        docker = binaries / "docker"
        docker.write_text('''#!/bin/sh
set -eu
printf '%s\\n' "$@" >> "$BUILD_LOG"
case "$1" in
  build) printf 'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\\n' > "$3" ;;
  run) test "${FAIL_SMOKE:-0}" = 0 ;;
  save) : > "$4" ;;
  *) exit 2 ;;
esac
''')
        sbx = binaries / "sbx"
        sbx.write_text('''#!/bin/sh
set -eu
printf '%s\\n' "$@" >> "$BUILD_LOG"
''')
        for executable in (docker, sbx):
            executable.chmod(0o755)
        self.env = {
            **os.environ, "PATH": f"{binaries}:{os.environ['PATH']}",
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "BUILD_LOG": str(self.root / "build.log"),
        }
        self.pin = self.root / "cache/agent-harness/browser-image.txt"

    def build(self, *args):
        return subprocess.run(
            ["sh", str(self.assets / "build.sh"), *args],
            cwd=self.project, env=self.env, capture_output=True, text=True,
        )

    def test_build_uses_installed_assets_and_user_cache(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.pin.read_text().strip(), "sha256:" + "a" * 64)
        log = (self.root / "build.log").read_text()
        self.assertIn(str(self.assets), log)
        self.assertIn("template\nload\n", log)
        self.assertEqual(set(path.name for path in self.assets.iterdir()), {"Dockerfile", "build.sh"})
        self.assertEqual(list(self.project.iterdir()), [])

    def test_explicit_pin_path_overrides_cache_default(self):
        pin = self.root / "custom cache/image.txt"
        result = self.build(str(pin))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(pin.is_file())
        self.assertFalse(self.pin.exists())

    def test_failed_smoke_check_preserves_existing_pin(self):
        self.pin.parent.mkdir(parents=True)
        self.pin.write_text("previous image")
        self.env["FAIL_SMOKE"] = "1"
        result = self.build()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.pin.read_text(), "previous image")
        self.assertNotIn("template\nload\n", (self.root / "build.log").read_text())
