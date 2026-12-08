"""Minimal OpenAI REST client (chat + embeddings) over ``requests``.

The SDK is deliberately not used: the Vercel bundle is size-capped and the
three calls we make are plain JSON POSTs. Everything is configured from env:

- ``GEMINI_API_KEY`` (or ``OPENAI_API_KEY``) is required to enable any AI feature
- ``OPENAI_BASE_URL`` (default ``https://api.openai.com/v1``)
- ``OPENAI_SEARCH_MODEL`` — comma-separated models that turn a search sentence
  into filters, tried in order (default: Gemini 3.8 Flash, then 3.5 Flash)
- ``OPENAI_SUMMARY_MODEL`` — comma-separated, tried in order for summaries
- ``OPENAI_EMBEDDING_MODEL`` / ``OPENAI_EMBEDDING_DIMENSIONS`` — listing vectors

No ``temperature`` is sent: newer reasoning models reject non-default values,
and the structured-output schema already pins the shape of every answer.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import requests

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_CHAT_MODEL = "gpt-4.1-mini"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
GEMINI_CHAT_MODEL = "gemini-3.8-flash"
# Tried when the main model is busy (503), slow or down: a search should not
# wait on one overloaded model.
GEMINI_BACKUP_MODEL = "gemini-3.5-flash"
_USABLE_GEMINI_MODELS = {GEMINI_CHAT_MODEL, GEMINI_BACKUP_MODEL}
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"
DEFAULT_EMBEDDING_DIMENSIONS = 512


class OpenAIError(Exception):
    """Any failure talking to OpenAI: not configured, HTTP error, bad payload."""


@dataclass
class ChatResult:
    content: str
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


def api_key() -> str:
    return os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("OPENAI_API_KEY", "").strip()


def is_configured() -> bool:
    return bool(api_key())


def base_url() -> str:
    explicit = os.environ.get("OPENAI_BASE_URL", "").strip().rstrip("/")
    if explicit:
        return explicit
    if os.environ.get("GEMINI_API_KEY", "").strip() or api_key().startswith("AQ."):
        return GEMINI_BASE_URL
    return DEFAULT_BASE_URL


def using_gemini() -> bool:
    return "generativelanguage.googleapis.com" in base_url()


def _model_list(raw: str) -> list[str]:
    seen: list[str] = []
    for name in (m.strip() for m in raw.split(",")):
        if name and name not in seen:
            seen.append(name)
    return seen


def search_models() -> list[str]:
    """Models for structured answers (search, assistant, valuation), in order."""
    explicit = _model_list(os.environ.get("OPENAI_SEARCH_MODEL", ""))
    if using_gemini():
        chosen = [m for m in explicit if m in _USABLE_GEMINI_MODELS] or [GEMINI_CHAT_MODEL]
        if GEMINI_BACKUP_MODEL not in chosen:
            chosen.append(GEMINI_BACKUP_MODEL)
        return chosen
    return explicit or [DEFAULT_CHAT_MODEL]


def search_model() -> str:
    return search_models()[0]


def summary_models() -> list[str]:
    raw = _model_list(os.environ.get("OPENAI_SUMMARY_MODEL", ""))
    if raw:
        return raw
    return [GEMINI_CHAT_MODEL, GEMINI_BACKUP_MODEL] if using_gemini() else [DEFAULT_CHAT_MODEL]


def embedding_model() -> str:
    return os.environ.get("OPENAI_EMBEDDING_MODEL", "").strip() or DEFAULT_EMBEDDING_MODEL


def embedding_dimensions() -> int:
    try:
        return int(os.environ.get("OPENAI_EMBEDDING_DIMENSIONS", DEFAULT_EMBEDDING_DIMENSIONS))
    except ValueError:
        return DEFAULT_EMBEDDING_DIMENSIONS


def _post(path: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    key = api_key()
    if not key:
        raise OpenAIError("GEMINI_API_KEY is not configured on the backend.")
    base = base_url()
    try:
        response = requests.post(
            f"{base}{path}",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise OpenAIError(f"network error: {exc}") from exc
    if not response.ok:
        try:
            message = response.json().get("error", {}).get("message") or response.text
        except ValueError:
            message = response.text
        raise OpenAIError(f"[HTTP {response.status_code}] {message[:500]}")
    try:
        return response.json()
    except ValueError as exc:
        raise OpenAIError("OpenAI returned a non-JSON response.") from exc


def chat(
    messages: list[dict[str, str]],
    *,
    model: str,
    json_schema: dict[str, Any] | None = None,
    schema_name: str = "result",
    max_tokens: int = 800,
    timeout: float = 20,
) -> ChatResult:
    """One chat completion. With ``json_schema`` the reply is strict JSON."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": max_tokens,
    }
    if using_gemini():
        # Gemini 3 spends the token budget on thinking unless this is set, and
        # then returns an empty message that search treats as a failure.
        payload["reasoning_effort"] = "low"
    if json_schema is not None:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": json_schema},
        }
    data = _post("/chat/completions", payload, timeout)
    try:
        choice = data["choices"][0]
        message = choice["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise OpenAIError("OpenAI response had no choices.") from exc
    if message.get("refusal"):
        raise OpenAIError(f"model refused: {message['refusal'][:200]}")
    content = (message.get("content") or "").strip()
    if not content:
        reason = choice.get("finish_reason") or "unknown"
        raise OpenAIError(f"empty completion (finish_reason={reason}).")
    usage = data.get("usage") or {}
    return ChatResult(
        content=content,
        model=data.get("model") or model,
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        raw=data,
    )


def chat_first(
    messages: list[dict[str, str]],
    *,
    models: list[str],
    timeouts: tuple[float, ...],
    **kwargs: Any,
) -> ChatResult:
    """``chat`` on each model in turn until one answers.

    ``timeouts`` is per attempt; the last value repeats. A refusal is final:
    another model would only be asked the same thing.
    """
    if not models:
        raise OpenAIError("no model configured.")
    last: OpenAIError | None = None
    for index, model in enumerate(models):
        timeout = timeouts[min(index, len(timeouts) - 1)]
        try:
            return chat(messages, model=model, timeout=timeout, **kwargs)
        except OpenAIError as exc:
            if str(exc).startswith("model refused"):
                raise
            last = OpenAIError(f"{model}: {exc}") if last is None else OpenAIError(f"{last} | {model}: {exc}")
    raise last  # type: ignore[misc]


def embed(texts: list[str], *, timeout: float = 30) -> list[list[float]]:
    """Embeddings for ``texts``, in input order."""
    if not texts:
        return []
    data = _post(
        "/embeddings",
        {
            "model": embedding_model(),
            "input": texts,
            "dimensions": embedding_dimensions(),
        },
        timeout,
    )
    try:
        rows = sorted(data["data"], key=lambda row: row["index"])
        vectors = [row["embedding"] for row in rows]
    except (KeyError, TypeError) as exc:
        raise OpenAIError("OpenAI embeddings response was malformed.") from exc
    if len(vectors) != len(texts):
        raise OpenAIError("OpenAI returned a different number of embeddings than inputs.")
    return vectors
