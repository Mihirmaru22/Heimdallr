"""Tests for India CIN positional validation and full-page extraction."""

from __future__ import annotations

from app.kb.register_link import extract_cins_from_page, validate_india_cin


def test_validate_india_cin_checks_state_year_type_and_zero_segments():
    assert validate_india_cin("U33111KA1990PTC016063") == (True, "ok")
    assert validate_india_cin("L24299MH1977PLC019982") == (True, "ok")
    assert validate_india_cin("U29308PN2020PLC194429") == (True, "ok")
    assert validate_india_cin("U27310TZ2004PTC011284") == (True, "ok")
    assert validate_india_cin("U72200ZZ2015PTC123456")[0] is False
    assert validate_india_cin("U72200KA2099PTC123456", max_year=2026)[0] is False
    assert validate_india_cin("U72200KA2015PLN123456")[0] is False
    assert validate_india_cin("U00000KA2015PTC123456")[0] is False
    assert validate_india_cin("U72200KA2015PTC000000")[0] is False


def test_extract_cins_from_page_keeps_valid_cins():
    text = (
        "Registered Office Mumbai. Corporate Identity Number (CIN): L24299MH1977PLC019982. "
        "Bad type CIN: U72200KA2015PLN123456."
    )
    assert [c for c, _ev in extract_cins_from_page(text, require_cin_keyword=True)] == ["L24299MH1977PLC019982"]


def test_extract_cins_from_page_normalizes_spaces_and_case():
    text = (
        "Registered office CIN: L24223wB1947PLC015202 and Corporate Identity Number "
        "U 29222 KA 2004 PTC 034730."
    )
    assert [c for c, _ev in extract_cins_from_page(text, require_cin_keyword=True)] == [
        "L24223WB1947PLC015202",
        "U29222KA2004PTC034730",
    ]
