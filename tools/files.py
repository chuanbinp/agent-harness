"""Read, write, and edit UTF-8 files in the current project directory."""

from pydantic import BaseModel, ConfigDict, Field


class ReadFileArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    path: str = Field(min_length=1, description="File path relative to the project directory.")


class WriteFileArgs(ReadFileArgs):
    content: str = Field(description="Full file content. Replaces any existing content.")


class EditFileArgs(ReadFileArgs):
    old_text: str = Field(min_length=1, description="Exact text that must occur once.")
    new_text: str = Field(description="Replacement text. May be empty to delete old_text.")
