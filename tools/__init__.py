"""Tool registration, API definitions, and argument validation."""

import json

from .bash import BashArgs, bash
from .files import EditFileArgs, ReadFileArgs, WriteFileArgs, edit_file, read_file, write_file

TOOLS = {
    "bash": {
        "description": "Run a Bash command on the local machine in the current directory.",
        "args_model": BashArgs,
        "handler": bash,
    },
    "read_file": {
        "description": "Read a project-relative UTF-8 text file.",
        "args_model": ReadFileArgs,
        "handler": read_file,
    },
    "write_file": {
        "description": "Create or overwrite a project-relative UTF-8 text file. Creates parent directories.",
        "args_model": WriteFileArgs,
        "handler": write_file,
    },
    "edit_file": {
        "description": "Replace exactly one occurrence of old_text in a project-relative UTF-8 file.",
        "args_model": EditFileArgs,
        "handler": edit_file,
    },
}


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
    except Exception as error:
        # Tool errors become results; interrupts and process exit still propagate.
        return json.dumps({"error": str(error)})
