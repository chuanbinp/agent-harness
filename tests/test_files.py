import io
import json
import os
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from main import reply
from tools import TOOLS, execute_tool
from sandbox_worker import edit_file, read_file, write_file


class FileToolTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        for name, handler in [("read_file", read_file), ("write_file", write_file), ("edit_file", edit_file)]:
            self.enterContext(patch.dict(TOOLS[name], {"handler": handler}))

    def call(self, name, **arguments):
        return json.loads(execute_tool(name, json.dumps(arguments)))

    def test_nested_unicode_file_round_trip(self):
        content = "Hello, café!\nこんにちは\n"
        result = self.call("write_file", path="nested/notes.txt", content=content)
        self.assertEqual(result, {"path": "nested/notes.txt", "bytes_written": len(content.encode("utf-8"))})
        self.assertEqual(self.call("read_file", path="nested/notes.txt")["content"], content)

    def test_write_overwrites_and_accepts_empty_content(self):
        write_file("notes.txt", "original")
        for content in ("updated", ""):
            with self.subTest(content=content):
                result = self.call("write_file", path="notes.txt", content=content)
                self.assertEqual(result["bytes_written"], len(content.encode("utf-8")))
                self.assertEqual(read_file("notes.txt")["content"], content)

    def test_edit_preserves_unrelated_text_and_line_endings(self):
        content = "First line\r\nHello, café!\r\nLast line\r\n"
        write_file("notes.txt", content)
        result = self.call("edit_file", path="notes.txt", old_text="café", new_text="世界")
        expected = content.replace("café", "世界")
        self.assertNotIn("error", result)
        self.assertEqual((self.root / "notes.txt").read_bytes(), expected.encode("utf-8"))

    def test_edit_can_delete_text(self):
        write_file("notes.txt", "keep remove end")
        result = self.call("edit_file", path="notes.txt", old_text="remove ", new_text="")
        self.assertNotIn("error", result)
        self.assertEqual(read_file("notes.txt")["content"], "keep end")

    def test_failed_edits_do_not_change_file(self):
        original = "repeat repeat"
        write_file("notes.txt", original)
        for old_text in ("missing", "repeat", ""):
            with self.subTest(old_text=old_text):
                result = self.call("edit_file", path="notes.txt", old_text=old_text, new_text="changed")
                self.assertIn("error", result)
                self.assertEqual(read_file("notes.txt")["content"], original)
        write_file("empty.txt", "")
        with self.assertRaises(ValueError):
            edit_file("empty.txt", "", "changed")
        self.assertEqual(read_file("empty.txt")["content"], "")

    def test_missing_or_non_utf8_files_return_errors(self):
        self.assertIn("error", self.call("read_file", path="missing.txt"))
        self.assertIn("error", self.call("edit_file", path="missing.txt", old_text="old", new_text="new"))
        (self.root / "binary.bin").write_bytes(b"\xff")
        self.assertIn("error", self.call("read_file", path="binary.bin"))

    def test_invalid_arguments_do_not_write_files(self):
        invalid_calls = [
            ("read_file", {"path": 1}),
            ("read_file", {"path": ""}),
            ("write_file", {"path": "file.txt", "content": 123}),
            ("write_file", {"path": "file.txt", "content": "data", "extra": True}),
            ("edit_file", {"path": "file.txt", "old_text": "old", "new_text": False}),
        ]
        for name, arguments in invalid_calls:
            with self.subTest(name=name, arguments=arguments):
                self.assertIn("error", self.call(name, **arguments))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_absolute_and_outside_paths_are_rejected(self):
        outside = Path(self.enterContext(TemporaryDirectory())).resolve()
        target = outside / "protected.txt"
        target.write_text("unchanged", encoding="utf-8")
        paths = [str(target), os.path.relpath(target, self.root), str(self.root / "inside.txt")]
        for path in paths:
            with self.subTest(path=path):
                self.assertIn("error", self.call("read_file", path=path))
                self.assertIn("error", self.call("write_file", path=path, content="changed"))
                self.assertIn("error", self.call("edit_file", path=path, old_text="unchanged", new_text="changed"))
        self.assertEqual(target.read_text(), "unchanged")
        self.assertFalse((self.root / "inside.txt").exists())

    def test_symlink_escapes_are_rejected(self):
        outside = Path(self.enterContext(TemporaryDirectory())).resolve()
        target = outside / "protected.txt"
        target.write_text("unchanged", encoding="utf-8")
        (self.root / "link.txt").symlink_to(target)
        (self.root / "linked").symlink_to(outside, target_is_directory=True)
        self.assertIn("error", self.call("read_file", path="link.txt"))
        self.assertIn("error", self.call("write_file", path="link.txt", content="changed"))
        self.assertIn("error", self.call("write_file", path="linked/new.txt", content="changed"))
        self.assertIn("error", self.call("edit_file", path="link.txt", old_text="unchanged", new_text="changed"))
        self.assertEqual(target.read_text(), "unchanged")
        self.assertFalse((outside / "new.txt").exists())

    def test_model_can_write_read_and_edit_through_registry(self):
        operations = [
            ("write_file", {"path": "notes.txt", "content": "hello world"}),
            ("read_file", {"path": "notes.txt"}),
            ("edit_file", {"path": "notes.txt", "old_text": "world", "new_text": "agent"}),
        ]
        turns = []
        for index, (name, arguments) in enumerate(operations):
            call = SimpleNamespace(type="function_call", name=name, call_id=f"file-{index}", arguments=json.dumps(arguments))
            turns.append(SimpleNamespace(output=[call], usage=None))
        final = SimpleNamespace(output=[], output_text="Done", usage=None)
        client = Mock()
        client.responses.create.side_effect = [*turns, final]
        messages = []
        with redirect_stdout(io.StringIO()):
            self.assertIs(reply(client, "test/model", messages, "Update notes"), final)
        results = [item for item in messages if isinstance(item, dict) and item.get("type") == "function_call_output"]
        self.assertEqual([item["call_id"] for item in results], ["file-0", "file-1", "file-2"])
        self.assertEqual(json.loads(results[1]["output"])["content"], "hello world")
        self.assertEqual(read_file("notes.txt")["content"], "hello agent")


if __name__ == "__main__":
    unittest.main()
