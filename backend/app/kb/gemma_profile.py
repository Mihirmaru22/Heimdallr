"""Tier 2 + Tier 3 (2, 4c) Gemma 4 + Groq profile extraction and 300-company Sonnet benchmark.

Strictly isolated from teacher labels: writes only to `kb.gemma_profile` with `source='gemma'`
or `source='groq:<model>'`, never into `kb.teach_label`, so weaker/cheap model outputs never
pollute teacher training sets.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import random
import re
import threading
import time
import traceback
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from app.config import get_settings
from app.kb import loop_resilience
from app.kb.teach import PAGE_CHARS, PROFILE_PAGE_CHARS, SECTORS, TAIL_CHARS, page_for_model

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS kb.gemma_profile (
    domain text PRIMARY KEY,
    model text NOT NULL,
    source text NOT NULL DEFAULT 'gemma',
    sector text,
    niche text,
    offers text,
    serves text,
    description text,
    locations text,
    people text,
    sector_confidence text,
    prompt_tokens integer,
    reply_tokens integer,
    raw text,
    error text,
    seconds real,
    labelled_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE kb.gemma_profile ADD COLUMN IF NOT EXISTS sector_confidence text;
ALTER TABLE kb.gemma_profile ADD COLUMN IF NOT EXISTS hiring_status text;
ALTER TABLE kb.gemma_profile ADD COLUMN IF NOT EXISTS open_roles integer;
ALTER TABLE kb.gemma_profile ADD COLUMN IF NOT EXISTS job_ads text;
ALTER TABLE kb.gemma_profile ADD COLUMN IF NOT EXISTS retry_count integer NOT NULL DEFAULT 0;
"""

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
EVAL_FLAG_PATH: str | None = None  # override for tests; otherwise settings.eval_flag_path
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_DAILY_REQUEST_CAP = 95
GROQ_TPM_LIMIT = 7_200
GROQ_RPM_LIMIT = 20
GROQ_TEAM_MODEL = "openai/gpt-oss-120b"
GROQ_MODEL_PARAMS: dict[str, dict[str, Any]] = {
    "openai/gpt-oss-120b": {"reasoning_effort": "low", "response_format": {"type": "json_object"}},
    "qwen/qwen3.8-27b": {"reasoning_effort": "none", "response_format": {"type": "json_object"}},
    "openai/gpt-oss-20b": {"reasoning_effort": "low", "response_format": {"type": "json_object"}},
}
SECTOR_LIST = sorted(SECTORS)
SECTOR_CANON = {s.lower(): s for s in SECTOR_LIST}
EMPTY_TOKENS = {"", "none", "null", "n/a", "na", "unknown", "not specified", "not mentioned"}

BENCH_PROMPT = """You extract structured company profile fields strictly from the website pages below.
Return ONLY a single valid JSON object (no commentary) with these exact keys:

- "sector": MUST be one exact string from this list (or null only if completely impossible):
  {sectors}
- "niche": concise 3-6 word lowercase company type (e.g. "commercial roofing contractor", "b2b payroll software").
- "offers": semicolon-separated lowercase products/services offered
  (e.g. "roof repair; waterproofing; solar installation").
- "serves": semicolon-separated lowercase buyer types served
  (e.g. "commercial buildings; schools"), or null if unclear.
- "description": concise 1-2 sentence third-person neutral summary of what the company does
  (at most 20 words).
- "locations": semicolon-separated "City, COUNTRY" or branch offices mentioned
  (e.g. "Austin, US; Dallas, US"), or null if none found.
- "people": semicolon-separated "Full Name (Role)" of executives explicitly named
  (e.g. "Jane Doe (CEO); John Smith (Director)"), or null if none named.
- "hiring_status": "open_roles" if careers/job text lists open jobs, "no_open_roles" if careers
  page states no openings, else "unknown".
- "open_roles": integer count of listed open positions (0 if no_open_roles), or null if "unknown".
- "job_ads": semicolon-separated job titles listed
  (e.g. "Backend Engineer; Account Executive"), or null if none.

Only state facts supported by the provided text.

Company: {name} | Domain: {domain} | Country: {iso2} | PDL hint: {industry}
{pages}"""


@dataclass(frozen=True)
class GemmaProfile:
    sector: str | None
    niche: str | None
    offers: str | None
    serves: str | None
    description: str | None
    locations: str | None
    people: str | None
    raw: str
    hiring_status: str = "unknown"
    open_roles: int | None = None
    job_ads: str | None = None


def normalize_hiring_fields(
    raw_status: Any, raw_count: Any, raw_ads: Any
) -> tuple[str, int | None, str | None]:
    """Normalize Gemma hiring outputs strictly into (open_roles|no_open_roles|unknown, count, job_ads)."""
    ads = _clean_text(raw_ads)
    count: int | None = None
    if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool) and raw_count >= 0:
        count = int(raw_count)
    elif isinstance(raw_count, str) and raw_count.strip().isdigit():
        count = int(raw_count.strip())
    st = str(raw_status or "").strip().lower().replace(" ", "_").replace("-", "_")
    if count is not None and count > 0:
        return "open_roles", count, ads
    if st == "open_roles" or ads:
        return "open_roles", count if (count is not None and count > 0) else None, ads
    if st in ("no_open_roles", "none", "not_hiring") or count == 0 and st != "unknown":
        return "no_open_roles", 0, None
    return "unknown", None, None


def _clean_text(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, list):
        items = [str(x).strip() for x in val if str(x).strip()]
        s = "; ".join(items)
    else:
        s = " ".join(str(val).split())
    s = s.strip()
    if s.lower() in EMPTY_TOKENS:
        return None
    return s or None


def canonical_sector(raw_sector: Any) -> str | None:
    s = _clean_text(raw_sector)
    if not s:
        return None
    if s in SECTORS:
        return s
    return SECTOR_CANON.get(s.lower())


def extract_reply_text(body: dict[str, Any]) -> str:
    """Extract non-thought text parts from a Gemini/Gemma generateContent JSON response."""
    cands = body.get("candidates") or []
    parts = ((cands[0] if cands else {}).get("content") or {}).get("parts") or []
    return "".join(p.get("text") or "" for p in parts if not p.get("thought"))


def parse_gemma_profile(raw: str) -> GemmaProfile:
    """Parse Gemma JSON profile response tolerating fences or surrounding prose."""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text).strip()
    if not text.startswith("{"):
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            text = m.group(0)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Gemma output JSON is not an object")
    h_status, h_count, h_ads = normalize_hiring_fields(
        data.get("hiring_status"), data.get("open_roles"), data.get("job_ads")
    )
    return GemmaProfile(
        sector=canonical_sector(data.get("sector")),
        niche=_clean_text(data.get("niche")),
        offers=_clean_text(data.get("offers")),
        serves=_clean_text(data.get("serves")),
        description=_clean_text(data.get("description")),
        locations=_clean_text(data.get("locations")),
        people=_clean_text(data.get("people")),
        raw=raw,
        hiring_status=h_status,
        open_roles=h_count,
        job_ads=h_ads,
    )


