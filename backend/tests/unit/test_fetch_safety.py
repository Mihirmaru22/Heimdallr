"""One page that cannot be fetched is that page's failure, never the job's; the crawler keeps no cookies."""

import httpx
import pytest

from app.crawl.fetcher import Fetcher, FetchError
from app.crawl.netguard import NoCookies, make_client


async def test_an_error_the_http_library_raises_for_one_page_marks_only_that_page_unreadable():
    def handler(request):
        raise UnicodeEncodeError("ascii", "ā", 0, 1, "ordinal not in range(128)")  # a header it cannot encode

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    fetcher = Fetcher(client, resolver=lambda host, port: ["93.184.216.34"])
    with pytest.raises(FetchError) as exc:
        await fetcher.fetch("https://news.example/article", attempts=1)
    assert exc.value.kind == "request" and not exc.value.retryable


async def test_the_crawler_keeps_no_cookie_a_site_sets():
    client = make_client()
    try:
        assert isinstance(client.cookies.jar, NoCookies)
        client.cookies.set("session", "ā-value", domain="news.example")  # what a response would store
        assert list(client.cookies.jar) == []
    finally:
        await client.aclose()


async def test_a_host_that_refuses_the_crawler_user_agent_is_read_with_the_fallback_one():
    from app.config import get_settings
    from app.crawl import fetcher as fetcher_mod

    fetcher_mod.FALLBACK_HOSTS.discard("walled.example")
    ours, browser = get_settings().user_agent, get_settings().fallback_user_agent
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ua = request.headers["user-agent"]
        seen.append(ua)
        if ua != browser:
            return httpx.Response(403, text="Access Denied")
        return httpx.Response(200, headers={"content-type": "text/html"}, text="<p>ok</p>")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), headers={"User-Agent": ours})
    fetcher = Fetcher(client, resolver=lambda host, port: ["93.184.216.34"])
    r1 = await fetcher.fetch("https://walled.example/a")
    r2 = await fetcher.fetch("https://walled.example/b")
    assert r1.status == 200 and r1.fetch_mode == "browser_ua"
    assert r2.status == 200 and r2.fetch_mode == "browser_ua"
    assert seen == [ours, browser, browser]  # one refused request for the host, then the fallback directly
    fetcher_mod.FALLBACK_HOSTS.discard("walled.example")


async def test_a_403_stays_a_403_when_the_fallback_user_agent_is_off(monkeypatch):
    from app.config import get_settings
    from app.crawl.fetcher import FetchError

    monkeypatch.setattr(get_settings(), "fallback_user_agent", "")
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403)))
    fetcher = Fetcher(client, resolver=lambda host, port: ["93.184.216.34"])
    try:
        await fetcher.fetch("https://walled-off.example/a")
    except FetchError as exc:
        assert exc.kind == "http_403"
    else:
        raise AssertionError("expected a 403")


def test_pdf_lines_broken_by_width_are_joined_back_into_sentences():
    from app.crawl.fetcher import pdf_paragraphs

    text = ("Customer Story\n\nVeeva Systems announced that Kemwell\nBioPharma has implemented Veeva Vault QMS to "
            "stream-\nline quality.\nNext sentence here.")
    assert pdf_paragraphs(text) == ["Customer Story", "Veeva Systems announced that Kemwell BioPharma has implemented "
                                    "Veeva Vault QMS to streamline quality.", "Next sentence here."]


async def test_a_403_to_fallback_ua_uses_keenable_fetch_live(monkeypatch):
    from pydantic import SecretStr

    from app.config import get_settings
    from app.crawl import fetcher as fetcher_mod

    host = "akamai-walled.example"
    fetcher_mod.FALLBACK_HOSTS.discard(host)
    fetcher_mod.KEENABLE_HOSTS.discard(host)
    monkeypatch.setattr(get_settings(), "keenable_api_key", SecretStr("k-test-123"))
    monkeypatch.setattr(get_settings(), "keenable_enabled", True)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.keenable.ai":
            seen.append(f"keenable:{request.url.params['live']}:{request.headers.get('x-api-key')}")
            return httpx.Response(200, json={
                "url": f"https://{host}/case-studies",
                "title": "Customer Stories",
                "content": "# Case Studies\n\nRead [SRAM story](https://example.org/sram).",
            })
        seen.append(f"direct:{request.headers.get('user-agent')}")
        return httpx.Response(403, text="Access Denied")

    try:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            headers={"User-Agent": get_settings().user_agent},
        )
        fetcher = Fetcher(client, resolver=lambda _h, _p: ["93.184.216.34"])
        r1 = await fetcher.fetch(f"https://{host}/case-studies")
        r2 = await fetcher.fetch(f"https://{host}/customers")
        assert r1.status == 200 and r1.fetch_mode == "keenable"
        assert "<h1>Case Studies</h1>" in r1.text and '<a href="https://example.org/sram">SRAM story</a>' in r1.text
        assert r2.status == 200 and r2.fetch_mode == "keenable"
        # Page 1 tried crawler UA -> fallback UA -> Keenable; page 2 went straight to Keenable.
        assert len(seen) == 4
        assert seen[2] == "keenable:true:k-test-123"
        assert seen[3] == "keenable:true:k-test-123"
    finally:
        fetcher_mod.FALLBACK_HOSTS.discard(host)
        fetcher_mod.KEENABLE_HOSTS.discard(host)


