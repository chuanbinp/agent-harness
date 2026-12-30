from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sandbox import Sandbox, SandboxError, project_snapshot


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)

    def prepare(self, before, after, subdirectory='.'):
        repo = self.root / subdirectory
        repo.mkdir(parents=True, exist_ok=True)
        for name, content in before.items():
            target = repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode('utf-8'))
        box = Sandbox(repo)
        box.output = self.root / '.agent-harness'
        box.baseline = project_snapshot(repo)
        with patch.object(box, '_request', return_value=after):
            box.export()
        return box, (box.output / 'changes.patch').read_bytes()

    def test_apply_works_in_an_automatically_initialized_repository(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / 'app.py').write_text('original')
            box = Sandbox(root)
            box.output = root / '.agent-harness'
            box.baseline = project_snapshot(root)
            with patch.object(box, '_request', return_value={'app.py': 'updated'}):
                output = box.export()
            box.apply((output / 'changes.patch').read_bytes())
            self.assertEqual((root / 'app.py').read_text(), 'updated')
            self.assertTrue((root / '.git').is_dir())
            self.assertEqual(subprocess.check_output(['git', 'ls-files', '--cached'], cwd=root), b'')

    def test_apply_edits_additions_and_deletions(self):
        after = {'app.py': 'new\r\n', 'empty.py': '', 'nested/new.py': 'hello\n'}
        box, reviewed_patch = self.prepare({'app.py': 'old\r\n', 'deleted.py': 'old'}, after)
        self.assertEqual((box.repo / 'app.py').read_bytes(), b'old\r\n')
        box.apply(reviewed_patch)
        self.assertEqual(project_snapshot(box.repo), after)
        self.assertEqual(box.baseline, after)

    def test_next_patch_starts_from_last_applied_state(self):
        box, reviewed_patch = self.prepare({'app.py': 'original\n'}, {'app.py': 'first\n'})
        box.apply(reviewed_patch)
        with patch.object(box, '_request', return_value={'app.py': 'second\n'}):
            box.export()
        next_patch = (box.output / 'changes.patch').read_bytes()
        self.assertIn(b'-first', next_patch)
        self.assertNotIn(b'-original', next_patch)
        box.apply(next_patch)
        self.assertEqual((box.repo / 'app.py').read_text(), 'second\n')

    def test_host_edits_block_application(self):
        box, reviewed_patch = self.prepare({'app.py': 'original'}, {'app.py': 'agent change'})
        (box.repo / 'app.py').write_text('concurrent host edit')
        with self.assertRaisesRegex(ValueError, 'changed outside'):
            box.apply(reviewed_patch)
        self.assertEqual((box.repo / 'app.py').read_text(), 'concurrent host edit')

    def test_unrelated_host_edits_are_preserved_and_later_conflicts_still_block(self):
        box, reviewed_patch = self.prepare(
            {'app.py': 'original', 'helper.py': 'original helper'},
            {'app.py': 'agent change', 'helper.py': 'original helper'},
        )
        (box.repo / 'helper.py').write_text('host helper edit')
        box.apply(reviewed_patch)
        self.assertEqual((box.repo / 'app.py').read_text(), 'agent change')
        self.assertEqual((box.repo / 'helper.py').read_text(), 'host helper edit')
        with patch.object(box, '_request', return_value={'app.py': 'agent change', 'helper.py': 'agent helper edit'}):
            box.export()
        next_patch = (box.output / 'changes.patch').read_bytes()
        with self.assertRaisesRegex(ValueError, 'helper.py'):
            box.apply(next_patch)
        self.assertEqual((box.repo / 'helper.py').read_text(), 'host helper edit')

    def test_unrelated_new_binary_file_does_not_block_application(self):
        box, reviewed_patch = self.prepare({'app.py': 'original'}, {'app.py': 'agent change'})
        (box.repo / 'unrelated.bin').write_bytes(b'\xff\x00')
        box.apply(reviewed_patch)
        self.assertEqual((box.repo / 'app.py').read_text(), 'agent change')
        self.assertEqual((box.repo / 'unrelated.bin').read_bytes(), b'\xff\x00')

    def test_unrelated_host_deletion_is_preserved(self):
        box, reviewed_patch = self.prepare(
            {'app.py': 'original', 'helper.py': 'original helper'},
            {'app.py': 'agent change', 'helper.py': 'original helper'},
        )
        (box.repo / 'helper.py').unlink()
        box.apply(reviewed_patch)
        self.assertEqual((box.repo / 'app.py').read_text(), 'agent change')
        self.assertFalse((box.repo / 'helper.py').exists())

    def test_new_file_collision_blocks_the_whole_patch(self):
        for index, content in enumerate(('', 'host version')):
            with self.subTest(content=content):
                box, reviewed_patch = self.prepare(
                    {'app.py': 'original'}, {'app.py': 'agent change', 'new.py': 'agent version'},
                    f'collision-{index}',
                )
                (box.repo / 'new.py').write_text(content)
                with self.assertRaisesRegex(ValueError, 'new.py'):
                    box.apply(reviewed_patch)
                self.assertEqual((box.repo / 'app.py').read_text(), 'original')
                self.assertEqual((box.repo / 'new.py').read_text(), content)

    def test_host_edit_to_a_deleted_file_blocks_the_whole_patch(self):
        box, reviewed_patch = self.prepare(
            {'app.py': 'original', 'deleted.py': 'original'}, {'app.py': 'agent change'},
        )
        (box.repo / 'deleted.py').write_text('host edit')
        with self.assertRaisesRegex(ValueError, 'deleted.py'):
            box.apply(reviewed_patch)
        self.assertEqual((box.repo / 'app.py').read_text(), 'original')
        self.assertEqual((box.repo / 'deleted.py').read_text(), 'host edit')

    def test_symlink_in_affected_parent_directory_blocks_application(self):
        box, reviewed_patch = self.prepare({'nested/app.py': 'original'}, {'nested/app.py': 'agent change'})
        (box.repo / 'nested').rename(box.repo / 'moved')
        (box.repo / 'nested').symlink_to(box.repo / 'moved', target_is_directory=True)
        with self.assertRaises(SandboxError):
            box.apply(reviewed_patch)
        self.assertEqual((box.repo / 'moved/app.py').read_text(), 'original')

    def test_different_patch_is_not_applied(self):
        box, reviewed_patch = self.prepare({'app.py': 'original'}, {'app.py': 'agent change'})
        with self.assertRaisesRegex(ValueError, 'differs'):
            box.apply(reviewed_patch.replace(b'+agent change', b'+different change'))
        self.assertEqual((box.repo / 'app.py').read_text(), 'original')

    def test_symlink_replacing_host_file_blocks_application(self):
        box, reviewed_patch = self.prepare({'app.py': 'original'}, {'app.py': 'agent change'})
        outside = Path(self.enterContext(TemporaryDirectory())) / 'outside.py'
        outside.write_text('untouched')
        (box.repo / 'app.py').unlink()
        (box.repo / 'app.py').symlink_to(outside)
        with self.assertRaises(SandboxError):
            box.apply(reviewed_patch)
        self.assertEqual(outside.read_text(), 'untouched')

    def test_project_in_git_subdirectory_is_applied_correctly(self):
        (self.root / 'other.py').write_text('untouched')
        box, reviewed_patch = self.prepare({'app.py': 'original'}, {'app.py': 'updated'}, 'subproject')
        box.apply(reviewed_patch)
        self.assertEqual((box.repo / 'app.py').read_text(), 'updated')
        self.assertEqual((self.root / 'other.py').read_text(), 'untouched')

    def test_apply_requires_an_export(self):
        with self.assertRaises(ValueError):
            Sandbox(self.root).apply(b'anything')