def build_company_prompt(
    *,
    domain: str,
    name: str | None,
    iso2: str | None,
    industry: str | None,
    homepage: str,
    tail: str,
    extra_pages: dict[str, list[str]],
) -> str:
    blocks = [f"HOMEPAGE:\n{homepage}"]
    if tail and tail not in homepage:
        blocks.append(f"HOMEPAGE FOOTER:\n{tail}")
    for kind in ("about", "offers", "team", "contact", "careers", "job"):
        items = extra_pages.get(kind) or []
        if items:
            cap = 900 if kind == "careers" else (700 if kind == "job" else PROFILE_PAGE_CHARS.get(kind, 800))
            joined = " | ".join(items)[:cap]
            blocks.append(f"{kind.upper()} PAGE:\n{joined}")
    pages_text = "\n\n".join(blocks)[:8400]
    return BENCH_PROMPT.format(
        sectors=", ".join(f'"{s}"' for s in SECTOR_LIST),
        name=name or domain,
        domain=domain,
        iso2=iso2 or "?",
        industry=industry or "unknown",
        pages=pages_text,
    )


def to_gemma_request(prompt: str, max_output_tokens: int = 2048) -> dict[str, Any]:
    return {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.0,
            "maxOutputTokens": max_output_tokens,
            "thinkingConfig": {"thinkingLevel": "MINIMAL"},
        },
    }


def estimate_tokens(prompt: str) -> int:
    """Estimate prompt + concise JSON reply tokens (~0.21 tok/char + ~160 reply) without massive over-reserve."""
    return max(400, int(len(prompt) * 0.21) + 160)


class SlidingRateLimiter:
    """Per-model 60-second sliding TPM + RPM gate with failed-call refund & stagger."""

    def __init__(self, tpm: int = 14_000, rpm: int = 24) -> None:
        self.tpm = tpm
        self.rpm = rpm
        self._events: deque[tuple[float, int]] = deque()
        self._lock = asyncio.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - 60.2
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()

    async def acquire(self, est_tokens: int) -> tuple[float, float]:
        t_start = time.monotonic()
        while True:
            wait_s = 0.0
            async with self._lock:
                now = time.monotonic()
                self._prune(now)
                used_tok = sum(t for _, t in self._events)
                if len(self._events) >= self.rpm or (used_tok + est_tokens > self.tpm and self._events):
                    oldest = self._events[0][0]
                    wait_s = max(0.15, oldest + 60.2 - now) + random.uniform(0.02, 0.25)  # noqa: S311
                else:
                    self._events.append((now, est_tokens))
                    return now, now - t_start
            await asyncio.sleep(wait_s)

    async def release(self, reserved_ts: float, est_tokens: int) -> None:
        """Refund reservation only when the request never reached Google (e.g. ConnectError/DNS) or was rejected 429."""
        async with self._lock:
            for idx, (ts, tok) in enumerate(self._events):
                if ts == reserved_ts and tok == est_tokens:
                    del self._events[idx]
                    break

    async def wait_window_clear(self, min_wait: float = 5.0) -> float:
        """Return seconds until the active 60s window clears after a 429."""
        async with self._lock:
            now = time.monotonic()
            self._prune(now)
            if self._events:
                oldest = self._events[0][0]
                return max(min_wait, oldest + 60.2 - now) + random.uniform(0.2, 1.0)  # noqa: S311
            return min_wait + random.uniform(0.2, 1.0)  # noqa: S311

    async def record_actual(self, reserved_ts: float, est_tokens: int, actual_tokens: int) -> None:
        if actual_tokens <= 0:
            await self.release(reserved_ts, est_tokens)
            return
        async with self._lock:
            for idx, (ts, tok) in enumerate(self._events):
                if ts == reserved_ts and tok == est_tokens:
                    self._events[idx] = (ts, actual_tokens)
                    break


def _source_for_model(model: str) -> str:
    """Return `gemma` for Google Gemma models or `groq:<model>` for Groq models."""
    return "gemma" if model.startswith("gemma") else f"groq:{model}"


def estimate_groq_tokens(prompt: str) -> int:
    """Conservative Groq token estimate (prompt + JSON + low reasoning) for 8K TPM gate."""
    return max(400, int(len(prompt) * 0.25) + 220)


def to_groq_request(model: str, prompt: str, max_tokens: int = 1024) -> dict[str, Any]:
    """Build OpenAI-compatible Groq chat completion payload with per-model reasoning settings."""
    extra = GROQ_MODEL_PARAMS.get(model, {"response_format": {"type": "json_object"}})
    return {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        **extra,
    }


def extract_groq_reply(body: dict[str, Any]) -> tuple[str, int, int]:
    """Extract `(content, prompt_tokens, completion_tokens)` from a Groq chat response."""
    choices = body.get("choices") or []
    msg = (choices[0].get("message") or {}) if choices else {}
    raw = str(msg.get("content") or "")
    usage = body.get("usage") or {}
    return raw, int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)


class DailyRequestBudget:
    """Atomic rolling-24h request cap per model persisted to disk across chunk restarts."""

    def __init__(
        self,
        cap: int = GROQ_DAILY_REQUEST_CAP,
        path: Path | None = None,
        window_seconds: float = 86_400.0,
    ) -> None:
        self.cap = cap
        self.window_seconds = window_seconds
        if path is None:
            path = Path(get_settings().data_dir) / "groq_daily_usage.json"
        self.path = Path(path)
        self._lock = threading.Lock()

    def _load_locked(self, now: float) -> dict[str, list[float]]:
        cutoff = now - self.window_seconds
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        cleaned: dict[str, list[float]] = {}
        for mod, stamps in raw.items():
            if isinstance(stamps, list):
                valid = [float(t) for t in stamps if isinstance(t, (int, float)) and float(t) > cutoff]
                if valid:
                    cleaned[str(mod)] = valid
        return cleaned

    def _save_locked(self, data: dict[str, list[float]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, sort_keys=True))
        os.replace(tmp, self.path)

    def remaining(self, model: str, now: float | None = None) -> int:
        ts_now = time.time() if now is None else now
        with self._lock:
            data = self._load_locked(ts_now)
            return max(0, self.cap - len(data.get(model, [])))

    def try_reserve(self, model: str, now: float | None = None) -> bool:
        ts_now = time.time() if now is None else now
        with self._lock:
            data = self._load_locked(ts_now)
            stamps = data.setdefault(model, [])
            if len(stamps) >= self.cap:
                return False
            stamps.append(ts_now)
            self._save_locked(data)
            return True

    def sync_upstream_remaining(
        self, model: str, upstream_remaining: int | None, upstream_limit: int | None, now: float | None = None
    ) -> None:
        """Keep at least `upstream_limit - cap` buffer left even if external calls spent quota."""
        if upstream_remaining is None or upstream_limit is None or upstream_limit <= 0:
            return
        buffer_req = max(0, upstream_limit - self.cap)
        allowed_left = max(0, upstream_remaining - buffer_req)
        target_used = max(0, self.cap - allowed_left)
        ts_now = time.time() if now is None else now
        with self._lock:
            data = self._load_locked(ts_now)
            stamps = data.setdefault(model, [])
            if target_used > len(stamps):
                stamps.extend([ts_now] * (target_used - len(stamps)))
                self._save_locked(data)


