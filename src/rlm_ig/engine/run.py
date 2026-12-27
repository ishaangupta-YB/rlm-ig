"""State shared by every agent in one run."""

from __future__ import annotations

import asyncio
import itertools
import json
import tempfile
import time
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from ..budget import Ledger, Limits
from ..config import Config
from ..errors import BudgetExceeded, ModelError
from ..models.base import Chat, Model, Reply
from ..sandbox import Sandbox, SandboxOptions
from ..schema import parse_json_reply, validate
from ..tools import Toolbox
from . import prompts
from .events import Events


class Run:
    """Models, budget, concurrency limits and bookkeeping for one run."""

    def __init__(
        self,
        config: Config,
        model: Model,
        sub_model: Model,
        *,
        toolbox: Toolbox | None = None,
        events: Events | None = None,
    ):
        self.config = config
        self.model = model
        self.sub_model = sub_model
        self.toolbox = toolbox or Toolbox()
        self.events = events or Events()
        self.ledger = Ledger(
            Limits(
                max_calls=config.max_calls,
                max_usd=config.max_usd,
                max_tokens=config.max_tokens,
                timeout=config.timeout,
            )
        )
        parallel = config.max_parallel or min(model.parallel, sub_model.parallel)
        self.parallel = max(1, parallel)
        # Requests in flight, and sub-agents alive and working. Two separate
        # pools: an agent gives its slot back while it waits on children, so a
        # deep tree can never starve itself.
        self.request_slots = asyncio.Semaphore(self.parallel)
        self.agent_slots = asyncio.Semaphore(self.parallel)
        self.ask_limit = config.ask_limit or sub_model.window_chars
        self.agents = 0
        self.steps = 0
        self._calls = itertools.count(1)
        self._workdir: tempfile.TemporaryDirectory | None = None
        self._warned_cost = False

    # ------------------------------------------------------------- sandboxes

    def new_sandbox(self, agent_id: str) -> Sandbox:
        base = self.config.sandbox
        options = SandboxOptions(**{**base.__dict__})
        if base.workdir is None:
            if self._workdir is None:
                self._workdir = tempfile.TemporaryDirectory(prefix="rlm-run-")
            options.workdir = str(Path(self._workdir.name) / f"agent-{agent_id}")
        return Sandbox(options, name=agent_id)

    def cleanup(self) -> None:
        if self._workdir is not None:
            self._workdir.cleanup()
            self._workdir = None

    # ----------------------------------------------------------- model calls

    def next_call_id(self) -> int:
        return next(self._calls)

    async def turn(self, chat: Chat, model: Model, message: str, *, agent: str, depth: int, step: int) -> Reply:
        """One agent turn: reserve budget, wait for a slot, send, account."""
        started = time.monotonic()
        async with self.request_slots:
            waited = time.monotonic() - started
            reply = await self._metered(model, chat.send(message))
        self.steps += 1
        if reply.stop == "runaway":
            self.events.emit(
                "note", agent, depth, message="the model's output ran away and was cut off; its session was restarted"
            )
        self.events.emit(
            "model.reply",
            agent,
            depth,
            step=step,
            text=reply.text,
            seconds=round(time.monotonic() - started - waited, 3),
            usage=reply.usage.to_dict(calls=False),
            model=reply.model or model.spec,
        )
        return reply

    async def ask(self, prompt: str, data: str | None, schema: dict | None) -> Any:
        """A single-shot sub-model call, with JSON parsing and one repair try."""
        model = self.sub_model
        text = prompts.ask_prompt(prompt, data)
        if len(text) > self.ask_limit:
            raise ValueError(
                f"ask() input is {len(text):,} characters; one call handles about {self.ask_limit:,}. "
                "Split it with chunk() and use ask_map(), or hand it to delegate()."
            )
        system = prompts.ask_system(schema)
        reply = await self._complete(model, system, text)
        if not schema:
            return reply.text.strip()
        problems, value = _parse(reply.text, schema)
        if problems:
            reply = await self._complete(model, system, text + "\n\n" + prompts.ask_repair(reply.text, problems))
            problems, value = _parse(reply.text, schema)
            if problems:
                raise ModelError("the sub-model did not return valid JSON for the schema: " + "; ".join(problems[:3]))
        return value

    async def ask_batch(self, prompt: str, items: list[str], schema: dict | None) -> list[Any]:
        """One sub-model call that answers ``prompt`` for several items at once.

        Raises ``ModelError`` when the reply is not a well-formed list of the
        right length; the caller then falls back to one call per item.
        """
        count = len(items)
        text = prompts.batch_prompt(prompt, items)
        if len(text) > self.ask_limit:
            raise ValueError("batch too large")
        wrapper = {"type": "array", "minItems": count, "maxItems": count, "items": schema or {}}
        system = prompts.batch_system(count, schema)
        reply = await self._complete(self.sub_model, system, text)
        problems, value = _parse_batch(reply.text, wrapper, schema)
        if problems:
            # One repair call is far cheaper than falling back to a call per item.
            reply = await self._complete(
                self.sub_model, system, text + "\n\n" + prompts.ask_repair(reply.text, problems)
            )
            problems, value = _parse_batch(reply.text, wrapper, schema)
            if problems:
                raise ModelError("batched reply was not usable: " + "; ".join(problems[:2]))
        if schema:
            return list(value)
        return [item.strip() if isinstance(item, str) else json.dumps(item, ensure_ascii=False) for item in value]

    async def _complete(self, model: Model, system: str, prompt: str) -> Reply:
        async with self.request_slots:
            return await self._metered(model, model.complete(system, prompt))

    async def _metered(self, model: Model, request: Coroutine[Any, Any, Reply]) -> Reply:
        """Check the budget, make one request, and record what it used.

        Call it while holding a request slot. Hundreds of queued ``ask_map``
        calls would otherwise all pass the check before the first of them has
        reported a cost. This way at most the calls in flight can overshoot.
        """
        try:
            self.ledger.reserve(model.spec)
        except BudgetExceeded:
            request.close()
            raise
        try:
            reply = await request
        except ModelError as exc:
            if exc.usage is not None:
                self.ledger.record(exc.usage, model.spec)
            raise
        self._account(reply, model)
        return reply

    def _account(self, reply: Reply, model: Model) -> None:
        if reply.stop == "runaway" and reply.usage.cost_usd is None:
            # It was cut off before the backend reported a price: use what
            # this model's output has cost so far.
            seen = self.ledger.by_model.get(model.spec)
            if seen is not None and seen.cost_usd is not None and seen.output_tokens:
                reply.usage.cost_usd = seen.cost_usd / seen.output_tokens * reply.usage.output_tokens
        self.ledger.record(reply.usage, model.spec)
        if reply.usage.cost_usd is None and self.config.max_usd is not None and not self._warned_cost:
            self._warned_cost = True
            self.events.emit(
                "note",
                message=(
                    f"{model.spec} does not report cost, so max_usd cannot be enforced for it; "
                    "max_calls and max_tokens still apply (add a [pricing] entry to estimate cost)"
                ),
            )


def _parse_batch(text: str, wrapper: dict, schema: dict | None) -> tuple[list[str], Any]:
    """Parse a batched reply, tolerating one common shortcut.

    Asked for a list of single-field objects, models often return the bare
    field values instead. When the item schema is an object with exactly one
    property, such values are wrapped back into objects before validation.
    """
    problems, value = _parse(text, wrapper)
    if not problems or not schema or not isinstance(value, list):
        return problems, value
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    if schema.get("type") == "object" and len(properties) == 1:
        (key,) = properties
        wrapped = [item if isinstance(item, dict) else {key: item} for item in value]
        if not validate(wrapped, wrapper):
            return [], wrapped
    return problems, value


def _parse(text: str, schema: dict) -> tuple[list[str], Any]:
    try:
        value = parse_json_reply(text, schema)
    except ValueError as exc:
        return [str(exc)], None
    return validate(value, schema), value
