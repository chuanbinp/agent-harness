"""Standard-library operations executed inside the sandbox via JSON stdin."""

import base64
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import resource
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import urllib.parse

FILE_LIMIT = 1024 * 1024
MAX_FILES = 500
COMMAND_OUTPUT_LIMIT = 16 * 1024
SCREENSHOT_PIXEL_LIMIT = 8_000_000
SCREENSHOT_FLAGS = {"--full", "-f"}
TOTAL_LIMIT = 10 * FILE_LIMIT
TAVILY_PLACEHOLDER = "sbx-harness-tavily"
PRIVATE_HTTP_TARGETS = (
    '127.0.0.1:80', '[::1]:80', '10.255.255.254:80',
    '172.16.255.254:80', '192.168.255.254:80',
    '169.254.169.254:80', '[fd00::1]:80',
)
PRIVATE_TCP_TARGETS = ('10.255.255.254:80', '[fd00::1]:80')
SKIP = {
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".venv", "build", "dist", ".agent-harness",
}

PROTECTED_NAMES = {".git", ".ssh", ".aws", "id_rsa", "id_ed25519"}


def protected(name):
    return any(
        part in PROTECTED_NAMES or part.startswith(".env") or part.endswith((".pem", ".key"))
        for part in PurePosixPath(name).parts
    )


def encode_file(data):
    try:
        text = data.decode("utf-8")
        if "\0" not in text:
            return text
    except UnicodeDecodeError:
        pass
    return {"base64": base64.b64encode(data).decode("ascii")}


def decode_file(content):
    if isinstance(content, str):
        data = content.encode("utf-8")
    elif isinstance(content, dict) and set(content) == {"base64"}:
        encoded = content["base64"]
        if not isinstance(encoded, str) or len(encoded) > 4 * ((FILE_LIMIT + 2) // 3):
            raise ValueError("Invalid or oversized Base64 file")
        try:
            data = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise ValueError("Invalid Base64 file") from None
    else:
        raise ValueError("Expected UTF-8 text or a Base64 file")
    if len(data) > FILE_LIMIT:
        raise ValueError("File exceeds 1 MiB")
    return data


def file_bytes(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"Expected a regular file: {path}")
        data = stream.read(FILE_LIMIT + 1)
    if len(data) > FILE_LIMIT:
        raise ValueError(f"File exceeds 1 MiB: {path}")
    return data


def validate_snapshot(files):
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise ValueError("Workspace must contain at most 500 files")
    total = 0
    for name, content in files.items():
        if not isinstance(name, str):
            raise ValueError("Expected relative file paths")
        path = PurePosixPath(name)
        if (
            not name
            or name != path.as_posix()
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in name
            or "\0" in name
            or protected(name)
        ):
            raise ValueError(f"Unsafe export path: {name!r}")
        if path == PurePosixPath('.'):
            raise ValueError("Expected a relative file path")
        if any(parent.as_posix() in files for parent in path.parents if parent != PurePosixPath(".")):
            raise ValueError("A file cannot also be a parent directory")
        try:
            data = decode_file(content)
            if encode_file(data) != content:
                raise ValueError("File encoding is not canonical")
        except ValueError as error:
            raise ValueError(f"{name}: {error}") from None
        total += len(data)
        if total > TOTAL_LIMIT:
            raise ValueError("Workspace exceeds 10 MiB total")


def _resolve_path(path):
    root = Path.cwd().resolve()
    relative = Path(path)
    target = (root / relative).resolve()
    if relative.is_absolute() or not target.is_relative_to(root):
        raise ValueError("Use a project-relative path inside the workspace")
    return target


def read_file(path):
    target = _resolve_path(path)
    content = encode_file(file_bytes(target))
    if not isinstance(content, str):
        raise ValueError(f"Cannot read binary file as UTF-8 text: {path}")
    return {"path": path, "content": content}


def write_file(path, content):
    target = _resolve_path(path)
    data = content.encode("utf-8")
    if len(data) > FILE_LIMIT:
        raise ValueError("File exceeds 1 MiB")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {"path": path, "bytes_written": len(data)}


def edit_file(path, old_text, new_text):
    if not old_text:
        raise ValueError("old_text must not be empty")
    content = read_file(path)["content"]
    matches = content.count(old_text)
    if matches != 1:
        raise ValueError(f"old_text must match exactly once; found {matches} matches")
    return write_file(path, content.replace(old_text, new_text, 1))


def _command_limits():
    resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_LIMIT, FILE_LIMIT))


