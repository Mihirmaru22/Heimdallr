"""A website from a company's name: taken only when the search agrees and the homepage names the company."""

import httpx

from app.discovery.websites import WebsiteFinder, domain_fits, names_company


def finder(urls, pages):
    def search(request):
        return httpx.Response(200, json={"results": [{"url": u} for u in urls]})

    async def fetch_text(url):
        return pages.get(url)

    return WebsiteFinder(httpx.AsyncClient(transport=httpx.MockTransport(search)), "http://searx", fetch_text)


async def test_a_distinctive_name_is_found_and_checked_on_its_homepage():
    urls = ["https://www.accuray.com/", "https://www.accuray.com/about/", "https://www.accuray.com/x",
            "https://en.wikipedia.org/wiki/Accuray", "https://www.accuray.com/contact"]
    site, how = await finder(urls, {"https://www.accuray.com/": "Accuray | Radiation therapy"}).find("ACCURAY INC")
    assert site == "https://www.accuray.com/" and "homepage names it" in how


async def test_a_generic_name_or_an_unconfirmed_homepage_gives_no_website():
    vertex = ["https://www.vertexinc.com/", "https://www.vertex.com/", "https://www.vrtx.com/",
              "https://vertexhomes.com/", "https://www.vertexinc.com/a"]
    assert (await finder(vertex, {}).find("Vertex, Inc."))[0] == ""
    same = ["https://www.acme.com/"] * 5
    site, why = await finder(same, {"https://www.acme.com/": "Road runner supplies"}).find("Acme Holdings Inc")
    assert site == "" and "does not name" in why
    assert (await finder(same, {}).find("Acme Holdings Inc"))[1].endswith("could not be read")


def test_name_checks():
    assert domain_fits("commscope.com", "CommScope Holding Company, Inc.")
    assert not domain_fits("bloomberg.com", "CommScope Holding Company, Inc.")
    assert names_company("Welcome to CommScope", "CommScope Holding Company, Inc.")
    assert not names_company("Welcome to Vistance", "CommScope Holding Company, Inc.")


async def test_two_letter_acronym_company_matches_exact_domain_and_uppercase_token():
    assert domain_fits("hp.com", "HP")
    assert not domain_fits("hp.com", "Acme")
    assert not domain_fits("ab.com", "Acme Corp")
    assert names_company("Laptops & Printers | HP Official Site", "HP")
    assert not names_company("Welcome to php tutorial", "HP")
    urls = ["https://www.hp.com/"] * 5
    site, how = await finder(urls, {"https://www.hp.com/": "HP | Official Site"}).find("HP")
    assert site == "https://www.hp.com/" and "homepage names it" in how


def test_a_short_name_inside_a_longer_address_needs_a_company_word_for_the_rest():
    # Oracle APEX run (2026-12-17): SFG got sfgov.org, San Francisco's city government.
    assert not domain_fits("sfgov.org", "SFG")
    assert domain_fits("bsigroup.com", "BSI") and domain_fits("jbsglobal.com", "JBS") and domain_fits("nri.com", "NRI")