async def test_keenable_fallback_is_skipped_when_use_fallback_false_or_keenable_fails(monkeypatch):
    from pydantic import SecretStr

    from app.config import get_settings
    from app.crawl import fetcher as fetcher_mod

    host = "double-blocked.example"
    fetcher_mod.FALLBACK_HOSTS.discard(host)
    fetcher_mod.KEENABLE_HOSTS.discard(host)
    monkeypatch.setattr(get_settings(), "keenable_api_key", SecretStr("k-test-123"))
    monkeypatch.setattr(get_settings(), "keenable_enabled", True)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.keenable.ai":
            return httpx.Response(402, json={"error": "quota"})
        return httpx.Response(403, text="Forbidden")

    try:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        no_fb = Fetcher(client, resolver=lambda _h, _p: ["93.184.216.34"], use_fallback=False)
        with pytest.raises(FetchError) as exc1:
            await no_fb.fetch(f"https://{host}/a")
        assert exc1.value.kind == "http_403"

        with_fb = Fetcher(client, resolver=lambda _h, _p: ["93.184.216.34"])
        with pytest.raises(FetchError) as exc2:
            await with_fb.fetch(f"https://{host}/b")
        assert exc2.value.kind == "http_403"
        assert host not in fetcher_mod.KEENABLE_HOSTS
    finally:
        fetcher_mod.FALLBACK_HOSTS.discard(host)
        fetcher_mod.KEENABLE_HOSTS.discard(host)


async def test_robots_disallow_blocks_keenable_even_after_host_uses_keenable(monkeypatch):
    from pydantic import SecretStr

    from app.config import get_settings
    from app.crawl import fetcher as fetcher_mod
    from app.crawl.robots import RobotsCache, RobotsDecision

    host = "robots-checked.example"
    fetcher_mod.KEENABLE_HOSTS.add(host)
    monkeypatch.setattr(get_settings(), "keenable_api_key", SecretStr("k-test-123"))
    monkeypatch.setattr(get_settings(), "keenable_enabled", True)
    keenable_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal keenable_called
        if request.url.host == "api.keenable.ai":
            keenable_called = True
        return httpx.Response(200, text="ok")

    class _Robots(RobotsCache):
        async def check(self, url: str) -> RobotsDecision:
            if "/private/" in url:
                return RobotsDecision(False, "disallowed by robots.txt")
            return RobotsDecision(True, "allowed by robots.txt")

    try:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        fetcher = Fetcher(client, resolver=lambda _h, _p: ["93.184.216.34"])
        fetcher.robots = _Robots(fetcher, "Heimdallr/0.1")
        with pytest.raises(FetchError) as exc:
            await fetcher.fetch(f"https://{host}/private/secret")
        assert exc.value.kind == "robots"
        assert not keenable_called
    finally:
        fetcher_mod.KEENABLE_HOSTS.discard(host)


def test_a_heading_in_spaced_capitals_is_joined_and_kept_apart_from_the_next_words():
    from app.crawl.fetcher import pdf_paragraphs

    text = "T O P L I N E SRAM\nSRAM, a maker of bicycle parts, selected PTC Windchill to\nmanage its product data."
    assert pdf_paragraphs(text) == ["TOPLINE", "SRAM", "SRAM, a maker of bicycle parts, selected PTC Windchill to "
                                    "manage its product data."]
async def test_fetcher_truncate_caps_oversized_pages_without_failing():
    body = b"<html><body>" + b"A" * 500 + b"</body></html>"
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(
                200, content=body, headers={"content-type": "text/html", "content-length": str(len(body))}
            )
        )
    )
    fetcher = Fetcher(client, resolver=lambda host, port: ["93.184.216.34"], max_bytes=64, truncate=True)
    res = await fetcher.fetch("https://huge.example/", attempts=1)
    assert res.status == 200 and len(res.body) == 64
