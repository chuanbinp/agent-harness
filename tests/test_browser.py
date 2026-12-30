import base64
from contextlib import chdir
import json
import os
import struct
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from sandbox_worker import COMMAND_OUTPUT_LIMIT, FILE_LIMIT, _run_command, browser_execute, browser_help
from tools import TOOLS, bind_tools, execute_tool


class BrowserTests(unittest.TestCase):
    def test_help_lists_commands_and_explains_one_command(self):
        with patch('sandbox_worker._run_command', return_value={}) as run:
            browser_help('')
            self.assertEqual(run.call_args.args, (['/usr/local/bin/agent-browser', '--help'], 15))
            browser_help('click')
            self.assertEqual(run.call_args.args, (['/usr/local/bin/agent-browser', 'click', '--help'], 15))

    def test_browser_arguments_reach_runner_without_shell_parsing(self):
        args = ['fill', '@e1', 'hello; $(echo injected)']
        with patch('sandbox_worker._run_command', return_value={'exit_code': 0}) as run:
            browser_execute(args, 20)
        run.assert_called_once_with(['/usr/local/bin/agent-browser', *args], 20)

    def test_runner_preserves_shell_metacharacters(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'injected'
            literal = f'$(touch {marker}); echo injected'
            result = _run_command([sys.executable, '-c', 'import sys; print(sys.argv[1])', literal], 5)
            self.assertEqual(result['stdout'].strip(), literal)
            self.assertFalse(marker.exists())

    def test_runner_bounds_output_and_stops_on_timeout(self):
        result = _run_command([sys.executable, '-c', 'print("x" * 20000)'], 5)
        self.assertEqual(len(result['stdout']), COMMAND_OUTPUT_LIMIT)
        self.assertTrue(result['stdout_truncated'])
        result = _run_command([sys.executable, '-c', 'import time; time.sleep(10)'], 1)
        self.assertTrue(result['timed_out'])

    def test_registry_validates_before_sandbox_execution(self):
        with patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}):
            with patch('sandbox.Sandbox') as box:
                bind_tools(box)
                for arguments in (
                    {'args': 'open example.com', 'timeout_seconds': 30},
                    {'args': [], 'timeout_seconds': 30},
                    {'args': ['open'], 'timeout_seconds': 61},
                    {'args': ['snapshot'], 'timeout_seconds': 10},
                    {'args': [3], 'timeout_seconds': 30},
                ):
                    self.assertIn('error', json.loads(execute_tool('browser_execute', json.dumps(arguments))))
                box.call.assert_not_called()
                box.call.return_value = {'stdout': 'help'}
                self.assertEqual(json.loads(execute_tool('browser_help', '{"command":""}')), {'stdout': 'help'})
                box.call.assert_called_once_with('browser_help', command='')


PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB9kAAAAASUVORK5CYII="
)


