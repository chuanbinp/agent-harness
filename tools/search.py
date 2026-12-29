"""Validated arguments for sandboxed web search."""

from pydantic import BaseModel, ConfigDict, Field


class WebSearchArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    query: str = Field(min_length=1, description="The web search query.")
