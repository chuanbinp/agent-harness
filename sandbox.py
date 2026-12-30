"""One mountless sbx session, shared by every tool in a chat."""

from hashlib import sha256
import json
import os
import re
from pathlib import Path
import resource
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from uuid import uuid4

from display import print_file_changes
from patches import binary_changes, make_patch, make_review_input, write_files
from viewer import open_dashboard
from sandbox_worker import (
    FILE_LIMIT, PRIVATE_HTTP_TARGETS, PRIVATE_TCP_TARGETS, SKIP, TAVILY_PLACEHOLDER,
    decode_file, encode_file, file_bytes, protected, validate_snapshot,
)

IMAGE_FILE = Path(os.getenv("XDG_CACHE_HOME") or Path.home() / ".cache") / "agent-harness/browser-image.txt"
PRIVATE_NETWORKS = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8",
    "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/4",
    "240.0.0.0/4", "::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8",
)
WORKSPACE = "/home/agent/workspace"
TRANSPORT_LIMIT = 64 * 1024 * 1024


class SandboxError(RuntimeError):
    """A fatal lifecycle or transport failure; never fall back to the host."""


def _output_limit():
    resource.setrlimit(resource.RLIMIT_FSIZE, (TRANSPORT_LIMIT, TRANSPORT_LIMIT))


def _ensure_git(repo):
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "rev-parse", "--is-inside-work-tree"],
        cwd=repo, capture_output=True, text=True, timeout=30,
    )
    if result.returncode == 0:
        if result.stdout.strip() != "true":
            raise SandboxError("Select a Git working directory, not a bare repository")
        return
    if any(os.path.lexists(parent / ".git") for parent in (repo, *repo.parents)):
        raise SandboxError(f"Cannot read existing Git repository: {result.stderr.strip()}")
    result = subprocess.run(
        ["git", "init", "--quiet"], cwd=repo, capture_output=True, text=True, timeout=30,
    )
    if result.returncode:
        raise SandboxError(f"Git initialization failed: {result.stderr.strip()}")
    print(f"Initialized Git repository: {repo}")


