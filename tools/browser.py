"""Validated arguments for the sandbox browser CLI."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class BrowserHelpArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    command: str = Field(description="Subcommand to explain, or an empty string to list commands.")


class BrowserExecuteArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    args: list[Annotated[str, Field(min_length=1)]] = Field(
        min_length=1, description='CLI arguments, for example ["snapshot", "-i"]. No shell syntax.',
    )
    timeout_seconds: int = Field(ge=30, le=60)
