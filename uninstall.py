"""Remove harness-owned runtime resources before uninstalling the CLI."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from sandbox import IMAGE_FILE

IMAGE_REPOSITORIES = ("agent-harness-browser", "docker.io/library/agent-harness-browser")


def _run(command):
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"{' '.join(command)} failed: {detail[:2000]}")
    return result.stdout


def _rows(command):
    rows = json.loads(_run(command))
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("Unexpected resource listing; nothing removed")
    return rows


def _resources():
    commands = []
    for row in _rows(["sbx", "--no-input", "ls", "--format", "json"]):
        name = row.get("name")
        if not isinstance(name, str):
            raise ValueError("Unexpected sandbox listing; nothing removed")
        if re.fullmatch(r"harness-[0-9a-f]{12}", name):
            commands.append((f"Sandbox: {name}", ["sbx", "rm", "--force", name]))

    templates = set()
    for row in _rows(["sbx", "--no-input", "template", "ls", "--all", "--no-trunc", "--json"]):
        repository = row.get("repository")
        if repository not in IMAGE_REPOSITORIES:
            continue
        tag = row.get("tag")
        digest = row.get("digest")
        if isinstance(tag, str) and re.fullmatch(r"[\w][\w.-]{0,127}", tag):
            templates.add(f"{repository}:{tag}")
        elif isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            templates.add(f"{repository}@{digest}")
        else:
            raise ValueError("Unexpected harness image reference; nothing removed")
    for reference in sorted(templates):
        commands.append((f"sbx image: {reference}", ["sbx", "template", "rm", "--force", reference]))

    images = _run([
        "docker", "image", "ls", "--filter", "reference=agent-harness-browser:*",
        "--format", "{{.Repository}}:{{.Tag}}",
    ])
    for reference in sorted(set(images.splitlines())):
        if re.fullmatch(r"(?:docker.io/library/)?agent-harness-browser:[\w][\w.-]{0,127}", reference):
            commands.append((f"Docker image: {reference}", ["docker", "image", "rm", reference]))
    return commands


def _uninstall(repo, purge):
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is required to uninstall agent-harness")
    cache = IMAGE_FILE.parent
    if cache.is_symlink() or IMAGE_FILE.is_symlink() or (IMAGE_FILE.exists() and not IMAGE_FILE.is_file()):
        raise ValueError(f"Refusing unsafe cache path: {str(IMAGE_FILE)!r}")
    pin_exists = IMAGE_FILE.exists()
    directories = []
    if purge:
        project = Path(repo).resolve(strict=True)
        if _run(["git", "-c", "core.fsmonitor=false", "-C", str(project), "rev-parse", "--is-inside-work-tree"]).strip() != "true":
            raise ValueError("--repo must select a Git working directory")
        directories.append(project / ".agent-harness")
    for directory in directories:
        if (
            directory.is_symlink()
            or (directory.exists() and not directory.is_dir())
            or Path(__file__).resolve().is_relative_to(directory.resolve())
        ):
            raise ValueError(f"Refusing unsafe cleanup directory: {str(directory)!r}")

    directories = [directory for directory in directories if directory.exists()]
    commands = _resources()
    print("Resources to remove:")
    for label, _ in commands:
        print(f"  {label}")
    if pin_exists:
        print(f"  Cache pin: {str(IMAGE_FILE)!r}")
    for directory in directories:
        print(f"  Directory: {str(directory)!r}")
    print("  Installed agent-harness command and Python environment")
    if purge:
        print("WARNING: --purge deletes pending patches and exported workspace files in the selected repository.")
    print("Credentials, source files, other projects, and shared runtime caches are kept.")
    try:
        confirmed = input("Remove these resources and uninstall? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        confirmed = ""
    if confirmed not in {"y", "yes"}:
        print("Uninstall cancelled. Nothing removed.")
        return

    for label, command in commands:
        print(f"Removing {label}", flush=True)
        _run(command)
    for directory in directories:
        if directory.exists():
            shutil.rmtree(directory)
    if pin_exists:
        IMAGE_FILE.unlink(missing_ok=True)
    if cache.is_dir() and not any(cache.iterdir()):
        cache.rmdir()
    print("Runtime cleanup complete. Uninstalling agent-harness...", flush=True)
    os.execv(uv, [uv, "tool", "uninstall", "agent-harness"])


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness uninstall", description=__doc__)
    parser.add_argument("--purge", action="store_true", help="Also delete the selected project's .agent-harness artifacts")
    parser.add_argument("--repo", help="Git working directory whose artifacts --purge removes")
    args = parser.parse_args(argv)
    if args.purge and not args.repo:
        parser.error("--purge requires an explicit --repo /path/to/project")
    try:
        _uninstall(args.repo, args.purge)
    except KeyboardInterrupt:
        print("\nUninstall interrupted. The CLI was kept installed.")
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as error:
        raise SystemExit(
            f"Uninstall stopped: {error}\n"
            "The CLI was kept installed. Resolve the error and retry, or use "
            "'uv tool uninstall agent-harness' to remove only the application."
        ) from error
