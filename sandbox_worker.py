"""Standard-library operations executed inside the sandbox via JSON stdin."""

import json
import os
from pathlib import Path, PurePosixPath
import resource
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

FILE_LIMIT = 1024 * 1024
MAX_FILES = 500
COMMAND_OUTPUT_LIMIT = 16 * 1024
TOTAL_LIMIT = 10 * FILE_LIMIT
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


def validate_snapshot(files):
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        raise ValueError("Workspace must contain at most 500 files")
    total = 0
    for name, content in files.items():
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
        if path == PurePosixPath('.') or not isinstance(content, str):
            raise ValueError("Expected relative paths and UTF-8 text")
        if any(parent.as_posix() in files for parent in path.parents if parent != PurePosixPath(".")):
            raise ValueError("A file cannot also be a parent directory")
        size = len(content.encode("utf-8"))
        total += size
        if size > FILE_LIMIT or total > TOTAL_LIMIT:
            raise ValueError("Workspace exceeds 1 MiB per file or 10 MiB total")


def _resolve_path(path):
    root = Path.cwd().resolve()
    relative = Path(path)
    target = (root / relative).resolve()
    if relative.is_absolute() or not target.is_relative_to(root):
        raise ValueError("Use a project-relative path inside the workspace")
    return target


def read_file(path):
    target = _resolve_path(path)
    if not stat.S_ISREG(target.stat().st_mode):
        raise ValueError("Expected a regular file")
    with target.open('rb') as stream:
        content = stream.read(FILE_LIMIT + 1)
    if len(content) > FILE_LIMIT:
        raise ValueError("File exceeds 1 MiB")
    return {"path": path, "content": content.decode("utf-8")}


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


def bash(command, timeout_seconds=30):
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(
            ["bash", "--noprofile", "--norc", "-c", command],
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


def load(files):
    validate_snapshot(files)
    for name, content in files.items():
        write_file(name, content)
    return {"files": len(files)}


def snapshot():
    files = {}
    for parent, dirs, names in os.walk('.', followlinks=False):
        dirs[:] = [name for name in dirs if name not in SKIP]
        for name in dirs + names:
            if (Path(parent) / name).is_symlink():
                raise ValueError("Cannot export symlinks")
        for name in names:
            path = (Path(parent) / name).as_posix()
            files[path] = read_file(path)["content"]
            validate_snapshot(files)
    return files


def probe(canary, home):
    checks = {
        "host_file_hidden": not Path(canary).exists(),
        "host_home_hidden": not Path(home).exists(),
        "secrets_absent": not any(os.environ.get(k) for k in
                                  ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "SSH_AUTH_SOCK", "HARNESS_CANARY")),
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
    operations = {"bash": bash, "read_file": read_file, "write_file": write_file,
                  "edit_file": edit_file, "load": load, "snapshot": snapshot, "probe": probe}
    try:
        request = json.load(sys.stdin)
        result = {"ok": True, "result": operations[request["operation"]](**request["arguments"])}
    except Exception as error:
        result = {"ok": False, "error": str(error)}
    print(json.dumps(result, ensure_ascii=False))
