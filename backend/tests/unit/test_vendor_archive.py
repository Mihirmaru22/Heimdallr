"""The maker's own customer stories and press releases, listed from its sitemaps: which hosts, which pages."""

import asyncio

from app.discovery.vendor_archive import VendorArchiveProvider, choose, keep, names_product, page_key
from app.evidence.products import product_for
from app.search import Hit

WINDCHILL = product_for("Windchill")


def test_stories_and_product_releases_are_kept_from_the_address_alone():
    assert keep("https://www.ptc.com/en/case-studies/welbilt-lower-tco-rapid-mass-customization", WINDCHILL)
    assert keep("https://investor.ptc.com/news-releases/news-release-details/cummins-inc-selects-ptcs-windchill-plm",
                WINDCHILL)
    # A release about something else, a product page and a job ad are not candidates.
    assert not keep("https://investor.ptc.com/news-releases/news-release-details/ptc-reports-q3-results", WINDCHILL)
    assert not keep("https://www.ptc.com/en/products/windchill/features", WINDCHILL)
    assert not keep("https://www.ptc.com/en/careers/jobs/windchill-consultant", WINDCHILL)
    assert names_product("https://x.example/news/2010/Raytheon-Selects-PTC-Windchill", WINDCHILL)


def test_language_copies_are_kept_once_and_stories_naming_the_product_come_first():
    urls = ["https://www.ptc.com/de/case-studies/hp-minimizes-complexity",
            "https://www.ptc.com/en/case-studies/hp-minimizes-complexity",
            "https://www.ptc.com/case-studies/hp-minimizes-complexity",
            "https://investor.ptc.com/news-releases/raytheon-windchill",
            "https://www.ptc.com/en/case-studies/polaris-windchill-rollout"]
    assert page_key(urls[0]) == page_key(urls[1]) == page_key(urls[2])
    # A release naming the product comes before a story that does not: most of those are about other products.
    assert choose(urls, WINDCHILL) == ["https://www.ptc.com/en/case-studies/polaris-windchill-rollout",
                                       "https://investor.ptc.com/news-releases/raytheon-windchill",
                                       "https://www.ptc.com/case-studies/hp-minimizes-complexity"]
    # A page a site search shows naming the product comes first, whatever its address says.
    assert choose(urls, WINDCHILL, searched=["https://www.ptc.com/en/case-studies/hp-minimizes-complexity"])[0] == \
        "https://www.ptc.com/case-studies/hp-minimizes-complexity"


class FakeHub:
    def __init__(self, hits):
        self.hits, self.queries, self.problems = hits, [], {}

    async def search(self, query, page=1, kind="general"):
        self.queries.append(query)
        return self.hits


def test_the_makers_hosts_come_from_search_results_and_their_sitemaps_are_followed_story_files_first():
    hub = FakeHub([Hit("https://investor.ptc.com/news-releases/x", "PTC news", "", "fake"),
                   Hit("https://www.ptc.com/en/products/windchill", "Windchill", "", "fake"),
                   Hit("https://www.spkaa.com/windchill-guide", "Guide", "", "fake")])  # a partner: not the maker
    files = {
        "https://www.ptc.com/sitemap-index.xml": "<sitemapindex><sitemap><loc>https://www.ptc.com/sitemap-products.xml"
            "</loc></sitemap><sitemap><loc>https://www.ptc.com/sitemap-case-studies.xml</loc></sitemap>"
            "<sitemap><loc>https://www.ptc.com/sitemap-old.xml.gz</loc></sitemap></sitemapindex>",
        "https://www.ptc.com/sitemap-case-studies.xml": "<urlset><url><loc>https://www.ptc.com/en/case-studies/"
            "welbilt-lower-tco</loc></url></urlset>",
        "https://www.ptc.com/sitemap-products.xml": "<urlset><url><loc>https://www.ptc.com/en/products/creo</loc>"
            "</url></urlset>",
        "https://investor.ptc.com/sitemap.xml": "<urlset><url><loc>https://investor.ptc.com/news-releases/"
            "cummins-selects-ptcs-windchill</loc></url><url><loc>https://investor.ptc.com/news-releases/q3-results"
            "</loc></url></urlset>",
    }
    fetched = []

    async def fetch_xml(url):
        fetched.append(url)
        return files.get(url)

    async def sitemaps_of(origin):
        return ["https://www.ptc.com/sitemap-index.xml"] if origin == "https://www.ptc.com" else []

    p = VendorArchiveProvider()
    p.hub, p.fetch_xml, p.sitemaps_of = hub, fetch_xml, sitemaps_of
    urls = asyncio.run(p.search(None, WINDCHILL))

    assert set(p.hosts) == {"investor.ptc.com", "www.ptc.com"}
    # The fake search answers every query alike: its investor news page counts as a site-search hit (first); its
    # product page does not (a product page is not proof).
    assert urls == ["https://investor.ptc.com/news-releases/x",
                    "https://investor.ptc.com/news-releases/cummins-selects-ptcs-windchill",
                    "https://www.ptc.com/en/case-studies/welbilt-lower-tco"]
    assert 'site:www.ptc.com "Windchill"' in hub.queries
    # The story sitemap was read before the products one, and the compressed one was never asked for.
    assert fetched.index("https://www.ptc.com/sitemap-case-studies.xml") < fetched.index(
        "https://www.ptc.com/sitemap-products.xml")
    assert not any(u.endswith(".gz") for u in fetched)
    assert "3 kept as stories or product releases" in p.notes[-1]


