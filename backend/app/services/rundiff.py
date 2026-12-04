"""Why two runs of the same question gave different answers (roadmap item 8: repeatability).

Read from two finished jobs only; no search or model call is made. For each answer-key company found by one run
and not the other, it names the first point where the runs parted:

- "search": only one run's searches surfaced a page naming the company,
- "reading": both had such a page, only one read it (budget, order or a refusal),
- "judging": both read a page naming it, the readings disagreed (often different free models),
- "later": both proved it; it was lost after proof (website, country, merge).

Run-level differences that explain many of those at once are listed too: how much of the candidate pages and of
the pages read the runs share, which free models judged, and which search backends were switched off.
"""

from __future__ import annotations

import re
import uuid
from collections import Counter
from typing import Any

from sqlalchemy import select

from app.models import CrawlJobEvent, Evidence, ExtractedRecord
from app.services.scorecard import _match, name_key

NOT_READ = ("not read", "page could not be read")
MODEL = re.compile(r"model:([\w./:~-]+)")


def _read(e: Evidence) -> bool:
    return not (e.reason or "").startswith(NOT_READ)


def _names(e: Evidence, entry: dict[str, Any]) -> bool:
    want, have = name_key(entry.get("company", "")), name_key(e.company)
    return bool(want and have and (want in have or have in want))


def _share(a: set[str], b: set[str]) -> str:
    both = len(a & b)
    union = len(a | b)
    return f"{both} of {union} ({round(100 * both / union) if union else 0}%)" if union else "-"


def job_facts(db, job_id: uuid.UUID) -> dict[str, Any]:
    ev = db.execute(select(Evidence).where(Evidence.job_id == job_id)).scalars().all()
    recs = db.execute(select(ExtractedRecord).where(ExtractedRecord.job_id == job_id,
                                                    ExtractedRecord.excluded.is_(False))).scalars().all()
    events = db.execute(select(CrawlJobEvent.message).where(CrawlJobEvent.job_id == job_id)).scalars().all()
    models = Counter(m for e in ev if _read(e) for m in MODEL.findall(e.judged_by or ""))
    return {
        "evidence": ev, "records": recs,
        "candidates": {e.url for e in ev if e.url},
        "read": {e.url for e in ev if e.url and _read(e)},
        "models": models,
        "stops": [m for m in events if "stopped" in m or "switched off" in m or "reading budget" in m],
    }


def where_parted(entry: dict[str, Any], a: dict[str, Any], b: dict[str, Any]) -> str:
    """For a company run A delivered and run B did not: the first stage at which B fell behind."""
    named_a = [e for e in a["evidence"] if _names(e, entry)]
    named_b = [e for e in b["evidence"] if _names(e, entry)]
    if not named_b:
        return "search: no page naming it reached run B's candidates"
    if not any(_read(e) for e in named_b):
        why = Counter((e.reason or "")[:60] for e in named_b).most_common(1)[0][0]
        return f"reading: run B had {len(named_b)} page(s) naming it, read none ({why})"
    if not any(e.kept for e in named_b):
        b_models = {m for e in named_b if _read(e) for m in MODEL.findall(e.judged_by or "")}
        a_models = {m for e in named_a if e.kept for m in MODEL.findall(e.judged_by or "")}
        same = {e.url for e in named_b if _read(e)} & {e.url for e in named_a if e.kept}
        detail = "same page" if same else "different pages"
        return (f"judging: run B read it but kept no proof ({detail}; run A judged by "
                f"{', '.join(sorted(a_models)) or 'rules'}, run B by {', '.join(sorted(b_models)) or 'rules'})")
    return "later: run B proved it but lost it after proof (website, country or merge)"


def diff_jobs(db, job_a: uuid.UUID, job_b: uuid.UUID, key: dict[str, Any] | None) -> list[tuple[str, str]]:
    a, b = job_facts(db, job_a), job_facts(db, job_b)
    rows = [
        ("candidate pages shared", _share(a["candidates"], b["candidates"])),
        ("pages read shared", _share(a["read"], b["read"])),
        ("judge models, run A", ", ".join(f"{m} {n}" for m, n in a["models"].most_common(5)) or "-"),
        ("judge models, run B", ", ".join(f"{m} {n}" for m, n in b["models"].most_common(5)) or "-"),
        ("stops and switch-offs, run A", " | ".join(a["stops"][:6]) or "-"),
        ("stops and switch-offs, run B", " | ".join(b["stops"][:6]) or "-"),
    ]
    for entry in (key or {}).get("must_include") or []:
        in_a = any(_match(r, entry) for r in a["records"])
        in_b = any(_match(r, entry) for r in b["records"])
        if in_a == in_b:
            continue
        if in_a:
            why = where_parted(entry, a, b)
        else:  # the same story told from B's side: swap the run names
            why = where_parted(entry, b, a).replace("run A", "\0").replace("run B", "run A").replace("\0", "run B")
        rows.append((f"{entry['company']} ({'A only' if in_a else 'B only'})", why))
    return rows
