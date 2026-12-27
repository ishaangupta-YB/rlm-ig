"""Sessions: several tasks sharing one live REPL.

Within a session the root agent's sandbox is never torn down, so whatever one
task built (parsed data, indexes, helper functions) is simply still there for
the next. Each task starts a fresh model conversation, seeded with a short
record of the earlier tasks and an inventory of the variables that exist, so
the prompt stays small no matter how long the session runs.

Give the session a ``path`` and the namespace is also written to disk after
every task and restored the next time the same path is opened.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import tempfile
from collections.abc import AsyncIterator, Callable, Iterable
from pathlib import Path
from typing import Any

from .api import Engine, EventHandler, Result, _answer_text, build_config
from .config import Config
from .errors import RlmError
from .sandbox import Sandbox, SandboxOptions
from .text import clip_middle, first_line

STATE_VERSION = 1
HISTORY_SHOWN = 8


class Session:
    """A sequence of related runs over one persistent REPL.

    Use it as a context manager, sync or async::

        with rlm.Session(model="claude-code") as session:
            session.run("Parse this export and index it by customer.", context=export)
            answer = session.run("Which customers have more than three open tickets?")
    """

    def __init__(
        self,
        *,
        config: Config | None = None,
        tools: Iterable[Any] | None = None,
        path: str | os.PathLike | None = None,
        max_snapshot_bytes: int = 50_000_000,
        **options: Any,
    ):
        self.config = build_config(config, options)
        self.path = Path(path).expanduser() if path else None
        self.max_snapshot_bytes = max_snapshot_bytes
        #: completed tasks, oldest first: ``{"task": ..., "answer": ..., "status": ...}``
        self.history: list[dict[str, Any]] = []
        #: variables that could not be saved or restored, with the reason
        self.skipped: dict[str, str] = {}
        #: why the last task could not be saved to ``path``, or None
        self.save_error: str | None = None
        self._tools = list(tools or ())
        self._engine: Engine | None = None
        self._sandbox: Sandbox | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._opening: asyncio.Lock | None = None
        #: parts of the file this worker could not load, kept so that saving does not drop them
        self._unrestored: dict[str, dict[str, Any]] = {}
        self._unrestored_imports: list[list] = []
        self._unrestored_why: dict[str, str] = {}
        self._stamp: tuple | None = None  # identifies the file as last read or written here
        self._context_is_newer = False  # than the one in the file

    # ------------------------------------------------------------ lifecycle

    async def _ensure(self) -> Sandbox:
        if self._opening is None:
            self._opening = asyncio.Lock()
        async with self._opening:  # two callers at once must not start two workers
            if self._engine is None:
                self._engine = Engine(self.config, self._tools)
            if self._sandbox is None:
                if self.path:  # find out now, not after the first task has been paid for
                    self.path.parent.mkdir(parents=True, exist_ok=True)
                await self._engine._connect_mcp()
                base = self.config.sandbox
                sandbox = Sandbox(SandboxOptions(**{**base.__dict__}), name="session")
                try:
                    await sandbox.start(None, tools=self._engine.toolbox.meta())
                    if self.path and self.path.is_file():
                        await self._load(sandbox)
                except BaseException:
                    # Not kept: a retry would run on an empty REPL and then save that over the file.
                    await sandbox.close()
                    raise
                sandbox.on_restart = self._saved_state
                self._sandbox = sandbox
        return self._sandbox

    async def _load(self, sandbox: Sandbox) -> None:
        assert self.path is not None
        try:
            stamp = _stamp(self.path)
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RlmError(f"could not read the session file {self.path}: {exc}") from exc
        version = saved.get("version") if isinstance(saved, dict) else None
        if version != STATE_VERSION:
            raise RlmError(f"{self.path} was written by an incompatible version (state version {version})")
        state = saved.get("state") or {}
        failed = await sandbox.restore(state)
        await sandbox.describe()
        self.history = list(saved.get("history") or [])
        self._unrestored = {
            "vars": {k: v for k, v in (state.get("vars") or {}).items() if k in failed},
            "defs": {k: v for k, v in (state.get("defs") or {}).items() if k in failed},
        }
        self._unrestored_imports = [item for item in state.get("imports") or [] if (item[1] or item[0]) in failed]
        self._unrestored_why = failed
        self.skipped = {**(state.get("skipped") or {}), **failed}
        self._stamp = stamp
        self._context_is_newer = False

    def _saved_state(self) -> dict | None:
        """What a replacement worker starts from: the namespace as last saved."""
        if self.path is None or self._stamp is None:
            return None
        try:
            if _stamp(self.path) != self._stamp:
                return None
            state = json.loads(self.path.read_text(encoding="utf-8")).get("state") or {}
        except (OSError, ValueError):
            return None
        if self._context_is_newer:
            state.get("vars", {}).pop("context", None)
        return state

    async def asave(self) -> None:
        """Write the namespace and history to ``path`` (atomic replace)."""
        if self.path is None or self._sandbox is None:
            return
        state = await self._sandbox.snapshot(self.max_snapshot_bytes)
        self._carry_over(state)
        self.skipped = dict(state.get("skipped") or {})
        payload = {"version": STATE_VERSION, "history": self.history, "state": state}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # A name of its own: two processes writing one temporary file would mix their data.
        temp = self.path.with_name(f"{self.path.name}.{secrets.token_hex(4)}.tmp")
        try:
            temp.write_text(json.dumps(payload), encoding="utf-8")
            async with _folder_lock(self.path.parent):
                current = _stamp(self.path)
                if current is not None and current != self._stamp:
                    raise RlmError(
                        f"{self.path} was changed by another session since this one read it, so it was left alone; "
                        "set session.path to another file to save this session"
                    )
                os.replace(temp, self.path)
                self._stamp = _stamp(self.path)
        finally:
            temp.unlink(missing_ok=True)
        self._context_is_newer = "context" not in (state.get("vars") or {})

    def _carry_over(self, state: dict[str, Any]) -> None:
        """Keep what could not be restored in the file, for a time when it can be."""
        present = {**state.get("vars", {}), **state.get("defs", {}), **state.get("skipped", {})}
        for kind, items in self._unrestored.items():
            for name, item in items.items():
                if name not in present:
                    state.setdefault(kind, {})[name] = item
                    state.setdefault("skipped", {})[name] = self._unrestored_why[name]
        known = [item[0] for item in state.get("imports", [])]
        for item in self._unrestored_imports:
            if item[0] not in known:
                state.setdefault("imports", []).append(item)

    async def aclose(self) -> None:
        sandbox, self._sandbox = self._sandbox, None
        if sandbox is not None:
            await sandbox.close()
        engine, self._engine = self._engine, None
        if engine is not None:
            await engine.close()

    # ------------------------------------------------------------------ runs

    async def arun(
        self,
        task: str,
        context: Any = None,
        *,
        schema: Any = None,
        on_event: EventHandler | None = None,
    ) -> Result:
        """Run one task. ``context`` replaces the REPL's ``context`` when given."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:  # one task at a time per REPL
            sandbox = await self._ensure()
            assert self._engine is not None
            lost = await sandbox.check()
            if context is not None:
                self._context_is_newer = True
                await sandbox.set_context(context)
            notes = await self._notes(sandbox, lost)
            result = await self._engine.solve(
                task, context, schema=schema, on_event=on_event, sandbox=sandbox, notes=notes
            )
            self.history.append(
                {
                    "task": task,
                    "status": result.status,
                    "answer": clip_middle(_answer_text(result.answer), 2000) if result.status != "failed" else None,
                }
            )
            self.save_error = None
            if self.path is not None:
                try:
                    await self.asave()
                except (RlmError, OSError) as exc:
                    # The answer is paid for: hand it over, and say what went wrong.
                    self.save_error = f"the session was not saved: {exc}"
                    result.note = f"{result.note}; {self.save_error}" if result.note else self.save_error
            return result

    async def _notes(self, sandbox: Sandbox, lost: str = "") -> str:
        rows = await sandbox.inventory()
        if not self.history and not rows:
            return ""
        lines = ["This REPL has already been used in this session. Its variables are still defined; reuse them."]
        if lost:
            lines = ["This session has been used before. " + lost]
        if self.history:
            lines.append("")
            lines.append("Earlier tasks and their answers:")
            start = max(0, len(self.history) - HISTORY_SHOWN)
            if start:
                lines.append(f"  ({start} older task(s) not shown)")
            for number, item in enumerate(self.history[start:], start + 1):
                answer = first_line(item.get("answer") or f"({item.get('status')})", 300)
                lines.append(f"  {number}. {first_line(item['task'], 200)}")
                lines.append(f"     -> {answer}")
        if rows:
            lines.append("")
            lines.append("Variables and functions defined so far:")
            for row in rows[:60]:
                lines.append(f"  {row['name']} ({row['type']}): {row['preview']}")
            if len(rows) > 60:
                lines.append(f"  ... and {len(rows) - 60} more")
        # A lock made in this very REPL cannot be saved, but it is still here.
        missing = sorted(set(self.skipped) - {row["name"] for row in rows})
        if missing:
            lines.append("")
            lines.append("Not carried over from the saved session: " + ", ".join(missing))
        return "\n".join(lines)

    async def avariables(self) -> list[dict[str, str]]:
        """``[{"name", "type", "preview"}]`` for everything the REPL holds."""
        return await (await self._ensure()).inventory()

    # ------------------------------------------------------ async and sync use

    async def __aenter__(self) -> Session:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    def _sync(self, coro: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            coro.close()
            raise RlmError("this Session method blocks; inside an event loop use the a-prefixed coroutine instead")
        if self._loop is None:
            # A private loop that lives as long as the session: the REPL worker
            # and backend processes are bound to it.
            self._loop = asyncio.new_event_loop()
        task = self._loop.create_task(coro)
        try:
            return self._loop.run_until_complete(task)
        except BaseException:
            if not task.done():
                # Ctrl-C stops the loop, not the task. Left pending, it would go
                # on (and go on spending) the next time this session is used.
                task.cancel()
                self._loop.run_until_complete(asyncio.wait({task}))
            raise

    def run(
        self, task: str, context: Any = None, *, schema: Any = None, on_event: EventHandler | None = None
    ) -> Result:
        return self._sync(self.arun(task, context, schema=schema, on_event=on_event))

    def variables(self) -> list[dict[str, str]]:
        return self._sync(self.avariables())

    def save(self) -> None:
        self._sync(self.asave())

    def close(self) -> None:
        if self._loop is None:
            return
        try:
            self._loop.run_until_complete(self.aclose())
        finally:
            self._loop.close()
            self._loop = self._lock = self._opening = None  # locks belong to the loop they were used on

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _stamp(path: Path) -> tuple | None:
    """What changes whenever someone replaces or rewrites the file. None when there is no file."""
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):  # any other error does not mean that there is no file
        return None
    return (str(path), info.st_ino, info.st_size, info.st_mtime_ns)


