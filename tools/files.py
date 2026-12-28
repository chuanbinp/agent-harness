"""Read, write, and edit UTF-8 files in the current project directory."""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class ReadFileArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    path: str = Field(min_length=1, description="File path relative to the project directory.")


class WriteFileArgs(ReadFileArgs):
    content: str = Field(description="Full file content. Replaces any existing content.")


class EditFileArgs(ReadFileArgs):
    old_text: str = Field(min_length=1, description="Exact text that must occur once.")
    new_text: str = Field(description="Replacement text. May be empty to delete old_text.")


def _resolve_path(path):
    relative = Path(path)
    if relative.is_absolute():
        raise ValueError("Use a project-relative file path")
    root = Path.cwd().resolve()
    target = (root / relative).resolve()
    if not target.is_relative_to(root):
        raise ValueError("File path must stay inside the project directory")
    return target


def read_file(path):
    content = _resolve_path(path).read_bytes().decode("utf-8")
    return {"path": path, "content": content}


def write_file(path, content):
    target = _resolve_path(path)
    data = content.encode("utf-8")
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
