"""Unit tests for Tier 2/3 Gemma profile extraction and benchmark comparison."""

from __future__ import annotations

from app.kb.gemma_profile import (
    BENCH_PROMPT,
    SCHEMA_SQL,
    build_comparison_report,
    extract_reply_text,
    parse_gemma_profile,
    to_gemma_request,
)


def test_extract_reply_text_skips_thought_parts():
    body = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "Let me analyze the page...", "thought": True},
                        {"text": '{"sector": "Technology"}'},
                    ]
                }
            }
        ]
    }
    assert extract_reply_text(body) == '{"sector": "Technology"}'


def test_parse_gemma_profile_normalizes_sector_lists_and_empties():
    raw = """```json
    {
      "sector": "healthcare and pharma",
      "niche": "physical therapy clinic",
      "offers": ["injury rehab", "chiropractic care"],
      "serves": "N/A",
      "description": "Outpatient clinic providing rehabilitation services.",
      "locations": "Austin, US",
      "people": "Dr. Jane Doe (Medical Director)"
    }
    ```"""
    p = parse_gemma_profile(raw)
    assert p.sector == "Healthcare and pharma"
    assert p.niche == "physical therapy clinic"
    assert p.offers == "injury rehab; chiropractic care"
    assert p.serves is None
    assert p.locations == "Austin, US"
    assert p.people == "Dr. Jane Doe (Medical Director)"


