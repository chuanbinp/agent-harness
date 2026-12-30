"""Byte-preserving patches and a compact, host-generated review summary."""

from hashlib import sha256
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from sandbox_worker import decode_file, validate_snapshot

MAX_PATCH_BYTES = 32 * 1024 * 1024
MAX_REVIEW_BYTES = 1_000_000
BINARY_REVIEW_NOTE = (
    "Binary contents were not security-reviewed. Recognized image/font assets "
    "are checked only by extension and basic file signature."
)

ASSET_SIGNATURES = {
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".gif": (b"GIF87a", b"GIF89a"),
    ".ico": (b"\0\0\x01\0",),
    ".woff": (b"wOFF",),
    ".woff2": (b"wOF2",),
    ".ttf": (b"\0\x01\0\0", b"true"),
    ".otf": (b"OTTO",),
}


def write_files(root, files):
    root.mkdir()
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(decode_file(content))


def make_patch(before, after, *, text=False):
    validate_snapshot(before)
    validate_snapshot(after)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        for side, files in (("a", before), ("b", after)):
            write_files(root / side, files)
        result = subprocess.run(
            ["git", "diff", "--no-index", "--text" if text else "--binary",
             "--no-ext-diff", "--no-textconv", "--no-renames", "--no-prefix", "--", "a", "b"],
            cwd=root, capture_output=True,
        )
    if result.returncode not in (0, 1):
        raise ValueError(f"Patch export failed: {result.stderr.decode(errors='replace')}")
    if len(result.stdout) > MAX_PATCH_BYTES:
        raise ValueError("Patch exceeds 32 MiB; manual export required")
    return result.stdout


def recognized_asset(name, data):
    suffix = Path(name).suffix.lower()
    if suffix == ".webp":
        return data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    return suffix in ASSET_SIGNATURES and data.startswith(ASSET_SIGNATURES[suffix])


def binary_changes(before, after):
    changes = []
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name), after.get(name)
        if old == new or not any(isinstance(value, dict) for value in (old, new)):
            continue
        change = {"path": name, "auto_apply": True}
        for side, value in (("before", old), ("after", new)):
            if value is None:
                change[side] = None
                continue
            data = decode_file(value)
            binary = isinstance(value, dict)
            change[side] = {"bytes": len(data), "sha256": sha256(data).hexdigest(), "binary": binary}
            if binary and not recognized_asset(name, data):
                change["auto_apply"] = False
        changes.append(change)
    return changes


def make_review_input(before, after, patch):
    text_patch = make_patch(
        {name: value for name, value in before.items() if isinstance(value, str)},
        {name: value for name, value in after.items() if isinstance(value, str)},
        text=True,
    )
    result = {
        "patch_sha256": sha256(patch).hexdigest(),
        "binary_files": binary_changes(before, after),
        "patch": text_patch.decode("utf-8") if len(text_patch) <= MAX_REVIEW_BYTES else "",
    }
    if len(text_patch) > MAX_REVIEW_BYTES:
        result["error"] = "Text diff exceeds the 100 KB review limit; manual review required"
    return result
