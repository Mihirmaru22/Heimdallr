"""Every answer key can be scored: a question, named must-have rows, and a source for each new-style row."""

from __future__ import annotations

from app.services.evaluation import load_keys


def test_every_key_has_a_question_and_named_rows():
    keys = load_keys()
    assert {"workday-germany", "guidewire-us"} <= set(keys)
    for name, key in keys.items():
        assert key["question"], name
        assert all(e.get("company") for e in key["must_include"]), name
        assert all(e.get("company") for e in key.get("must_exclude") or []), name


def test_set_2_rows_each_cite_a_public_page():
    for name in ("workday-germany", "guidewire-us"):
        for e in load_keys()[name]["must_include"]:
            assert e["evidence_url"].startswith("https://"), (name, e["company"])