def select_benchmark_domains(conn, limit: int = 300, seed: int = 42) -> list[str]:
    """Deterministically sample `limit` real multi-page Claude rows (recent run2 first)."""
    rows = conn.execute(
        """SELECT t.domain
           FROM kb.teach_label t
           JOIN kb.homepage h ON h.domain = t.domain AND h.found
           WHERE t.model = 'claude'
             AND t.pages_read IS NOT NULL
             AND t.real_page IS TRUE
             AND t.error IS NULL
           ORDER BY (t.labelled_at >= now() - interval '4 days') DESC,
                    md5(t.domain || ':' || %s)
           LIMIT %s""",
        (str(seed), limit),
    ).fetchall()
    return [r[0] for r in rows]


def _load_company_inputs(conn, domains: list[str]) -> list[dict[str, Any]]:
    if not domains:
        return []
    home_rows = conn.execute(
        """SELECT h.domain, h.title, h.description, h.text, p.name, p.industry, p.iso2
           FROM kb.homepage h
           LEFT JOIN LATERAL (
               SELECT name, industry, iso2 FROM kb.pdl_company c
               WHERE c.domain = h.domain ORDER BY c.sector IS NULL LIMIT 1
           ) p ON true
           WHERE h.domain = ANY(%s)""",
        (domains,),
    ).fetchall()
    extra_pages: dict[str, dict[str, list[str]]] = {}
    for dom, kind, url, title, text in conn.execute(
        "SELECT domain, kind, url, title, text FROM kb.company_page WHERE domain = ANY(%s) ORDER BY domain, url",
        (domains,),
    ).fetchall():
        cap = PROFILE_PAGE_CHARS.get(kind, 600)
        extra_pages.setdefault(dom, {}).setdefault(kind, []).append(
            " ".join(f"{url} {title or ''} {text or ''}".split())[:cap]
        )
    out = []
    by_dom = {r[0]: r for r in home_rows}
    for dom in domains:
        row = by_dom.get(dom)
        if not row:
            continue
        _, title, desc, text, name, industry, iso2 = row
        flat = " ".join((text or "").split())
        tail = flat[-TAIL_CHARS:] if len(flat) > PAGE_CHARS + TAIL_CHARS else flat[PAGE_CHARS:]
        prompt = build_company_prompt(
            domain=dom,
            name=name,
            iso2=iso2,
            industry=industry,
            homepage=page_for_model(title, desc, text),
            tail=tail,
            extra_pages=extra_pages.get(dom, {}),
        )
        out.append({"domain": dom, "prompt": prompt})
    return out


def _build_profile_result(
    *,
    model: str,
    source: str,
    raw: str,
    p_tok: int,
    r_tok: int,
    elapsed: float,
    gate_wait_total: float,
    retries: int,
    telemetry: dict[str, Any] | None,
) -> dict[str, Any]:
    if telemetry is not None:
        telemetry[model]["ok"] += 1
        telemetry[model]["lat_sum"] += elapsed
        telemetry[model]["gate_wait_sum"] += gate_wait_total
        telemetry[model]["retries"] += retries
    try:
        prof = parse_gemma_profile(raw)
    except Exception as exc:  # noqa: BLE001
        return {
            "model": model,
            "source": source,
            "prompt_tokens": p_tok,
            "reply_tokens": r_tok,
            "raw": raw,
            "error": f"parse: {exc}",
            "seconds": elapsed,
            "gate_wait_s": round(gate_wait_total, 2),
            "retries": retries,
        }
    return {
        "model": model,
        "source": source,
        "profile": prof,
        "prompt_tokens": p_tok,
        "reply_tokens": r_tok,
        "seconds": elapsed,
        "gate_wait_s": round(gate_wait_total, 2),
        "retries": retries,
    }


def _fast_5xx_delay(attempt: int) -> float:
    return min(60.0, 2.0 * (2 ** attempt)) + random.uniform(0.2, 1.0)  # noqa: S311


