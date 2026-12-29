import json
import os
from pathlib import Path
import subprocess
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sandbox import Sandbox, SandboxError, make_patch, project_snapshot
from sandbox_worker import validate_snapshot
from tools import TOOLS, bind_tools, execute_tool


class SandboxTests(unittest.TestCase):
    def test_uninitialized_tools_do_not_fall_back_to_host(self):
        from tools import TOOLS
        with patch.dict(TOOLS['bash'], {'handler': None}):
            result = json.loads(execute_tool('bash', '{"command":"echo hello","timeout_seconds":5}'))
        self.assertIn('error', result)

    def test_fatal_transport_errors_propagate(self):
        from tools import TOOLS
        def fail(**args):
            raise SandboxError('Connection lost')
        with patch.dict(TOOLS['bash'], {'handler': fail}):
            with self.assertRaises(SandboxError):
                execute_tool('bash', '{"command":"echo hello","timeout_seconds":5}')

    def test_guest_commands_are_passed_as_json_not_host_shell(self):
        box = Sandbox('.')
        box.ready = True
        with patch.object(box, '_cli', return_value='{"ok":true,"result":{"stdout":"ok"}}') as cli:
            result = box.call('bash', command='echo "$(secret)"', timeout_seconds=5)
        self.assertEqual(result['stdout'], 'ok')
        self.assertEqual(cli.call_args.args[0], 'exec')
        self.assertEqual(json.loads(cli.call_args.kwargs['stdin'])['arguments']['command'], 'echo "$(secret)"')

    def test_registry_passes_validated_arguments_to_sandbox(self):
        box = Sandbox('.')
        box.ready = True
        with patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}):
            bind_tools(box)
            with patch.object(box, '_cli', return_value='{"ok":true,"result":{"content":"hello"}}') as cli:
                result = json.loads(execute_tool('read_file', '{"path":"app.py"}'))
            self.assertEqual(result, {"content": "hello"})
            self.assertEqual(json.loads(cli.call_args.kwargs['stdin'])['arguments'], {"path": "app.py"})

    def test_preflight_failure_cleans_up(self):
        box = Sandbox('.')
        with patch('sandbox.project_snapshot', return_value={}), patch.object(box, '_cli'), patch.object(box, '_verify', side_effect=SandboxError('Policy failed')), patch.object(box, 'close') as close:
            with self.assertRaises(SandboxError):
                box.__enter__()
        close.assert_called_once()

    def test_failed_export_does_not_write_host_files(self):
        with TemporaryDirectory() as directory:
            box = Sandbox('.')
            box.output = Path(directory) / 'export'
            with patch.object(box, '_cli', return_value='{"ok":false,"error":"Cannot export symlinks"}'):
                with self.assertRaises(ValueError):
                    box.export()
            self.assertFalse(box.output.exists())

    def test_export_replaces_workspace_and_invalidates_previous_review(self):
        with TemporaryDirectory() as directory:
            box = Sandbox('.')
            box.output = Path(directory) / '.agent-harness'
            box.baseline = {"app.py": "original"}
            with patch.object(box, '_request', side_effect=[
                {"app.py": "first fix", "deleted.py": "temporary"},
                {"app.py": "second fix"}, {"app.py": "second fix"},
            ]):
                first = box.export()
                self.assertEqual((first / 'workspace/app.py').read_text(), 'first fix')
                (first / 'review.md').write_text('Old review')
                second = box.export()
                self.assertFalse((second / 'review.md').exists())
                (second / 'review.md').write_text('Current review')
                self.assertIsNone(box.export(skip_unchanged=True))
            self.assertEqual(first, second)
            self.assertEqual((second / 'workspace/app.py').read_text(), 'second fix')
            self.assertFalse((second / 'workspace/deleted.py').exists())
            self.assertEqual((second / 'review.md').read_text(), 'Current review')
            patch_text = (second / 'changes.patch').read_text()
            self.assertIn('-original', patch_text)
            self.assertIn('+second fix', patch_text)
            self.assertEqual({p.name for p in second.iterdir()}, {'workspace', 'changes.patch', 'review.md'})

    def test_export_rejects_symlink_destinations(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / 'outside'
            outside.mkdir()
            (outside / 'keep.py').write_text('untouched')
            box = Sandbox('.')
            box.baseline = {}
            box.output = root / '.agent-harness'
            box.output.symlink_to(outside, target_is_directory=True)
            with patch.object(box, '_request', return_value={'app.py': 'new'}):
                with self.assertRaises(SandboxError):
                    box.export()
            self.assertEqual((outside / 'keep.py').read_text(), 'untouched')
            self.assertFalse((outside / 'workspace').exists())

    def test_export_cannot_replace_the_source_project(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / '.agent-harness'
            source = output / 'workspace'
            source.mkdir(parents=True)
            (source / 'app.py').write_text('original')
            box = Sandbox(source)
            box.output = output
            box.baseline = {'app.py': 'original'}
            with patch.object(box, '_request', return_value={'app.py': 'changed'}):
                with self.assertRaises(SandboxError):
                    box.export()
            self.assertEqual((source / 'app.py').read_text(), 'original')

    def test_initial_unchanged_snapshot_does_not_create_an_export(self):
        with TemporaryDirectory() as directory:
            box = Sandbox('.')
            box.output = Path(directory) / '.agent-harness'
            box.baseline = {'app.py': 'original'}
            with patch.object(box, '_request', return_value=box.baseline):
                self.assertIsNone(box.export(skip_unchanged=True))
            self.assertFalse(box.output.exists())
            self.assertIsNone(box.exported_files)

    def test_request_without_edits_still_gets_a_patch_file(self):
        with TemporaryDirectory() as directory:
            box = Sandbox('.')
            box.output = Path(directory) / 'exports'
            box.baseline = {"app.py": "original"}
            with patch.object(box, '_request', return_value=box.baseline):
                first = box.export()
                (first / 'review.md').write_text('Old report')
                second = box.export()
            self.assertFalse((second / 'review.md').exists())
            for output in (first, second):
                self.assertTrue((output / 'changes.patch').is_file())
                self.assertEqual((output / 'changes.patch').read_text(), '')
                self.assertEqual((output / 'workspace/app.py').read_text(), 'original')
            self.assertEqual(first, second)

    def test_every_export_validates_paths_before_writing(self):
        with TemporaryDirectory() as directory:
            box = Sandbox('.')
            box.output = Path(directory) / 'exports'
            box.baseline = {}
            with patch.object(box, '_request', side_effect=[{"app.py": "safe"}, {"../escaped.py": "bad"}]):
                first = box.export()
                with self.assertRaises(ValueError):
                    box.export()
            self.assertTrue(first.is_dir())
            self.assertEqual((first / 'workspace/app.py').read_text(), 'safe')
            self.assertFalse((Path(directory) / 'escaped.py').exists())

    def test_cleanup_runs_even_when_export_fails(self):
        box = Sandbox('.')
        box.ready = True
        with patch.object(box, 'export', side_effect=SandboxError('Bad export')), patch.object(box, 'close') as close:
            with self.assertRaises(SandboxError):
                box.__exit__(None, None, None)
        close.assert_called_once()

    def test_export_paths_and_limits(self):
        for files in ({'../secret': ''}, {'/absolute': ''}, {'.env': ''}, {'.git/config': ''}, {'a': '', 'a/b': ''}, {'large': 'x' * (1024 * 1024 + 1)}):
            with self.subTest(files=list(files)):
                with self.assertRaises(ValueError):
                    validate_snapshot(files)

    def test_patch_applies_additions_deletions_and_missing_newlines(self):
        before = {'edit.py': 'old', 'delete.py': 'gone\n', 'empty-old': '', 'crlf.py': 'old\r\n'}
        after = {'edit.py': 'new', 'new file.py': 'hello\n', 'empty-new': '', 'crlf.py': 'new\r\n'}
        with TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(['git', 'init', '-q', directory], check=True)
            for name, content in before.items():
                (root / name).write_bytes(content.encode("utf-8"))
            patch_text = make_patch(before, after)
            subprocess.run(['git', 'apply', '--check', '-'], cwd=root, input=patch_text.encode('utf-8'), check=True)
            subprocess.run(['git', 'apply', '-'], cwd=root, input=patch_text.encode('utf-8'), check=True)
            actual = {p.name: p.read_bytes().decode("utf-8") for p in root.iterdir() if p.is_file()}
            self.assertEqual(actual, after)

    def test_snapshot_keeps_untracked_code_but_excludes_secrets(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            subprocess.run(['git', 'init', '-q', directory], check=True)
            (root / 'code.py').write_text('print(1)')
            (root / '.env').write_text('SYNTHETIC_SECRET=example')
            self.assertEqual(project_snapshot(root), {'code.py': 'print(1)'})


@unittest.skipUnless(os.getenv('HARNESS_TEST_SBX') == '1', 'Set HARNESS_TEST_SBX=1 for real sbx execution')
class RealSandboxTest(unittest.TestCase):
    def test_all_tools_export_and_cleanup(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            subprocess.run(['git', 'init', '-q', directory], check=True)
            (root / 'app.py').write_text('def add(a, b):\n    return a - b\n')
            (root / 'test_app.py').write_text('import unittest\nfrom app import add\nclass AdditionTest(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n')
            box = Sandbox(root)
            box.output = root / '.agent-harness'
            def call(name, **arguments):
                return json.loads(execute_tool(name, json.dumps(arguments)))

            with box, patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}):
                bind_tools(box)
                self.assertIn('a - b', call('read_file', path='app.py')['content'])
                self.assertEqual(call('bash', command='python3 -m unittest -q', timeout_seconds=5)['exit_code'], 1)
                call('edit_file', path='app.py', old_text='a - b', new_text='a + b')
                call('write_file', path='new.txt', content='hello')
                self.assertEqual(call('bash', command='python3 -m unittest -q', timeout_seconds=5)['exit_code'], 0)
                first_export = box.export()
                self.assertEqual((first_export / 'workspace/new.txt').read_text(), 'hello')
                (first_export / 'review.md').write_text('Previous review')
                call('write_file', path='new.txt', content='updated')
                second_export = box.export()
                self.assertEqual((root / 'app.py').read_text(), 'def add(a, b):\n    return a - b\n')
                box.apply((second_export / 'changes.patch').read_bytes())
                self.assertTrue(call('bash', command='sleep 10', timeout_seconds=1)['timed_out'])
                self.assertIn('error', call('read_file', path='../outside'))
            self.assertEqual((root / 'app.py').read_text(), 'def add(a, b):\n    return a + b\n')
            self.assertEqual((root / 'new.txt').read_text(), 'updated')
            self.assertEqual(first_export, second_export)
            self.assertFalse((second_export / 'review.md').exists())
            self.assertEqual((second_export / 'workspace/new.txt').read_text(), 'updated')
            self.assertIn('+    return a + b', (second_export / 'changes.patch').read_text())
            self.assertEqual(len(list(box.output.iterdir())), 2)
            self.assertNotIn(box.name, box._cli('ls', '--format', 'json'))
