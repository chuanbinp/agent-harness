"""Destructive cleanup is restricted to temporary fixtures and mocked services."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import uninstall


class UninstallTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / 'project'
        self.repo.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.repo)], check=True)
        self.source = self.repo / 'app.py'
        self.source.write_text('keep source')
        self.secret = self.repo / '.env'
        self.secret.write_text('keep credentials')
        self.artifacts = self.repo / '.agent-harness'
        self.artifacts.mkdir()
        (self.artifacts / 'changes.patch').write_text('pending changes')
        self.other_artifacts = self.root / 'other-project/.agent-harness'
        self.other_artifacts.mkdir(parents=True)
        self.cache = self.root / 'cache/agent-harness'
        self.cache.mkdir(parents=True)
        (self.cache / 'browser-image.txt').write_text('cached image')
        self.commands = []
        self.fail_discovery = False
        self.fail_removal = False
        self.real_run = uninstall._run
        self.output = io.StringIO()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('uninstall.IMAGE_FILE', self.cache / 'browser-image.txt'))
        self.stack.enter_context(patch('uninstall.shutil.which', return_value='/path/to/uv'))
        self.run = self.stack.enter_context(patch('uninstall._run', side_effect=self.run_command))
        self.exec = self.stack.enter_context(patch('uninstall.os.execv'))
        self.input = self.stack.enter_context(patch('builtins.input', return_value='yes'))
        self.stack.enter_context(redirect_stdout(self.output))
        self.stack.enter_context(redirect_stderr(self.output))

    def run_command(self, command):
        self.commands.append(command)
        if command[0] == 'git':
            return self.real_run(command)
        if self.fail_discovery:
            raise RuntimeError('Daemon unavailable')
        if 'rm' in command:
            if self.fail_removal:
                raise RuntimeError('Image still in use')
            return ''
        if command[:3] == ['sbx', '--no-input', 'ls']:
            return json.dumps([
                {'name': 'harness-012345abcdef'}, {'name': 'other-sandbox'},
                {'name': 'harness-documentation'},
            ])
        if command[:4] == ['sbx', '--no-input', 'template', 'ls']:
            return json.dumps([
                {'repository': 'docker.io/library/agent-harness-browser', 'tag': 'local', 'id': 'shared-id'},
                {'repository': 'docker.io/library/sandbox-kit-assembled', 'tag': 'shared', 'id': 'shared-id'},
                {'repository': 'unrelated/agent-harness-browser', 'tag': 'local'},
            ])
        if command[:3] == ['docker', 'image', 'ls']:
            return 'agent-harness-browser:local\nunrelated:latest\n'
        raise AssertionError(f'Unexpected command: {command}')

    def assert_user_data_kept(self):
        self.assertEqual(self.source.read_text(), 'keep source')
        self.assertEqual(self.secret.read_text(), 'keep credentials')
        self.assertTrue(self.other_artifacts.is_dir())

    def test_default_cleanup_preserves_project_data_and_unrelated_resources(self):
        uninstall.main([])
        self.assertFalse(self.cache.exists())
        self.assertTrue(self.artifacts.is_dir())
        self.assert_user_data_kept()
        removals = [command for command in self.commands if 'rm' in command]
        self.assertEqual(removals, [
            ['sbx', 'rm', '--force', 'harness-012345abcdef'],
            ['sbx', 'template', 'rm', '--force', 'docker.io/library/agent-harness-browser:local'],
            ['docker', 'image', 'rm', 'agent-harness-browser:local'],
        ])
        self.exec.assert_called_once_with('/path/to/uv', ['/path/to/uv', 'tool', 'uninstall', 'agent-harness'])
        self.input.assert_called_once()

    def test_unknown_cache_contents_are_preserved(self):
        other = self.cache / 'source.py'
        other.write_text('keep this')
        uninstall.main([])
        self.assertEqual(other.read_text(), 'keep this')
        self.assertFalse((self.cache / 'browser-image.txt').exists())
        self.exec.assert_called_once()

    def test_purge_removes_only_the_explicit_projects_artifacts(self):
        uninstall.main(['--purge', '--repo', str(self.repo)])
        self.assertFalse(self.artifacts.exists())
        self.assert_user_data_kept()
        self.assertIn('pending patches', self.output.getvalue())

    def test_cancellation_or_closed_input_changes_nothing(self):
        for answer in ('n', '', EOFError(), KeyboardInterrupt()):
            with self.subTest(answer=repr(answer)):
                self.input.side_effect = answer if isinstance(answer, BaseException) else None
                self.input.return_value = answer
                uninstall.main([])
                self.assertTrue(self.cache.exists())
                self.assertTrue(self.artifacts.exists())
                self.exec.assert_not_called()
                self.assertFalse(any('rm' in command for command in self.commands))

    def test_purge_requires_an_explicit_repository(self):
        with self.assertRaises(SystemExit) as stopped:
            uninstall.main(['--purge'])
        self.assertEqual(stopped.exception.code, 2)
        self.run.assert_not_called()
        self.exec.assert_not_called()

    def test_purge_rejects_non_git_directories(self):
        directory = self.root / 'not-a-repo'
        directory.mkdir()
        with self.assertRaises(SystemExit):
            uninstall.main(['--purge', '--repo', str(directory)])
        self.assertTrue(self.cache.exists())
        self.input.assert_not_called()
        self.exec.assert_not_called()

    def test_purge_rejects_symlinks_without_following_them(self):
        shutil.rmtree(self.artifacts)
        self.artifacts.symlink_to(self.other_artifacts, target_is_directory=True)
        with self.assertRaises(SystemExit):
            uninstall.main(['--purge', '--repo', str(self.repo)])
        self.assertTrue(self.other_artifacts.exists())
        self.assertTrue(self.cache.exists())
        self.exec.assert_not_called()

    def test_cache_symlinks_are_not_followed(self):
        shutil.rmtree(self.cache)
        self.cache.symlink_to(self.other_artifacts, target_is_directory=True)
        with self.assertRaises(SystemExit):
            uninstall.main([])
        self.assertTrue(self.other_artifacts.exists())
        self.exec.assert_not_called()

    def test_cache_pin_symlink_does_not_delete_credentials(self):
        pin = self.cache / 'browser-image.txt'
        pin.unlink()
        pin.symlink_to(self.secret)
        with self.assertRaises(SystemExit):
            uninstall.main([])
        self.assertEqual(self.secret.read_text(), 'keep credentials')
        self.exec.assert_not_called()

    def test_purge_cannot_delete_the_harness_installation(self):
        with patch('uninstall.__file__', str(self.artifacts / 'uninstall.py')):
            with self.assertRaises(SystemExit):
                uninstall.main(['--purge', '--repo', str(self.repo)])
        self.assertTrue(self.artifacts.exists())
        self.exec.assert_not_called()

    def test_interrupt_during_discovery_keeps_the_cli(self):
        self.run.side_effect = KeyboardInterrupt
        uninstall.main([])
        self.exec.assert_not_called()
        self.assertTrue(self.cache.exists())
        self.assertIn('interrupted', self.output.getvalue())

    def test_discovery_failure_makes_no_changes(self):
        self.fail_discovery = True
        with self.assertRaisesRegex(SystemExit, 'CLI was kept installed'):
            uninstall.main([])
        self.assertTrue(self.cache.exists())
        self.assertTrue(self.artifacts.exists())
        self.input.assert_not_called()
        self.exec.assert_not_called()

    def test_cleanup_failure_keeps_cli_and_local_data(self):
        self.fail_removal = True
        with self.assertRaisesRegex(SystemExit, 'CLI was kept installed'):
            uninstall.main([])
        self.assertTrue(self.cache.exists())
        self.assertTrue(self.artifacts.exists())
        self.exec.assert_not_called()

    def test_malformed_listing_blocks_cleanup(self):
        self.run.side_effect = lambda command: '{}'
        with self.assertRaises(SystemExit):
            uninstall.main([])
        self.input.assert_not_called()
        self.exec.assert_not_called()
        self.assertTrue(self.cache.exists())
