"""Regression tests for overnight crawl hardening (bad IPv6 URLs, worker error isolation, robots cap)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.crawl.urlnorm import normalize_url
from app.kb import homepages


def test_normalize_url_ignores_invalid_ipv6_relative_href():
    assert normalize_url("http://[broken-ipv6", base="https://acme.com/") is None


def test_collect_isolates_per_domain_exceptions(tmp_path: Path):
    seen: list[homepages.Homepage] = []

    async def fake_own_fetch(domain: str) -> homepages.Homepage:
        if domain == "bad.example":
            raise ValueError("Invalid IPv6 URL")
        return homepages.Homepage(domain, found=True, crawl="own", url=f"https://{domain}/")

    async def run() -> None:
        await homepages.collect(
            ["bad.example", "good.example"],
            crawls=["CC-MAIN-2026-47"],
            on_page=seen.append,
            data_dir=tmp_path,
            own_fetch=fake_own_fetch,
            own_lanes=2,
        )

    idx = tmp_path / "commoncrawl" / "CC-MAIN-2026-47" / "cluster.idx"
    idx.parent.mkdir(parents=True, exist_ok=True)
    idx.write_text("com,example)/ 0 0 10\n", encoding="utf-8")

    asyncio.run(run())
    by_dom = {p.domain: p for p in seen}
    assert by_dom["good.example"].found is True
    assert by_dom["bad.example"].found is False
    assert "Invalid IPv6 URL" in by_dom["bad.example"].error
