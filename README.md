# rlm-ig

Ask questions over data that is far too large for a context window.

rlm-ig loads your data into a Python REPL and lets a language model explore it by writing code. The model never has to read the whole thing: it searches, slices and filters with code, fans the parts that need reading out to cheaper sub-models in parallel, starts sub-agents for pieces that are still too big, and returns an answer you can validate against a schema.

It runs on the coding agent you already have. **Claude Code** and **opencode** work out of the box with no API key, and any Anthropic or OpenAI-compatible API works too.

```bash
pip install rlm-ig
rlm "Was there a fatal error, and on which worker?" -f server.log
```

```python
import rlm_ig as rlm

result = rlm.run("Which customers churned twice?", context=open("events.log").read())
print(result.answer)
```

## Contents

- [Why this exists](#why-this-exists)
- [Install](#install)
- [First five minutes](#first-five-minutes)
- [A real run on public data](#a-real-run-on-public-data)
- [Codebases and piles of JSON](#codebases-and-piles-of-json)
- [How a run works](#how-a-run-works)
- [Backends](#backends)
- [Python API](#python-api)
- [Command line](#command-line)
- [Limits and cost control](#limits-and-cost-control)
- [What to expect](#what-to-expect)
- [System requirements](#system-requirements)
- [Security](#security)
- [Testing](#testing)
- [Known limits](#known-limits)
- [Documentation](#documentation)
- [Contributing and releases](#contributing-and-releases)

## Why this exists

A model given a 2 MB log either cannot fit it or reads it badly. A model given a REPL that holds the log can do what a person would: check its shape, grep, count, read the three places that matter, and hand the bulk classification work to something cheaper.

This approach is known as a recursive language model. rlm-ig is an engine for it built around a few decisions:

- **A real Python process, not a toy interpreter.** The REPL is a native subprocess that starts in about 50 ms, has the whole standard library and whatever packages you have installed, and keeps its state across turns. A runaway cell is interrupted without losing variables; a crashed worker is replaced.
- **Coding agents as first-class backends.** One long-lived Claude Code process (or one opencode server session) per agent, so each turn sends only the new message and reuses the prompt cache. Their own tools are switched off: every computation happens in the REPL, where you can see it.
- **Two kinds of sub-call.** `ask` is one cheap completion for work that only needs reading. `delegate` starts a full sub-agent with its own REPL for work that needs exploring. Both have parallel forms.
- **The engine does the batching.** `ask_map` over 300 short records becomes about 20 calls, not 300, and the answers come back per record.
- **Hard limits that degrade gracefully.** Calls, cost, tokens and wall-clock time are capped per run. When a cap is hit the root agent gets one last turn to submit what it has, and the result is marked `partial` rather than thrown away.
- **Everything is traceable.** Each run writes a JSONL trace you can replay in the terminal or as a self-contained HTML page.

## Install

Requires Python 3.11 or newer on Linux or macOS (Windows through WSL). The core has no third-party dependencies.

**From PyPI** (recommended). Use a virtual environment, or `pipx` / `uv tool` to get the `rlm` command on its own:

```bash
pip install rlm-ig                 # Claude Code, opencode, OpenAI-compatible APIs, Ollama
pip install "rlm-ig[anthropic]"    # adds the Anthropic API backend (official SDK)
pipx install rlm-ig                # or: uv tool install rlm-ig
```

**From GitHub**, for the newest code, or when `pip` says it cannot find `rlm-ig` because the release is not on PyPI yet:

```bash
pip install "git+https://github.com/ishaangupta-yb/rlm-ig"
uv tool install "git+https://github.com/ishaangupta-yb/rlm-ig"                       # the rlm command on its own
pip install "rlm-ig[anthropic] @ git+https://github.com/ishaangupta-yb/rlm-ig"       # with the Anthropic API backend
```

**From a clone**, to read the code, run the tests or change something:

```bash
git clone https://github.com/ishaangupta-yb/rlm-ig.git
cd rlm-ig
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

**Check it worked:** `rlm --version` prints the version, and `rlm demo` runs a full example with no model and no credentials.

### With Docker

The image runs `rlm` itself, so you need nothing but Docker. Anything after the image name is an `rlm` command line, and `/work` is where you mount your data:

```bash
# API backend, data in the current directory, traces kept in a named volume
docker run --rm -e ANTHROPIC_API_KEY -v "$PWD:/work:ro" -v rlm-state:/home/rlm/.local/state \
  ghcr.io/ishaangupta-yb/rlm-ig "Which IPs failed to log in most?" -f OpenSSH_2k.log -m anthropic:claude-haiku-5-5

# stdin needs -i (not -t)
cat server.log | docker run --rm -i -e OPENAI_API_KEY ghcr.io/ishaangupta-yb/rlm-ig "Summarise the outage" -m openai:<model>

# Claude Code, with a token from `claude setup-token`
docker run --rm -e CLAUDE_CODE_OAUTH_TOKEN -v "$PWD:/work:ro" ghcr.io/ishaangupta-yb/rlm-ig:claude "..." -f data.log -m claude-code:haiku

# Ollama on the host
docker run --rm --add-host=host.docker.internal:host-gateway -e OLLAMA_HOST=http://host.docker.internal:11434 \
  -v "$PWD:/work:ro" ghcr.io/ishaangupta-yb/rlm-ig "..." -f data.log -m ollama:<model>

# writing output into the mounted directory: run as your own uid
docker run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp -e ANTHROPIC_API_KEY -v "$PWD:/work" \
  ghcr.io/ishaangupta-yb/rlm-ig "..." -f data.log -o answer.txt
```

These names mean the latest release. Until a release has been published, or to try what is on `main`, add the tag `:edge` (or `:edge-claude` in place of `:claude`).

The default image (about 56 MB compressed) has the Anthropic SDK; the `:claude` variant adds the Claude Code CLI. Both run as an unprivileged user. **Inside this container the model's code can use the same network as `rlm`**, because `rlm` needs it to reach the model; the container only limits which of your files it can see. To keep the model's code off the network, run `rlm` on your machine with `--sandbox docker` instead (see [Security](#security)). Never mount `/var/run/docker.sock` into the container. Details, and how each line was checked: [guide section 10](https://github.com/ishaangupta-yb/rlm-ig/blob/main/GUIDE.md#10-run-everything-in-docker).

You also need at least one model backend:

| Backend | What to do |
| --- | --- |
| Claude Code | Install the `claude` CLI and sign in by running it once |
| opencode | Install the `opencode` CLI and run `opencode auth login` |
| Anthropic API | `pip install "rlm-ig[anthropic]"` and set `ANTHROPIC_API_KEY` |
| OpenAI-compatible | Set `OPENAI_API_KEY` (or `OPENROUTER_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `DEEPSEEK_API_KEY`), or run Ollama locally |

## First five minutes

**1. Check the setup.** `rlm doctor` shows what is installed and which model would be used. Add `--live` to send one tiny request.

```text
$ rlm doctor --live
runtime
  + python         3.13.18
  + sandbox        REPL worker starts and runs code in 51 ms
backends
  + claude-code    2.1.322 (Claude Code)
  + opencode       1.19.5
  - anthropic      SDK 2.8.0, no ANTHROPIC_API_KEY set
configuration
  + default model  claude-code
live check
  + claude-code    answered 'ready' in 2.1s
```

**2. Watch a complete run offline.** `rlm demo` drives the real engine with a scripted stand-in for the model, so it needs no credentials and costs nothing.

```text
$ rlm demo
rlm  scripted:demo  · context: str, 2,432,029 chars
root   ▸ turn 1  0.2s  First a look at the size and shape of the data.
root     └ ran 0.00s, 1,283 chars of output
root   ▸ turn 2  0.2s  Lines are `timestamp service LEVEL message`. Counting failures per service is exact work…
root   ▸ turn 3  0.1s  Now the reasons for the worst service. I fan the lines out to sub-models in parallel…
root     ⇉ ask_map ×2  43,584 chars
root     ⇇ ask_map done in 0.2s
root   ▸ turn 4  0.2s  A sub-agent double-checks the top reason independently, on a sample of the lines.
root     ⇉ delegate  Double-check: which failure reason is most common in these lines?
  1      ◆ sub-agent Double-check: which failure reason is most common… (21,735 chars)
  1      ▸ turn 1  0.2s  I only need to count the reason fields in my slice.
  1      ✔ gateway_timeout
root   ▸ turn 5  0.2s  Both agree, so I can answer.
root     ✔ submitted
✔ ok  1.2s · 8 calls · 21k in / 453 out · $0.0000
{"service": "billing", "failures": 492, "top_reason": "gateway_timeout", "top_reason_count": 334}
```

**3. Run it on your own data.**

```bash
rlm "What changed between v1 and v2 of the pricing rules?" -f contracts/
cat access.log | rlm "Which IPs look like scanners? Top 10 with evidence." --max-usd 0.50
rlm trace            # replay the last run step by step
```

## A real run on public data

This uses a public log file, `OpenSSH_2k.log`. It is 2,000 lines from a real SSH server under attack.

```bash
curl -LO https://raw.githubusercontent.com/logpai/loghub/master/OpenSSH/OpenSSH_2k.log
rlm "Which 5 IP addresses have the most failed password attempts? Give each IP with its count." \
    -f OpenSSH_2k.log -m claude-code:haiku --max-usd 0.50
```

Output from a real run (Claude Code 2.1.325, Claude Haiku):

```text
183.62.140.253: 286
187.141.143.180: 80
103.99.0.122: 46
112.95.230.3: 26
5.188.10.180: 18
✔ ok  5.9s · 3 calls · 11k in (6.8k cached) / 665 out · $0.0013
```

All five counts match `grep "Failed password" OpenSSH_2k.log | grep -o 'from [0-9.]*' | sort | uniq -c | sort -rn`. The model counted with code instead of reading the 2,000 lines. More worked examples, each with its dataset, are in the [guide](https://github.com/ishaangupta-yb/rlm-ig/blob/main/GUIDE.md).

## Codebases and piles of JSON

Point `-f` at a folder, a repository or a `.zip`. The model gets it as a dict of path to text and never sees more than its code prints:

```bash
rlm "List every server action and the file it is in." -f my-nextjs-app
rlm "Which workflows send email outside our domain without an approval step?" -f workflows.zip
```

The language does not matter, because the model searches text with `grep` and its own code. For JSON, `outline` shows the merged structure of thousands of records on one page, so the model can go straight to the fields it needs instead of reading brackets and quotes.

A large repository is not a problem in itself. On the source of Kubernetes 1.31 (7,909 text files, 1.4 million lines of Go, 80 million characters), loading took half a second, and with Claude Sonnet as the root and Haiku as the sub-model:

| Question | Result | Time | Cost |
| --- | --- | --- | --- |
| The 5 folders under `pkg/` with the most Go code | all 5 counts exact | 7 s | $0.03 |
| How the scheduler picks a node for preemption, with call chain and tie-break rules | the five rules and the fallback match the source, in order | 34 s | $0.18 |
| Every admission plugin, with its file and what it enforces | all 29 plugins registered there found, plus one extra entry for a plugin that has only a test file there (the answer says so) | 50 s | $0.17 |

The guide has the [step-by-step version](https://github.com/ishaangupta-yb/rlm-ig/blob/main/GUIDE.md#17-use-case-a-large-codebase): what is loaded, how to ask, follow-up questions and cost.

What else was tried, with DeepSeek Flash:

- One question each on four public repositories: a JavaScript web framework, a Next.js shop, a TypeScript library and a Rust command-line tool. All four answers matched a separate check of the source, for $0.001 to $0.018 each.
- 120 generated workflow exports, 9 million characters of minified, nested JSON that is mostly filler. Five runs of a two-part question were all exactly right, with 17,000 to 94,000 input tokens per run. The raw text would be roughly 2 million.

These are small checks, not a benchmark. Questions that need an understanding of the whole architecture are harder than these.

## How a run works

```text
                 ┌────────────────────────── host process ──────────────────────────┐
  task + data ──▶│  agent loop ◀──── text ────▶ model backend (Claude Code, API…)   │
                 │      │  code                                                      │
                 │      ▼                                                            │
                 │  REPL worker (subprocess)   context, variables, your code         │
                 │      │  ask / ask_map ─────▶ sub-model, one completion each       │
                 │      │  delegate[_map] ────▶ sub-agent: its own loop and REPL     │
                 │      │  tools ─────────────▶ your functions, run in the host      │
                 │      ▼                                                            │
                 │  submit(value) ──▶ schema check ──▶ Result                        │
                 └───────────────────────────────────────────────────────────────────┘
```

Each turn the model replies with a short note and one Python block. The block runs, and what it printed comes back (cut in the middle if long). This is what the model has available:

| In the REPL | What it does |
| --- | --- |
| `context` | Your data: a string of any size, or a dict, list, or any picklable object |
| `peek(x)`, `grep(pattern, where="*.ts")`, `chunk(text, size)` | Look at structure, search text or whole folders, split on natural boundaries |
| `outline(x)`, `leaves(x)`, `dig(x, path)` | See the merged structure of nested JSON, list every value with its path, follow a path |
| `ask(prompt, data, schema=None)` | One sub-model completion. Returns text, or parsed JSON with a schema |
| `ask_map(prompt, items, schema=None)` | The same prompt over many items, in parallel, batched automatically |
| `delegate(task, data, schema=None)` | A sub-agent with its own REPL where `data` is its `context` |
| `delegate_map(task, items)` | One sub-agent per item, in parallel |
| your tools | Plain Python functions you pass in; they run in your process |
| `submit(value)` | Finish with this answer |

These are ordinary synchronous functions, so the model writes plain Python with no `await`. See [docs/concepts.md](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/concepts.md) and [docs/repl-api.md](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/repl-api.md).

## Backends

Models are named `provider:model`. With nothing configured, rlm-ig uses Claude Code if `claude` is on your PATH, then opencode, then the Anthropic API if a key is set and the SDK is installed.

| Model string | Backend | Notes |
| --- | --- | --- |
| `claude-code`, `claude-code:sonnet`, `claude-code:haiku` | Claude Code CLI | Uses your Claude Code login. Without a model name it uses Claude Code's own default |
| `opencode`, `opencode:anthropic/claude-sonnet-5-5` | opencode CLI | Uses your opencode login and any provider it supports |
| `anthropic:claude-opus-5-5` | Anthropic API | Official SDK, streaming, prompt caching |
| `openai:<model>`, `openrouter:<model>`, `gemini:<model>`, `groq:<model>`, `deepseek:<model>`, `ollama:<model>` | OpenAI-compatible | No extra dependency |
| `<name>:<model>` | Your own | Any endpoint or command-line program, defined in `rlm.toml` |

A cheaper model for the fan-out work is usually the best first optimisation:

```python
rlm.run(task, data, model="claude-code:sonnet", sub_model="claude-code:haiku")
```

Details, settings and billing notes for each backend: [docs/backends.md](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/backends.md).

## Python API

```python
import rlm_ig as rlm
```

**Typed answers.** `schema` takes a JSON Schema dict, a type hint, a dataclass, a TypedDict or a Pydantic model. A value that does not fit is sent back to the model with the validation errors.

```python
from dataclasses import dataclass

@dataclass
class Summary:
    average_stars: float
    complaints: list[str]
    verdict: str

result = rlm.run("Summarise these reviews.", reviews, schema=Summary)
result.parsed.average_stars     # a Summary instance
```

**Your own tools.** Plain functions, sync or async. They run in your process, so they can use any library and any credentials; the model sees only the signature and docstring.

```python
def price_of(sku: str) -> float:
    """Current unit price of a SKU in USD."""
    return catalog[sku].price

rlm.run("Total this order.", order_text, tools=[price_of])
```

**MCP servers.** Each MCP tool becomes a function in the REPL named `<server>_<tool>`.

```python
rlm.run(task, mcp={"files": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/srv/data"]}})
```

**Sessions.** Follow-up questions reuse what earlier ones built, because the REPL stays alive. Pass `path=` to keep it between program runs.

```python
with rlm.Session(path="analysis.json") as session:
    session.run("Parse this export into `rows`.", context=export)
    session.run("Which region had the highest revenue?")     # uses rows, no re-parsing
```

**Results.** `run` returns a `Result` and does not raise for things that go wrong during a run.

```python
result.answer        # the submitted value
result.status        # "ok", "partial" (forced wrap-up), or "failed"
result.usage         # calls, input/output/cached tokens, cost
result.trace         # path of the JSONL trace
result.raise_for_status()
```

**Progress.** `on_event=` receives every event as it happens (`model.reply`, `cell`, `call.start`, `agent.end`, …). `arun` is the async form of `run`, and many runs can share one event loop.

Full reference: [docs/python-api.md](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/python-api.md). Runnable scripts: [examples/](https://github.com/ishaangupta-yb/rlm-ig/tree/main/examples).

## Command line

```text
rlm "task" [-f PATH ...] [-m MODEL] [-s SUB_MODEL] [--schema FILE|JSON] [--session NAME]
           [--json] [-o FILE] [--max-usd N] [--max-calls N] [--max-steps N] [--max-depth N]
           [--timeout S] [--parallel N] [--sandbox docker[:IMAGE]] [-q | -v]
rlm doctor [--live] [--sandbox docker[:IMAGE]]      rlm trace [FILE] [--full] [--html OUT]      rlm demo
```

- `-f` takes files or directories and can repeat. `.json`, `.jsonl`, `.csv` and `.tsv` are parsed; a directory or `.zip` becomes a dict of path to text. With no `-f`, piped stdin is the data.
- The answer goes to stdout and progress to stderr, so `rlm … > answer.txt` and pipelines behave.
- Exit code 0 for `ok`, 2 for `partial`, 1 for `failed`.

Project defaults live in `rlm.toml` (see [examples/rlm.toml](https://github.com/ishaangupta-yb/rlm-ig/blob/main/examples/rlm.toml) and [docs/configuration.md](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/configuration.md)).

## Limits and cost control

| Option | Default | Meaning |
| --- | --- | --- |
| `max_usd` | 5.00 | Spend ceiling for the run |
| `max_calls` | 300 | Model calls, all agents combined |
| `max_steps` | 20 | Turns per agent |
| `max_depth` | 2 | Levels of sub-agents below the root |
| `max_tokens` | none | Total input plus output tokens |
| `timeout` | none | Wall-clock seconds |
| `cell_timeout` | 120 | Seconds one cell may compute (waiting on sub-calls is not counted) |

`max_calls` is exact: a call is reserved before it is made. Cost and tokens are only known once a reply arrives, so the calls in flight at that moment (at most `max_parallel`) and the final wrap-up call can take a run past `max_usd` or `max_tokens`. In a live check with a tiny cap of $0.01, a wide `ask_map` ended at $0.02. Queued calls never start once a limit is reached. Cost is whatever the backend reports. Claude Code reports a figure even under a subscription: that is the API-equivalent price, not a charge to you. Backends that report only tokens get an estimate when the model has an entry in the price table, and are otherwise limited by calls and tokens.

## What to expect

Measured in the development sandbox (Linux, 4 vCPUs, Claude Code 2.1.322 serving Claude Haiku 5.5 as both root and sub-model, default settings). Your numbers depend mostly on the model's speed.

| Task | Data | Result | Time | Calls | Cost |
| --- | --- | --- | --- | --- | --- |
| Find one planted line in a log | 488 KB text | exact | 5 to 7 s | 2 to 4 | $0.0005 |
| Same question from the CLI over a file | 3.7 MB text | exact | 4.9 s | 2 to 3 | $0.0008 |
| Classify 300 support tickets into 4 categories (needs reading, not keywords) | 350 KB text | 296 of 300 correct | 23 s | 22 | $0.028 |
| Top expense category per department, one sub-agent each | 519 KB, 6 documents | exact | 18 s | 16 | $0.0065 |
| Order total using two host tools | 1 short order | exact | 4.3 s | 2 | $0.0006 |
| Three chained questions in one session | 5,000-row CSV | consistent | 15 s | 7 | $0.0025 |

Other things worth knowing before you rely on it:

- **A turn through Claude Code takes about 1 to 3 seconds** with Haiku, longer with larger models. The REPL itself is not the bottleneck: a cell that scans 100 MB of text takes well under a second.
- **Batching trades a little per-item attention for a lot of speed.** The 300-ticket run above made 22 calls. With `ask_batch=1` it makes one call per ticket, which took over three minutes and ran into the default 300-call limit, for roughly the same accuracy with this model.
- **Small models occasionally fumble a turn.** In testing Haiku sometimes replied without a code block or with a mangled one. The engine reminds it, salvages what it can, and the run continues; you will see this as an extra turn in the trace. Stronger root models do it less.
- **Upstream stalls happen.** A request that produces nothing but keep-alives for 90 seconds is abandoned and the conversation is rebuilt from its transcript, instead of waiting out the CLI's much longer internal timeout.
- **Answers can still be wrong.** The model decides what to read. Use `-v` or `rlm trace --full` to see exactly what it did, and prefer tasks where code can verify the result.

## System requirements

| | Minimum | Recommended |
| --- | --- | --- |
| OS | Linux, or macOS; Windows through WSL | Linux or macOS |
| Python | 3.11 | 3.12 or 3.13 |
| CPU | 2 cores | 4 or more |
| Memory | 2 GB free | 8 GB or more with Claude Code and parallel fan-out |
| Disk | under 1 MB for the package, plus traces | SSD |
| Network | Whatever your model backend needs | |
| Backend | One of: Claude Code CLI, opencode CLI, an API key, or a local Ollama | Claude Code with a strong root model and a cheap sub-model |

Where the memory goes, measured:

- rlm-ig itself: about 30 MB.
- Each REPL worker: about 20 MB plus the size of its context (a 100 MB context gives a 114 MB worker). The root has one worker and each live sub-agent has one.
- Each Claude Code process: about 200 MB. One exists per live agent and per in-flight `ask`. With the default parallelism of 4 that is roughly 1 to 2 GB at peak; `--parallel` moves it up or down.
- API backends add almost nothing per call, and default to 8 parallel requests.

To try it on the smallest possible setup, use an API backend with `--parallel 2`: a 2 GB machine is enough. To get the most out of it, use Claude Code or an API with a strong root model, a fast cheap sub-model, and `--parallel 8` on a machine with 8 GB or more.

## Security

The REPL worker is an ordinary subprocess running as you. **It is not a security boundary.** Model-written code can read your files and use your network. What rlm-ig does do:

- Credentials are not passed into the worker's environment unless you list them.
- Each worker runs in a throwaway directory, cells have a time limit, and memory can be capped.
- The host only ever parses JSON from a worker. It never unpickles anything a worker produced.
- Claude Code and opencode run with their own tools disabled, in a temporary directory.

For real isolation, run the worker in a container with one flag:

```bash
rlm "..." -f data.log --sandbox docker
```

That starts each worker as `docker run --rm -i --network none --read-only --tmpfs /tmp -w /tmp --cap-drop ALL --security-opt no-new-privileges --memory 1g --pids-limit 256 --user 65534:65534 ghcr.io/ishaangupta-yb/rlm-ig-sandbox:<version>`. The image holds Python 3.12 with numpy, pandas, python-dateutil and regex; `--sandbox docker:IMAGE` picks another, such as `docker:ghcr.io/ishaangupta-yb/rlm-ig-sandbox:edge` when the image for your version is not published yet. The same is `preset = "docker"` under `[sandbox]` in `rlm.toml`, or `RLM_SANDBOX=docker`. For any other wrapper (a jail, a remote shell), set `sandbox.launcher` to a command prefix. The worker's source is shipped over stdin, so nothing needs to be mounted or installed in the image. The preset is covered by tests that run against a real Docker daemon in CI: no network, read-only root with a writable `/tmp`, and a runaway cell whose container is killed and replaced with none left behind.

The model's code then cannot reach the network or your files, while `ask`, `delegate` and your tools still work, because they run on the host. See [docs/security.md](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/security.md), including the note on prompt injection from the data you load.

## Testing

```bash
pip install -e ".[dev]"
pytest                      # about 2 minutes, no network or credentials
pytest -m docker            # the container tests, if Docker is running
ruff check src tests
```

The suite runs the real engine and real REPL workers. Models are replaced by a scripted backend, and each real backend is exercised against a protocol-level fake: a stand-in `claude` CLI that speaks stream-json, local OpenAI and Anthropic API servers, and stdio and HTTP MCP servers. If the `opencode` binary is on your PATH, its tests drive the real binary against the local fake API.

To check a live backend yourself:

```bash
rlm doctor --live                          # one round trip to your default model
python examples/02_long_document.py        # a real question over a generated 4 MB log
RLM_MODEL=claude-code:haiku python examples/05_session.py
```

## Known limits

Stated plainly, so you know what has and has not been proven:

- CI runs the test suite on Linux x86_64 (Python 3.11 to 3.15), Linux arm64, macOS and Windows (3.13). Windows has gaps: a cell past its time limit cannot be interrupted, so its worker is restarted and loses its variables, and there is no memory limit. No live model was tried there, so WSL is still the safer choice.
- Live runs, each on one small task (count and rank entries in a 0.9 MB log, checked against the exact answer): **Claude Code** with Haiku, **opencode** with a hosted model, and the **OpenAI-compatible** backend with DeepSeek Flash and three free OpenRouter models. That shows the connections work, not how good every model is. Some free endpoints were rate limited or down when tried.
- The **Anthropic** backend was run live against OpenRouter's Anthropic-format endpoint, not against Anthropic's own API.
- The **MCP client** was run against two reference servers, `server-everything` (stdio and HTTP) and `server-filesystem` (stdio).
- The Docker sandbox was run on x86_64 and arm64, and the Podman one with Podman 4.3 and 5.4. Rootless Podman can silently ignore the memory and process limits; see [Security](docs/security.md).
- **When the data fits the model's context, a plain call can be the better choice.** On 22 questions from the OOLONG-synth benchmark, each over about 32,000 tokens of text, DeepSeek Flash asked directly got 20 exactly right and rlm-ig got 19, at about 1.7 times the cost. Exact counts over many judged items were the weakest spot. rlm-ig is for data that does not fit, or that code can filter.
- Models that prefer native tool calls (DeepSeek does this now and then) sometimes write one out instead of code. rlm-ig notices, explains and asks again, which costs a turn.
- In the app image, the model's code shares the container's network with `rlm`. Use `--sandbox docker` on the host when it must have no network.
- A sub-agent cannot see its parent's variables. Everything it needs has to be passed in the call.
- Sessions save picklable variables and REPL-defined functions. Open files, locks, generators and the like are skipped and reported. So is any single variable over 50 MB, which includes the data of a very large codebase: pass `-f` again with the follow-up question.
- Hidden files and folders inside a folder you load are left out, `.github` and `.env` among them. Name a hidden folder itself to load it: `-f .github`.

## Documentation

Start with the **[step-by-step guide](https://github.com/ishaangupta-yb/rlm-ig/blob/main/GUIDE.md)**: install, backends, real use cases on public datasets, Docker isolation, cost control and troubleshooting.

The reference is in [docs/](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/README.md):

[Quickstart](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/quickstart.md) · [Concepts](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/concepts.md) · [REPL reference](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/repl-api.md) · [Backends](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/backends.md) · [Configuration](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/configuration.md) · [Python API](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/python-api.md) · [Tools and MCP](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/tools-and-mcp.md) · [Sessions](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/sessions.md) · [Tracing](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/tracing.md) · [Security](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/security.md) · [Troubleshooting](https://github.com/ishaangupta-yb/rlm-ig/blob/main/docs/troubleshooting.md)

## Contributing and releases

Issues and pull requests are welcome at [github.com/ishaangupta-yb/rlm-ig](https://github.com/ishaangupta-yb/rlm-ig). Run `ruff check .` and `pytest` before opening a pull request; CI runs both, with the tests on Python 3.11 to 3.15 and on arm64, macOS and Windows. Releases are published to PyPI from GitHub Actions with Trusted Publishing, so no upload token exists. The process is in [RELEASING.md](https://github.com/ishaangupta-yb/rlm-ig/blob/main/RELEASING.md) and changes are listed in [CHANGELOG.md](https://github.com/ishaangupta-yb/rlm-ig/blob/main/CHANGELOG.md).

## License

MIT. See [LICENSE](https://github.com/ishaangupta-yb/rlm-ig/blob/main/LICENSE).
