"""A job's model calls, per step, as the job report and the scorecard print them."""

from types import SimpleNamespace

import httpx

from app.llm.openrouter import check_daily_quota
from app.services.common import model_call_lines, model_calls, search_call_lines, search_calls


def test_the_calls_a_job_stored_are_read_back_per_step_with_the_plan_s():
    job = SimpleNamespace(id="j", schema_id="s", counters={
        "model_calls_kept": 1, "fetched": 12,
        "model_calls.proof_read.answered": 30, "model_calls.proof_read.failed": 9,
        "model_calls.second_read.answered": 2, "plan_model_calls.plan.answered": 1})
    calls, plan = model_calls(job)
    assert calls == {"proof_read": {"answered": 30, "failed": 9}, "second_read": {"answered": 2, "failed": 0}}
    assert plan == {"plan": {"answered": 1, "failed": 0}}
    lines = dict(model_call_lines(job))
    assert lines["model calls"] == "total 42: answered 33, failed 9"
    assert lines["model calls: proof_read"] == "total 39: answered 30, failed 9"
    assert lines["model calls: plan"] == "total 1: answered 1, failed 0"


def test_search_calls_are_formatted_per_service_and_quota_guard_checks_remaining():
    job = SimpleNamespace(id="j", schema_id="s", counters={
        "search_calls.keenable.answered": 40, "search_calls.keenable.failed": 2,
        "search_calls.searxng.answered": 15, "search_calls.searxng.failed": 1})
    assert search_calls(job) == {
        "keenable": {"answered": 40, "failed": 2},
        "searxng": {"answered": 15, "failed": 1},
    }
    lines = dict(search_call_lines(job))
    assert lines["search calls"] == "total 58: answered 55, failed 3"
    assert lines["search calls: keenable"] == "total 42: answered 40, failed 2"
    assert lines["search calls: searxng"] == "total 16: answered 15, failed 1"

    def mock_key(remaining: int) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"data": {"free_model_daily_requests": {
                "used": 1000 - remaining, "limit": 1000, "remaining": remaining}}})))

    ok_low, info_low = check_daily_quota("k", min_remaining=550, client=mock_key(549))
    assert not ok_low and info_low["remaining"] == 549
    ok_high, info_high = check_daily_quota("k", min_remaining=550, client=mock_key(550))
    assert ok_high and info_high["remaining"] == 550