def test_no_maker_site_in_search_means_no_candidates_and_a_note_saying_so():
    p = VendorArchiveProvider()
    p.hub = FakeHub([Hit("https://www.spkaa.com/windchill-guide", "Guide", "", "fake")])
    assert asyncio.run(p.search(None, WINDCHILL)) == []
    assert "no site of Windchill's maker" in p.notes[-1]


def test_the_maker_is_recognised_from_the_products_own_names():
    from app.discovery.vendor_archive import maker_site

    assert maker_site("ptc.com", WINDCHILL)  # "PTC Windchill" is one of its names
    assert maker_site("oracle.com", product_for("NetSuite")) and maker_site("netsuite.co.uk", product_for("NetSuite"))
    assert maker_site("veeva.com", product_for("Veeva Vault"))
    assert not maker_site("spkaa.com", WINDCHILL)


def test_sitemap_addresses_wrapped_in_cdata_are_read():
    from app.discovery.vendor_archive import LOC

    text = ("<sitemapindex><sitemap><loc><![CDATA[https://www.veeva.com/customer-stories-sitemap.xml]]></loc>"
            "</sitemap><sitemap><loc> https://www.veeva.com/page-sitemap.xml </loc></sitemap></sitemapindex>")
    assert LOC.findall(text) == ["https://www.veeva.com/customer-stories-sitemap.xml",
                                 "https://www.veeva.com/page-sitemap.xml"]


def test_maker_hosts_for_a_country_question_put_that_countrys_site_first_and_drop_other_countries():
    from app.discovery.vendor_archive import for_countries

    hosts = ["netsuite.com", "www.netsuite.com", "www.netsuite.cn", "www.oracle.com", "www.netsuite.co.uk",
             "netsuite.co.uk"]
    assert for_countries(hosts, ["GB"]) == ["www.netsuite.co.uk", "www.netsuite.com", "www.oracle.com"]
    assert for_countries(hosts, []) == ["www.netsuite.com", "www.netsuite.cn", "www.oracle.com", "www.netsuite.co.uk"]
    assert for_countries(["www.maker.de"], ["GB"]) == ["www.maker.de"]  # the maker's only site is kept


def test_another_countrys_regional_sitemaps_are_read_last():
    files = {
        "https://www.oracle.com/sitemap.xml": "<sitemapindex>" + "".join(
            f"<sitemap><loc>https://www.oracle.com/{c}/sitemap-wcs.xml</loc></sitemap>" for c in ("ae", "au", "uk"))
            + "</sitemapindex>",
        "https://www.oracle.com/uk/sitemap-wcs.xml": "<urlset><url><loc>https://www.oracle.com/uk/customers/acme/"
            "</loc></url></urlset>",
    }
    fetched = []

    async def fetch_xml(url):
        fetched.append(url)
        return files.get(url)

    p = VendorArchiveProvider()
    p.fetch_xml, p.countries = fetch_xml, ["GB"]
    pages = asyncio.run(p.sitemap_pages("www.oracle.com", budget=2))
    assert fetched == ["https://www.oracle.com/sitemap.xml", "https://www.oracle.com/uk/sitemap-wcs.xml"]
    assert pages == ["https://www.oracle.com/uk/customers/acme/"]


