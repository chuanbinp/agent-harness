"""Local Bash execution and its validated arguments."""

import subprocess

from pydantic import BaseModel, ConfigDict, Field


class BashArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    command: str = Field(min_length=1, description="The command to execute.")
    timeout_seconds: int = Field(ge=1, le=60)


def bash(command, timeout_seconds=30):
    print(f"Executing bash tool '$ {command}'")
    try:
        result = subprocess.run(
            ["bash", "-c", command],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return {"error": "Command timed out"}

    return {
        "stdout": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.returncode,
    }
