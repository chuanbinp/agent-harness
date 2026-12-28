# Agent Harness from Zero

A small Python agent harness with interactive chat and model-driven tool calls.
It uses OpenRouter through the official OpenAI SDK and keeps the execution loop
simple enough to read and extend.

## Setup

Requires Python 3.12+, [uv](https://docs.astral.sh/uv/), and Bash.

```sh
uv sync --locked
cp .env.example .env
```

Edit `.env` with your OpenRouter credentials and chosen model ID:

```dotenv
OPENROUTER_API_KEY=your-openrouter-api-key
OPENROUTER_MODEL=author/model
```

The `.env` file is ignored by Git.

## Run

```sh
uv run --env-file .env main.py
```

Enter messages at `You:`. Type `exit` or `quit`, or press Ctrl+C / Ctrl+D, to
leave. Conversation history stays in memory for the session.

Override the configured model with `--model author/model`. If the credentials
and model are already exported in your shell, omit `--env-file .env`.

## What it does

- Sends conversation history through OpenRouter's Responses API.
- Lets the model call registered tools and use their results in its answer.
- Validates tool arguments with Pydantic before execution.
- Shares a budget of 20 tool requests per reply, including invalid requests.
- Keeps the chat available after the tool budget is exceeded.
- Shows numbered turns, tool arguments/results, and a final-answer section.
- Renders Markdown headings, lists, tables, and code blocks with Rich.
- Shows input, output, reasoning, cached tokens, and cost per model request.

Prompts are cyan, tool headings yellow, the synthesis label magenta, and the
assistant heading green. Usage lines are dimmed. Set `NO_COLOR=1` to disable
colors. Redirected answers retain their Markdown source; JSON is pretty-printed.
Unavailable usage values display `N/A`.

## Local Bash tool

The included `bash(command, timeout_seconds)` tool uses `subprocess.run()` and
returns stdout, stderr, and the exit code. Commands time out after at most
60 seconds.

Commands run directly on your machine in the directory where you start the
script, with its environment and permissions. File changes persist on disk.

After the twentieth tool request, the model gets a final request with tools
disabled. Any extra tool calls receive limit-error results. The current reply
then stops, and you can enter another message.

## File tools

- `read_file(path)` returns a file's path and UTF-8 content.
- `write_file(path, content)` creates or overwrites a file and returns the number
  of bytes written. Missing parent directories are created; empty content is allowed.
- `edit_file(path, old_text, new_text)` replaces exactly one literal match.
  Missing or ambiguous matches return an error without changing the file.
  `old_text` must be nonempty; empty `new_text` deletes the matched text.

Paths are relative to the current working directory. Absolute paths and symlink
escapes outside that directory are rejected. These are local filesystem tools;
these path checks do not restrict the separate Bash tool or provide a sandbox.
All tools share the existing 20-request budget and error handling.

## Code layout

- `main.py`: chat loop, model requests, tool budget, and terminal rendering.
- `tools/__init__.py`: tool registry, API definitions, validation, and dispatch.
- `tools/bash.py`: Bash argument schema and local command execution.
- `tools/files.py`: file argument schemas, path validation, and read/write/edit functions.
- `tests/`: deterministic tests using mocked model responses and tool handlers.

## Add a tool

Write a Pydantic argument model and a handler function, then add an entry to
`TOOLS` in `tools/__init__.py`:

```python
TOOLS["word_count"] = {
    "description": "Count words in text.",
    "args_model": WordCountArgs,
    "handler": word_count,
}
```

Argument models should use strict validation and forbid extra fields. Handlers
receive validated keyword arguments and return JSON-serializable values.
Validation, execution, and serialization errors are returned to the model.
Adding a tool requires no changes to `reply()`.

## Tests

```sh
uv run python -m unittest discover -s tests -v
```

The tests require no API credentials or paid model calls.
