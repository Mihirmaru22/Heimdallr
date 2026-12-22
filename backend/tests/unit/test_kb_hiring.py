"""Unit tests for ATS job-board discovery and structured department parsing."""

from __future__ import annotations

from app.kb import hiring


def test_parse_ats_board_recognizes_greenhouse_eu_lever_and_ashby():
    assert hiring.parse_ats_board("https://job-boards.eu.greenhouse.io/abbyy/jobs/4926103101") == (
        "greenhouse", "abbyy", "https://boards-api.eu.greenhouse.io/v1/boards/abbyy/jobs?content=false"
    )
    assert hiring.parse_ats_board("https://jobs.lever.co/bhhc") == (
        "lever", "bhhc", "https://api.lever.co/v0/postings/bhhc?mode=json"
    )
    assert hiring.parse_ats_board("https://jobs.ashbyhq.com/delinea") == (
        "ashby", "delinea", "https://api.ashbyhq.com/posting-api/job-board/delinea"
    )


def test_extract_department_counts_from_ats_payloads():
    gh = {"jobs": [
        {"departments": [{"name": "Engineering"}]},
        {"departments": [{"name": "Engineering"}]},
        {"departments": [{"name": "Sales"}]},
    ]}
    assert hiring.extract_department_counts("greenhouse", gh) == (3, {"Engineering": 2, "Sales": 1})
    lv = [{"categories": {"department": "Revenue"}}, {"categories": {"team": "Data"}}]
    assert hiring.extract_department_counts("lever", lv) == (2, {"Revenue": 1, "Data": 1})
    ab = {"jobs": [{"department": "Security"}, {"department": "Security"}]}
    assert hiring.extract_department_counts("ashby", ab) == (2, {"Security": 2})



def test_parse_ats_board_and_jobs_for_extended_boards():
    assert hiring.parse_ats_board("https://apply.workable.com/acme-ltd/") == (
        "workable", "acme-ltd", "https://apply.workable.com/api/v3/accounts/acme-ltd/jobs"
    )
    assert hiring.parse_ats_board("https://acme.bamboohr.com/careers") == (
        "bamboohr", "acme", "https://acme.bamboohr.com/careers/list"
    )
    assert hiring.parse_ats_board("https://acme.jobs.personio.de/") == (
        "personio", "acme", "https://acme.jobs.personio.de/xml"
    )
    assert hiring.parse_ats_board("https://acme.wd5.myworkdayjobs.com/en-US/Careers") == (
        "workday", "acme/Careers", "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"
    )
    total, depts, ads = hiring.extract_jobs_and_departments(
        "workable",
        {"total": 2, "results": [{"title": "Data Engineer", "department": ["Data"], "url": "https://apply.workable.com/x"}]},
    )
    assert (total, depts) == (2, {"Data": 1})
    assert ads[0]["title"] == "Data Engineer"


def test_analyze_careers_pages_distinguishes_open_zero_and_unknown():
    st1, n1, ads1, _ = hiring.analyze_careers_pages(
        [("https://acme.com/careers", "Careers", "Senior Backend Engineer\nProduct Designer")],
        [],
    )
    assert st1 == "open_roles" and n1 >= 1 and ads1

    st0, n0, ads0, _ = hiring.analyze_careers_pages(
        [(
            "https://acme.com/careers",
            "Careers",
            "We are not currently hiring and have no open positions right now. " + ("x" * 60),
        )],
        [],
    )
    assert (st0, n0, ads0) == ("no_open_roles", 0, [])

    st_u, _, _, _ = hiring.analyze_careers_pages([], [])
    assert st_u == "unknown"
