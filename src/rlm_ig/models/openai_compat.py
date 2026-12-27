"""Any OpenAI-compatible chat-completions endpoint, with no dependencies.

Covers OpenAI itself, OpenRouter, Gemini's compatibility endpoint, Groq,
DeepSeek, Ollama and other local servers, and anything else you describe in a
``[providers.<name>]`` table with ``kind = "openai"``.
"""

from __future__ import annotations

import contextlib
import email.utils
import http.client
import json
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..budget import Usage
from ..errors import ModelError
from ..text import approx_tokens
from ..threads import in_thread
from . import pricing as pricing_table
from .base import Chat, Model, Reply, StatelessChat, TextSink

# provider -> (base URL, environment variable holding the key)
PRESETS: dict[str, tuple[str, str | None]] = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "deepseek": ("https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    "ollama": ("http://localhost:11434/v1", None),
}


def ollama_url(host: str | None) -> str | None:
    """The OpenAI-compatible endpoint for ``$OLLAMA_HOST``.

    Accepts what Ollama itself accepts: ``host``, ``host:port``,
    ``http://host:port`` or ``https://...``. Like Ollama, a bare host without
    a scheme gets port 11434, and a URL with a scheme keeps that scheme's port.
    """
    host = (host or "").strip().rstrip("/")
    if not host:
        return None
    if "://" not in host:
        parts = urllib.parse.urlsplit(f"http://{host}")
        try:
            port = parts.port
        except ValueError:
            port = None
        if port is None:
            netloc = parts.netloc or "127.0.0.1"
            host = f"http://{netloc}:11434{parts.path}"
        else:
            host = f"http://{host}"
    return host if host.endswith("/v1") else f"{host}/v1"


_RETRY_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}
_BUSY_STATUS = {429, 503, 529}
_SPENT = re.compile(r"quota|billing|credit|balance|per.day|daily", re.IGNORECASE)


