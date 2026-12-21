"""Unit tests for Friday #1: footer/legal page registration extraction and register validation."""

from __future__ import annotations

from app.kb.register_link import extract_footer_register_ids, names_roughly_match


def test_extract_register_ids_requires_proximity_and_sec_link():
    text = (
        "Copyright ACME Engineering Ltd. Registered in England Company No: 01234567. "
        "Corporate Identity Number (CIN): U72900KA2015PTC081234. " + ("." * 100) + " "
        "Also ignore unlabelled string L12345MH2010PLC000111 far away from any keyword. "
        "See our filings at https://www.sec.gov/edgar/browse/?CIK=0000320193 "
        "and bare number 87654321 without label."
    )
    uk, cin, sec = extract_footer_register_ids(text)
    assert [n for n, _ in uk] == ["01234567"]
    assert [c for c, _ in cin] == ["U72900KA2015PTC081234"]
    assert [k for k, _ in sec] == ["0000320193"]


def test_extract_register_ids_supports_sc_ni_oc_prefixes():
    text = (
        "Registered in Scotland Registration number SC123456. "
        "Registered in Northern Ireland Co No NI654321. "
        "Company No. OC987654."
    )
    uk, _, _ = extract_footer_register_ids(text)
    assert [n for n, _ in uk] == ["SC123456", "NI654321", "OC987654"]


def test_names_roughly_match_blocks_third_party_web_agencies():
    assert names_roughly_match("ACME ENGINEERING LIMITED", ["Acme Engineering"], "acmeengineering.co.uk")
    assert names_roughly_match("Apple Inc.", ["Apple"], "apple.com")
    assert not names_roughly_match(
        "PIXEL FORGE DIGITAL AGENCY LTD",
        ["Oakwood Dental Practice"],
        "oakwooddental.co.uk",
    )
