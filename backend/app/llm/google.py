"""Google AI Studio (Gemini API) as a second source of free model calls, tried before OpenRouter.

OpenRouter's free allowance (1,000 calls a day) and its changing free models set how many pages a run can read
(Windchill US read 286 pages one day and 120 two days later, when the fast free model disappeared, 2026-12-09).
Google AI Studio gives each model its own daily allowance: Gemma 4 about 14,400 calls a day, Flash-Lite 500.

Rules this module guarantees:
- Only models in the allow list are called. Gemma models are allowed by default; Gemini models (Flash-Lite) are
  allowed only with WEBDATA_GOOGLE_ALLOW_GEMINI=true, to be set only for a project with billing switched off,
  where Google cannot charge for any call.
- Each model's per-minute requests, per-minute tokens and daily requests are counted in Redis, shared by every
  process, and a model is used only while it is under all three. A model that cannot take a call right now is
  skipped (no waiting): the call goes to the next Google model, then to OpenRouter.
- A 429 rests that model (until midnight Pacific time if it says the day is used up); other failures rest it ten
  minutes. Every attempt is logged and counted with its step and job like OpenRouter's.
The API key is sent in a header, never in a URL, and never logged.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.config import get_settings

log = logging.getLogger("webdata.llm.google")

API = "https://generativelanguage.googleapis.com/v1beta"
PREFIX = "webdata:llm:google:"
PACIFIC = ZoneInfo("America/Los_Angeles")  # AI Studio's daily allowances reset at midnight Pacific time
COOLDOWN = 600
RATE_LIMIT_REST = 65
# Google's free tier answers 503 "model overloaded" often (42% of Gemma profile calls one weekend, 2026-12-14);
# it passes in seconds, so resting the model ten minutes for it left Gemma idle most of each eval night.
BUSY_REST = 20
BUSY_STATUSES = (500, 502, 503, 504)


@dataclass(frozen=True)
class Limits:
    per_minute: int
    tokens_per_minute: int
    per_day: int


# The free tier's limits as AI Studio showed them for this account (2026-12-02), kept a little under each.
LIMITS = {
    "gemma": Limits(28, 15_000, 14_000),
    "flash-lite": Limits(14, 240_000, 490),
}


def limits_for(model: str) -> Limits | None:
    if model.startswith("gemma-"):
        return LIMITS["gemma"]
    if "flash-lite" in model:
        return LIMITS["flash-lite"]
    return None


def allowed(model: str, allow_gemini: bool) -> bool:
    """Gemma is free on every tier; a Gemini model is free only on a project with no billing."""
    if model.startswith("gemma-"):
        return True
    return allow_gemini and model.startswith("gemini-") and "flash-lite" in model


def estimate_tokens(messages: list[dict[str, str]], max_tokens: int) -> int:
    """About four characters a token, plus the reply's room: counted before the call, against the minute."""
    return sum(len(m.get("content") or "") for m in messages) // 4 + max_tokens


def _pacific_day() -> str:
    return datetime.now(PACIFIC).strftime("%Y-%m-%d")


def _seconds_to_pacific_midnight() -> int:
    now = datetime.now(PACIFIC)
    end = datetime(now.year, now.month, now.day, tzinfo=PACIFIC) + timedelta(days=1)
    return int((end - now).total_seconds()) + 1


class GoogleUnavailable(Exception):
    """No Google model can take this call right now: the caller goes on to OpenRouter."""


