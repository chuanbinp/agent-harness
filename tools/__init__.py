"""Tool registration, API definitions, and argument validation."""

import json
from functools import partial

from sandbox import SandboxError

from .bash import BashArgs
from .browser import BrowserExecuteArgs, BrowserHelpArgs
from .files import EditFileArgs, ReadFileArgs, WriteFileArgs
from .search import WebSearchArgs

TOOLS = {
    "bash": {
        "description": "Run a Bash command inside the isolated project workspace.",
        "args_model": BashArgs,
        "handler": None,
    },
    "web_search": {
        "description": "Search the web using Tavily. Returns up to 10 titles, URLs, and short snippets.",
        "args_model": WebSearchArgs,
        "handler": None,
    },
    "browser_help": {
        "description": "List agent-browser commands or show help for one command inside the sandbox.",
        "args_model": BrowserHelpArgs,
        "handler": None,
    },
    "browser_execute": {
        "description": (
            "Execute agent-browser arguments inside the sandbox's persistent browser session. "
            'Use ["screenshot"] or ["screenshot", "--full"] to return an image you can inspect. '
            'Add a PNG path, e.g. ["screenshot", "assets/og.png"], to save and inspect the same image. '
            'Use these screenshot forms directly; read_file only handles text.'
        ),
        "args_model": BrowserExecuteArgs,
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
    for name in TOOLS:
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
        if isinstance(result, dict) and "image_url" in result:
            metadata = result.copy()
            image_url = metadata.pop("image_url")
            return [
                {"type": "input_text", "text": json.dumps(metadata)},
                {"type": "input_image", "image_url": image_url},
            ]
        return json.dumps(result)
    except SandboxError:
        raise
    except Exception as error:
        # Tool errors become results; interrupts and process exit still propagate.
        return json.dumps({"error": str(error)})