class ScreenshotTests(unittest.TestCase):
    def capture(self, image, args=None):
        paths = []

        def run(command, timeout):
            path = Path(command[2])
            paths.append(path)
            path.write_bytes(image)
            return {"exit_code": 0, "timed_out": False, "stdout": "Saved"}

        try:
            with patch('sandbox_worker._run_command', side_effect=run) as runner:
                result = browser_execute(args or ["screenshot"], 20)
                self.assertEqual(runner.call_args.args[1], 20)
                self.assertEqual(runner.call_args.args[0][3:], (args or ["screenshot"])[1:])
                return result
        finally:
            self.assertEqual(len(paths), 1)
            self.assertFalse(paths[0].parent.exists())

    def test_viewport_and_full_page_images_are_encoded_without_stdout_truncation(self):
        image = PNG + b"x" * COMMAND_OUTPUT_LIMIT
        for args in (["screenshot"], ["screenshot", "--full"]):
            with self.subTest(args=args):
                result = self.capture(image, args)
                self.assertEqual(result["screenshot"], {"width": 1, "height": 1, "bytes": len(image)})
                self.assertEqual(base64.b64decode(result["image_url"].split(",", 1)[1]), image)
                self.assertNotIn("base64", result["stdout"])

    def test_invalid_png_and_oversized_images_are_rejected_and_removed(self):
        for image in (b"not an image", PNG[:24], PNG + b"x" * FILE_LIMIT):
            with self.subTest(size=len(image)), self.assertRaises(ValueError):
                self.capture(image)

    def test_invalid_or_excessive_dimensions_are_rejected(self):
        for width, height in ((0, 1), (1, 0), (4000, 2001)):
            image = PNG[:16] + struct.pack(">II", width, height) + PNG[24:]
            with self.subTest(dimensions=(width, height)), self.assertRaises(ValueError):
                self.capture(image)

    def test_failed_or_timed_out_capture_returns_no_image(self):
        for failure in (
            {"exit_code": 1, "timed_out": False, "stderr": "Capture failed"},
            {"exit_code": -9, "timed_out": True},
        ):
            with self.subTest(failure=failure), patch('sandbox_worker._run_command', return_value=failure) as run:
                self.assertEqual(browser_execute(["screenshot"], 20), failure)
                self.assertFalse(Path(run.call_args.args[0][2]).parent.exists())

    def test_missing_output_is_a_recoverable_tool_error(self):
        with (
            patch.dict(TOOLS['browser_execute'], {'handler': browser_execute}),
            patch('sandbox_worker._run_command', return_value={"exit_code": 0, "timed_out": False}),
        ):
            result = execute_tool('browser_execute', '{"args":["screenshot"],"timeout_seconds":30}')
        self.assertIn('error', json.loads(result))

    def test_symlinks_and_nonregular_files_are_rejected(self):
        paths = []
        for kind in ('symlink', 'directory', 'fifo'):
            def run(command, timeout):
                path = Path(command[2])
                paths.append(path)
                if kind == 'symlink':
                    target = path.with_name('source.png')
                    target.write_bytes(PNG)
                    path.symlink_to(target)
                elif kind == 'directory':
                    path.mkdir()
                else:
                    os.mkfifo(path)
                return {"exit_code": 0, "timed_out": False}

            with self.subTest(kind=kind), patch('sandbox_worker._run_command', side_effect=run):
                with self.assertRaises((ValueError, OSError)):
                    browser_execute(["screenshot"], 20)
            self.assertFalse(paths[-1].parent.exists())

    def test_saved_png_is_preserved_and_attached_in_one_capture(self):
        with tempfile.TemporaryDirectory(prefix="saved screenshots ") as directory:
            path = Path(directory) / "og.png"
            for options in ([str(path)], [str(path), "--full"], ["--full", str(path)], ["-f", str(path)]):
                args = ["screenshot", *options]
                def capture(command, timeout):
                    flags = [arg for arg in options if arg in ("--full", "-f")]
                    self.assertEqual(command, ["/usr/local/bin/agent-browser", "screenshot", str(path), *flags])
                    path.write_bytes(PNG)
                    return {"exit_code": 0, "timed_out": False}
                with self.subTest(args=args), patch("sandbox_worker._run_command", side_effect=capture) as run:
                    result = browser_execute(args, 30)
                    run.assert_called_once()
                    self.assertEqual(path.read_bytes(), PNG)
                    self.assertEqual(base64.b64decode(result["image_url"].split(",", 1)[1]), PNG)
                    self.assertEqual(result["screenshot"]["path"], str(path))
                    self.assertIn("saved", result["stdout"])

    def test_relative_saved_path_is_resolved_from_worker_workspace(self):
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            path = Path("assets/og.png")
            def capture(command, timeout):
                self.assertEqual(command[2], str(path.absolute()))
                path.parent.mkdir()
                path.write_bytes(PNG)
                return {"exit_code": 0, "timed_out": False}
            with patch("sandbox_worker._run_command", side_effect=capture):
                result = browser_execute(["screenshot", str(path)], 30)
            self.assertEqual(result["screenshot"]["path"], "assets/og.png")
            self.assertEqual(path.read_bytes(), PNG)
            self.assertEqual(base64.b64decode(result["image_url"].split(",", 1)[1]), PNG)

    def test_saved_png_reuses_attachment_safety_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "saved.png"
            for image in (b"not a PNG", PNG + b"x" * FILE_LIMIT,
                          PNG[:16] + struct.pack(">II", 4000, 2001) + PNG[24:]):
                def capture(command, timeout):
                    path.write_bytes(image)
                    return {"exit_code": 0, "timed_out": False}
                with self.subTest(image_size=len(image)), patch("sandbox_worker._run_command", side_effect=capture):
                    with self.assertRaises(ValueError):
                        browser_execute(["screenshot", str(path)], 30)
                    self.assertEqual(path.read_bytes(), image)
            path.unlink()
            source = Path(directory) / "source.png"
            source.write_bytes(PNG)
            path.symlink_to(source)
            with patch("sandbox_worker._run_command", return_value={"exit_code": 0, "timed_out": False}):
                with self.assertRaises(OSError):
                    browser_execute(["screenshot", str(path)], 30)

    def test_advanced_options_and_help_keep_normal_cli_behavior(self):
        for args in (["screenshot", "--help"], ["screenshot", "--annotate", "/tmp/saved.png"],
                     ["screenshot", "body"], ["screenshot", "--screenshot-format", "jpeg"]):
            with patch('sandbox_worker._run_command', return_value={"exit_code": 0}) as run:
                self.assertEqual(browser_execute(args, 20), {"exit_code": 0})
                run.assert_called_once_with(["/usr/local/bin/agent-browser", *args], 20)
