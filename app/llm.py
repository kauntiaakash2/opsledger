"""Gemini client (OpenAI-compatible endpoint) with timeouts, limited retries, a fallback model and a daily cap."""
import threading
import time
from datetime import datetime, timezone

import httpx

from . import config

URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
_client = httpx.Client(timeout=httpx.Timeout(25, connect=5))
_lock = threading.Lock()
_usage = {"day": None, "calls": 0}


class LLMUnavailable(Exception):
    pass


class RateLimited(LLMUnavailable):
    pass


def _count_call() -> None:
    today = datetime.now(timezone.utc).date()
    with _lock:
        if _usage["day"] != today:
            _usage.update(day=today, calls=0)
        if _usage["calls"] >= config.DAILY_LLM_CALL_LIMIT:
            raise LLMUnavailable("the demo's daily model limit is reached")
        _usage["calls"] += 1


def complete(messages: list[dict], tools: list[dict]) -> dict:
    """Return the assistant message. If every model is rate limited, wait and try again for a limited time."""
    deadline = time.monotonic() + config.RATE_LIMIT_WAIT_SECONDS
    while True:
        try:
            return _try_models(messages, tools)
        except RateLimited:
            if time.monotonic() > deadline:
                raise
            time.sleep(5)


def _try_models(messages: list[dict], tools: list[dict]) -> dict:
    """Try the main model, then the fallback, at most twice each."""
    if not config.GEMINI_API_KEY:
        raise LLMUnavailable("GEMINI_API_KEY is not set")
    problem = "no attempt made"
    for model in (config.GEMINI_MODEL, config.GEMINI_FALLBACK_MODEL):
        for attempt in range(2):
            _count_call()
            try:
                response = _client.post(URL, headers={"Authorization": f"Bearer {config.GEMINI_API_KEY}"}, json={
                    "model": model, "messages": messages, "tools": tools, "temperature": 0})
            except httpx.HTTPError as error:
                problem = type(error).__name__
                continue
            if response.status_code == 200:
                choices = response.json().get("choices") or [{}]
                message = choices[0].get("message") or {}
                if message.get("content") or message.get("tool_calls"):
                    return message
                problem = "empty reply"
            else:
                problem = f"HTTP {response.status_code}"
                if response.status_code not in (500, 502, 503, 504):
                    break  # a rate limit is per model, so go to the next one; other errors will not improve
            time.sleep(1.5 * (attempt + 1))
    raise (RateLimited if problem == "HTTP 429" else LLMUnavailable)(problem)