class OpenAICompatible(Model):
    parallel = 8
    window_chars = 400_000

    def __init__(
        self,
        provider: str = "openai",
        model: str = "",
        settings: dict[str, Any] | None = None,
        pricing: dict | None = None,
    ):
        settings = dict(settings or {})
        self.provider = provider
        self.model_name = model or settings.get("model") or ""
        if not self.model_name:
            raise ModelError(f"{provider} needs a model id, for example {provider}:<model-id>")
        self.spec = f"{provider}:{self.model_name}"
        preset_url, preset_key = PRESETS.get(provider, (None, None))
        base = settings.get("base_url")
        if not base and provider == "openai":
            base = os.environ.get("OPENAI_BASE_URL")
        if not base and provider == "ollama":
            base = ollama_url(os.environ.get("OLLAMA_HOST"))
        self.base_url = (base or preset_url or "").rstrip("/")
        if not self.base_url:
            raise ModelError(f"[providers.{provider}] needs a base_url")
        self.key_env = settings.get("api_key_env", preset_key)
        self._key = settings.get("api_key")
        self.headers = {str(k): str(v) for k, v in (settings.get("headers") or {}).items()}
        #: extra fields merged into every request body (temperature, max_tokens, reasoning_effort, ...)
        self.params = dict(settings.get("params") or {})
        if provider == "openrouter":
            self.params.setdefault("usage", {"include": True})  # ask OpenRouter to report cost
        self.timeout = float(settings.get("timeout", 600))
        self.retries = int(settings.get("retries", 4))
        #: keep retrying a rate-limited or overloaded endpoint for this many seconds
        self.rate_limit_wait = float(settings.get("rate_limit_wait", 120))
        self.compact_at = int(settings.get("compact_at", 300_000))
        self.window_chars = int(settings.get("window_chars", self.window_chars))
        self.parallel = int(settings.get("parallel", self.parallel))
        self.pricing = pricing or {}
        self.reports_cost = provider == "openrouter" or pricing_table.lookup(self.model_name, self.pricing) is not None
        self._asked_price = False

    def api_key(self) -> str | None:
        if self._key:
            return str(self._key)
        if self.key_env:
            key = os.environ.get(self.key_env)
            if not key:
                raise ModelError(
                    f"{self.spec} needs an API key: set ${self.key_env} (or api_key in [providers.{self.provider}])"
                )
            return key
        return None

    def chat(self, system: str) -> Chat:
        return _OpenAIChat(self, system)

    async def find_price(self) -> bool:
        """Look the model's price up in the endpoint's own ``/models`` list.

        Gateways such as Vercel's publish prices there. Only custom providers
        are asked, once, and a failure just means the price stays unknown.
        """
        if not self.reports_cost and not self._asked_price and self.provider not in PRESETS:
            self._asked_price = True
            with contextlib.suppress(Exception):
                price = await in_thread(self._listed_price)
                if price:
                    self.pricing = {**self.pricing, self.model_name: price}
                    self.reports_cost = True
        return self.reports_cost

    def _listed_price(self) -> dict[str, float] | None:
        request = urllib.request.Request(f"{self.base_url}/models", headers=self._headers())
        with urllib.request.urlopen(request, timeout=10) as response:
            listed = json.loads(response.read())["data"]
        entry = next(m for m in listed if m.get("id") == self.model_name)
        return _price_entry(entry.get("pricing"))

    # ------------------------------------------------------------------ http

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json", "accept": "application/json", **self.headers}
        key = self.api_key()
        if key:
            headers.setdefault("authorization", f"Bearer {key}")
        return headers

    def post(self, body: dict[str, Any]) -> dict[str, Any]:
        """Blocking request with retries; run it on a thread."""
        headers = self._headers()
        data = json.dumps(body).encode("utf-8")
        url = f"{self.base_url}/chat/completions"
        attempt, started = 0, time.monotonic()

        def out_of_retries(code: int | None, detail: str) -> bool:
            if attempt < self.retries:
                return False
            # Limits are mostly counted per minute, and a run is worth waiting for.
            # A used-up quota will not come back that soon.
            patient = code in _BUSY_STATUS and self.retries > 0 and not _SPENT.search(detail)
            return not patient or time.monotonic() - started > self.rate_limit_wait

        while True:
            request = urllib.request.Request(url, data=data, method="POST", headers=headers)
            wait: float | None = None
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = _read_all(response, self.timeout)
                if not raw.strip():  # gateways send blanks to keep a slow request open, and may then give up
                    raise http.client.HTTPException("the reply was empty")
                payload = json.loads(raw)
                code, detail = _reported_error(payload)
                if detail is None:
                    return payload
                # Gateways often answer 200 and put the upstream failure in the body.
                if code not in _RETRY_STATUS or out_of_retries(code, detail):
                    raise ModelError(f"{self.spec}: the provider reported an error: {detail}")
            except urllib.error.HTTPError as exc:
                raw = b""
                with contextlib.suppress(OSError, http.client.HTTPException):
                    raw = exc.read()
                detail = _error_text(raw)
                if exc.code not in _RETRY_STATUS or out_of_retries(exc.code, detail):
                    hint = ""
                    if exc.code in (401, 403):
                        hint = f" Check the API key{f' in ${self.key_env}' if self.key_env else ''}."
                    elif exc.code == 404:
                        hint = " Check the model id and base_url."
                    raise ModelError(f"{self.spec}: HTTP {exc.code}: {detail.rstrip('.')}.{hint}") from None
                wait = _retry_after(exc.headers.get("retry-after"))
            except (OSError, http.client.HTTPException) as exc:
                # Refused, reset, timed out, or cut off in the middle of the reply.
                if attempt >= self.retries:
                    reason = getattr(exc, "reason", None) or str(exc) or type(exc).__name__
                    raise ModelError(
                        f"{self.spec}: could not reach {self.base_url}: {reason}", retryable=True
                    ) from None
            except ValueError as exc:
                raise ModelError(f"{self.spec}: the endpoint did not return JSON ({exc})") from None
            attempt += 1
            time.sleep(wait if wait is not None else min(30.0, 0.5 * 2**attempt) * (0.5 + random.random() / 2))

    def usage(self, raw: Any, *, sent: int = 0, received: int = 0) -> Usage:
        """Token counts and cost; estimated from the characters exchanged when none were reported."""
        raw = raw if isinstance(raw, dict) else {}
        prompt = _count(raw.get("prompt_tokens")) or approx_tokens(sent)
        output = _count(raw.get("completion_tokens")) or approx_tokens(received)
        details = raw.get("prompt_tokens_details") if isinstance(raw.get("prompt_tokens_details"), dict) else {}
        cached = _count(details.get("cached_tokens"))
        cost = raw.get("cost") if isinstance(raw.get("cost"), (int, float)) else None
        if cost is None:
            cost = pricing_table.estimate(
                self.model_name, self.pricing, fresh_input=max(0, prompt - cached), output=output, cache_read=cached
            )
        return Usage(input_tokens=prompt, output_tokens=output, cached_tokens=cached, cost_usd=cost)