def test_gemma_request_leaves_out_system_instruction_and_keeps_room():
    req = to_gemma_request("test prompt")
    assert "systemInstruction" not in req
    assert "responseMimeType" not in req["generationConfig"]
    assert req["generationConfig"]["maxOutputTokens"] == 2048
    assert req["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "MINIMAL"}


def test_schema_isolated_from_teach_label():
    assert "kb.gemma_profile" in SCHEMA_SQL
    assert "DEFAULT 'gemma'" in SCHEMA_SQL
    assert "teach_label" not in SCHEMA_SQL


def test_build_comparison_report_scores_sector_locations_and_people():
    rows = [
        {
            "domain": "acme.com",
            "model": "gemma-4-31b-it",
            "c_sector": "Technology",
            "c_niche": "b2b payroll software",
            "c_offers": "payroll automation; tax filing",
            "c_serves": "mid-market employers",
            "c_description": "Acme automates payroll and tax compliance.",
            "c_locations": "Austin, US; London, GB",
            "c_people": "Jane Doe (CEO); Bob Smith (CTO)",
            "g_sector": "Technology",
            "g_niche": "b2b payroll SaaS",
            "g_offers": "payroll automation; compliance",
            "g_serves": "employers",
            "g_description": "Acme provides automated payroll software.",
            "g_locations": "Austin, US",
            "g_people": "Jane Doe (Chief Executive Officer)",
            "prompt_tokens": 1400,
            "reply_tokens": 350,
            "g_error": None,
            "seconds": 2.4,
        },
        {
            "domain": "beta.co.uk",
            "model": "gemma-4-26b-a4b-it",
            "c_sector": "Manufacturing and industrial",
            "c_niche": "precision metal fabricator",
            "c_offers": "cnc machining",
            "c_serves": "aerospace OEMs",
            "c_description": "Beta machines metal components.",
            "c_locations": None,
            "c_people": None,
            "g_sector": "Aerospace and defense",
            "g_niche": "aerospace machining firm",
            "g_offers": "cnc machining",
            "g_serves": "aerospace firms",
            "g_description": "Beta supplies CNC machined parts.",
            "g_locations": "Bristol, GB",
            "g_people": "Tom Jones (Managing Director)",
            "prompt_tokens": 1300,
            "reply_tokens": 310,
            "g_error": None,
            "seconds": 2.1,
        },
    ]
    md = build_comparison_report(rows, use_embeddings=False)
    assert "exact 1/2 (50.0%)" in md
    assert "`gemma-4-31b-it`" in md
    assert "`gemma-4-26b-a4b-it`" in md
    assert "extra when Sonnet empty: 1" in md


def test_prompt_caps_description_words_and_keeps_sector_confidence_schema():
    assert "at most 20 words" in BENCH_PROMPT
    assert "sector_confidence text" in SCHEMA_SQL



def test_gemma_profile_parses_hiring_status_and_preserves_existing_rows():
    p_open = parse_gemma_profile(
        '{"sector": "Technology", "niche": "dev tools", "offers": "ci", "serves": "engineers", '
        '"description": "CI platform.", "hiring_status": "open_roles", "open_roles": 4, '
        '"job_ads": "Backend Engineer; SRE"}'
    )
    assert (p_open.hiring_status, p_open.open_roles) == ("open_roles", 4)
    assert p_open.job_ads == "Backend Engineer; SRE"

    p_zero = parse_gemma_profile(
        '{"sector": "Technology", "niche": "dev tools", "offers": "ci", "serves": "engineers", '
        '"description": "CI platform.", "hiring_status": "no_open_roles", "open_roles": 0, "job_ads": null}'
    )
    assert (p_zero.hiring_status, p_zero.open_roles, p_zero.job_ads) == ("no_open_roles", 0, None)

    p_unk = parse_gemma_profile('{"sector": "Technology", "niche": "dev tools"}')
    assert (p_unk.hiring_status, p_unk.open_roles) == ("unknown", None)
    assert "hiring_status" in BENCH_PROMPT



async def test_sliding_rate_limiter_refunds_failed_calls_and_tracks_wait():
    from app.kb.gemma_profile import SlidingRateLimiter, estimate_tokens

    assert 1500 <= estimate_tokens("x" * 6800) <= 1700
    lim = SlidingRateLimiter(tpm=3000, rpm=10)
    ts1, w1 = await lim.acquire(1600)
    assert w1 < 0.05
    await lim.release(ts1, 1600)
    # After releasing failed reservation, another 2000-token call enters immediately without blocking!
    ts2, w2 = await lim.acquire(2000)
    assert w2 < 0.05
    await lim.record_actual(ts2, 2000, 1200)
    assert sum(t for _, t in lim._events) == 1200


def test_groq_request_reply_and_source_isolation(tmp_path):
    from app.kb.gemma_profile import (
        DailyRequestBudget,
        _fast_5xx_delay,
        _source_for_model,
        extract_groq_reply,
        to_groq_request,
    )

    assert _source_for_model("gemma-4-26b-a4b-it") == "gemma"
    assert _source_for_model("openai/gpt-oss-120b") == "groq:openai/gpt-oss-120b"
    assert _source_for_model("qwen/qwen3.8-27b") == "groq:qwen/qwen3.8-27b"

    req_120 = to_groq_request("openai/gpt-oss-120b", "hello")
    assert req_120["reasoning_effort"] == "low"
    assert req_120["response_format"] == {"type": "json_object"}
    req_qwen = to_groq_request("qwen/qwen3.8-27b", "hello")
    assert req_qwen["reasoning_effort"] == "none"

    raw, pt, ct = extract_groq_reply({
        "choices": [{"message": {"content": '{"sector": "Technology"}'}}],
        "usage": {"prompt_tokens": 1400, "completion_tokens": 180},
    })
    assert "Technology" in raw
    assert (pt, ct) == (1400, 180)

    # Fast 503 backoff stays ~2-9s on attempts 0..2 instead of 20-30s
    for att in range(3):
        assert _fast_5xx_delay(att) <= 9.5

    # Persistent 95/day budget survives instance reloads and syncs upstream remaining buffer
    budget_file = tmp_path / "groq_usage.json"
    b1 = DailyRequestBudget(cap=95, path=budget_file)
    for _ in range(95):
        assert b1.try_reserve("openai/gpt-oss-120b", now=1000.0)
    assert not b1.try_reserve("openai/gpt-oss-120b", now=1001.0)
    assert b1.remaining("openai/gpt-oss-120b", now=1001.0) == 0

    b2 = DailyRequestBudget(cap=95, path=budget_file)
    assert b2.remaining("openai/gpt-oss-120b", now=2000.0) == 0
    assert b2.remaining("openai/gpt-oss-120b", now=1000.0 + 86_401.0) == 95
    b2.sync_upstream_remaining("qwen/qwen3.8-27b", upstream_remaining=5, upstream_limit=100, now=5000.0)
    assert b2.remaining("qwen/qwen3.8-27b", now=5001.0) == 0


async def test_run_gemma_items_routes_team_queue_to_120b_and_respects_95_cap(monkeypatch, tmp_path):
    from app.kb import gemma_profile
    from app.kb.gemma_profile import DailyRequestBudget, _run_gemma_items

    seen: list[tuple[str, str]] = []
    saved: list[dict] = []
    sample_prof = gemma_profile.parse_gemma_profile('{"sector":"Technology","niche":"saas"}')

    async def fake_gemma(client, api_key, model, prompt, limiter, telemetry=None):
        seen.append((model, prompt))
        return {"model": model, "source": "gemma", "profile": sample_prof}

    async def fake_groq(client, api_key, model, prompt, limiter, budget, telemetry=None):
        if not budget.try_reserve(model):
            return {"model": model, "source": f"groq:{model}", "error": "daily limit hit: cap", "attempted": False}
        seen.append((model, prompt))
        return {"model": model, "source": f"groq:{model}", "profile": sample_prof, "attempted": True}

    monkeypatch.setattr(gemma_profile, "EVAL_FLAG_PATH", str(tmp_path / "no_eval.flag"))
    monkeypatch.setattr(gemma_profile, "_call_gemma_once", fake_gemma)
    monkeypatch.setattr(gemma_profile, "_call_groq_once", fake_groq)

    budget = DailyRequestBudget(cap=2, path=tmp_path / "b.json")
    team_items = [{"domain": f"team{i}.com", "prompt": f"TEAM:{i}"} for i in range(2)]
    normal_items = [{"domain": f"norm{i}.com", "prompt": f"NORM:{i}"} for i in range(4)]

    res = await _run_gemma_items(
        normal_items,
        ["gemma-4-26b-a4b-it"],
        "gkey",
        saved.append,
        workers_by_model={"gemma-4-26b-a4b-it": 1, "openai/gpt-oss-120b": 1, "qwen/qwen3.8-27b": 1},
        groq_models=["openai/gpt-oss-120b", "qwen/qwen3.8-27b"],
        groq_api_key="grkey",
        team_items=team_items,
        groq_budget=budget,
    )
    assert len(res) == 6
    by_prompt = {prompt: model for model, prompt in seen}
    assert by_prompt["TEAM:0"] == "openai/gpt-oss-120b"
    assert by_prompt["TEAM:1"] == "openai/gpt-oss-120b"
    assert sum(1 for r in saved if r["source"] == "groq:openai/gpt-oss-120b") == 2
    assert sum(1 for r in saved if r["source"] == "groq:qwen/qwen3.8-27b") <= 2