class GoogleState:
    def __init__(self, redis_client) -> None:
        self.r = redis_client

    def _int(self, key: str) -> int:
        v = self.r.get(PREFIX + key)
        return int(v.decode() if isinstance(v, bytes) else v or 0)

    def can_take(self, model: str, tokens: int, lim: Limits) -> bool:
        if self.r.get(PREFIX + f"rest:{model}"):
            return False
        minute = int(time.time() // 60)
        return (self._int(f"day:{_pacific_day()}:{model}") < lim.per_day
                and self._int(f"min:{minute}:{model}") < lim.per_minute
                and self._int(f"tok:{minute}:{model}") + tokens <= lim.tokens_per_minute)

    def count(self, model: str, tokens: int) -> None:
        minute = int(time.time() // 60)
        for key, by, ttl in ((f"day:{_pacific_day()}:{model}", 1, 2 * 86400), (f"min:{minute}:{model}", 1, 120),
                             (f"tok:{minute}:{model}", tokens, 120)):
            self.r.incrby(PREFIX + key, by)
            self.r.expire(PREFIX + key, ttl)

    def rest(self, model: str, seconds: int) -> None:
        self.r.set(PREFIX + f"rest:{model}", "1", ex=max(1, seconds))

    def used_today(self, model: str) -> int:
        return self._int(f"day:{_pacific_day()}:{model}")


def to_request(messages: list[dict[str, str]], model: str, *, json_mode: bool, max_tokens: int,
               temperature: float) -> dict[str, Any]:
    """The Gemini API body. Gemma takes neither a system instruction nor JSON mode, so for Gemma the system text
    leads the first user turn and the JSON request stays in the prompt (the reply parser tolerates fences)."""
    gemma = model.startswith("gemma-")
    system = "\n\n".join(m["content"] for m in messages if m.get("role") == "system" and m.get("content"))
    contents: list[dict[str, Any]] = []
    for m in messages:
        if m.get("role") == "system":
            continue
        role = "model" if m.get("role") == "assistant" else "user"
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"][0]["text"] += "\n\n" + (m.get("content") or "")
        else:
            contents.append({"role": role, "parts": [{"text": m.get("content") or ""}]})
    if gemma and system:
        if contents and contents[0]["role"] == "user":
            contents[0]["parts"][0]["text"] = system + "\n\n" + contents[0]["parts"][0]["text"]
        else:
            contents.insert(0, {"role": "user", "parts": [{"text": system}]})
    config: dict[str, Any] = {"temperature": temperature, "maxOutputTokens": max_tokens}
    if json_mode and not gemma:
        config["responseMimeType"] = "application/json"
    body: dict[str, Any] = {"contents": contents, "generationConfig": config}
    if system and not gemma:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    return body


def reply_text(body: dict[str, Any]) -> str:
    """The answer's text, leaving out any thinking parts."""
    cands = body.get("candidates") or []
    parts = ((cands[0] if cands else {}).get("content") or {}).get("parts") or []
    return "".join(p.get("text") or "" for p in parts if not p.get("thought"))


class GoogleAI:
    def __init__(self, client: httpx.AsyncClient, redis_client, sleep=None) -> None:
        s = get_settings()
        self.api_key = s.google_ai_api_key.get_secret_value()
        self.models = [m for m in s.google_models if allowed(m, s.google_allow_gemini) and limits_for(m)]
        self.client = client
        self.state = GoogleState(redis_client)

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.models)

    async def chat(self, messages: list[dict[str, str]], *, json_mode: bool, max_tokens: int, temperature: float,
                   avoid: str | None, step: str, scope: str, count_step) -> tuple[str, str, int, int, list[str]]:
        """(text, model, prompt tokens, reply tokens, models tried) from the first Google model that can take the
        call now; raises GoogleUnavailable when none can, or none answered."""
        if not self.configured:
            raise GoogleUnavailable("no Google AI Studio key or no allowed model")
        tokens = estimate_tokens(messages, max_tokens)
        order = [m for m in self.models if f"google/{m}" != avoid] + [m for m in self.models if f"google/{m}" == avoid]
        tried: list[str] = []
        for model in order:
            lim = limits_for(model)
            if lim is None or tokens > lim.tokens_per_minute or not self.state.can_take(model, tokens, lim):
                continue
            tried.append(f"google/{model}")
            self.state.count(model, tokens)
            began = time.monotonic()
            label = f"google/{model}"

            def measured(outcome: str, label: str = label, began: float = began) -> None:
                log.info("model call %s: %s after %.1f s step=%s job=%s", label, outcome,
                         time.monotonic() - began, step, scope or "-")
                count_step(scope, step, "answered" if outcome == "ok" else "failed")

            payload = to_request(messages, model, json_mode=json_mode, max_tokens=max_tokens,
                                 temperature=temperature)
            try:
                resp = await self.client.post(f"{API}/models/{model}:generateContent", json=payload,
                                              headers={"x-goog-api-key": self.api_key})
            except httpx.HTTPError as exc:
                measured(f"network error {type(exc).__name__}")
                self.state.rest(model, 120)
                continue
            try:
                body = resp.json()
            except ValueError:
                body = {}
            if resp.status_code == 429:
                message = str((body.get("error") or {}).get("message", "")) if isinstance(body, dict) else ""
                daily = "per day" in message.lower() or "perday" in message.lower().replace(" ", "")
                measured("daily allowance used up" if daily else "rate limited")
                self.state.rest(model, _seconds_to_pacific_midnight() if daily else RATE_LIMIT_REST)
                continue
            if resp.status_code != 200:
                measured(f"HTTP {resp.status_code}")
                self.state.rest(model, _seconds_to_pacific_midnight() if resp.status_code in (403, 404)
                                else BUSY_REST if resp.status_code in BUSY_STATUSES else COOLDOWN)
                continue
            text = reply_text(body)
            if not text.strip():
                measured("empty reply")
                self.state.rest(model, 120)
                continue
            measured("ok")
            usage = body.get("usageMetadata") or {}
            return (text, label, int(usage.get("promptTokenCount") or 0),
                    int(usage.get("candidatesTokenCount") or 0), tried)
        raise GoogleUnavailable("no Google model could take the call" + (f" (tried {', '.join(tried)})"
                                                                          if tried else ""))

    async def list_models(self) -> list[str]:
        """Model ids this key can call with generateContent (for the setup check)."""
        resp = await self.client.get(f"{API}/models", headers={"x-goog-api-key": self.api_key},
                                     params={"pageSize": 1000})
        resp.raise_for_status()
        return sorted(m["name"].removeprefix("models/") for m in resp.json().get("models", [])
                      if "generateContent" in (m.get("supportedGenerationMethods") or []))