class _OpenAIChat(StatelessChat):
    def __init__(self, model: OpenAICompatible, system: str):
        super().__init__(system, compact_at=model.compact_at)
        self.model = model

    async def _request(self, on_text: TextSink | None) -> Reply:
        body = {
            "model": self.model.model_name,
            "messages": [{"role": "system", "content": self.system}, *self.messages],
            **self.model.params,
            "stream": False,
        }
        data = await in_thread(self.model.post, body)
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else None
        if not isinstance(choice, dict):
            raise ModelError(f"{self.model.spec}: the response had no choices: {json.dumps(data)[:300]}")
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        content = message.get("content")
        if isinstance(content, list):  # some servers return content parts
            content = "".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
        text = content if isinstance(content, str) else ""
        stop = choice.get("finish_reason")
        usage = self.model.usage(data.get("usage"), sent=self._size(), received=len(text))
        if not text.strip() and stop == "length":
            raise ModelError(
                f"{self.model.spec}: the reply reached its token limit before any answer text (a reasoning model can "
                f"spend the whole limit thinking); raise max_tokens in [providers.{self.model.provider}.params]",
                usage=usage,
            )
        if on_text and text:
            on_text(text)
        return Reply(text=text, usage=usage, model=data.get("model") or self.model.spec, stop=stop)


def _read_all(response: Any, seconds: float) -> bytes:
    """The whole body, within ``seconds`` (a socket timeout only bounds each read)."""
    deadline = time.monotonic() + seconds
    parts = []
    while True:
        part = response.read1(1 << 16)
        if not part:
            break
        parts.append(part)
        if time.monotonic() > deadline:
            raise TimeoutError(f"no complete reply within {seconds:g}s")
    if response.length:  # the connection closed before Content-Length bytes arrived
        raise http.client.IncompleteRead(b"".join(parts), response.length)
    return b"".join(parts)


def _reported_error(payload: Any) -> tuple[int | None, str | None]:
    """``(code, message)`` of an error carried inside a 200 response, or ``(None, None)``."""
    if not isinstance(payload, dict):
        return None, f"expected a JSON object, got {json.dumps(payload)[:100]}"
    error = payload.get("error")
    choices = payload.get("choices")
    first = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    if first.get("finish_reason") == "error" or first.get("error"):
        error = first.get("error") or error or "the model stopped with an error"
    if not error or (choices and not first.get("error") and first.get("finish_reason") != "error"):
        return None, None
    code = error.get("code") if isinstance(error, dict) else None
    code = int(code) if isinstance(code, (int, str)) and str(code).isdigit() else 502
    return code, _error_text(json.dumps({"error": error}).encode())


def _price_entry(raw: Any) -> dict[str, float] | None:
    """USD per token, as gateways list it, turned into USD per million tokens."""
    if not isinstance(raw, dict):
        return None
    price_in = raw.get("prompt", raw.get("input"))
    price_out = raw.get("completion", raw.get("output"))
    if price_in is None or price_out is None:
        return None
    # Above a cent per token this is not a per-token price; do not guess the unit.
    if not (0 <= float(price_in) < 0.01 and 0 <= float(price_out) < 0.01):
        return None
    out = {"input": float(price_in) * 1e6, "output": float(price_out) * 1e6}
    if raw.get("input_cache_read") is not None:
        out["cached"] = float(raw["input_cache_read"]) * 1e6
    return out


def _count(value: Any) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _error_text(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace").strip()
    try:
        payload = json.loads(text)
    except ValueError:
        return text[:400] or "no details"
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or error)[:400]
    return str(error or payload)[:400]


def _retry_after(value: str | None) -> float | None:
    """Seconds to wait, from either form of the header: a number or an HTTP date."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = email.utils.parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError):
            return None
    return min(60.0, max(0.0, seconds)) if seconds == seconds else None