async def _call_gemma_once(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    prompt: str,
    limiter: SlidingRateLimiter,
    telemetry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    est_tokens = estimate_tokens(prompt)
    payload = to_gemma_request(prompt, max_output_tokens=2048)
    gate_wait_total = 0.0
    retries = 0
    for attempt in range(8):
        reserved_ts, gw = await limiter.acquire(est_tokens)
        gate_wait_total += gw
        t0 = time.monotonic()
        try:
            resp = await client.post(
                f"{API_BASE}/models/{model}:generateContent",
                json=payload,
                headers={"x-goog-api-key": api_key},
            )
        except httpx.HTTPError as exc:
            # Google may still charge input tokens on ReadTimeout/post-connect errors; refund only if never connected.
            if isinstance(exc, httpx.ConnectError):
                await limiter.release(reserved_ts, est_tokens)
            if telemetry is not None:
                telemetry[model]["timeouts"] += 1
            if attempt < 7:
                retries += 1
                await asyncio.sleep(loop_resilience.safe_backoff_seconds(attempt, base=4.0, cap=600.0))
                continue
            return {
                "model": model,
                "source": "gemma",
                "error": f"{type(exc).__name__}: {exc}",
                "seconds": round(time.monotonic() - t0, 2),
                "gate_wait_s": round(gate_wait_total, 2),
                "retries": retries,
            }
        elapsed = round(time.monotonic() - t0, 2)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code == 429:
            await limiter.release(reserved_ts, est_tokens)
            if telemetry is not None:
                telemetry[model]["http_429"] += 1
            msg = str((body.get("error") or {}).get("message", ""))
            if "per day" in msg.lower():
                return {
                    "model": model,
                    "source": "gemma",
                    "error": f"daily limit hit: {msg[:120]}",
                    "seconds": elapsed,
                    "gate_wait_s": round(gate_wait_total, 2),
                    "retries": retries,
                }
            if attempt < 7:
                retries += 1
                delay = await limiter.wait_window_clear(min_wait=5.0)
                ra = resp.headers.get("retry-after", "")
                try:
                    delay = max(delay, min(600.0, float(ra)))
                except ValueError:
                    pass
                await asyncio.sleep(delay)
                continue
            return {
                "model": model,
                "source": "gemma",
                "error": f"HTTP 429: {msg[:120]}",
                "seconds": elapsed,
                "gate_wait_s": round(gate_wait_total, 2),
                "retries": retries,
            }
        if resp.status_code != 200:
            # Do not refund on 503/5xx: Google charges input tokens for 503s. Fast retry with 3-try cap on 503.
            if telemetry is not None and resp.status_code == 503:
                telemetry[model]["http_503"] += 1
            msg = str((body.get("error") or {}).get("message", ""))[:120]
            max_5xx_tries = 3 if resp.status_code == 503 else 7
            if resp.status_code >= 500 and attempt < max_5xx_tries:
                retries += 1
                await asyncio.sleep(_fast_5xx_delay(attempt))
                continue
            return {
                "model": model,
                "source": "gemma",
                "error": f"HTTP {resp.status_code}: {msg}",
                "seconds": elapsed,
                "gate_wait_s": round(gate_wait_total, 2),
                "retries": retries,
            }

        usage = body.get("usageMetadata") or {}
        p_tok = int(usage.get("promptTokenCount") or 0)
        r_tok = int(usage.get("candidatesTokenCount") or 0) + int(usage.get("thoughtsTokenCount") or 0)
        tot_tok = int(usage.get("totalTokenCount") or (p_tok + r_tok))
        await limiter.record_actual(reserved_ts, est_tokens, tot_tok)
        return _build_profile_result(
            model=model,
            source="gemma",
            raw=extract_reply_text(body),
            p_tok=p_tok,
            r_tok=r_tok,
            elapsed=elapsed,
            gate_wait_total=gate_wait_total,
            retries=retries,
            telemetry=telemetry,
        )
    return {"model": model, "source": "gemma", "error": "exhausted retries", "seconds": 0.0}


def _parse_int_header(headers: httpx.Headers, name: str) -> int | None:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


async def _call_groq_once(
    client: httpx.AsyncClient,
    api_key: str,
    model: str,
    prompt: str,
    limiter: SlidingRateLimiter,
    budget: DailyRequestBudget,
    telemetry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    source = _source_for_model(model)
    est_tokens = estimate_groq_tokens(prompt)
    payload = to_groq_request(model, prompt)
    gate_wait_total = 0.0
    retries = 0
    for attempt in range(4):
        if not budget.try_reserve(model):
            return {
                "model": model,
                "source": source,
                "error": f"daily limit hit: reached {budget.cap}/day budget",
                "attempted": attempt > 0,
                "seconds": 0.0,
                "gate_wait_s": round(gate_wait_total, 2),
                "retries": retries,
            }
        reserved_ts, gw = await limiter.acquire(est_tokens)
        gate_wait_total += gw
        t0 = time.monotonic()
        try:
            resp = await client.post(
                GROQ_API_URL,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}"},
            )
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.ConnectError):
                await limiter.release(reserved_ts, est_tokens)
            if telemetry is not None:
                telemetry[model]["timeouts"] += 1
            if attempt < 3:
                retries += 1
                await asyncio.sleep(_fast_5xx_delay(attempt))
                continue
            return {
                "model": model,
                "source": source,
                "attempted": True,
                "error": f"{type(exc).__name__}: {exc}",
                "seconds": round(time.monotonic() - t0, 2),
                "gate_wait_s": round(gate_wait_total, 2),
                "retries": retries,
            }
        elapsed = round(time.monotonic() - t0, 2)
        rem_req = _parse_int_header(resp.headers, "x-ratelimit-remaining-requests")
        lim_req = _parse_int_header(resp.headers, "x-ratelimit-limit-requests")
        budget.sync_upstream_remaining(model, rem_req, lim_req)
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code == 429:
            await limiter.release(reserved_ts, est_tokens)
            if telemetry is not None:
                telemetry[model]["http_429"] += 1
            msg = str((body.get("error") or {}).get("message", ""))
            if "per day" in msg.lower() or "requests per day" in msg.lower() or rem_req == 0:
                budget.sync_upstream_remaining(model, 0, lim_req or 100)
                return {
                    "model": model,
                    "source": source,
                    "attempted": True,
                    "error": f"daily limit hit: {msg[:120]}",
                    "seconds": elapsed,
                    "gate_wait_s": round(gate_wait_total, 2),
                    "retries": retries,
                }
            if attempt < 3:
                retries += 1
                delay = await limiter.wait_window_clear(min_wait=5.0)
                ra = resp.headers.get("retry-after", "")
                try:
                    delay = max(delay, min(120.0, float(ra)))
                except ValueError:
                    pass
                await asyncio.sleep(delay)
                continue
            return {
                "model": model,
                "source": source,
                "attempted": True,
                "error": f"HTTP 429: {msg[:120]}",
                "seconds": elapsed,
                "gate_wait_s": round(gate_wait_total, 2),
                "retries": retries,
            }
        if resp.status_code != 200:
            if telemetry is not None and resp.status_code == 503:
                telemetry[model]["http_503"] += 1
            msg = str((body.get("error") or {}).get("message", ""))[:120]
            if resp.status_code >= 500 and attempt < 3:
                retries += 1
                await asyncio.sleep(_fast_5xx_delay(attempt))
                continue
            return {
                "model": model,
                "source": source,
                "attempted": True,
                "error": f"HTTP {resp.status_code}: {msg}",
                "seconds": elapsed,
                "gate_wait_s": round(gate_wait_total, 2),
                "retries": retries,
            }
        raw, p_tok, r_tok = extract_groq_reply(body)
        await limiter.record_actual(reserved_ts, est_tokens, p_tok + r_tok)
        out = _build_profile_result(
            model=model,
            source=source,
            raw=raw,
            p_tok=p_tok,
            r_tok=r_tok,
            elapsed=elapsed,
            gate_wait_total=gate_wait_total,
            retries=retries,
            telemetry=telemetry,
        )
        out["attempted"] = True
        return out
    return {"model": model, "source": source, "attempted": True, "error": "exhausted retries", "seconds": 0.0}


