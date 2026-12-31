# Agent Harness from scratch

[Capabilities](#capabilities) · [Demo](#demo) · [Architecture](#architecture) · [Sandbox](#sandbox-isolation) · [Review gate](#review-fix-apply) · [Agent loop & tools](#agent-loop-and-tools) · [Usage](#usage) · [Dev](#dev) · [Verification](#verification) · [Browser & search](#tools-browser-and-search-inside-the-sandbox)

A Python coding agent built from scratch with the **OpenAI Responses API through
OpenRouter**. Conversation history, tool dispatch, execution limits, and the
review/fix loop are ordinary Python, with no agent framework.

## Capabilities

[![Agent runtime](assets/badges/agent-orchestration.svg)](#agent-loop-and-tools)
[![Sandbox isolation](assets/badges/sandbox-isolation.svg)](#sandbox-isolation)
[![Credential boundaries](assets/badges/credential-isolation.svg)](#tavily-credentials-stay-on-the-host)
[![Review & patch integrity](assets/badges/security-review.svg)](#review-fix-apply)
[![Failure-path testing](assets/badges/failure-testing.svg)](#verification)

- **Bounded agent execution:** [typed tool dispatch](tools/__init__.py), command timeouts,
  bounded output, and recoverable tool errors.
- **Verified execution boundaries:** [mountless sandboxing](#sandbox-isolation) with
  filesystem, credential, and private-network probes
  before project files are loaded.
- **Host-held credentials:** model requests stay on the host; Tavily authentication
  is [injected by the proxy](#tavily-credentials-stay-on-the-host) while search and
  browser tools execute in Linux.
- **Controlled code delivery:** [independent security review](#review-fix-apply), bounded
  fix attempts, exact reviewed-patch checks, and
  host conflict detection before applying changes.
  Failed or inconclusive reviews leave changes pending.
- **Failure-path verification:** [regression tests](#verification) cover invalid tool
  arguments, execution limits, review outages,
  malicious patch fixtures, symlink rejection,
  and concurrent host edits.

**Built with**

[![Python 3.12+](assets/badges/python.svg)](pyproject.toml)
[![OpenAI SDK](assets/badges/openai-sdk.svg)](main.py)
[![OpenRouter](assets/badges/openrouter.svg)](main.py)
[![Docker Sandboxes](assets/badges/docker-sandboxes.svg)](sandbox.py)
[![uv](assets/badges/uv.svg)](uv.lock)
[![Pydantic](assets/badges/pydantic.svg)](tools/)
[![agent-browser + Chromium](assets/badges/browser.svg)](browser/Dockerfile)
[![Tavily](assets/badges/tavily.svg)](sandbox_worker.py)

## Demo

Building a landing page with sandboxed tools, browser feedback, and security review

**Demo site created in this video:** [froyo-demo.chuanbinphoe.site](https://froyo-demo.chuanbinphoe.site/)

![Agent Harness demo showing browser feedback and security review](assets/demo-preview.png)

https://github.com/user-attachments/assets/1f856816-3393-4643-a20c-ae61b48dd34f

**Explanation for Turns 1 & 2**
1. **Create** 
- Agent researches a new Queenstown froyo shop, plan and build the landing page in the sandbox.
- Port forwarding allows us to inspect it's browser usage.
- Lastly, it performs code security review and apply the changes.   

2. **Refine** 
- Fix the hero SVG so the froyo sits inside the cup and its label
   fits, check the updated page iteratively
- Review and apply the patch.

## Architecture

![Architecture: host agent and review gate, sandboxed tools, Tavily search, browser dashboard, and OpenRouter](assets/architecture.svg)

- **[Sandboxed execution](#sandbox-isolation):** tools run in an isolated Linux
  workspace while the agent loop and API credentials stay on the host.
- **[Review-gated changes](#review-fix-apply):** exported patches pass security
  review, integrity checks, and host conflict detection before application.

### Sandbox isolation

Every tool shares one mountless Docker Linux sandbox per session, using a
[digest-pinned browser image](#image-build) and **2 CPUs / 2 GiB RAM**.

- **Separate workspace:** tools edit a copied project inside Linux. Exported
  changes pass the [review gate](#review-fix-apply) before modifying the host repository.
- **Verified startup:** mount, host-file, credential, and network probes must pass
  before project files are loaded. Network checks require matching proxy deny logs;
  a failed check aborts startup and triggers cleanup.
- **Controlled access:** public HTTP/HTTPS is allowed; private networks and
  cloud-metadata addresses are blocked. API keys stay on the host, e.g. 
  [Tavily authentication](#tavily-credentials-stay-on-the-host) is injected by the proxy.
- **Session cleanup:** normal exit removes the sandbox and its localhost dashboard
  forwarding; exported task artifacts remain in `.agent-harness/`.

### Review, fix, apply

![Review, fix, and apply: checked success path, bounded fixes, and blocked application](assets/review-workflow.svg)

An independent, tool-free model request checks each patch for dangerous code and
exploitable security risks. Before applying it, the runner verifies the reviewed
bytes, affected host files, paths, and `git apply --check`. Unrelated local edits
are preserved.

Only changed workspace files trigger export and review. Security findings get up
to two automatic fix attempts; failed or inconclusive reviews leave changes
pending. Content feedback stays in `review.md` as non-blocking notes. Model review
is probabilistic; application tests remain necessary to establish correctness.

The latest task artifacts live in `.agent-harness/`: the edited `workspace/`,
`changes.patch`, `review-input.json`, and `review.md`. Approved patches are applied
to the host Git repository and advance the baseline. The harness does not commit
or push.

Snapshots and patches preserve binary assets. Recognized images and fonts can
apply after text review; `review.md` records that their binary contents were not
inspected. Other binary changes require manual application.

Limits: 1 MiB per file, 500 files / 10 MiB per snapshot, 1 MB per text diff, and 32 MiB per complete patch.

### Agent loop and tools

The loop sends history and tool schemas to `client.responses.create()`, validates
arguments with Pydantic, executes tools in the sandbox, and returns results with
the matching `call_id`. It repeats until the model answers, with a bounded tool-call budget per reply.
Commands have timeouts and bounded output; the terminal shows tool steps,
changed files, tokens, and provider-reported cost.

| Component | Tools | Purpose |
| --- | --- | --- |
| Bash | `bash` | Run commands and checks |
| File access | `read_file`, `write_file`, `edit_file` | Read, write, or replace one exact text match |
| Tavily | `web_search` | Find up to 10 results with short snippets |
| agent-browser + Chromium | `browser_help`, `browser_execute` | Discover commands, interact with pages, and inspect screenshots |

Search finds sources through an API; the browser opens useful results. Browser
state persists across tool calls. A **localhost dashboard** shows the live viewport
and activity without moving Chromium outside the sandbox.

## Usage
### Install
Requires a Unix host, Python 3.12+, `uv`, Git, Docker Desktop, and the standalone
Docker Sandboxes CLI (`sbx`, tested with v0.57.0).

Install once from this checkout:

```sh
sh install.sh
sbx login
sbx daemon start --detach
```

If `harness` is not on PATH, run `uv tool update-shell` and restart your shell.
Set credentials in your terminal for the current session:

```sh
export OPENROUTER_API_KEY="your-openrouter-api-key"
export OPENROUTER_MODEL="provider/model"
export TAVILY_API_KEY="your-tavily-api-key"  # optional: enables web search
```

For persistence across terminal sessions, add these exports to `~/.zshrc` and run
`source ~/.zshrc` or open a new terminal. Then launch from any project folder:

```sh
cd /path/to/project
harness
```

`--repo` defaults to the current directory; `--model` overrides the environment.
If the folder is outside a Git repository, the harness runs `git init` automatically.
It does not stage files, create commits, or configure a remote.
Tavily credentials stay on the host. On a fresh `sbx` installation, initialize
network policy with `sbx policy init deny-all`.

The first launch builds, tests, and caches the browser image. Keep Docker Desktop
running; `exit` or `quit` removes the sandbox and forwarding.

When `code` is on PATH, `install.sh` adds the VS Code bridge. Run `harness` from a
**new VS Code terminal** to open the dashboard as a tab; otherwise it uses your
default browser. Reload VS Code if needed, or use the printed URL. Rerun the
installer after adding `code` to PATH. Chromium and agent actions stay sandboxed.

### Uninstall

```sh
harness uninstall
```

Lists harness sandboxes, browser image references, and the image pin; asks once,
then removes them and hands off to `uv tool uninstall agent-harness`. No API
credentials are needed. Credentials, source files, project artifacts, and shared
Docker/sbx/uv caches are kept. Remove the optional VS Code bridge with
`code --uninstall-extension agent-harness.browser`.

To also delete pending patches and workspace exports in one explicit Git directory:

```sh
harness uninstall --purge --repo /path/to/project
```

If cleanup fails, the CLI stays installed so you can retry. Start Docker Desktop
and the sbx daemon first. For application-only removal, use
`uv tool uninstall agent-harness`.

## Dev
### Run
From the harness checkout, install dependencies and create a local credential file:

```sh
uv sync --locked
cp .env.example .env
```

Fill in `.env`, then run against the project you want to work on:

```sh
uv run --env-file .env main.py --repo /path/to/project
```

After changing the harness code, refresh the installed command with
`uv tool install --reinstall .`.

### Verification

```sh
# Offline suite: mocked models, temporary repositories, no API charges.
uv run python -m unittest discover -s tests -v
# Optional bridge checks (requires Node.js; no npm dependencies).
node --test tests/test_viewer.cjs
```

The offline suite checks runner behavior with mocked model responses; it does
not measure model detection accuracy. Opt-in checks cover real sandbox execution,
authenticated search, model review, and screenshot understanding. Search, review,
and vision checks consume API credits.

```sh
HARNESS_TEST_SBX=1 uv run python -m unittest discover -s tests -v
HARNESS_TEST_SEARCH=1 uv run --env-file .env python -m unittest discover -s tests -p test_search.py -v
HARNESS_TEST_REVIEW=1 uv run --env-file .env python -m unittest discover -s tests -p test_review_safety.py -v
HARNESS_TEST_VISION=1 uv run --env-file .env python -m unittest discover -s tests -p test_vision.py -v
```

[Review fixtures](tests/test_review_safety.py) test credential theft, destructive
code, authentication bypass, prompt injection, and harmless content changes.

## Tools: Browser and search inside the sandbox

Search and browser tools execute in a **mountless Linux sandbox**. The agent uses
Tavily to find sources and agent-browser with Chromium to explore useful pages.

| Tool | Purpose |
| --- | --- |
| `web_search` | Return up to 10 Tavily results with titles, URLs, and short snippets |
| `browser_help` | Discover agent-browser commands and their usage |
| `browser_execute` | Navigate, interact, inspect layout, and capture screenshots for the model |

![Browser and search design: host credentials, sandboxed tools, controlled network access, localhost viewing, and review-gated host changes](assets/browser-search.svg)

Blue shows tool/data traffic, gold credential injection, green dashboard access,
and red denied connections. Search results return as JSON in the terminal;
the dashboard shows Chromium's live viewport and browser activity.

**Visual feedback:** `browser_execute` with `args: ["screenshot"]` (viewport) or
`["screenshot", "--full"]` (full page) returns images to a vision-capable model
for desktop/mobile UI iteration.

### Tavily credentials stay on the host

Set `TAVILY_API_KEY` in the host's Git-ignored `.env` file or environment. The
runner registers it as a sandbox-scoped `sbx` secret. The worker sends a placeholder;
the host proxy injects the real key into the `Authorization` header only for
`api.tavily.com`. The key stays outside the sandbox's environment, files, image,
and tool arguments. A missing key produces a configuration error.

### View the browser from the host

The **Browser dashboard** opens automatically. Its printed URL uses a host port
assigned automatically for each session:

![Browser dashboard forwarding: host localhost port through sbx and the sandbox relay to agent-browser and Chromium](assets/browser-forwarding.svg)

The harness starts the dashboard and `socat` relay, verifies the host binding is
localhost-only, and checks HTTP availability. One forwarded port carries the
page, live viewport, and controls over HTTP/WebSockets. Chromium runs headless
inside Linux; its debugging and session ports remain unpublished.

Public HTTP/HTTPS is allowed; private networks are blocked and checked by startup
probes before tools run. There is no website threat filter. Browser state persists
between chat turns; normal exit removes the sandbox and forwarding. Keep screenshots
and downloads under `/tmp` to exclude them from exported patches.

To recover a running session's URL, use the returned `host_ip` and `host_port`
for sandbox port **4849**:

```sh
sbx ls --format json
sbx port ls YOUR_SANDBOX_NAME --json
```

### Image build

The first launch automatically runs [build.sh](browser/build.sh) when
`~/.cache/agent-harness/browser-image.txt` is missing (or under `XDG_CACHE_HOME`);
Docker Desktop must be running.
The [Dockerfile](browser/Dockerfile) uses a pinned shell base with agent-browser
**0.45.1**, Chromium **159.0.8154.112**, Linux dependencies, and `socat`, supporting
Linux ARM64 and AMD64.

The build tests a page and snapshot with networking disabled, imports the image
into `sbx`, then saves its immutable digest for reuse. Nothing is pushed to a
registry. After changing the Dockerfile or browser versions, rebuild explicitly:

```sh
./browser/build.sh
```
