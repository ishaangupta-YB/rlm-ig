"""Blocking calls on daemon threads.

``asyncio.to_thread`` and thread pools use threads that Python joins before
it exits. One HTTP request that hangs would then keep the whole process
alive long after its run hit the time limit. A daemon thread does not.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import threading
from collections.abc import Callable
from typing import Any


async def in_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Await ``fn(*args, **kwargs)`` running on its own daemon thread."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future = loop.create_future()
    context = contextvars.copy_context()

    def settle(value: Any, error: BaseException | None) -> None:
        if future.done():  # the caller stopped waiting
            return
        if isinstance(error, StopIteration):  # a future cannot hold one
            error = RuntimeError(f"StopIteration: {error}")
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(value)

    def work() -> None:
        value, error = None, None
        try:
            value = context.run(fn, *args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            error = exc
        with contextlib.suppress(RuntimeError):  # the loop has closed
            loop.call_soon_threadsafe(settle, value, error)

    threading.Thread(target=work, name="rlm-call", daemon=True).start()
    return await future