async def _run_gemma_items(
    items: list[dict[str, Any]],
    models: list[str],
    api_key: str,
    save_fn,
    workers_by_model: dict[str, int] | None = None,
    deadline_wall: float | None = None,
    *,
    groq_models: list[str] | None = None,
    groq_api_key: str = "",
    team_items: list[dict[str, Any]] | None = None,
    groq_budget: DailyRequestBudget | None = None,
) -> list[dict[str, Any]]:
    normal_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    for it in items:
        normal_queue.put_nowait(it)
    team_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    for it in team_items or []:
        team_queue.put_nowait(it)

    results: list[dict[str, Any]] = []
    budget = groq_budget or DailyRequestBudget(cap=GROQ_DAILY_REQUEST_CAP)
    active_groq = [m for m in (groq_models or []) if m and budget.remaining(m) > 0] if groq_api_key else []
    all_models = [*models, *active_groq]
    limiters = {m: SlidingRateLimiter(tpm=14_000, rpm=24) for m in models}
    for m in active_groq:
        limiters[m] = SlidingRateLimiter(tpm=GROQ_TPM_LIMIT, rpm=GROQ_RPM_LIMIT)

    exhausted: set[str] = set()
    telemetry = {
        m: {"ok": 0, "http_429": 0, "http_503": 0, "timeouts": 0, "retries": 0, "lat_sum": 0.0, "gate_wait_sum": 0.0}
        for m in all_models
    }
    wmap = dict(workers_by_model or {})
    for m in models:
        wmap.setdefault(m, 4 if "26b" in m else 3)
    for m in active_groq:
        wmap.setdefault(m, 2)
    total_target = len(items) + len(team_items or [])

    def _should_stop(model: str, is_groq: bool) -> bool:
        if (
            model in exhausted
            or (deadline_wall and time.time() >= deadline_wall)
            or os.path.exists(EVAL_FLAG_PATH or get_settings().eval_flag_path)
        ):
            return True
        return bool(is_groq and budget.remaining(model) <= 0)

    def _pop_next(model: str, is_groq: bool) -> tuple[dict[str, Any] | None, asyncio.Queue[dict[str, Any]]]:
        if is_groq and model == GROQ_TEAM_MODEL and not team_queue.empty():
            try:
                return team_queue.get_nowait(), team_queue
            except asyncio.QueueEmpty:
                pass
        if not normal_queue.empty():
            try:
                return normal_queue.get_nowait(), normal_queue
            except asyncio.QueueEmpty:
                pass
        # Drain leftover team items with Gemma only once team model has finished/hit its daily cap.
        team_model_active = (
            GROQ_TEAM_MODEL in active_groq
            and GROQ_TEAM_MODEL not in exhausted
            and budget.remaining(GROQ_TEAM_MODEL) > 0
        )
        if not is_groq and not team_model_active and not team_queue.empty():
            try:
                return team_queue.get_nowait(), team_queue
            except asyncio.QueueEmpty:
                pass
        return None, normal_queue

    t_batch0 = time.monotonic()
    async with httpx.AsyncClient(timeout=90.0) as client:
        async def worker(model: str, is_groq: bool) -> None:
            limiter = limiters[model]
            while True:
                if _should_stop(model, is_groq):
                    return
                it, src_queue = _pop_next(model, is_groq)
                if it is None:
                    return
                dom = it.get("domain", "?")
                try:
                    if is_groq:
                        res = await _call_groq_once(
                            client, groq_api_key, model, it["prompt"], limiter, budget, telemetry
                        )
                    else:
                        res = await _call_gemma_once(client, api_key, model, it["prompt"], limiter, telemetry)
                    res["domain"] = dom
                    if (res.get("error") or "").startswith("daily limit hit"):
                        exhausted.add(model)
                        if is_groq and not res.get("attempted"):
                            src_queue.put_nowait(it)
                            return
                        if any(m not in exhausted for m in all_models):
                            src_queue.put_nowait(it)
                            return
                        save_fn(res)
                        results.append(res)
                        return
                    save_fn(res)
                    results.append(res)
                    if len(results) % 50 == 0:
                        print(f"  [gemma_218k] progress {len(results):,}/{total_target:,}", flush=True)
                except Exception as exc:  # noqa: BLE001 - isolate single domain failure
                    tb = traceback.format_exc()
                    print(f"  [gemma_218k] FAIL domain={dom}: {type(exc).__name__}: {exc}", flush=True)
                    err_res = {
                        "domain": dom,
                        "model": model,
                        "source": _source_for_model(model),
                        "error": f"{type(exc).__name__}: {exc}",
                        "traceback": tb,
                    }
                    try:
                        save_fn(err_res)
                    except Exception:  # noqa: BLE001, S110
                        pass
                    results.append(err_res)
                finally:
                    src_queue.task_done()

        tasks = [worker(m, False) for m in models for _ in range(max(1, wmap.get(m, 3)))]
        tasks.extend(worker(m, True) for m in active_groq for _ in range(max(1, wmap.get(m, 2))))
        await asyncio.gather(*tasks)

    mins = max(0.01, (time.monotonic() - t_batch0) / 60.0)
    for m, st in telemetry.items():
        if st["ok"] or st["http_429"] or st["http_503"] or st["timeouts"]:
            n_ok = max(1, st["ok"])
            print(
                f"  [telemetry] {m}: {st['ok']} ok ({st['ok']/mins:.2f}/min) | "
                f"avg_lat={st['lat_sum']/n_ok:.2f}s gate_wait={st['gate_wait_sum']:.1f}s "
                f"(avg={st['gate_wait_sum']/n_ok:.2f}s) | 429={st['http_429']} "
                f"503={st['http_503']} to={st['timeouts']} retries={st['retries']}",
                flush=True,
            )
    return results


def _split_items(val: str | None) -> list[str]:
    if not val:
        return []
    return [" ".join(part.lower().split()) for part in re.split(r"[;\n]+", val) if part.strip()]


def _person_names(val: str | None) -> set[str]:
    names: set[str] = set()
    for seg in _split_items(val):
        name = re.sub(r"\([^)]*\)", "", seg).strip(" ,-|–—")
        if name:
            names.add(name)
    return names


def _item_prf(gold_items: set[str], pred_items: set[str]) -> tuple[float | None, float | None, float | None]:
    if not gold_items and not pred_items:
        return None, None, None
    if not gold_items:
        return 0.0, None, 0.0
    if not pred_items:
        return None, 0.0, 0.0
    tp = len(gold_items & pred_items)
    p = tp / len(pred_items) if pred_items else 0.0
    r = tp / len(gold_items) if gold_items else 0.0
    f1 = (2 * p * r / (p + r)) if (p + r) > 0 else 0.0
    return p, r, f1


def _location_tokens(val: str | None) -> set[str]:
    cities: set[str] = set()
    for seg in _split_items(val):
        city = seg.split(",")[0].strip()
        if city:
            cities.add(city)
    return cities


def _cosine_batch(pairs: list[tuple[str, str]], encoder) -> list[float]:
    if not pairs or encoder is None:
        return []
    left = [a for a, _ in pairs]
    right = [b for _, b in pairs]
    emb_a = list(encoder.embed(left))
    emb_b = list(encoder.embed(right))
    sims: list[float] = []
    for a, b in zip(emb_a, emb_b, strict=True):
        na = math.sqrt(sum(float(x) * float(x) for x in a)) or 1.0
        nb = math.sqrt(sum(float(y) * float(y) for y in b)) or 1.0
        sims.append(sum(float(x) * float(y) for x, y in zip(a, b, strict=True)) / (na * nb))
    return sims


