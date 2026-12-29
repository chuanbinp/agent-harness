"""Validated arguments for sandboxed Bash execution."""

from pydantic import BaseModel, ConfigDict, Field


class BashArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    command: str = Field(min_length=1, description="The command to execute.")
    timeout_seconds: int = Field(ge=1, le=60)