def test_releases_on_product_site_follow_customer_stories_and_other_product_stories_rank_last():
    netsuite = product_for("Oracle NetSuite")
    uk = "https://www.netsuite.co.uk/portal/uk/"
    oliver = uk + "company/newsroom/oliver-bonas-sees-ns-as-the-perfect-fit-for-its-growth-journey.shtml"
    story = uk + "customer-testimonials/vivobarefoot-retail.shtml"
    other = "https://www.oracle.com/customers/some-database-user/"
    title_named = "https://www.oracle.com/customers/acme-corp/"
    assert keep(oliver, netsuite)
    # Only its news: a product page there is not a candidate, nor a maker's release about another product.
    assert not keep(uk + "products/erp.shtml", netsuite)
    assert not keep("https://www.oracle.com/news/announcement/oracle-database-23ai/", netsuite)
    assert not keep("https://investor.ptc.com/news-releases/news-release-details/ptc-reports-q3-results", WINDCHILL)
    assert choose(
        [other, oliver, story, title_named],
        netsuite,
        titles={title_named: "Acme runs Oracle NetSuite ERP"},
    ) == [title_named, story, oliver, other]


def test_maker_hosts_skips_docs_and_learning_subdomains_and_site_pages_queries_case_studies():
    hub = FakeHub([
        Hit("https://docs.ptc.com/en/windchill/help", "Windchill Docs", "", "fake"),
        Hit("https://mylearn.ptc.com/course/windchill", "Windchill Learn", "", "fake"),
        Hit("https://www.ptc.com/en/case-studies/hp-minimizes-complexity", "HP Windchill Case Study", "", "fake"),
    ])
    p = VendorArchiveProvider()
    p.hub = hub
    hosts = asyncio.run(p.maker_hosts(None, WINDCHILL))
    assert "docs.ptc.com" not in hosts and "mylearn.ptc.com" not in hosts
    assert "www.ptc.com" in hosts

    found = asyncio.run(p.site_pages("www.ptc.com", WINDCHILL))
    assert found == ["https://www.ptc.com/en/case-studies/hp-minimizes-complexity"]
    assert 'site:www.ptc.com "Windchill" "case study"' in hub.queries
    assert p.meta[found[0]][0] == "HP Windchill Case Study"
    # VendorArchiveProvider.rank preserves named/story > product-site newsroom > other-product story order.
    other = "https://www.ptc.com/en/case-studies/other-creo-story"
    p.meta[other] = ("", "")
    assert sorted([other, found[0]], key=lambda u: p.rank(u, WINDCHILL, ["US"])) == [found[0], other]

    # Product-site customer stories and newsroom releases alternate 1:1 per site so neither pile starves the other.
    uk_news = "https://www.netsuite.co.uk/portal/uk/company/newsroom/oliver-bonas.shtml"
    uk_news2 = "https://www.netsuite.co.uk/portal/uk/company/newsroom/petshop.shtml"
    uk_bloom = "https://www.netsuite.co.uk/portal/uk/company/newsroom/bloom-wild-turns-to-netsuite.shtml"
    us_story = "https://www.netsuite.co.uk/portal/uk/customer-testimonials/reddit-inc-software.shtml"
    us_story2 = "https://www.netsuite.co.uk/portal/uk/customer-testimonials/crumbl-cookies-food.shtml"
    guide = "https://www.netsuite.com/portal/resource/articles/erp-guide.shtml"
    crm = "https://www.netsuite.co.uk/portal/uk/products/crm.shtml"
    assert choose([guide, us_story, us_story2, uk_news, uk_news2, uk_bloom],
                  product_for("Oracle NetSuite"), searched=[guide]) == [
        uk_bloom, us_story, uk_news, us_story2, uk_news2, guide,
    ]
    hub2 = FakeHub([
        Hit(crm, "Customer Relationship Management | NetSuite", "", "fake"),
        Hit(uk_news, "Oliver Bonas | NetSuite", "", "fake"),
    ])
    p2 = VendorArchiveProvider()
    p2.hub, p2.place = hub2, "United Kingdom"
    found2 = asyncio.run(p2.site_pages("www.netsuite.co.uk", product_for("Oracle NetSuite")))
    assert found2 == [uk_news]
    assert 'site:www.netsuite.co.uk "NetSuite" "United Kingdom"' in hub2.queries
