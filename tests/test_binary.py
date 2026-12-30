"""Binary assets survive export and application without bypassing review checks."""

import base64
from contextlib import chdir, redirect_stdout
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from main import run_task
from patches import BINARY_REVIEW_NOTE, MAX_REVIEW_BYTES, make_patch, make_review_input, recognized_asset
from review import Review, review_patch
from sandbox import Sandbox, project_snapshot
from sandbox_worker import FILE_LIMIT, decode_file, encode_file, load, read_file, snapshot, validate_snapshot

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jB9kAAAAASUVORK5CYII=")
FONT = b"wOF2\0" + bytes(range(64))


def encoded(files):
    return {name: encode_file(data) for name, data in files.items()}


class BinaryFileTests(unittest.TestCase):
    def test_codec_and_guest_round_trip_keep_exact_bytes(self):
        files = {"index.html": b"<h1>Page</h1>\r\n", "assets/og.png": PNG,
                 "assets/font.woff2": FONT, "opaque.bin": b"\xff\xfe", "empty.txt": b""}
        with TemporaryDirectory() as directory, chdir(directory):
            self.assertEqual(load(encoded(files)), {"files": len(files)})
            self.assertEqual(snapshot(), encoded(files))
            for name, data in files.items():
                self.assertEqual(Path(name).read_bytes(), data)
                self.assertEqual(decode_file(encode_file(data)), data)
            with self.assertRaisesRegex(ValueError, "binary.*assets/og.png"):
                read_file("assets/og.png")
        self.assertEqual(encode_file(b"UTF-8 text"), "UTF-8 text")
        self.assertIsInstance(encode_file(b"text\0bytes"), dict)

    def test_validation_rejects_invalid_and_noncanonical_encodings(self):
        invalid = ({"base64": "???"}, {"base64": 1}, {"base64": "Y29kZQ=="},
                   {"base64": "AA==", "extra": True}, "text\0bytes",
                   {"base64": "AB=="}, {"base64": "A" * (4 * ((FILE_LIMIT + 2) // 3) + 1)})
        for value in invalid:
            with self.subTest(value=str(value)[:40]), self.assertRaisesRegex(ValueError, "asset.bin"):
                validate_snapshot({"asset.bin": value})
        with patch("sandbox_worker.TOTAL_LIMIT", 9):
            validate_snapshot(encoded({"a.bin": b"\0" * 9}))  # Encoded overhead is not counted.
            with self.assertRaisesRegex(ValueError, "10 MiB total"):
                validate_snapshot(encoded({"a.bin": b"\0" * 9, "b.txt": b"x"}))
        with self.assertRaisesRegex(ValueError, "1 MiB"):
            validate_snapshot(encoded({"large.bin": b"\0" * (FILE_LIMIT + 1)}))

    def test_binary_paths_and_symlinks_are_still_rejected(self):
        for name in ("../escape.png", "/absolute.png", ".env", ".git/config"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_snapshot({name: encode_file(PNG)})
        with TemporaryDirectory() as directory, chdir(directory):
            Path("file.png").write_bytes(PNG)
            Path("link.png").symlink_to("file.png")
            with self.assertRaisesRegex(ValueError, "symlink"):
                snapshot()

    def test_asset_policy_checks_extension_and_signature(self):
        samples = {"a.png": PNG, "a.jpg": b"\xff\xd8\xff\0", "a.jpeg": b"\xff\xd8\xff\0",
                   "a.gif": b"GIF89a\0", "a.webp": b"RIFF\0\0\0\0WEBP", "a.ico": b"\0\0\x01\0",
                   "a.woff": b"wOFF\0", "a.woff2": FONT, "a.ttf": b"\0\x01\0\0", "a.otf": b"OTTO\0"}
        for name, data in samples.items():
            with self.subTest(name=name):
                self.assertTrue(recognized_asset(name, data))
        self.assertFalse(recognized_asset("program.png", b"\x7fELF\0"))
        self.assertFalse(recognized_asset("image.exe", PNG))


class BinaryWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.repo = self.root / "project"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.box = Sandbox(self.repo)
        self.box.output = self.repo / ".agent-harness"
        self.client = Mock()
        result = Review(verdict="no_issues", findings=[], summary="No dangerous text changes.")
        self.response = SimpleNamespace(status="completed", output_text=result.model_dump_json(), usage=None)
        self.client.responses.create.return_value = self.response
        self.enterContext(redirect_stdout(io.StringIO()))

    def export(self, before, after):
        for name, data in before.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.box.baseline = project_snapshot(self.repo)
        with patch.object(self.box, "_request", return_value=encoded(after)):
            return self.box.export()

    def review(self):
        return review_patch(self.client, "test/model", [], self.box.output / "changes.patch",
                            review_input_hash=self.box.review_input_hash)

    def test_images_fonts_and_text_round_trip_through_review_and_apply(self):
        before = {"index.html": b"Old\n", "old.png": PNG, "assets/font.woff2": FONT}
        after = {"index.html": b"Updated\n", "assets/og.png": PNG, "assets/font.woff2": FONT + b"updated"}
        output = self.export(before, after)
        review, _, patch_bytes = self.review()
        self.assertEqual(review.verdict, "no_issues")
        self.assertIn(BINARY_REVIEW_NOTE, (output / "review.md").read_text())
        self.assertIn(b"GIT binary patch", patch_bytes)
        self.box.apply(patch_bytes)
        for name, data in after.items():
            self.assertEqual((self.repo / name).read_bytes(), data)
            self.assertEqual((output / "workspace" / name).read_bytes(), data)
        self.assertFalse((self.repo / "old.png").exists())
        with patch.object(self.box, "_request", return_value=encoded(after)):
            self.assertIsNone(self.box.export(skip_unchanged=True))

    @patch("patches.MAX_REVIEW_BYTES", 100_000)
    @patch("review.MAX_REVIEW_BYTES", 100_000)
    def test_large_binary_patch_uses_small_text_review(self):
        image = PNG + os.urandom(200_000)
        output = self.export({}, {"assets/og.png": image, "index.html": b"<h1>Page</h1>"})
        self.assertGreater((output / "changes.patch").stat().st_size, 100_000)
        self.review()
        request = json.loads(self.client.responses.create.call_args.kwargs["input"])
        self.assertIn("<h1>Page</h1>", request["patch"])
        self.assertNotIn("GIT binary patch", request["patch"])
        self.assertLess(len(json.dumps(request)), 4000)
        row = request["binary_files"][0]
        self.assertEqual(row["after"]["sha256"], sha256(image).hexdigest())
        self.assertEqual(row["after"]["bytes"], len(image))

    def test_opaque_non_utf8_patch_is_preserved_but_needs_manual_application(self):
        self.export({}, {"raw.bin": b"\xff\xfe"})
        patch_bytes = (self.box.output / "changes.patch").read_bytes()
        with self.assertRaises(UnicodeDecodeError):
            patch_bytes.decode("utf-8")
        review, _, reviewed = self.review()
        self.assertEqual(review.verdict, "inconclusive")
        self.assertIn("manual application", review.summary.lower())
        with self.assertRaisesRegex(ValueError, "manual application"):
            self.box.apply(reviewed)
        self.assertFalse((self.repo / "raw.bin").exists())

    def test_unsupported_binaries_do_not_trigger_agent_fix_loop(self):
        self.box.baseline = {}
        answer = SimpleNamespace(output=[], output_text="Done", usage=None)
        self.client.responses.create.side_effect = [answer, self.response]
        with patch.object(self.box, "_request", return_value=encoded({"program.png": b"\x7fELF\0"})):
            run_task(self.client, "test/model", [], "Create files", self.box)
        self.assertEqual(self.client.responses.create.call_count, 2)
        self.assertTrue((self.box.output / "changes.patch").exists())
        self.assertFalse((self.repo / "program.png").exists())

    def test_text_binary_transitions_keep_readable_code_in_review(self):
        for old, new in ((PNG, b"<script>new code</script>"), (b"old code", PNG)):
            before, after = encoded({"image.png": old}), encoded({"image.png": new})
            data = make_review_input(before, after, make_patch(before, after))
            self.assertIn("new code" if new != PNG else "old code", data["patch"])
            self.assertEqual(len(data["binary_files"]), 1)

    def test_git_attributes_cannot_hide_text_from_review(self):
        before = {}
        after = {".gitattributes": "*.py -diff\n", "code.py": "print('visible')\n"}
        data = make_review_input(before, after, make_patch(before, after))
        self.assertIn("+print('visible')", data["patch"])

    def test_patch_and_metadata_tampering_block_review(self):
        output = self.export({}, {"assets/og.png": PNG})
        patch_path, metadata_path = output / "changes.patch", output / "review-input.json"
        original_patch, original_metadata = patch_path.read_bytes(), metadata_path.read_bytes()
        patch_path.write_bytes(original_patch + b"\n")
        with self.assertRaisesRegex(ValueError, "differs"):
            self.review()
        patch_path.write_bytes(original_patch)
        data = json.loads(original_metadata)
        data["patch"] = "hidden changes"
        metadata_path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "differs"):
            self.review()
        metadata_path.unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            self.review()
        self.client.responses.create.assert_not_called()

    def test_binary_host_conflict_blocks_entire_patch(self):
        self.export({"old.png": PNG, "index.html": b"original"},
                    {"old.png": PNG + b"agent", "index.html": b"updated"})
        _, _, reviewed = self.review()
        (self.repo / "old.png").write_bytes(PNG + b"host")
        with self.assertRaisesRegex(ValueError, "changed outside"):
            self.box.apply(reviewed)
        self.assertEqual((self.repo / "index.html").read_bytes(), b"original")

    def test_failed_export_preserves_previous_artifacts(self):
        output = self.export({}, {"old.png": PNG})
        self.review()
        old_files = {path.relative_to(output): path.read_bytes() for path in output.rglob("*") if path.is_file()}
        old_hash = self.box.review_input_hash
        with patch.object(self.box, "_request", return_value=encoded({"new.png": PNG})), patch("sandbox.write_files", side_effect=OSError("Disk full")):
            with self.assertRaisesRegex(OSError, "Disk full"):
                self.box.export()
        self.assertEqual(self.box.review_input_hash, old_hash)
        self.assertEqual({path.relative_to(output): path.read_bytes() for path in output.rglob("*") if path.is_file()}, old_files)

    def test_failed_commit_restores_previous_export(self):
        output = self.export({}, {"old.png": PNG})
        old_patch = (output / "changes.patch").read_bytes()
        rename = Path.rename
        def fail_new(path, target):
            if path.name == "new" and target == output:
                raise OSError("Rename failed")
            return rename(path, target)
        with patch.object(self.box, "_request", return_value=encoded({"new.png": PNG})), patch.object(Path, "rename", fail_new):
            with self.assertRaisesRegex(OSError, "Rename failed"):
                self.box.export()
        self.assertEqual((output / "changes.patch").read_bytes(), old_patch)
        self.assertTrue((output / "workspace/old.png").exists())

    def test_large_text_stays_exported_for_manual_review(self):
        output = self.export({}, {"large.txt": b"x" * (MAX_REVIEW_BYTES + 1)})
        self.assertTrue((output / "changes.patch").exists())
        with self.assertRaisesRegex(ValueError, "100 KB"):
            self.review()
        self.client.responses.create.assert_not_called()

    def test_full_patch_limit_is_checked_before_model_request(self):
        output = self.export({}, {"image.png": PNG})
        with patch("review.MAX_PATCH_BYTES", 1), self.assertRaisesRegex(ValueError, "32 MiB"):
            self.review()
        self.client.responses.create.assert_not_called()


@unittest.skipUnless(os.getenv("HARNESS_TEST_SBX") == "1", "Set HARNESS_TEST_SBX=1 for real sbx execution")
class RealBinaryWorkflowTest(unittest.TestCase):
    def test_binary_import_export_review_and_apply_in_real_sandbox(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "index.html").write_bytes(b"original\n")
            (root / "assets").mkdir()
            (root / "assets/old.png").write_bytes(PNG)
            (root / "assets/font.woff2").write_bytes(FONT)
            box = Sandbox(root)
            box.output = root / ".agent-harness"
            with patch("sandbox.open_dashboard"), box:
                result = box.call("bash", command=(
                    "python3 - <<'PY'\nfrom pathlib import Path\n"
                    "image=Path('assets/old.png').read_bytes()\n"
                    "Path('assets/og.png').write_bytes(image + b'changed')\n"
                    "Path('assets/old.png').unlink()\n"
                    "font=Path('assets/font.woff2')\n"
                    "font.write_bytes(font.read_bytes() + b'changed')\n"
                    "Path('index.html').write_bytes(b'updated\\n')\nPY"
                ), timeout_seconds=30)
                self.assertEqual(result["exit_code"], 0, result)
                error = box.call("read_file", path="assets/og.png")
                self.assertIn("binary file", error["error"])
                output = box.export()
                client = Mock()
                result = Review(verdict="no_issues", findings=[], summary="Mock text review.")
                client.responses.create.return_value = SimpleNamespace(
                    status="completed", output_text=result.model_dump_json(), usage=None,
                )
                review, _, reviewed = review_patch(client, "test/model", [], output / "changes.patch",
                                                  review_input_hash=box.review_input_hash)
                self.assertEqual(review.verdict, "no_issues")
                box.apply(reviewed)
                self.assertEqual((root / "assets/og.png").read_bytes(), PNG + b"changed")
                self.assertEqual((root / "assets/font.woff2").read_bytes(), FONT + b"changed")
                self.assertFalse((root / "assets/old.png").exists())
                self.assertEqual((root / "index.html").read_bytes(), b"updated\n")
            self.assertNotIn(box.name, box._cli("ls", "--format", "json"))
