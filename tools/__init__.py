"""Tool registration, API definitions, and argument validation."""

import json

from .bash import BashArgs, bash

TOOLS = {
    "bash": {
        "description": "Run a Bash command on the local machine in the current directory.",
        "args_model": BashArgs,
        "handler": bash,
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