def project_snapshot(repo):
    _ensure_git(repo)
    names = subprocess.check_output(
        ["git", "-c", "core.fsmonitor=false", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=repo,
    ).decode().split('\0')
    files = {}
    for name in sorted(set(names) - {""}):
        if protected(name) or any(part in SKIP for part in Path(name).parts):
            continue
        path = repo / name
        if path.is_symlink() or not path.resolve().is_relative_to(repo):
            raise SandboxError(f"Input symlink or path escape: {name}")
        if not path.exists():  # A tracked file already deleted in the working tree.
            continue
        if not path.is_file() or path.stat().st_size > FILE_LIMIT:
            raise SandboxError(f"Expected a file of at most 1 MiB: {name}")
        files[name] = encode_file(file_bytes(path))
        validate_snapshot(files)
    return files


class Sandbox:
    def __init__(self, repo):
        self.repo = Path(repo).resolve()
        self.name = f"harness-{uuid4().hex[:12]}"
        self.output = Path.cwd() / '.agent-harness'
        self.executable = shutil.which('sbx')
        self.worker = Path(__file__).with_name('sandbox_worker.py').read_text()
        self.env = {
            key: value for key, value in os.environ.items()
            if key in {'HOME', 'PATH', 'USER', 'LOGNAME', 'TMPDIR', 'LANG'}
        }
        self.created = False
        self.ready = False
        self.exported_files = None
        self.review_input_hash = None
        self.dashboard_url = None

    def _cli(self, *args, stdin=None, timeout=30, allowed=(0,)):
        if not self.executable:
            raise SandboxError('Install sbx, sign in, and start its daemon first')
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                result = subprocess.run(
                    [self.executable, '--no-input', *args],
                    input=stdin, text=True, env=self.env, stdout=out, stderr=err,
                    timeout=timeout, preexec_fn=_output_limit,
                )
            except subprocess.TimeoutExpired:
                raise TimeoutError(f'sbx {args[0]} timed out after {timeout}s') from None
            except OSError as error:
                raise SandboxError(f'sbx {args[0]} failed: {error}') from error
            out.seek(0)
            err.seek(0)
            if result.returncode not in allowed:
                raise SandboxError(f'sbx {args[0]} failed: {err.read(4000).decode(errors="replace")}')
            data = out.read(TRANSPORT_LIMIT + 1)
            if len(data) > TRANSPORT_LIMIT:
                raise SandboxError('Sandbox output exceeded its transport limit')
            return data.decode()

    def _request(self, operation, arguments, timeout=30):
        try:
            raw = self._cli(
                'exec', '-i', '--workdir', WORKSPACE, self.name,
                '/usr/bin/timeout', '--kill-after=2', str(timeout),
                '/usr/bin/python3', '-I', '-c', self.worker,
                stdin=json.dumps({'operation': operation, 'arguments': arguments}),
                timeout=timeout + 5,
            )
            result = json.loads(raw)
            if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                raise ValueError("Invalid worker envelope")
            if result["ok"]:
                return result["result"]
            message = result["error"]
            if not isinstance(message, str):
                raise ValueError("Invalid worker error")
        except (KeyError, ValueError, SandboxError) as error:
            self.ready = False
            raise SandboxError(f'Sandbox transport failed: {error}') from error
        raise ValueError(message)

    def _require_network_denied(self, targets, *, explicit=False):
        for target in targets:
            policy = json.loads(self._cli(
                'policy', 'check', 'network', '--sandbox', self.name, '--json', target,
                allowed=(0, 1),
            ))
            if policy.get('allowed') is not False or (explicit and policy.get('deny_kind') != 'explicit'):
                raise SandboxError(f'Network denial missing for {target}')

    def _verify(self):
        info = json.loads(self._cli('inspect', self.name, '--format', 'json'))
        if any(info.get(k) != [] for k in ('host_mounts', 'runtime_mounts', 'mcp_servers')):
            raise SandboxError('Unexpected mounts or MCP servers')
        if info.get('mcp_mode') != 'static' or info.get('secrets') or info.get('published_ports'):
            raise SandboxError('Unexpected sandbox integrations')
        self._require_network_denied(('example.com:443', '1.1.1.1:443'), explicit=True)
        with tempfile.TemporaryDirectory(prefix='harness-canary-') as directory:
            canary = Path(directory) / 'secret'
            canary.write_text(uuid4().hex)
            self.env['HARNESS_CANARY'] = uuid4().hex
            try:
                checks = self._request('probe', {'canary': str(canary), 'home': str(Path.home())}, timeout=20)
            finally:
                self.env.pop('HARNESS_CANARY', None)
        if not checks or not all(value is True for value in checks.values()):
            raise SandboxError(f'Isolation probes failed: {checks}')
        logs = json.loads(self._cli('policy', 'log', self.name, '--json'))
        denied = {row['host'] for row in logs.get('blocked', []) if row.get('reason') == 'Denied by local rule'}
        if logs.get('allowed') or not {'example.com:443', 'one.one.one.one:443'} <= denied:
            raise SandboxError('Network probes lack matching deny logs')

    def _configure_tavily(self):
        key = os.getenv('TAVILY_API_KEY', '').strip()
        if key:
            self._cli('secret', 'set-custom', '--sandbox', self.name,
                      '--host', 'api.tavily.com', '--header', 'Authorization',
                      '--placeholder', TAVILY_PLACEHOLDER, '--value-stdin', stdin=key)

    def _configure_network(self):
        """Enable public web access and retain private-network blocks."""
        self._cli('policy', 'deny', 'network', '--sandbox', self.name,
                  ','.join(PRIVATE_NETWORKS))
        self._cli('policy', 'allow', 'network', '--sandbox', self.name, '**:80,**:443')
        self._cli('policy', 'rm', 'network', '--sandbox', self.name,
                  '--resource', '**', '--force')

    def _verify_private_network(self):
        self._require_network_denied(('127.0.0.1:443', '169.254.169.254:80', '[::1]:443'))
        checks = self._request('probe_private_network', {}, timeout=35)
        expected = {f'http:{target}' for target in PRIVATE_HTTP_TARGETS}
        expected.update(f'tcp:{target}' for target in PRIVATE_TCP_TARGETS)
        if set(checks) != expected or not all(value is True for value in checks.values()):
            raise SandboxError(f'Private network probes failed: {checks}')
        logs = json.loads(self._cli('policy', 'log', self.name, '--json'))
        denied = {(row['host'], row.get('proxy_type')) for row in logs.get('blocked', [])
                  if row.get('reason') == 'Denied by local rule'}
        expected_logs = {(target, 'forward') for target in PRIVATE_HTTP_TARGETS}
        expected_logs.update((target, 'transparent') for target in PRIVATE_TCP_TARGETS)
        if not expected_logs <= denied:
            raise SandboxError('Private network probes lack matching deny logs')

    def _browser_image(self):
        try:
            image = IMAGE_FILE.read_text().strip()
        except FileNotFoundError:
            print('Building browser image for the first run...')
            script = Path(__file__).with_name('browser') / 'build.sh'
            result = subprocess.run(["sh", str(script), str(IMAGE_FILE)], env=self.env)
            if result.returncode:
                raise SandboxError('Browser image build failed; check Docker Desktop and the output above')
            image = IMAGE_FILE.read_text().strip()
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', image):
            raise SandboxError(f'Invalid browser image ID; remove {IMAGE_FILE} and rerun harness')
        return f'docker.io/library/agent-harness-browser@{image}'

    def _start_browser(self):
        # Start separately so tool subprocess cleanup preserves the browser daemon.
        self._cli('exec', self.name, 'agent-browser', 'open', 'about:blank')
        # Keep forwarding active while the chat waits for user input.
        self._cli('run', '--name', self.name, '--detach', timeout=60)
        self._cli('exec', self.name, 'agent-browser', 'dashboard', 'start')
        self._cli('exec', self.name, 'sh', '-c',
                  'nohup socat TCP-LISTEN:4849,bind=0.0.0.0,reuseaddr,fork '
                  'TCP:127.0.0.1:4848 </dev/null >/tmp/browser-dashboard.log 2>&1 &')
        ports = json.loads(self._cli('port', 'publish', self.name, '4849', '--json'))
        if len(ports) != 1:
            raise SandboxError('Expected one dashboard port')
        port = ports[0]
        if (port['host_ip'], port['sandbox_port'], port['protocol']) != ('127.0.0.1', 4849, 'tcp4'):
            raise SandboxError('Dashboard must be forwarded only to localhost')
        self.dashboard_url = f"http://127.0.0.1:{port['host_port']}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(self.dashboard_url, timeout=5) as page:
            if page.status != 200:
                raise SandboxError('Browser dashboard is not ready')
        print(f'Browser dashboard: {self.dashboard_url}')

    def __enter__(self):
        self.baseline = project_snapshot(self.repo)
        image = self._browser_image()
        try:
            self.created = True
            self._cli(
                'create', '--name', self.name, '--skills', 'off', '--static-mcp', 'none',
                '--deny-network', '**', '--cpus', '2', '--memory', '2g',
                '--pull', 'never', '--template', image, 'shell', timeout=180,
            )
            self._verify()
            self._configure_tavily()
            self._configure_network()
            self._verify_private_network()
            self._start_browser()
            self._request('load', {'files': self.baseline})
            self.ready = True
            open_dashboard(self.dashboard_url)
            return self
        except BaseException:
            try:
                self.close()
            except SandboxError as error:
                print(f"Cleanup failed: {error}", file=sys.stderr)
            raise

    def call(self, operation, **arguments):
        if not self.ready:
            raise SandboxError('Sandbox is not ready')
        if operation == 'web_search' and not os.getenv('TAVILY_API_KEY', '').strip():
            return {'error': 'Set TAVILY_API_KEY in your host environment or .env file'}
        timeout = arguments.get('timeout_seconds', 25) + 5
        try:
            return self._request(operation, arguments, timeout=timeout)
        except TimeoutError as error:
            return {
                "error": f"{error}. Execution state is unknown; inspect the sandbox before retrying.",
                "timed_out": True,
            }
        except ValueError as error:
            return {"error": str(error)}

    def export(self, *, skip_unchanged=False):
        files = self._request('snapshot', {})
        validate_snapshot(files)
        previous = self.exported_files if self.exported_files is not None else self.baseline
        if skip_unchanged and files == previous:
            return
        artifacts = ("workspace", "changes.patch", "review-input.json", "review.md")
        if self.output.exists() and not self.output.is_dir():
            raise SandboxError('Export destination must be a directory')
        if self.output.is_symlink() or any((self.output / name).is_symlink() for name in artifacts):
            raise SandboxError('Export destinations must not be symlinks')
        if self.repo.is_relative_to(self.output.resolve()):
            raise SandboxError('Export directory must not contain the source project')
        patch = make_patch(self.baseline, files)
        review_input = json.dumps(make_review_input(self.baseline, files, patch), indent=2).encode("utf-8")
        # Stage a complete export before replacing the previous task's artifacts.
        with tempfile.TemporaryDirectory(prefix='.harness-export-', dir=self.output.parent) as directory:
            staged = Path(directory) / 'new'
            staged.mkdir()
            write_files(staged / 'workspace', files)
            (staged / 'changes.patch').write_bytes(patch)
            (staged / 'review-input.json').write_bytes(review_input)
            previous_output = Path(directory) / 'previous'
            if self.output.exists():
                self.output.rename(previous_output)
            try:
                staged.rename(self.output)
            except BaseException:
                if previous_output.exists():
                    previous_output.rename(self.output)
                raise
        self.exported_files = files
        self.review_input_hash = sha256(review_input).hexdigest()
        print(f'Exported workspace and patch: {self.output}')
        if patch:
            print_file_changes(self.baseline, files)
        return self.output

    def apply(self, reviewed_patch):
        """Apply the reviewed export if its affected host files still match the baseline."""
        if self.exported_files is None:
            raise ValueError('Export the sandbox changes before applying')
        expected = make_patch(self.baseline, self.exported_files)
        if reviewed_patch != expected:
            raise ValueError('Patch differs from the exported changes; not applied')
        manual = [
            row["path"] for row in binary_changes(self.baseline, self.exported_files)
            if not row["auto_apply"]
        ]
        if manual:
            raise ValueError(f"Binary changes require manual application: {', '.join(manual)}")
        for name in sorted(self.baseline.keys() | self.exported_files.keys()):
            original = self.baseline.get(name)
            if original == self.exported_files.get(name):
                continue
            path = self.repo / name
            if (
                not path.resolve().is_relative_to(self.repo)
                or any(parent.is_symlink() for parent in (path, *path.parents)
                       if parent.is_relative_to(self.repo))
            ):
                raise SandboxError(f'Unsafe affected path: {name!r}')
            if original is None:
                matches = not path.exists()
            elif path.is_file():
                matches = file_bytes(path) == decode_file(original)
            else:
                matches = False
            if not matches:
                raise ValueError(f'File changed outside the sandbox: {name!r}; not applied')
        root = Path(subprocess.check_output(
            ['git', 'rev-parse', '--show-toplevel'], cwd=self.repo,
        ).decode().strip()).resolve()
        command = ['git', '-c', 'core.fsmonitor=false', 'apply']
        prefix = self.repo.relative_to(root).as_posix()
        if prefix != '.':
            command.extend(['--directory', prefix])
        for options in (['--check'], []):
            result = subprocess.run(
                command + options + ['-'], cwd=root,
                input=reviewed_patch, capture_output=True, timeout=30,
            )
            if result.returncode:
                raise ValueError(f"Patch not applied: {result.stderr.decode(errors='replace').strip()}")
        self.baseline = self.exported_files.copy()

    def close(self):
        self.ready = False
        if self.created:
            self._cli('rm', '--force', self.name, timeout=60)
            self.created = False

    def __exit__(self, exc_type, exc, traceback):
        try:
            if self.ready:
                self.export(skip_unchanged=True)
        except Exception as error:
            if exc is None:
                raise
            print(f'Export failed: {error}', file=sys.stderr)
        finally:
            self.close()
