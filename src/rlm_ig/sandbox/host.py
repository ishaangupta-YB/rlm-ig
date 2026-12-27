"""Host side of the REPL sandbox: start a worker, run cells, serve its calls."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import math
import os
import pickle
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import ConfigError, SandboxError

WORKER_SOURCE = (Path(__file__).with_name("worker.py")).read_bytes()

# The worker receives its own source as the first bytes on stdin. Nothing has
# to exist on the worker's filesystem, which is what lets a launcher prefix
# (container, remote shell, jail) wrap it without any mounts.
# The read is unbuffered and exact on purpose: a buffered reader would pull the
# first protocol frames into its own buffer, where the worker never looks.
BOOTSTRAP = (
    "import os,sys\n"
    "n=int(sys.argv[1]);b=b''\n"
    "while len(b)<n:\n"
    " c=os.read(0,n-len(b))\n"
    " if not c:break\n"
    " b+=c\n"
    "exec(compile(b,'<rlm-worker>','exec'))"
)

# Environment the worker inherits by default. Credentials are intentionally
# absent: model-written code has no business reading the host's API keys.
PASSTHROUGH_ENV = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM",
    "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "COMSPEC", "PATHEXT", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONPATH", "PYTHONHOME",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
)  # fmt: skip

CallHandler = Callable[[str, dict], Awaitable[dict]]

#: seconds a cell gets to stop after it was interrupted, before the worker is killed
GRACE = 5.0
#: a worker that takes longer than this over a snapshot or a restore is stuck
REQUEST_TIMEOUT = 600.0
_WINDOWS = os.name == "nt"
_NOTHING = object()  # no message arrived in time

# `sandbox.preset = "docker[:IMAGE]"` (or podman) expands to the container
# runtime followed by these flags and the image. No network, a read-only root
# with a writable /tmp as the working directory, no capabilities, no privilege
# escalation, bounded memory and processes, and an unprivileged user.
CONTAINER_RUNTIMES = ("docker", "podman")
CONTAINER_FLAGS = (
    "run", "--rm", "-i",
    "--network", "none",
    "--read-only", "--tmpfs", "/tmp", "-w", "/tmp",
    "--cap-drop", "ALL",
    "--security-opt", "no-new-privileges",
    "--memory", "1g", "--pids-limit", "256",
    "--user", "65534:65534",
)  # fmt: skip
SANDBOX_IMAGE_REPO = "ghcr.io/ishaangupta-yb/rlm-ig-sandbox"
#: the plain interpreter image, for `docker:python:3.12-slim`
PLAIN_IMAGE = "python:3.12-slim"


# Lines a launcher prints after every error, which say nothing about the cause.
# Docker ends each failed `docker run` with the first one.
_BOILERPLATE = re.compile(r"^(Run '.*--help' for more information\.?|See '.*--help'\.?|Usage:.*)$")
_IMAGE_NOT_FOUND = re.compile(r"unable to find image '([^']+)'", re.IGNORECASE)
_NO_EXECUTABLE = re.compile(r"executable file .*not found")
_DAEMON_DOWN = (
    "cannot connect to the docker daemon",
    "failed to connect to the docker api",
    "is the docker daemon running",
)
_IMAGE_MISSING = (
    "pull access denied",
    "manifest unknown",
    "failed to resolve reference",
    "requested access to the resource is denied",
)


def _stderr_summary(tail: str, *, keep: int = 3, width: int = 300) -> str:
    """The last few meaningful lines of a worker's or launcher's stderr, on one line."""
    lines = [line.strip() for line in tail.splitlines()]
    lines = [line for line in lines if line and not _BOILERPLATE.match(line)]
    kept = lines[-keep:] if keep > 0 else []
    return " | ".join(line if len(line) <= width else line[: width - 1] + "…" for line in kept)


def _startup_hint(tail: str, runtime: str = "docker", image: str = "") -> str:
    """Advice for the common reasons a container launcher fails at once, or ``""``.

    ``runtime`` and ``image`` are what was started, as far as that is known.
    """
    text = tail.lower()
    # Before the image rules: this message also says "not found".
    if _NO_EXECUTABLE.search(text):
        return (
            "the image has no python3 on its PATH; use an image with Python 3, or set sandbox.python to its interpreter"
        )
    if any(marker in text for marker in _DAEMON_DOWN):
        return "Docker is not running; start Docker Desktop or the docker service, then check that `docker info` works"
    if "cannot connect to podman" in text:
        return "Podman is not running; run `podman machine start`, then check that `podman info` works"
    if "did not resolve to an alias" in text:
        full = "docker.io/" + ("" if "/" in image else "library/") + (image or "NAME")
        return f"Podman does not know which registry a short image name belongs to; use the full name, such as {full}"
    found = _IMAGE_NOT_FOUND.search(tail)
    if found or any(marker in text for marker in _IMAGE_MISSING):
        image = found.group(1) if found else image
        pull = f"`{runtime} pull {image or 'IMAGE'}`"
        return (
            f"{image or 'the image'} is not available locally or in its registry; pull it with {pull}, "
            f"or choose another image with --sandbox {runtime}:IMAGE"
        )
    return ""


def sandbox_image() -> str:
    """The default preset image: the sandbox image built from this release."""
    from .. import __version__

    return f"{SANDBOX_IMAGE_REPO}:{__version__}"


def expand_preset(preset: str) -> list[str]:
    """``"docker"`` or ``"docker:IMAGE"`` (or podman) -> the launcher command prefix."""
    runtime, _, image = str(preset).strip().partition(":")
    if runtime not in CONTAINER_RUNTIMES:
        raise ConfigError(
            f"unknown sandbox preset {preset!r}; use one of {', '.join(CONTAINER_RUNTIMES)}, optionally with :IMAGE"
        )
    return [runtime, *CONTAINER_FLAGS, image.strip() or sandbox_image()]


@dataclass
class SandboxOptions:
    """How REPL workers are launched and limited."""

    python: str | None = None
    launcher: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    pass_env: list[str] = field(default_factory=list)
    inherit_env: bool = False
    memory_mb: int | None = None
    cell_timeout: float = 120.0
    capture_limit: int = 200_000
    workdir: str | None = None
    #: ``"docker"``, ``"docker:IMAGE"``, ``"podman"`` or ``"podman:IMAGE"``; an explicit ``launcher`` wins
    preset: str | None = None

    def __post_init__(self) -> None:
        if self.preset is not None and not isinstance(self.preset, str):
            raise ConfigError(f"sandbox preset must be a string, got {self.preset!r}")
        if self.preset:
            expand_preset(self.preset)

    def prefix(self) -> list[str]:
        """The command the worker is wrapped in: the launcher, else the preset's, else nothing."""
        if self.launcher:
            return list(self.launcher)
        return expand_preset(self.preset) if self.preset else []

    def command(self, source_len: int, *, container: str | None = None) -> list[str]:
        """The full command. ``container`` names the container a preset starts."""
        prefix = self.prefix()
        if container:
            prefix[2:2] = ["--name", container]
        python = self.python or ("python3" if prefix else sys.executable)
        # Our environment does not reach into a container, so ask for UTF-8 on the command line too.
        utf8 = ["-X", "utf8"] if prefix and self.environment()["PYTHONUTF8"] == "1" else []
        return [*prefix, python, "-u", *utf8, "-c", BOOTSTRAP, str(source_len)]

    def runtime_and_image(self) -> tuple[str, str]:
        """``("podman", "img")`` as far as it can be told, for messages."""
        prefix = self.prefix()
        runtime = Path(prefix[0]).stem if prefix else ""
        if runtime not in CONTAINER_RUNTIMES:
            return "docker", ""
        return runtime, "" if self.launcher else prefix[-1]

    def environment(self) -> dict[str, str]:
        if self.inherit_env:
            env = dict(os.environ)
        else:
            env = {k: os.environ[k] for k in (*PASSTHROUGH_ENV, *self.pass_env) if k in os.environ}
        env.update(self.env)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        env.setdefault("PYTHONUTF8", "1")  # so that open(path) reads UTF-8 whatever the locale
        return env


