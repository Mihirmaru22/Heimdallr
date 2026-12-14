"""Google AI Studio as a free source of model calls, asked before OpenRouter (app/llm/google.py)."""

import httpx
import pytest

from app.config import get_settings
from app.llm import google as g
from tests.unit.test_openrouter import FREE, FakeRedis, answer, gateway


class Redis(FakeRedis):
    def incrby(self, key, n):
        self.data[key] = str(int(self.data.get(key, 0)) + n)


@pytest.fixture
def google_key(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "google_ai_api_key", type(s.google_ai_api_key)("AIza" + "x" * 35))
    monkeypatch.setattr(s, "google_models", ["gemma-4-31b-it", "gemini-3.1-flash-lite", "gemini-3-pro"])
    monkeypatch.setattr(s, "google_allow_gemini", False)
    return s


def google_reply(text="ready"):
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [
        {"text": "thinking...", "thought": True}, {"text": text}]}}],
        "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 1}})


def two_way(google_handler, openrouter_handler=None):
    from app.llm.openrouter import State

    seen = {"google": [], "openrouter": []}

    def handler(request):
        if request.url.host == "generativelanguage.googleapis.com":
            seen["google"].append(request)
            return google_handler(request)
        seen["openrouter"].append(request)
        return (openrouter_handler or (lambda r: answer(FREE["id"])))(request)

    router, _calls = gateway(handler, state=State(Redis()))
    return router, seen


def test_only_gemma_is_allowed_unless_billing_off_is_confirmed():
    assert g.allowed("gemma-4-31b-it", False)
    assert not g.allowed("gemini-3.1-flash-lite", False)
    assert g.allowed("gemini-3.1-flash-lite", True)
    assert not g.allowed("gemini-3-pro", True)  # not free even on a project with billing off


def test_gemma_gets_the_system_text_in_the_prompt_and_no_json_mode():
    msgs = [{"role": "system", "content": "Be strict."}, {"role": "user", "content": "Page text"}]
    body = g.to_request(msgs, "gemma-4-31b-it", json_mode=True, max_tokens=100, temperature=0)
    assert "systemInstruction" not in body and "responseMimeType" not in body["generationConfig"]
    assert body["contents"] == [{"role": "user", "parts": [{"text": "Be strict.\n\nPage text"}]}]
    body = g.to_request(msgs, "gemini-3.1-flash-lite", json_mode=True, max_tokens=100, temperature=0)
    assert body["systemInstruction"] == {"parts": [{"text": "Be strict."}]}
    assert body["generationConfig"]["responseMimeType"] == "application/json"


async def test_google_answers_first_with_the_key_in_a_header_and_thinking_left_out(google_key):
    router, seen = two_way(lambda r: google_reply("ready"))
    reply = await router.chat([{"role": "user", "content": "hi"}])
    assert reply.model == "google/gemma-4-31b-it" and reply.text == "ready"
    req = seen["google"][0]
    assert req.url.path.endswith("/models/gemma-4-31b-it:generateContent")
    assert "key=" not in str(req.url) and req.headers["x-goog-api-key"].startswith("AIza")
    assert not seen["openrouter"]  # no OpenRouter call, so its daily allowance is untouched
    assert all("gemini" not in str(r.url) for r in seen["google"])  # Gemini models are not allowed here


async def test_a_busy_or_failing_google_model_hands_the_call_to_openrouter(google_key):
    router, seen = two_way(lambda r: httpx.Response(429, json={"error": {"message": "Resource exhausted"}}))
    reply = await router.chat([{"role": "user", "content": "hi"}])
    assert reply.model == FREE["id"] and len(seen["google"]) == 1
    await router.chat([{"role": "user", "content": "hi"}])
    assert len(seen["google"]) == 1  # the model rests after a 429 instead of being asked again at once


async def test_per_minute_tokens_and_daily_requests_are_kept_under(google_key, monkeypatch):
    monkeypatch.setitem(g.LIMITS, "gemma", g.Limits(per_minute=100, tokens_per_minute=10_000, per_day=2))
    router, seen = two_way(lambda r: google_reply())
    for _ in range(3):
        await router.chat([{"role": "user", "content": "hi"}], max_tokens=10)
    # MIN_TOKENS of room each: 2,048 + a few, so the daily limit of 2 is what stops the third
    assert len(seen["google"]) == 2 and len(seen["openrouter"]) == 1
    big = [{"role": "user", "content": "x" * 60_000}]  # ~15,000 tokens: more than a minute's allowance
    await router.chat(big)
    assert len(seen["google"]) == 2


async def test_a_second_opinion_avoids_the_google_model_that_gave_the_first(google_key, monkeypatch):
    monkeypatch.setattr(google_key, "google_models", ["gemma-4-31b-it", "gemma-4-26b-a4b-it"])
    router, seen = two_way(lambda r: google_reply())
    reply = await router.chat([{"role": "user", "content": "hi"}], avoid="google/gemma-4-31b-it")
    assert reply.model == "google/gemma-4-26b-a4b-it"


async def test_without_a_google_key_only_openrouter_is_asked(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "google_ai_api_key", type(s.google_ai_api_key)(""))
    router, seen = two_way(lambda r: google_reply())
    reply = await router.chat([{"role": "user", "content": "hi"}])
    assert reply.model == FREE["id"] and not seen["google"]


def test_google_keys_are_redacted_from_logs():
    from app.logging_setup import redact

    assert "AIza" not in redact("calling with " + "AIza" + "B" * 35)


async def test_an_overloaded_google_model_rests_seconds_not_minutes(google_key, monkeypatch):
    rests = []
    monkeypatch.setattr(g.GoogleState, "rest", lambda self, model, seconds: rests.append(seconds))
    router, seen = two_way(lambda r: httpx.Response(503, json={"error": {"message": "The model is overloaded."}}))
    reply = await router.chat([{"role": "user", "content": "hi"}])
    assert reply.model == FREE["id"] and rests == [g.BUSY_REST]