def _open_lock(folder: Path) -> tuple[int, Callable[[], None]]:
    """A file to lock on behalf of ``folder``, and a call that locks it or raises ``OSError``."""
    if os.name == "nt":  # a folder cannot be locked there, so a file in the temporary folder stands in for it
        import msvcrt

        key = hashlib.sha256(os.path.normcase(os.path.realpath(folder)).encode("utf-8", "surrogatepass")).hexdigest()
        handle = os.open(os.path.join(tempfile.gettempdir(), f"rlm-{key[:16]}.lock"), os.O_RDWR | os.O_CREAT)
        return handle, lambda: msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
    import fcntl

    handle = os.open(folder, os.O_RDONLY)
    return handle, lambda: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextlib.asynccontextmanager
async def _folder_lock(folder: Path) -> AsyncIterator[None]:
    """Hold an advisory lock on ``folder`` for the moment it takes to compare and replace a file.

    Best effort: some systems and network drives have no such locks, and then
    the comparison alone has to do.
    """
    handle = None
    with contextlib.suppress(ImportError, OSError):
        handle, lock = _open_lock(folder)
        for _ in range(100):
            try:
                lock()
                break
            except (BlockingIOError, PermissionError):  # held by another process (POSIX, Windows)
                await asyncio.sleep(0.02)
    try:
        yield
    finally:
        if handle is not None:
            os.close(handle)  # lets go of the lock too