@dataclass
class CellResult:
    stdout: str = ""
    error: str | None = None
    submitted: bool = False
    value: Any = None
    seconds: float = 0.0
    interrupted: bool = False
    restarted: bool = False

    @property
    def text(self) -> str:
        """What the model should see: output followed by any error."""
        parts = [self.stdout.rstrip()] if self.stdout.strip() else []
        if self.error:
            parts.append(self.error)
        return "\n".join(parts)


def encode(value: Any) -> dict:
    """Package a host value for the worker: JSON when lossless, else a pickle."""
    if _is_plain(value):
        return {"j": value}
    try:
        return {"p": base64.b64encode(pickle.dumps(value, protocol=4)).decode("ascii")}
    except Exception as exc:
        raise SandboxError(f"value of type {type(value).__name__} cannot be sent to the sandbox: {exc}") from exc


def _is_plain(value: Any, depth: int = 0) -> bool:
    """True when JSON carries ``value`` without loss."""
    if value is None or isinstance(value, (bool, str)):
        return True
    if isinstance(value, int):
        return value.bit_length() < 14_000  # Python refuses to print or parse more than 4,300 digits
    if isinstance(value, float):
        return math.isfinite(value)
    if depth > 60:
        return False
    if isinstance(value, dict):
        return all(isinstance(k, str) and _is_plain(v, depth + 1) for k, v in value.items())
    if isinstance(value, list):
        return all(_is_plain(v, depth + 1) for v in value)
    return False


