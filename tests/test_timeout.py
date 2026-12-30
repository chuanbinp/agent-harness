"""A stalled sbx exec must not discard a healthy coding session."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from main import chat
from sandbox import Sandbox
from tools import TOOLS, bind_tools


class TimeoutTests(unittest.TestCase):
    def test_cli_timeout_does_not_print_worker_source(self):
        box = Sandbox(".")
        box.executable = "sbx"
        command = ["sbx", "exec", "python3", "-c", box.worker]
        with patch("sandbox.subprocess.run", side_effect=subprocess.TimeoutExpired(command, 40)):
            with self.assertRaisesRegex(TimeoutError, "sbx exec timed out after 40s") as stopped:
                box._cli("exec", box.name, "python3", "-c", box.worker, timeout=40)
        self.assertLess(len(str(stopped.exception)), 100)
        self.assertNotIn(box.worker, str(stopped.exception))

    def test_timed_out_tool_keeps_workspace_available_for_followup_and_export(self):
        with TemporaryDirectory() as directory:
            box = Sandbox(directory)
            box.ready = True
            box.baseline = {"app.py": "original"}
            box.output = Path(directory) / ".agent-harness"
            with patch.object(box, "_cli", side_effect=[
                TimeoutError("sbx exec timed out after 40s"),
                json.dumps({"ok": True, "result": {"content": "edited"}}),
                json.dumps({"ok": True, "result": {"app.py": "edited"}}),
            ]) as cli, redirect_stdout(io.StringIO()):
                result = box.call("browser_execute", args=["eval", "document.title"], timeout_seconds=30)
                self.assertTrue(result["timed_out"])
                self.assertIn("before retrying", result["error"])
                cli.assert_called_once()  # A timeout never replays an uncertain command.
                self.assertTrue(box.ready)
                self.assertEqual(box.call("read_file", path="app.py"), {"content": "edited"})
                output = box.export()
            self.assertEqual((output / "workspace/app.py").read_text(), "edited")
            self.assertIn("+edited", (output / "changes.patch").read_text())

    def test_chat_continues_after_real_subprocess_timeout(self):
        box = Sandbox(".")
        box.executable = "sbx"
        box.ready = True
        box.export = Mock(return_value=None)
        first = SimpleNamespace(type="function_call", name="browser_execute", call_id="eval-1",
                                arguments='{"args":["eval","document.title"],"timeout_seconds":30}')
        followup = SimpleNamespace(type="function_call", name="browser_execute", call_id="snapshot-2",
                                   arguments='{"args":["snapshot"],"timeout_seconds":30}')
        answer = SimpleNamespace(output=[], output_text="Recovered", usage=None)
        client = Mock()
        client.responses.create.side_effect = [
            SimpleNamespace(output=[first], usage=None),
            SimpleNamespace(output=[followup], usage=None), answer, answer,
        ]
        def run(command, **kwargs):
            if process.call_count == 1:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            kwargs["stdout"].write(b'{"ok":true,"result":{"stdout":"Page still available"}}')
            return SimpleNamespace(returncode=0)
        output = io.StringIO()
        with (
            patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}),
            patch("sandbox.subprocess.run", side_effect=run) as process,
            patch("builtins.input", side_effect=["Inspect the page", "Another question", "exit"]),
            redirect_stdout(output),
        ):
            bind_tools(box)
            chat(client, "test/model", box)
        self.assertTrue(box.ready)
        self.assertEqual(process.call_count, 2)
        self.assertEqual(client.responses.create.call_count, 4)
        result = client.responses.create.call_args_list[1].kwargs["input"][-1]
        self.assertEqual(result["call_id"], "eval-1")
        self.assertTrue(json.loads(result["output"])["timed_out"])
        self.assertNotIn(box.worker, output.getvalue())
        self.assertIn("Page still available", output.getvalue())
        self.assertIn("Goodbye.", output.getvalue())

    def test_startup_timeout_still_aborts_and_cleans_up(self):
        box = Sandbox(".")
        with (
            patch("sandbox.project_snapshot", return_value={}),
            patch.object(box, "_browser_image", return_value="test-image"),
            patch.object(box, "_cli", side_effect=TimeoutError("sbx create timed out")),
            patch.object(box, "close") as close,
            patch("sandbox.open_dashboard") as browser,
        ):
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                box.__enter__()
        close.assert_called_once()
        browser.assert_not_called()
        self.assertFalse(box.ready)