def build_comparison_report(rows: list[dict[str, Any]], use_embeddings: bool = True) -> str:
    """Compare Gemma vs Sonnet rows across all 7 fields and return a markdown report."""
    ok = [r for r in rows if not r["g_error"]]
    errs = [r for r in rows if r["g_error"]]
    encoder = None
    if use_embeddings and ok:
        try:
            from fastembed import TextEmbedding

            encoder = TextEmbedding("sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
        except Exception:  # noqa: BLE001
            encoder = None

    def section(subset: list[dict[str, Any]], title: str) -> list[str]:
        n = len(subset)
        lines = [f"## {title} ({n} completed)"]
        if not n:
            return lines + ["No rows.", ""]

        sec_both = [r for r in subset if r["c_sector"] and r["g_sector"]]
        sec_exact = sum(1 for r in sec_both if r["c_sector"] == r["g_sector"])
        sec_valid = sum(1 for r in subset if r["g_sector"] in SECTORS)
        conf = Counter((r["c_sector"], r["g_sector"]) for r in sec_both if r["c_sector"] != r["g_sector"])

        lines.append("")
        lines.append("| Field | Sonnet Fill | Gemma Fill | Agreement / Quality |")
        lines.append("| --- | ---: | ---: | --- |")
        c_sec_n = sum(1 for r in subset if r["c_sector"])
        g_sec_n = sum(1 for r in subset if r["g_sector"])
        lines.append(
            f"| `sector` | {c_sec_n}/{n} ({100*c_sec_n/n:.1f}%) | {g_sec_n}/{n} ({100*g_sec_n/n:.1f}%) | "
            f"exact {sec_exact}/{len(sec_both)} ({100*sec_exact/max(1,len(sec_both)):.1f}%), "
            f"valid-enum {sec_valid}/{n} |"
        )

        for field_name in ("niche", "offers", "serves", "description"):
            c_cnt = sum(1 for r in subset if r[f"c_{field_name}"])
            g_cnt = sum(1 for r in subset if r[f"g_{field_name}"])
            pairs = [
                (r[f"c_{field_name}"], r[f"g_{field_name}"])
                for r in subset
                if r[f"c_{field_name}"] and r[f"g_{field_name}"]
            ]
            sims = _cosine_batch(pairs, encoder)
            if sims:
                mean_sim = sum(sims) / len(sims)
                med_sim = sorted(sims)[len(sims) // 2]
                ge70 = sum(1 for s in sims if s >= 0.70)
                qual = (
                    f"embed cos mean {mean_sim:.3f}, median {med_sim:.3f}, "
                    f">=0.70: {ge70}/{len(sims)} ({100*ge70/len(sims):.1f}%)"
                )
            else:
                qual = f"shared non-empty {len(pairs)}"
            if field_name == "description" and pairs:
                c_w = sum(len(a.split()) for a, _ in pairs) / len(pairs)
                g_w = sum(len(b.split()) for _, b in pairs) / len(pairs)
                qual += f"; avg words {g_w:.1f} vs Sonnet {c_w:.1f}"
            lines.append(
                f"| `{field_name}` | {c_cnt}/{n} ({100*c_cnt/n:.1f}%) | {g_cnt}/{n} ({100*g_cnt/n:.1f}%) | {qual} |"
            )

        for field_name, tok_fn in (("locations", _location_tokens), ("people", _person_names)):
            c_cnt = sum(1 for r in subset if r[f"c_{field_name}"])
            g_cnt = sum(1 for r in subset if r[f"g_{field_name}"])
            precs, recs, f1s = [], [], []
            extra_on_null = 0
            for r in subset:
                g_tok = tok_fn(r[f"c_{field_name}"])
                p_tok = tok_fn(r[f"g_{field_name}"])
                if not g_tok and p_tok:
                    extra_on_null += 1
                if g_tok:
                    p, rec, f1 = _item_prf(g_tok, p_tok)
                    if p is not None:
                        precs.append(p)
                    if rec is not None:
                        recs.append(rec)
                    if f1 is not None:
                        f1s.append(f1)
            avg_p = sum(precs) / len(precs) if precs else math.nan
            avg_r = sum(recs) / len(recs) if recs else math.nan
            avg_f1 = sum(f1s) / len(f1s) if f1s else math.nan
            lines.append(
                f"| `{field_name}` | {c_cnt}/{n} ({100*c_cnt/n:.1f}%) | {g_cnt}/{n} ({100*g_cnt/n:.1f}%) | "
                f"on Sonnet>0 ({len(recs)}): P={avg_p:.2f} R={avg_r:.2f} F1={avg_f1:.2f}; "
                f"extra when Sonnet empty: {extra_on_null} |"
            )

        avg_sec = sum(r["seconds"] or 0.0 for r in subset) / n
        avg_pt = sum(r["prompt_tokens"] or 0 for r in subset) / n
        avg_rt = sum(r["reply_tokens"] or 0 for r in subset) / n
        lines.append("")
        lines.append(
            f"Latency/tokens: avg {avg_sec:.2f}s/company, "
            f"prompt {avg_pt:.0f} tok, reply+thought {avg_rt:.0f} tok."
        )
        if conf:
            lines.append("")
            lines.append("Top `sector` mismatches (`Sonnet` -> `Gemma`):")
            for (cs, gs), cnt in conf.most_common(10):
                lines.append(f"- `{cs}` -> `{gs}`: {cnt}")
        lines.append("")
        return lines

    report = ["# Gemma 4 vs Sonnet 300-Company Profile Benchmark", ""]
    report.append(f"Total target rows: {len(rows)} | Succeeded: {len(ok)} | Errors: {len(errs)}")
    if errs:
        ec = Counter(r["g_error"] for r in errs)
        report.append("Error breakdown: " + ", ".join(f"{k} ({v})" for k, v in ec.most_common(5)))
    report.append("")
    report.extend(section(ok, "Overall (All Models Combined)"))
    for m in sorted({r["model"] for r in ok if r["model"]}):
        report.extend(section([r for r in ok if r["model"] == m], f"Model: `{m}`"))

    report.append("## Sample Side-by-Side Comparisons")
    mismatches = [r for r in ok if r["c_sector"] and r["g_sector"] and r["c_sector"] != r["g_sector"]][:6]
    matches_with_people = [r for r in ok if r["c_sector"] == r["g_sector"] and (r["c_people"] or r["g_people"])][:6]
    for r in mismatches + matches_with_people:
        report.append(f"### {r['domain']} (`{r['model']}`)")
        report.append(f"- `sector`: Sonnet=`{r['c_sector']}` | Gemma=`{r['g_sector']}`")
        report.append(f"- `niche`: Sonnet=`{r['c_niche']}` | Gemma=`{r['g_niche']}`")
        report.append(f"- `serves`: Sonnet=`{r['c_serves']}` | Gemma=`{r['g_serves']}`")
        report.append(f"- `locations`: Sonnet=`{r['c_locations']}` | Gemma=`{r['g_locations']}`")
        report.append(f"- `people`: Sonnet=`{r['c_people']}` | Gemma=`{r['g_people']}`")
        report.append("")
    return "\n".join(report)


def _save_result(conn, res: dict[str, Any]) -> None:
    prof: GemmaProfile | None = res.get("profile")
    dom = res["domain"]
    source = str(res.get("source") or _source_for_model(str(res.get("model") or "")))
    err = res.get("error")
    if err:
        loop_resilience.record_failure(conn, "gemma_218k", dom, err, tb=res.get("traceback"), max_attempts=3)
    else:
        loop_resilience.clear_failure(conn, "gemma_218k", dom)
    conn.execute(
        """INSERT INTO kb.gemma_profile (
               domain, model, source, sector, niche, offers, serves, description,
               locations, people, hiring_status, open_roles, job_ads,
               prompt_tokens, reply_tokens, raw, error, seconds, retry_count, labelled_at
           ) VALUES (
               %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()
           )
           ON CONFLICT (domain) DO UPDATE SET
               model = EXCLUDED.model, source = EXCLUDED.source,
               sector = EXCLUDED.sector, niche = EXCLUDED.niche, offers = EXCLUDED.offers,
               serves = EXCLUDED.serves, description = EXCLUDED.description,
               locations = EXCLUDED.locations, people = EXCLUDED.people,
               hiring_status = EXCLUDED.hiring_status,
               open_roles = EXCLUDED.open_roles,
               job_ads = EXCLUDED.job_ads,
               prompt_tokens = EXCLUDED.prompt_tokens, reply_tokens = EXCLUDED.reply_tokens,
               raw = EXCLUDED.raw, error = EXCLUDED.error, seconds = EXCLUDED.seconds,
               labelled_at = now()
           WHERE kb.gemma_profile.error IS NOT NULL""",
        (
            res["domain"],
            res["model"],
            source,
            prof.sector if prof else None,
            prof.niche if prof else None,
            prof.offers if prof else None,
            prof.serves if prof else None,
            prof.description if prof else None,
            prof.locations if prof else None,
            prof.people if prof else None,
            prof.hiring_status if prof else None,
            prof.open_roles if prof else None,
            prof.job_ads if prof else None,
            res.get("prompt_tokens"),
            res.get("reply_tokens"),
            prof.raw if prof else res.get("raw"),
            res.get("error"),
            res.get("seconds"),
            1 if err else 0,
        ),
    )


def select_profile_targets(
    conn,
    limit: int = 500,
    skip_claude: bool = True,
    *,
    require_team_page: bool = False,
    exclude_domains: list[str] | None = None,
    shard_idx: int | None = None,
    shard_total: int = 1,
) -> list[str]:
    """Select pending real-company homepages (`51-500` in GB/IN/US first) for extraction."""
    if limit <= 0:
        return []
    clauses: list[str] = []
    params: list[Any] = []
    if skip_claude:
        clauses.append(
            """AND NOT EXISTS (
                SELECT 1 FROM kb.teach_label t
                WHERE t.domain = l.domain AND t.model = 'claude'
                  AND t.pages_read IS NOT NULL AND t.real_page IS TRUE AND t.error IS NULL
            )"""
        )
    if require_team_page:
        clauses.append(
            """AND EXISTS (
                SELECT 1 FROM kb.company_page cp
                WHERE cp.domain = l.domain AND cp.kind = 'team'
                  AND length(trim(coalesce(cp.text, ''))) > 0
            )"""
        )
    if exclude_domains:
        clauses.append("AND NOT (l.domain = ANY(%s))")
        params.append(exclude_domains)
    if shard_total > 1 and shard_idx is not None:
        clauses.append("AND abs(hashtext(l.domain)) %% %s = %s")
        params.extend([shard_total, shard_idx])
    params.append(limit)
    extra_sql = "\n              ".join(clauses)
    rows = conn.execute(
        f"""SELECT l.domain
            FROM kb.company_label l
            JOIN kb.homepage h ON h.domain = l.domain AND h.found
            LEFT JOIN LATERAL (
                SELECT iso2, size FROM kb.pdl_company c
                WHERE c.domain = l.domain ORDER BY c.sector IS NULL LIMIT 1
            ) p ON true
            WHERE l.real_page IS TRUE
              AND NOT EXISTS (
                  SELECT 1 FROM kb.gemma_profile g
                  WHERE g.domain = l.domain
                    AND (g.error IS NULL OR g.retry_count >= 3 OR (
                        g.error NOT LIKE 'HTTP 503%%'
                        AND g.error NOT LIKE 'HTTP 429%%'
                        AND g.error NOT LIKE 'ReadTimeout%%'
                    ))
              )
              {extra_sql}
            ORDER BY (p.size = '201-500') DESC NULLS LAST,
                     (p.iso2 = ANY(ARRAY['GB', 'IN', 'US', 'DE', 'FR', 'SE', 'NO', 'DK', 'FI'])) DESC NULLS LAST,
                     (p.iso2 = ANY(ARRAY['GB', 'IN', 'US'])) DESC NULLS LAST,
                     (coalesce(nullif(regexp_replace(split_part(p.size, '-', 1),
                         '[^0-9]', '', 'g'), '')::int, 0) BETWEEN 51 AND 500) DESC,
                     coalesce(nullif(regexp_replace(split_part(p.size, '-', 1),
                         '[^0-9]', '', 'g'), '')::int, 0) DESC,
                     l.domain
            LIMIT %s""",  # noqa: S608
        tuple(params),
    ).fetchall()
    return [r[0] for r in rows]


def sync_sector_confidence(conn, domains: list[str] | None = None) -> dict[str, int]:
    """Mark `high confidence` where classifier `sector` == extracted `sector`, else `review`."""
    has_sector = conn.execute(
        """SELECT 1 FROM information_schema.columns
           WHERE table_schema = 'kb' AND table_name = 'company_label' AND column_name = 'sector'"""
    ).fetchone()
    if not has_sector:
        return {"high_confidence": 0, "review": 0}
    dom_filter = "AND g.domain = ANY(%s)" if domains else ""
    params = (domains,) if domains else ()
    conn.execute(
        f"""UPDATE kb.gemma_profile g
            SET sector_confidence = CASE
                WHEN l.sector = g.sector THEN 'high confidence'
                ELSE 'review'
            END
            FROM kb.company_label l
            WHERE l.domain = g.domain
              AND g.error IS NULL
              AND g.sector IS NOT NULL
              AND l.sector IS NOT NULL
              {dom_filter}""",  # noqa: S608
        params,
    )
    rows = conn.execute(
        f"""SELECT sector_confidence, count(*)
            FROM kb.gemma_profile g
            WHERE g.error IS NULL AND sector_confidence IS NOT NULL {dom_filter}
            GROUP BY 1""",  # noqa: S608
        params,
    ).fetchall()
    counts = dict(rows)
    return {
        "high_confidence": int(counts.get("high confidence", 0)),
        "review": int(counts.get("review", 0)),
    }


def _ist_deadline(stop_ist: str | None) -> float | None:
    if not stop_ist:
        return None
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    ist = ZoneInfo("Asia/Kolkata")
    hh, mm = (int(x) for x in stop_ist.split(":"))
    now = datetime.now(ist)
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target.timestamp()


def _resolve_groq_key(settings) -> str:
    cfg_key = getattr(settings, "groq_api_key", None)
    val = cfg_key.get_secret_value().strip() if cfg_key is not None else ""
    return val or os.environ.get("GROQ_API_KEY", "").strip()


def run_gemma_profiles(
    conn,
    *,
    limit: int = 500,
    models: list[str] | None = None,
    skip_claude: bool = True,
    stop_ist: str | None = None,
    groq_models: list[str] | None = None,
    shard_idx: int | None = None,
    shard_total: int = 1,
) -> dict[str, Any]:
    """Run isolated Gemma 4 + Groq extraction on real company pages (26b + team-prioritized Groq)."""
    s = get_settings()
    api_key = s.google_ai_api_key.get_secret_value().strip()
    if not api_key:
        raise RuntimeError("WEBDATA_GOOGLE_AI_API_KEY is not configured")
    chosen = [m.strip() for m in (models or ["gemma-4-26b-a4b-it", "gemma-4-31b-it"]) if m.strip()]
    groq_key = _resolve_groq_key(s)
    if groq_models is None:
        raw_groq = list(getattr(s, "groq_models", []) or []) if groq_key else []
    else:
        raw_groq = list(groq_models)
    chosen_groq = [m.strip() for m in raw_groq if m.strip()] if groq_key else []

    conn.execute(SCHEMA_SQL)
    budget = DailyRequestBudget(cap=GROQ_DAILY_REQUEST_CAP)
    team_domains: list[str] = []
    if GROQ_TEAM_MODEL in chosen_groq and budget.remaining(GROQ_TEAM_MODEL) > 0:
        team_limit = min(limit, budget.remaining(GROQ_TEAM_MODEL))
        team_domains = select_profile_targets(
            conn,
            limit=team_limit,
            skip_claude=skip_claude,
            require_team_page=True,
            shard_idx=shard_idx,
            shard_total=shard_total,
        )
    domains = select_profile_targets(
        conn,
        limit=limit,
        skip_claude=skip_claude,
        exclude_domains=team_domains or None,
        shard_idx=shard_idx,
        shard_total=shard_total,
    )
    team_items = _load_company_inputs(conn, team_domains)
    items = _load_company_inputs(conn, domains)
    t0 = time.monotonic()
    res_list: list[dict[str, Any]] = []
    if items or team_items:
        res_list = asyncio.run(
            _run_gemma_items(
                items,
                chosen,
                api_key,
                lambda res: _save_result(conn, res),
                deadline_wall=_ist_deadline(stop_ist),
                groq_models=chosen_groq,
                groq_api_key=groq_key,
                team_items=team_items,
                groq_budget=budget,
            )
        )
    all_domains = [*team_domains, *domains]
    conf = sync_sector_confidence(conn, domains=all_domains)
    per_model = Counter(r["model"] for r in res_list if not r.get("error"))
    google_set = set(chosen)
    google_results = [r for r in res_list if r.get("model") in google_set]
    google_quota_hit = any((r.get("error") or "").startswith("daily limit hit") for r in google_results)
    all_daily_exhausted = bool(google_results) and google_quota_hit and all(
        bool(r.get("error")) for r in google_results
    )
    return {
        "quota_exhausted": all_daily_exhausted,
        "selected": len(all_domains),
        "selected_team": len(team_domains),
        "processed": len(res_list),
        "succeeded": sum(1 for r in res_list if not r.get("error")),
        "errors": sum(1 for r in res_list if r.get("error")),
        "per_model": dict(per_model),
        "groq_remaining": {m: budget.remaining(m) for m in chosen_groq},
        "sector_confidence": conf,
        "elapsed_s": round(time.monotonic() - t0, 1),
    }


def run_benchmark(
    conn,
    *,
    limit: int = 300,
    seed: int = 42,
    out_path: str | None = None,
    use_embeddings: bool = True,
) -> tuple[dict[str, Any], str]:
    """Run the isolated 300-company Gemma vs Sonnet comparison and write report markdown."""
    s = get_settings()
    api_key = s.google_ai_api_key.get_secret_value().strip()
    if not api_key:
        raise RuntimeError("WEBDATA_GOOGLE_AI_API_KEY is not configured")
    models = [m for m in s.google_models if m.startswith("gemma-")]
    if not models:
        models = ["gemma-4-26b-a4b-it", "gemma-4-31b-it"]

    conn.execute(SCHEMA_SQL)
    domains = select_benchmark_domains(conn, limit=limit, seed=seed)
    done = {
        r[0]
        for r in conn.execute(
            "SELECT domain FROM kb.gemma_profile WHERE domain = ANY(%s) AND error IS NULL",
            (domains,),
        ).fetchall()
    }
    pending_domains = [d for d in domains if d not in done]
    items = _load_company_inputs(conn, pending_domains)

    t0 = time.monotonic()
    if items:
        asyncio.run(_run_gemma_items(items, models, api_key, lambda res: _save_result(conn, res)))

    paired = conn.execute(
        """SELECT t.domain, g.model,
                  t.sector, t.niche, t.offers, t.serves, t.description, t.locations, t.people,
                  g.sector, g.niche, g.offers, g.serves, g.description, g.locations, g.people,
                  g.prompt_tokens, g.reply_tokens, g.error, g.seconds
           FROM kb.teach_label t
           JOIN kb.gemma_profile g ON g.domain = t.domain
           WHERE t.model = 'claude' AND t.domain = ANY(%s)
           ORDER BY t.domain""",
        (domains,),
    ).fetchall()
    rows = [
        {
            "domain": r[0], "model": r[1],
            "c_sector": r[2], "c_niche": r[3], "c_offers": r[4], "c_serves": r[5],
            "c_description": r[6], "c_locations": r[7], "c_people": r[8],
            "g_sector": r[9], "g_niche": r[10], "g_offers": r[11], "g_serves": r[12],
            "g_description": r[13], "g_locations": r[14], "g_people": r[15],
            "prompt_tokens": r[16], "reply_tokens": r[17], "g_error": r[18], "seconds": r[19],
        }
        for r in paired
    ]
    report = build_comparison_report(rows, use_embeddings=use_embeddings)
    if out_path:
        from pathlib import Path

        Path(out_path).write_text(report, encoding="utf-8")
    stats = {
        "target": len(domains),
        "new_calls": len(items),
        "completed": sum(1 for r in rows if not r["g_error"]),
        "errors": sum(1 for r in rows if r["g_error"]),
        "elapsed_s": round(time.monotonic() - t0, 1),
    }
    return stats, report