class Sandbox:
    """One worker process holding one persistent Python namespace."""

    def __init__(self, options: SandboxOptions | None = None, *, name: str = "sandbox"):
        self.options = options or SandboxOptions()
        self.name = name
        self.summary = ""
        self.context_size = 0
        self.python_version = ""
        self.helpers: list[str] = []
        self.problems: list[str] = []
        self._proc: asyncio.subprocess.Process | None = None
        self._init: dict | None = None
        self._write_lock = asyncio.Lock()
        self._busy = asyncio.Lock()
        self._ids = 0
        self._stderr_tail = b""
        self._stderr_task: asyncio.Task | None = None
        self._cwd: str | None = None
        self._own_cwd = False
        self._container: str | None = None
        #: called when a worker is replaced; returns a snapshot to start the new one from
        self.on_restart: Callable[[], dict | None] | None = None
        self._used = False  # the worker holds something that would be lost with it
        self._lost = ""
        self._ended = ""  # why there is no process, when that is known
        self._recovered: dict | None = None
        self._had_context = False  # `context` came from a restored snapshot, not from the caller
        self._reader: asyncio.Task | None = None
        self._calls: set[asyncio.Task] = set()
        self._unanswered: set[int] = set()  # calls the worker still waits on
        self._unfinished: int | None = None  # the cell that was running when `run` was cancelled

    # ------------------------------------------------------------------ life

    async def start(
        self,
        context: Any = None,
        *,
        tools: list[dict] | None = None,
        helpers: list[str] | None = None,
    ) -> str:
        """Launch the worker and load ``context``. Returns a summary of it."""
        self._init = {
            "op": "init",
            "context": encode(context),
            "tools": tools or [],
            "helpers": helpers or [],
            "config": {"capture_limit": self.options.capture_limit, "memory_mb": self.options.memory_mb},
        }
        self._used = False
        await self._spawn()
        return self.summary

    async def _spawn(self) -> None:
        opts = self.options
        if self._cwd is None:
            if opts.workdir:
                Path(opts.workdir).mkdir(parents=True, exist_ok=True)
                self._cwd = opts.workdir
            else:
                self._cwd = tempfile.mkdtemp(prefix="rlm-")
                self._own_cwd = True
        else:
            Path(self._cwd).mkdir(parents=True, exist_ok=True)  # a cell may have deleted it
        self._container = f"rlm-{secrets.token_hex(6)}" if opts.preset and not opts.launcher else None
        cmd = opts.command(len(WORKER_SOURCE), container=self._container)
        self._unanswered.clear()
        self._unfinished = None
        self._ended = ""
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._cwd,
                env=opts.environment(),
                start_new_session=(os.name == "posix"),
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise SandboxError(f"could not start the sandbox ({cmd[0]!r}): {exc}") from exc
        self._stderr_tail = b""
        self._stderr_task = asyncio.ensure_future(self._drain_stderr(self._proc))
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(WORKER_SOURCE)
            await self._send(self._init or {"op": "init"})
        except (SandboxError, BrokenPipeError, ConnectionResetError):
            # The launcher exited before reading its input (no daemon, no image,
            # a bad flag). That is a failed start, and its stderr says why.
            ready = None
        else:
            ready = await self._recv()
        if ready is None or ready.get("op") != "ready":
            detail = await self._death_note()
            tail = self._stderr_tail.decode("utf-8", "replace")
            hint = _startup_hint(tail, *self.options.runtime_and_image()) if self.options.prefix() else ""
            hint_part = f". Hint: {hint}" if hint else ""
            raise SandboxError(f"sandbox failed to start: {detail}{hint_part}")
        self.summary = ready.get("summary", "")
        self.context_size = int(ready.get("size") or 0)
        self.python_version = ready.get("python", "")
        self.helpers = list(ready.get("helpers") or [])
        self.problems = list(ready.get("problems") or [])

    async def close(self) -> None:
        if self._container and self.alive:
            # Hang up first: the worker exits by itself and its container goes with it.
            proc = self._proc
            with contextlib.suppress(Exception):
                proc.stdin.close()  # type: ignore[union-attr]
                await asyncio.wait_for(proc.wait(), 3)  # type: ignore[union-attr]
        try:
            await self._terminate()
        finally:
            if self._own_cwd and self._cwd:
                shutil.rmtree(self._cwd, ignore_errors=True)
                self._cwd = None

    @property
    def alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    # ------------------------------------------------------------------ cells

    async def run(self, code: str, on_call: CallHandler | None = None) -> CellResult:
        """Execute one cell, serving any calls the code makes back to the host."""
        async with self._busy:
            await self._settle()
            if not self.alive:
                if self._used:
                    return await self._crashed(await self._death_note(), ran=False)
                await self._spawn()
            self._used = True
            self._ids += 1
            cell_id = self._ids
            started = time.monotonic()
            try:
                await self._send({"op": "exec", "id": cell_id, "code": code})
            except SandboxError:
                return await self._crashed(await self._death_note(), ran=False)
            try:
                result = await self._drive(cell_id, on_call, started)
            except BaseException:
                # Cancelled, most likely. Stop the cell too, or it would go on
                # computing, or wait for ever on a call nobody serves any more.
                # A cell that cannot be interrupted but is waiting on a call ends
                # by itself once that call is refused, see `_settle`.
                self._unfinished = cell_id
                if self.alive and not self._interrupt() and not self._unanswered:
                    self._kill(self._proc)  # type: ignore[arg-type]
                raise
            finally:
                await self._cancel_calls()
            await self._refuse_calls(
                "the cell ended before this call finished; wait for calls in the cell they start in"
            )
            return result

    async def _drive(self, cell_id: int, on_call: CallHandler | None, started: float) -> CellResult:
        """Follow a running cell to its end."""
        limit = self.options.cell_timeout
        active = 0  # calls being served; the cell's clock stands still meanwhile
        computed = 0.0
        mark = started
        interrupted_at: float | None = None

        def tick() -> None:
            nonlocal computed, mark
            now = time.monotonic()
            if active == 0:
                computed += now - mark
            mark = now

        async def serve(msg: dict) -> None:
            nonlocal active
            try:
                if on_call is None:
                    reply = {"ok": False, "etype": "SubcallError", "error": "no host is serving calls"}
                else:
                    try:
                        reply = await on_call(msg.get("kind", ""), msg)
                    except Exception as exc:  # the handler is expected to catch its own errors
                        reply = {"ok": False, "etype": type(exc).__name__, "error": str(exc)}
                with contextlib.suppress(Exception):
                    await self._reply(msg.get("id"), reply)
            finally:
                tick()
                active -= 1

        while True:
            msg = await self._next(0.25)
            tick()
            op = msg.get("op") if isinstance(msg, dict) else None
            if op == "done" and msg.get("id") == cell_id:
                return CellResult(
                    stdout=msg.get("stdout") or "",
                    error=msg.get("error"),
                    submitted=bool(msg.get("submitted")),
                    value=msg.get("value"),
                    seconds=time.monotonic() - started,
                    interrupted=bool(msg.get("interrupted")),
                )
            if op == "fault" and msg.get("id") == cell_id:
                return CellResult(error=f"sandbox fault: {msg.get('error')}", seconds=time.monotonic() - started)
            if msg is None:
                return await self._crashed(await self._death_note())
            # Checked on every message, not only on silence: a loop of quick
            # calls is never silent.
            if interrupted_at is not None:
                if time.monotonic() - interrupted_at > GRACE:
                    return await self._crashed("the cell ignored its time limit and the worker was killed")
            elif computed >= limit:
                interrupted_at = time.monotonic()
                if not self._interrupt():
                    return await self._crashed(f"the cell ran past {limit:g}s and the worker was killed")
            if op == "call":
                self._unanswered.add(msg.get("id"))
                active += 1
                task = asyncio.ensure_future(serve(msg))
                self._calls.add(task)
                task.add_done_callback(self._calls.discard)

    async def _cancel_calls(self) -> None:
        calls = list(self._calls)
        for task in calls:
            task.cancel()
        if calls:
            await asyncio.gather(*calls, return_exceptions=True)

    async def _reply(self, call_id: Any, reply: dict) -> None:
        self._unanswered.discard(call_id)
        await self._send(dict(reply, op="reply", id=call_id))

    async def _refuse_calls(self, why: str) -> None:
        """Answer every open call with an error, so no thread in the worker waits for ever."""
        for call_id in list(self._unanswered):
            with contextlib.suppress(SandboxError):
                await self._reply(call_id, {"ok": False, "etype": "SubcallError", "error": why})
        self._unanswered.clear()

    async def _settle(self) -> None:
        """See off a cell whose `run` was cancelled, before the worker is used again."""
        if self._unfinished is None:
            return
        deadline = time.monotonic() + GRACE
        while self.alive and (left := deadline - time.monotonic()) > 0:
            await self._refuse_calls("the run was cancelled")
            msg = await self._next(left)
            if msg is None or msg is _NOTHING:
                break
            if msg.get("op") == "call":
                self._unanswered.add(msg.get("id"))
            elif msg.get("op") in ("done", "fault") and msg.get("id") == self._unfinished:
                self._unfinished = None
                return
        await self._terminate()
        self._unfinished = None
        self._ended = "a cancelled cell did not stop"

    async def _crashed(self, why: str, *, ran: bool = True) -> CellResult:
        """Replace a dead or stuck worker and report the loss to the model."""
        await self._cancel_calls()
        try:
            await self._restart()
            note = f"The REPL process stopped ({why}). It was restarted: {self._aftermath()}"
        except SandboxError as exc:
            note = f"The REPL process stopped ({why}) and could not be restarted: {exc}"
        if not ran:
            note += " This cell was not run."
        return CellResult(error=note, restarted=True)

    async def _restart(self) -> None:
        """A fresh worker, holding whatever ``on_restart`` can give back."""
        self._recovered = None
        await self._terminate()
        await self._spawn()
        state = self.on_restart() if self.on_restart else None
        if state and await self._exchange({"op": "restore", "state": state}, "restored") is not None:
            self._recovered = state

    def _aftermath(self) -> str:
        if self._recovered is None:
            if self._had_context and (self._init or {}).get("context") == {"j": None}:
                return "every variable is gone, `context` included."
            return "`context` is back, but every other variable is gone."
        return "`context` and the variables saved with the session are back; anything newer is gone."

    # --------------------------------------------------------------- requests

    async def _exchange(self, msg: dict, expect: str) -> dict | None:
        """Send one request and wait for its answer. None means the worker died."""
        self._ids += 1
        request_id = self._ids
        deadline = time.monotonic() + REQUEST_TIMEOUT
        try:
            await self._send(dict(msg, id=request_id))
        except SandboxError:
            return None
        while True:
            reply = await self._next(max(0.0, deadline - time.monotonic()))
            if reply is None:
                return None
            if reply is _NOTHING:
                await self._terminate()
                raise SandboxError(f"the sandbox did not answer within {REQUEST_TIMEOUT:g}s and was stopped")
            if reply.get("op") == "call":  # from a thread that outlived its cell
                self._unanswered.add(reply.get("id"))
                await self._refuse_calls("no cell is running")
            elif reply.get("id") == request_id:
                if reply.get("op") == "fault":
                    raise SandboxError(f"sandbox fault: {reply.get('error')}")
                if reply.get("op") == expect:
                    return reply

    async def _request(self, msg: dict, expect: str, *, replace: bool = True) -> dict:
        """Ask the worker something, replacing it first if it has died.

        With ``replace=False`` a dead worker is an error: an answer from a new,
        empty one would be wrong.
        """
        async with self._busy:
            await self._settle()
            for attempt in range(2):
                reply = await self._exchange(msg, expect) if self.alive else None
                if reply is not None:
                    self._used = True
                    return reply
                why = await self._death_note()
                if attempt or not replace:
                    break
                await self._restart()
                if self._used:
                    self._lost = f"The REPL process stopped ({why}). It was restarted: {self._aftermath()}"
            raise SandboxError(f"sandbox died: {why}")

    async def check(self) -> str:
        """Make sure the worker is alive. Returns what was lost if it had to be replaced."""
        self._lost = ""
        await self._request({"op": "ping"}, "pong")
        return self._lost

    async def set_context(self, context: Any) -> str:
        blob = encode(context)
        if self._init is not None:
            self._init["context"] = blob
        reply = await self._request({"op": "set_context", "context": blob}, "context")
        self.summary = reply.get("summary", "")
        self.context_size = int(reply.get("size") or 0)
        return self.summary

    async def describe(self) -> str:
        """Refresh the summary from whatever ``context`` currently holds."""
        reply = await self._request({"op": "describe"}, "context")
        self.summary = reply.get("summary", "")
        self.context_size = int(reply.get("size") or 0)
        return self.summary

    async def inventory(self) -> list[dict]:
        return (await self._request({"op": "inventory"}, "inventory")).get("rows") or []

    async def snapshot(self, max_bytes: int = 50_000_000) -> dict:
        return (await self._request({"op": "snapshot", "max_bytes": max_bytes}, "snapshot", replace=False)).get(
            "state"
        ) or {}

    async def restore(self, state: dict) -> dict:
        self._had_context = "context" in (state.get("vars") or {})
        return (await self._request({"op": "restore", "state": state}, "restored")).get("failed") or {}

    # ------------------------------------------------------------------- wire

    async def _send(self, msg: dict) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise SandboxError("sandbox is not running")
        data = json.dumps(msg, ensure_ascii=False).encode("utf-8", "surrogatepass")
        async with self._write_lock:
            try:
                proc.stdin.write(b"%d\n" % len(data))
                proc.stdin.write(data)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise SandboxError("sandbox pipe closed") from exc

    async def _recv(self) -> dict | None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return None
        try:
            header = await proc.stdout.readline()
            if not header:
                return None
            data = await proc.stdout.readexactly(int(header))
        except (asyncio.IncompleteReadError, ValueError, ConnectionResetError):
            return None
        return json.loads(data.decode("utf-8", "surrogatepass"))

    async def _next(self, timeout: float) -> Any:
        """The next message, None at the end of the stream, or ``_NOTHING`` after ``timeout``.

        The read outlives a timeout or a cancelled caller. Cancelling it could
        drop half a message, and the stream would never make sense again.
        """
        if self._reader is None:
            self._reader = asyncio.ensure_future(self._recv())
        done, _ = await asyncio.wait({self._reader}, timeout=timeout)
        if not done:
            return _NOTHING
        reader, self._reader = self._reader, None
        return reader.result()

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        with contextlib.suppress(Exception):
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    return
                self._stderr_tail = (self._stderr_tail + chunk)[-4000:]

    async def _death_note(self) -> str:
        proc = self._proc
        if proc is None:
            return self._ended or "it was not running"
        if proc.returncode is None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 2)
        code = proc.returncode
        if self._stderr_task is not None:
            # Let the drain reach end of file, but never wait long for it.
            # asyncio.wait, unlike wait_for, does not cancel the task on timeout.
            await asyncio.wait({self._stderr_task}, timeout=1.0)
        summary = _stderr_summary(self._stderr_tail.decode("utf-8", "replace"))
        suffix = f"; {summary}" if summary else ""
        if code is not None and code < 0:
            with contextlib.suppress(ValueError):
                return f"killed by {signal.Signals(-code).name}{suffix}"
        return f"exit code {code}{suffix}"

    def _interrupt(self) -> bool:
        """Ask the running cell to stop. False means it cannot be interrupted."""
        proc = self._proc
        if proc is None or os.name != "posix" or self.options.prefix():
            return False
        try:
            proc.send_signal(signal.SIGINT)
            return True
        except (ProcessLookupError, OSError):
            return False

    def _kill(self, proc: asyncio.subprocess.Process) -> None:
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
                return
        if _WINDOWS:
            # There are no process groups to signal. Killing only the worker
            # would leave the programs its cells started running.
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=10)
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()

    async def _terminate(self) -> None:
        """Stop the worker, whatever state it is in, and let go of everything tied to it."""
        proc, self._proc = self._proc, None
        container, self._container = self._container, None
        stderr, self._stderr_task = self._stderr_task, None
        reader, self._reader = self._reader, None
        for task in (reader, stderr):
            if task is not None:
                task.cancel()
        if proc is not None:
            if proc.returncode is None:
                self._kill(proc)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)
            with contextlib.suppress(Exception):
                proc._transport.close()  # type: ignore[attr-defined]
            if container and (proc.returncode is None or proc.returncode < 0):
                await self._remove_container(container)
        await asyncio.gather(*(t for t in (reader, stderr) if t is not None), return_exceptions=True)

    async def _remove_container(self, name: str) -> None:
        """Killing ``docker run`` leaves its container alone, and a busy worker may not notice the hang-up."""
        with contextlib.suppress(Exception):
            proc = await asyncio.create_subprocess_exec(
                self.options.prefix()[0], "rm", "-f", name,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                env=self.options.environment(),
            )  # fmt: skip
            await asyncio.wait_for(proc.wait(), 15)
