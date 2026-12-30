import base64
import hashlib
import json
import struct
import os
from pathlib import Path
import subprocess
import socket
import unittest
import urllib.request
import urllib.parse
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sandbox import Sandbox, SandboxError, make_patch, project_snapshot
from sandbox_worker import validate_snapshot
from tools import TOOLS, bind_tools, execute_tool


class SandboxTests(unittest.TestCase):
    def test_uninitialized_tools_do_not_fall_back_to_host(self):
        with patch.dict(TOOLS['bash'], {'handler': None}):
            result = json.loads(execute_tool('bash', '{"command":"echo hello","timeout_seconds":5}'))
        self.assertIn('error', result)

    def test_fatal_transport_errors_propagate(self):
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

    def test_malformed_worker_responses_disable_the_sandbox(self):
        responses = (
            'not JSON', '[]', '{"ok":1}', '{"ok":true}',
            '{"ok":false}', '{"ok":false,"error":null}',
        )
        for response in responses:
            with self.subTest(response=response):
                box = Sandbox('.')
                box.ready = True
                with patch.object(box, '_cli', return_value=response) as cli:
                    with self.assertRaisesRegex(SandboxError, 'transport failed'):
                        box.call('read_file', path='app.py')
                    self.assertFalse(box.ready)
                    with self.assertRaisesRegex(SandboxError, 'not ready'):
                        box.call('read_file', path='app.py')
                    cli.assert_called_once()

    def test_worker_errors_keep_the_sandbox_available(self):
        box = Sandbox('.')
        box.ready = True
        with patch.object(box, '_cli', return_value='{"ok":false,"error":"File missing"}'):
            self.assertEqual(box.call('read_file', path='app.py'), {'error': 'File missing'})
        self.assertTrue(box.ready)

    def test_registry_passes_validated_arguments_to_sandbox(self):
        box = Sandbox('.')
        box.ready = True
        with patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}):
            bind_tools(box)
            with patch.object(box, '_cli', return_value='{"ok":true,"result":{"content":"hello"}}') as cli:
                result = json.loads(execute_tool('read_file', '{"path":"app.py"}'))
            self.assertEqual(result, {"content": "hello"})
            self.assertEqual(json.loads(cli.call_args.kwargs['stdin'])['arguments'], {"path": "app.py"})

    def test_first_run_builds_browser_image(self):
        box = Sandbox('.')
        digest = 'sha256:' + 'a' * 64
        with (
            patch('sandbox.IMAGE_FILE') as image_file,
            patch('sandbox.subprocess.run') as build,
        ):
            image_file.read_text.side_effect = [FileNotFoundError, digest]
            build.return_value.returncode = 0
            self.assertTrue(box._browser_image().endswith('@' + digest))
        build.assert_called_once()
        command = build.call_args.args[0]
        self.assertEqual(command[0], 'sh')
        self.assertTrue(command[1].endswith('/browser/build.sh'))
        self.assertEqual(command[2], str(image_file))
        self.assertNotIn('OPENROUTER_API_KEY', build.call_args.kwargs['env'])

    def test_saved_browser_image_skips_build(self):
        box = Sandbox('.')
        with patch('sandbox.IMAGE_FILE') as image_file, patch('sandbox.subprocess.run') as build:
            image_file.read_text.return_value = 'sha256:' + 'a' * 64
            box._browser_image()
        build.assert_not_called()

    def test_failed_build_stops_before_sandbox_creation(self):
        box = Sandbox('.')
        with (
            patch('sandbox.project_snapshot', return_value={}),
            patch('sandbox.IMAGE_FILE') as image_file,
            patch('sandbox.subprocess.run') as build,
            patch.object(box, '_cli') as cli,
        ):
            image_file.read_text.side_effect = FileNotFoundError
            build.return_value.returncode = 1
            with self.assertRaisesRegex(SandboxError, 'Browser image build failed'):
                box.__enter__()
        cli.assert_not_called()

    def test_preflight_failure_cleans_up(self):
        box = Sandbox('.')
        with patch('sandbox.IMAGE_FILE') as image_file, patch('sandbox.project_snapshot', return_value={}), patch.object(box, '_cli'), patch.object(box, '_verify', side_effect=SandboxError('Policy failed')), patch.object(box, 'close') as close:
            image_file.read_text.return_value = 'sha256:' + 'a' * 64
            with self.assertRaises(SandboxError):
                box.__enter__()
        close.assert_called_once()

    def test_network_changes_are_scoped_to_the_sandbox(self):
        box = Sandbox('.')
        with patch.object(box, '_cli') as cli:
            box._configure_network()
        commands = [call.args for call in cli.call_args_list]
        for command in commands:
            self.assertIn('--sandbox', command)
            self.assertIn(box.name, command)
        self.assertIn('**:80,**:443', commands[1])

    def test_browser_rejects_private_network_access(self):
        box = Sandbox('.')
        with patch.object(box, '_cli', return_value='{"allowed":true}') as cli:
            with self.assertRaisesRegex(SandboxError, 'Network denial'):
                box._verify_private_network()
        self.assertFalse(any(call.args[0] == 'exec' for call in cli.call_args_list))

    def test_dashboard_uses_a_localhost_port_and_detached_sandbox(self):
        box = Sandbox('.')
        port = {'host_ip': '127.0.0.1', 'host_port': 49152, 'sandbox_port': 4849, 'protocol': 'tcp4'}
        with (
            patch.object(box, '_cli', side_effect=['', '', '', '', json.dumps([port])]) as cli,
            patch('sandbox.urllib.request.build_opener') as opener,
        ):
            opener.return_value.open.return_value.__enter__.return_value.status = 200
            box._start_browser()
        self.assertEqual(box.dashboard_url, 'http://127.0.0.1:49152')
        self.assertEqual(cli.call_args_list[0].args, ('exec', box.name, 'agent-browser', 'open', 'about:blank'))
        self.assertEqual(cli.call_args_list[1].args, ('run', '--name', box.name, '--detach'))
        self.assertEqual(cli.call_args_list[-1].args, ('port', 'publish', box.name, '4849', '--json'))

    def test_dashboard_rejects_nonlocal_bindings(self):
        box = Sandbox('.')
        port = {'host_ip': '0.0.0.0', 'host_port': 49152, 'sandbox_port': 4849, 'protocol': 'tcp4'}
        with patch.object(box, '_cli', side_effect=['', '', '', '', json.dumps([port])]):
            with self.assertRaisesRegex(SandboxError, 'only to localhost'):
                box._start_browser()
        self.assertIsNone(box.dashboard_url)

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
            self.assertEqual({p.name for p in second.iterdir()}, {'workspace', 'changes.patch', 'review-input.json', 'review.md'})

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
            subprocess.run(['git', 'apply', '--check', '-'], cwd=root, input=patch_text, check=True)
            subprocess.run(['git', 'apply', '-'], cwd=root, input=patch_text, check=True)
            actual = {p.name: p.read_bytes().decode("utf-8") for p in root.iterdir() if p.is_file()}
            self.assertEqual(actual, after)

    def test_plain_folder_is_initialized_without_staging_or_committing(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / 'app.py').write_text('print(1)')
            self.assertEqual(project_snapshot(root), {'app.py': 'print(1)'})
            self.assertTrue((root / '.git').is_dir())
            self.assertEqual((root / 'app.py').read_text(), 'print(1)')
            self.assertEqual(subprocess.check_output(['git', 'ls-files', '--cached'], cwd=root), b'')
            head = subprocess.run(['git', 'rev-parse', '--verify', 'HEAD'], cwd=root, capture_output=True)
            self.assertNotEqual(head.returncode, 0)

    def test_parent_repository_is_reused_without_nested_initialization(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            config = (root / '.git/config').read_bytes()
            child = root / 'subproject'
            child.mkdir()
            (child / 'app.py').write_text('print(1)')
            self.assertEqual(project_snapshot(child), {'app.py': 'print(1)'})
            self.assertFalse((child / '.git').exists())
            self.assertEqual((root / '.git/config').read_bytes(), config)

    def test_broken_git_metadata_is_not_reinitialized(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            metadata = root / '.git'
            metadata.write_text('gitdir: missing-directory\n')
            child = root / 'subproject'
            child.mkdir()
            with self.assertRaisesRegex(SandboxError, 'existing Git repository'):
                project_snapshot(child)
            self.assertEqual(metadata.read_text(), 'gitdir: missing-directory\n')
            self.assertFalse((child / '.git').exists())

    def test_bare_repositories_are_not_given_a_nested_working_tree(self):
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            subprocess.run(['git', 'init', '--bare', '-q', str(root)], check=True)
            with self.assertRaisesRegex(SandboxError, 'bare repository'):
                project_snapshot(root)
            self.assertFalse((root / '.git').exists())

    def test_failed_git_initialization_stops_before_image_or_sandbox_startup(self):
        with TemporaryDirectory() as directory:
            box = Sandbox(directory)
            with (
                patch('sandbox.subprocess.run', side_effect=[
                    subprocess.CompletedProcess([], 128, '', 'not a git repository'),
                    subprocess.CompletedProcess([], 1, '', 'permission denied'),
                ]),
                patch.object(box, '_browser_image') as image,
                patch.object(box, '_cli') as cli,
            ):
                with self.assertRaisesRegex(SandboxError, 'Git initialization failed'):
                    box.__enter__()
            image.assert_not_called()
            cli.assert_not_called()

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

            with patch('sandbox.open_dashboard') as open_browser, box, patch.dict(TOOLS, {name: tool.copy() for name, tool in TOOLS.items()}):
                open_browser.assert_called_once_with(box.dashboard_url)
                bind_tools(box)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(box.dashboard_url, timeout=5) as page:
                    self.assertEqual(page.status, 200)
                    self.assertIn(b'<html', page.read(1024 * 1024).lower())
                help_result = call('browser_help', command='')
                self.assertEqual(help_result['exit_code'], 0, help_result)
                self.assertIn('snapshot', help_result['stdout'])
                browser = call('browser_execute', args=['open', 'data:text/html,<h1>Browser ready</h1>'], timeout_seconds=30)
                self.assertEqual(browser['exit_code'], 0, browser)
                snapshot = call('browser_execute', args=['snapshot'], timeout_seconds=30)
                self.assertIn('Browser ready', snapshot['stdout'])
                for args in (["screenshot"], ["screenshot", "--full"], ["screenshot", "saved.png"]):
                    image_result = execute_tool('browser_execute', json.dumps({'args': args, 'timeout_seconds': 30}))
                    self.assertIsInstance(image_result, list)
                    metadata = json.loads(image_result[0]['text'])['screenshot']
                    image = base64.b64decode(image_result[1]['image_url'].split(',', 1)[1])
                    self.assertEqual(image[:8], b'\x89PNG\r\n\x1a\n')
                    self.assertEqual(struct.unpack('>II', image[16:24]), (metadata['width'], metadata['height']))
                    self.assertEqual(len(image), metadata['bytes'])
                    if "path" in metadata:
                        saved = call('bash', command='sha256sum saved.png', timeout_seconds=5)
                        self.assertIn(hashlib.sha256(image).hexdigest(), saved['stdout'])
                leftovers = call('bash', command="find /tmp -maxdepth 1 -name 'harness-screenshot-*' -print", timeout_seconds=5)
                self.assertEqual(leftovers['stdout'], '')
                public = call('browser_execute', args=['open', 'https://example.com'], timeout_seconds=30)
                self.assertEqual(public['exit_code'], 0, public)
                request = urllib.request.Request(
                    box.dashboard_url + '/api/sessions', headers={'Referer': box.dashboard_url + '/'},
                )
                with opener.open(request, timeout=5) as page:
                    sessions = json.load(page)
                self.assertTrue(sessions)
                # The viewport stream uses the same forwarded origin and port.
                address = urllib.parse.urlsplit(box.dashboard_url)
                with socket.create_connection((address.hostname, address.port), timeout=5) as connection:
                    handshake = (
                        f"GET /api/session/{sessions[0]['port']}/stream HTTP/1.1\r\n"
                        f"Host: {address.netloc}\r\nOrigin: {box.dashboard_url}\r\n"
                        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                        "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                        "Sec-WebSocket-Version: 13\r\n\r\n"
                    )
                    connection.sendall(handshake.encode())
                    with connection.makefile('rb') as stream:
                        self.assertIn(b'101', stream.readline())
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
            self.assertEqual(len(list(box.output.iterdir())), 3)
            self.assertNotIn(box.name, box._cli('ls', '--format', 'json'))