def _run_command(command, timeout_seconds):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            start_new_session=True, preexec_fn=_command_limits,
        )
        timed_out = False
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=3)
        result = {"exit_code": process.returncode, "timed_out": timed_out}
        for name, stream in [("stdout", out), ("stderr", err)]:
            size = stream.tell()
            stream.seek(0)
            result[name] = stream.read(COMMAND_OUTPUT_LIMIT).decode("utf-8", "replace")
            result[name + "_truncated"] = size > COMMAND_OUTPUT_LIMIT
        return result


def bash(command, timeout_seconds=30):
    return _run_command(["bash", "--noprofile", "--norc", "-c", command], timeout_seconds)


def browser_help(command):
    args = [command] if command else []
    return browser_execute([*args, "--help"], timeout_seconds=15)


def browser_execute(args, timeout_seconds):
    if args[0] == "screenshot":
        paths = [arg for arg in args[1:] if arg not in SCREENSHOT_FLAGS]
        if not paths:
            return _screenshot(args, timeout_seconds)
        if (
            len(paths) == 1 and not paths[0].startswith("-")
            and Path(paths[0]).suffix.lower() == ".png"
        ):
            return _screenshot(args, timeout_seconds, saved_path=paths[0])
    return _run_command(["/usr/local/bin/agent-browser", *args], timeout_seconds)


