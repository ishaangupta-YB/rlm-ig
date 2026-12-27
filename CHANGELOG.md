# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

This will be 0.2.0, the first published version.

### Added

- Recursive agent engine over a persistent native Python REPL, with `ask`,
  `ask_map`, `delegate` and `delegate_map` sub-calls and automatic batching.
- Backends: Claude Code, opencode, Anthropic API, OpenAI-compatible APIs and
  generic commands.
- Per-run limits on calls, cost, tokens and wall-clock time, with partial
  results when a limit is hit.
- Schema-validated answers, tools, MCP client, sessions.
- The `rlm` command with `run`, `doctor`, `trace` and `demo`; JSONL traces
  with terminal and HTML viewers.
- A step-by-step guide with worked examples on public log files and on a large
  codebase.
- Helpers for large or tangled JSON in the REPL: `outline()` prints the merged
  structure of nested data and shows where the text is, `leaves()` lists every
  value with its path, and `dig()` follows a path. `grep()` searches dicts and
  lists as well as text, takes `where="*.ts"` to limit it to matching files or
  keys, and its hits carry `path` and `line`.
- `rlm -f` and `rlm.load` read `.zip` archives, UTF-16 files, files with a byte
  order mark, and JSON Lines stored as `.json`.
- A directory inside a git repository loads the files git considers part of the
  project, so `.gitignore` is respected and source folders named `build` or
  `dist` are kept.
- Docker images on GitHub Container Registry: `ghcr.io/ishaangupta-yb/rlm-ig`
  runs the `rlm` command (with a `-claude` variant that includes Claude Code),
  and `ghcr.io/ishaangupta-yb/rlm-ig-sandbox` is a locked-down Python with
  numpy, pandas, python-dateutil and regex for the REPL worker. Multi-arch,
  with provenance, SBOM and signed attestations.
- A one-flag container sandbox: `--sandbox docker[:IMAGE]` or
  `--sandbox podman[:IMAGE]`, `sandbox.preset` or `RLM_SANDBOX` runs each REPL
  worker with no network, a read-only root, no capabilities and an
  unprivileged user.
- `RLM_SANDBOX_LAUNCHER`, `RLM_SANDBOX_PYTHON` and `RLM_SESSION_DIR`
  environment variables, and `OLLAMA_HOST` support for the `ollama` provider.
- `rlm doctor --sandbox`, and `--sandbox` on `rlm run`.
- Container tests against a real Docker daemon (`pytest -m docker`), run in CI.
- Prices for `claude-opus-5-6` and `claude-sonnet-5-6`, and the long-prompt
  rate of `claude-haiku-5-5`.
- `max_usd` works for custom OpenAI-compatible endpoints that list prices in
  `/models`.
- Rulesets for `main` and release tags, ready to import.

### Changed

- Repeated `ask` calls on Claude Code reuse a process that is already started.
- The system prompt tells the model to label many items in one careful pass
  instead of repeating passes in other words.
- When a class given as `schema` cannot be built from the answer, the model
  gets the error and up to two chances to correct it.
- A plain-text answer that never went through `submit` is marked in
  `result.note`, and a model that has not yet run any code is told once more to
  look at the data before its text is accepted.
- Files over 50 MB in a directory are skipped with a warning that names them.
  The limit was 5 MB, without a warning.

### Fixed

Limits and cost:

- `ask_map` with many queued items could run far past `max_usd`, `max_tokens`
  or `timeout`. Calls waiting for a slot now check the limits before they start.
- Refused and cut-off replies count towards the cost.
- `nan`, infinite and wrongly typed limits are rejected.

Backends:

- OpenAI-compatible: truncated replies, errors inside a 200 response, malformed
  bodies and `Retry-After` dates are handled, and `timeout` covers the whole
  request instead of each read.
- OpenAI-compatible: a rate-limited or overloaded endpoint is retried for up to
  two minutes (`rate_limit_wait`), because most limits are counted per minute.
  Blank replies are retried too.
- Missing Anthropic credentials give a one-line message, not a traceback.
- Generic commands: a Python program exchanges UTF-8 whatever the locale is.
- A hung request no longer keeps the process alive after a timeout.

Schemas and answers:

- Schemas with definitions nested inside containers work, such as
  `list[Model]` where the model has models of its own.
- A reply with thousands of brackets that are never closed no longer freezes the
  run while it is searched for JSON (25 seconds on Python 3.13, minutes on 3.14).
- A schema that is itself invalid is rejected before any model call.
- When a reply holds several JSON values, the last one that fits the schema is
  used, and `<think>` blocks are ignored.
- `result.parsed` builds nested dataclasses: fields typed `list[X]`,
  `tuple[X, ...]`, `dict[str, X]` or `X | None` hold `X` instances.
- Replies with stray tool-call markup (such as `</parameter>`) or an unclosed code
  block followed by prose are repaired before running, instead of failing with a
  SyntaxError and costing a turn. Repairs are reported as a `note` in the trace.
- A native tool call written out as text is never taken for the answer. The
  model is told how to do the same step in Python.
- `object` in a type used as `schema` means any value, like `Any`.

Command line:

- `result.note` is printed to stderr, also with `-q`.
- The model, schema and output folder are checked before stdin is read or a
  model is called.
- An answer with characters the terminal cannot show is escaped instead of
  ending in a traceback, and piped data is always read as UTF-8.
- `rlm doctor` checks the configured sandbox (and honours `--config`) instead
  of a default one, shows the launcher, and exits non-zero when it fails.
- After Ctrl-C or SIGTERM, `rlm` exits at once instead of waiting for an
  HTTP request that is still in flight. `docker stop` no longer has to kill it.
- An operating system error, such as an unwritable session directory, is
  reported as `rlm: ...` instead of a traceback.
- Auto-detection no longer picks the Anthropic backend when the Anthropic SDK
  is not installed, and the error says what to install.

Sandbox and sessions:

- When the REPL worker fails to start, the error shows the launcher's real
  stderr, plus a hint for a missing image, a stopped Docker daemon, or an image
  without `python3`.
- A `launcher` written as a string keeps quoted arguments together.
- Host calls no longer reset a cell's time limit: a loop of quick calls is
  stopped like any other runaway cell.
- A run that is cancelled or times out during a call leaves its sandbox and
  session usable, and a session cancelled this way is still saved. This holds
  in a container and on Windows too, where a cell cannot be interrupted.
- A worker that dies is always reported to the model. After a crash in a
  restored session, the saved variables come back instead of an empty namespace
  overwriting the file.
- Sessions keep dataclasses, functions with the imports they need, and `grep`
  hits. What cannot be saved or restored is reported and stays in the file.
- A failed session save no longer loses the answer: the reason is in
  `result.note` and `session.save_error`. Two sessions on one file no longer
  overwrite each other, on Windows too.
- Ctrl-C in synchronous use stops the task.
- A container that is too busy to notice its sandbox closing is removed.
- `ask_map` and `delegate_map` raise `TypeError` for a string or dict passed as
  the list of items, instead of looping over its characters or keys.
- A memory limit that cannot be applied (macOS, Windows) is reported instead of
  silently ignored. On Windows, processes started by a killed worker are
  stopped with it.

Tools, MCP and traces:

- MCP: replies over the size limit, dropped servers, expired HTTP sessions,
  endless event streams, repeated cursors and clashing tool names are handled.
- Half surrogate pairs, infinite numbers and malformed files no longer break
  traces or `rlm trace`.
