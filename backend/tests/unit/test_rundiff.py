"""run-diff names the first stage where two runs of one question parted."""

from __future__ import annotations

from collections import Counter
from types import SimpleNamespace

from app.services.rundiff import where_parted


def ev(company, url, reason="named by a vendor page", kept=True, judged="model:a/x:free"):
    return SimpleNamespace(company=company, url=url, reason=reason, kept=kept, judged_by=judged)


def facts(*rows):
    return {"evidence": list(rows), "records": [], "models": Counter()}


ENTRY = {"company": "Polaris"}
A = facts(ev("Polaris Inc.", "https://ptc.com/polaris"))


def test_search_reading_judging_and_later_are_told_apart():
    assert where_parted(ENTRY, A, facts(ev("HP", "https://ptc.com/hp"))).startswith("search")
    unread = facts(ev("Polaris", "https://ptc.com/polaris", reason="not read: the reading budget was reached",
                      kept=False))
    assert where_parted(ENTRY, A, unread).startswith("reading") and "budget" in where_parted(ENTRY, A, unread)
    judged = facts(ev("Polaris", "https://ptc.com/polaris", reason="mentioned only", kept=False,
                      judged="model:b/y:free"))
    why = where_parted(ENTRY, A, judged)
    assert why.startswith("judging") and "same page" in why and "b/y:free" in why and "a/x:free" in why
    assert where_parted(ENTRY, A, facts(ev("Polaris", "https://ptc.com/polaris"))).startswith("later")