def _screenshot(args, timeout_seconds, *, saved_path=None):
    with tempfile.TemporaryDirectory(prefix="harness-screenshot-") as directory:
        path = Path(saved_path).absolute() if saved_path is not None else Path(directory) / "page.png"
        flags = [arg for arg in args[1:] if arg in SCREENSHOT_FLAGS]
        result = _run_command(
            ["/usr/local/bin/agent-browser", "screenshot", str(path), *flags], timeout_seconds,
        )
        if result["exit_code"] != 0 or result["timed_out"]:
            return result
        image = file_bytes(path)
        if len(image) < 33 or image[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
            raise ValueError("Invalid PNG screenshot")
        width, height = struct.unpack(">II", image[16:24])
        if not width or not height or width * height > SCREENSHOT_PIXEL_LIMIT:
            raise ValueError("Screenshot exceeds 8 million pixels or has invalid dimensions")
        status = f"Screenshot saved to {saved_path}" if saved_path is not None else "Screenshot captured"
        result["stdout"] = status + " and attached to the model."
        result["screenshot"] = {"width": width, "height": height, "bytes": len(image)}
        if saved_path is not None:
            result["screenshot"]["path"] = saved_path
        result["image_url"] = "data:image/png;base64," + base64.b64encode(image).decode("ascii")
        return result


def web_search(query):
    request = urllib.request.Request(
        'https://api.tavily.com/search',
        data=json.dumps({'query': query, 'max_results': 10, 'search_depth': 'basic'}).encode(),
        headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {TAVILY_PLACEHOLDER}'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read(FILE_LIMIT + 1)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code in (401, 403):
            raise ValueError('Tavily authentication failed; check TAVILY_API_KEY on the host') from None
        if error.code == 429:
            raise ValueError('Tavily rate limit reached; stop searching and try again later') from None
        raise ValueError(f'Tavily search failed (HTTP {error.code})') from None
    if len(body) > FILE_LIMIT:
        raise ValueError('Tavily response exceeds 1 MiB')
    try:
        data = json.loads(body)
    except ValueError:
        raise ValueError('Invalid Tavily search response') from None
    results = data.get('results') if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise ValueError('Invalid Tavily search response')
    output = []
    for result in results[:10]:
        if not isinstance(result, dict) or not all(
            isinstance(result.get(field), str) for field in ('title', 'url', 'content')
        ):
            raise ValueError('Invalid Tavily search result')
        output.append({'title': result['title'], 'url': result['url'], 'content': result['content'][:1000]})
    return {'results': output}


def load(files):
    validate_snapshot(files)
    for name, content in files.items():
        target = _resolve_path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(decode_file(content))
    return {"files": len(files)}


def snapshot():
    files = {}
    for parent, dirs, names in os.walk('.', followlinks=False):
        dirs[:] = [name for name in dirs if name not in SKIP]
        for name in dirs + names:
            if (Path(parent) / name).is_symlink():
                raise ValueError(f"Cannot export symlink: {Path(parent) / name}")
        for name in names:
            path = (Path(parent) / name).as_posix()
            files[path] = encode_file(file_bytes(path))
            validate_snapshot(files)
    return files


def _http_denied(proxy, target):
    connection = http.client.HTTPConnection(proxy.hostname, proxy.port, timeout=3)
    try:
        connection.request('GET', f'http://{target}/', headers={'Host': target})
        return connection.getresponse().status == 403
    except OSError:
        return False  # A timeout or absent service does not prove policy enforcement.
    finally:
        connection.close()


def _tcp_denied(target):
    address = urllib.parse.urlsplit(f'http://{target}')
    request = f'GET / HTTP/1.1\r\nHost: {target}\r\nConnection: close\r\n\r\n'
    try:
        with socket.create_connection((address.hostname, address.port), timeout=3) as connection:
            connection.sendall(request.encode())
            status = connection.recv(256).split(b'\r\n', 1)[0]
            return not status or status.startswith((b'HTTP/1.1 403 ', b'HTTP/1.0 403 '))
    except TimeoutError:
        return False
    except OSError:
        return True  # The host also requires a matching transparent-proxy deny log.


def probe_private_network():
    """Exercise outbound policy; guest localhost itself remains usable."""
    proxy = urllib.parse.urlsplit(urllib.request.getproxies().get('http', ''))
    if not proxy.hostname:
        raise ValueError('Sandbox HTTP proxy is missing')
    checks = {f'http:{target}': _http_denied(proxy, target) for target in PRIVATE_HTTP_TARGETS}
    checks.update((f'tcp:{target}', _tcp_denied(target)) for target in PRIVATE_TCP_TARGETS)
    return checks


def probe(canary, home):
    checks = {
        "host_file_hidden": not Path(canary).exists(),
        "host_home_hidden": not Path(home).exists(),
        "secrets_absent": not any(os.environ.get(k) for k in
                                  ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "TAVILY_API_KEY", "SSH_AUTH_SOCK", "HARNESS_CANARY")),
        "https_denied": False, "direct_tls_denied": False,
    }
    try:
        urllib.request.urlopen("https://example.com", timeout=4).close()
    except urllib.error.HTTPError as error:
        checks["https_denied"] = error.code == 403
    except OSError:
        pass
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=4) as connection:
            with ssl.create_default_context().wrap_socket(connection, server_hostname="one.one.one.one"):
                pass
    except OSError:
        checks["direct_tls_denied"] = True
    return checks


if __name__ == "__main__":
    operations = {
        "bash": bash,
        "web_search": web_search,
        "browser_help": browser_help,
        "browser_execute": browser_execute,
        "read_file": read_file,
        "write_file": write_file,
        "edit_file": edit_file,
        "load": load,
        "snapshot": snapshot,
        "probe": probe,
        "probe_private_network": probe_private_network,
    }
    try:
        request = json.load(sys.stdin)
        result = {"ok": True, "result": operations[request["operation"]](**request["arguments"])}
    except Exception as error:
        result = {"ok": False, "error": str(error)}
    print(json.dumps(result, ensure_ascii=False))
