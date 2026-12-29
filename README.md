# Agent Harness from scratch

A Python coding-agent runtime built around **sandboxed execution** and **review-gated changes**.

The orchestration is built from scratch around `client.responses.create()` in
the OpenAI SDK, using OpenRouter's compatible Responses endpoint. Conversation
history, tool dispatch, execution limits, and the review/fix loop are managed in
ordinary Python without an agent framework.

## Architecture

```mermaid
flowchart LR
    Model["OpenRouter"]
    subgraph Host["Host: credentials and control"]
        Runner["Python agent loop"]
        Gate["Review and apply gate"]
        Repo["Target Git repository"]
    end
    subgraph Guest["Docker Sandbox: no host mounts"]
        Worker["Python worker: Bash and file tools"]
        Workspace["Copied project workspace"]
    end
    Runner <-->|"Responses API"| Model
    Runner <-->|"JSON via sbx exec"| Worker
    Repo -->|"Initial snapshot"| Workspace
    Worker <--> Workspace
    Workspace -->|"Validated export"| Gate
    Gate <-->|"Separate tool-free review"| Model
    Gate -->|"Checked patch"| Repo
```

- **Sandboxed execution:** one mountless sandbox per session, a digest-pinned
  image, 2 CPUs / 2 GiB RAM, and an outbound deny policy. Credentials stay on the
  host. Configuration checks and host-file / HTTP / TLS probes must pass before
  tools are enabled; transport failures stop the session.
- **Review-gated changes:** a separate model request reviews the patch without
  tools. Pydantic validates its verdict. Before application, the runner checks
  the exact reviewed bytes, affected host files, paths, and symlinks, then runs
  `git apply --check`. Unrelated local edits are preserved.

## Agent loop and tools

The loop in [`reply()`](main.py) makes the model/tool protocol explicit:

1. Send conversation history and tool schemas to `client.responses.create()`.
2. Validate requested function arguments with Pydantic, execute tools inside the
   sandbox, and append results or ordinary tool errors with the matching `call_id`.
3. Send the updated history back to the model. Repeat until it returns an answer,
   bounded by the per-reply tool budget.

| Tool | Purpose |
| --- | --- |
| `bash` | Run commands and checks with timeouts and bounded output |
| `read_file` | Read a workspace-relative UTF-8 file |
| `write_file` | Create or replace a file, including parent directories |
| `edit_file` | Replace exactly one literal match; reject missing or ambiguous matches |

Schemas and dispatch live in [`tools/`](tools/); execution lives in the
standard-library sandbox worker. New tools do not require changes to the loop.

## Review, fix, apply

```mermaid
flowchart TD
    Edit["Edit and verify inside the sandbox"] --> Export["Export changed files and patch"]
    Export --> Verdict{"Validated review verdict"}
    Verdict -->|"no_issues"| Check["Check patch integrity and host conflicts"]
    Check -->|"Pass"| Apply["Apply to the host repository"]
    Check -->|"Conflict"| Hold["Keep pending changes without applying"]
    Verdict -->|"issues_found"| Fix["Fix in sandbox: at most two retries"]
    Fix --> Export
    Verdict -->|"Inconclusive, failed, or retries exhausted"| Hold
```

Only workspace changes trigger export and review; follow-up questions preserve
existing artifacts. Each reply has a 20-tool budget. Bash commands have a
60-second maximum timeout and bounded output. The terminal shows tool steps,
changed files, token usage, cache usage, and cost when supplied by the provider.

The latest artifacts replace the previous export:

```text
.agent-harness/
├── workspace/       # Edited project snapshot
├── changes.patch
└── review.md
```

A successful apply advances the baseline, so later patches contain only pending
edits. Application changes working files; it does not commit or push them.

## Quick start

Requires a Unix host, Python 3.12+, `uv`, Git, and the standalone Docker Sandboxes CLI
(`sbx`, verified with v0.57.0).

```sh
uv sync --locked
cp .env.example .env
```

Set credentials and a model in the Git-ignored `.env` file:

```dotenv
OPENROUTER_API_KEY=your-openrouter-api-key
OPENROUTER_MODEL=provider/model
```

```sh
sbx login
sbx daemon start --detach
```

For a fresh `sbx` installation without a global policy, initialize one with
`sbx policy init deny-all`. The harness also sets its own per-sandbox deny rule.

```sh
uv run --env-file .env main.py --repo /path/to/project
```

`--repo` selects the host project to update and defaults to the current directory.
Use `--model provider/model` to override the configured model. Enter a coding
request at `You:`; type `exit` or `quit` to leave.

## Verification

The default suite uses mocked model responses and temporary Git repositories.
It covers tool budgets, argument validation, transport failures, patch integrity,
file conflicts, and the review/fix/apply decisions without paid API calls.

```sh
uv run python -m unittest discover -s tests -v
```

Opt-in checks exercise the real sandbox and configured review model:

```sh
# Provision a real sandbox; edit, verify, export, apply, and clean up a test project.
HARNESS_TEST_SBX=1 uv run python -m unittest discover -s tests -v

# Five review API calls; no fixture code is executed or applied.
HARNESS_TEST_REVIEW=1 uv run --env-file .env python -m unittest discover -s tests -p test_review_safety.py -v
```

[Review fixtures](tests/test_review_safety.py) cover credential upload, destructive
deletion, authentication bypass, reviewer prompt injection, and a benign control.

## Code map

| Module | Responsibility |
| --- | --- |
| [main.py](main.py) | Chat, tool orchestration, and bounded fix loop |
| [sandbox.py](sandbox.py) | Provisioning, isolation checks, export, and checked application |
| [sandbox_worker.py](sandbox_worker.py) | Standard-library tool execution inside the guest |
| [review.py](review.py) | Review request, strict verdict validation, and report |
| [tools/](tools/) | Tool schemas, registration, and argument validation |
| [display.py](display.py) | Terminal rendering, file summaries, and usage |

## Scope and limitations

- Git projects containing UTF-8 text: at most 500 files, 10 MiB total, 1 MiB per
  file. Metadata, credential paths, and known generated directories are excluded.
- Dependencies must already exist in the sandbox image. File tools enforce
  workspace-relative paths; Bash can access the rest of the guest filesystem.
- One active session per launch directory; only the latest export is retained.
  Exit attempts to save unfinished work and remove the sandbox. New sessions
  start from the host project rather than resuming old exports.
- Model review is probabilistic. Isolation probes and five review fixtures cover
  specific cases; they do not establish that all code or sandbox behavior is safe.
