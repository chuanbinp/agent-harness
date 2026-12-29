"""Tool registration, API definitions, and argument validation."""

import json
from functools import partial

from sandbox import SandboxError

from .bash import BashArgs
from .files import EditFileArgs, ReadFileArgs, WriteFileArgs

TOOLS = {
    "bash": {
        "description": "Run a Bash command inside the isolated project workspace.",
        "args_model": BashArgs,
        "handler": None,
    },
    "read_file": {
        "description": "Read a project-relative UTF-8 text file.",
        "args_model": ReadFileArgs,
        "handler": None,
    },
    "write_file": {
        "description": "Create or overwrite a project-relative UTF-8 text file. Creates parent directories.",
        "args_model": WriteFileArgs,
        "handler": None,
    },
    "edit_file": {
        "description": "Replace exactly one occurrence of old_text in a project-relative UTF-8 file.",
        "args_model": EditFileArgs,
        "handler": None,
    },
}


def bind_tools(sandbox):
    for name in ("bash", "read_file", "write_file", "edit_file"):
        TOOLS[name]["handler"] = partial(sandbox.call, name)


def tool_definitions():
    return [
        {
            "type": "function",
            "name": name,
            "description": tool["description"],
            "strict": True,
            "parameters": tool["args_model"].model_json_schema(),
        }
        for name, tool in TOOLS.items()
    ]


def execute_tool(name, arguments):
    """Validate, execute, and serialize a tool result for the model."""
    try:
        if name not in TOOLS:
            raise ValueError(f"Unknown tool: {name}")
        tool = TOOLS[name]
        args = tool["args_model"].model_validate_json(arguments)
        result = tool["handler"](**args.model_dump())
        return json.dumps(result)
    except SandboxError:
        raise
    except Exception as error:
        # Tool errors become results; interrupts and process exit still propagate.
        return json.dumps({"error": str(error)})
