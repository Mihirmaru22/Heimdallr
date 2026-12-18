"""The countries each region of a question covers (ISO 3166-1 alpha-2, larger economies first).

A region is a hard limit like a list of countries: "companies in Europe" keeps only companies based in one of
these. Europe is the UN M49 "Europe" region (sovereign states) plus Cyprus, an EU member the UN files under
Western Asia. The frontend mirrors this table in frontend/src/geo/regions.ts; keep the two in step.
"""
from __future__ import annotations

REGION_COUNTRIES: dict[str, list[str]] = {
    "europe": ["GB", "DE", "FR", "ES", "IT", "NL", "BE", "SE", "NO", "DK", "FI", "PL", "IE", "CH", "AT", "PT", "EE",
               "LU", "CZ", "HU", "GR", "RO", "RU", "UA", "SK", "BG", "HR", "LT", "SI", "RS", "LV", "BY", "CY", "IS",
               "BA", "AL", "MT", "MK", "MD", "ME", "MC", "LI", "AD", "SM", "VA"],
    "north_america": ["US", "CA", "MX"],
    "asia": ["IN", "JP", "CN", "KR", "TW", "SG", "HK", "AE", "IL", "ID", "MY", "TH", "VN", "PH"],
    "africa": ["ZA", "NG", "EG", "KE", "MA"],
    "south_america": ["BR", "AR", "CL", "CO", "PE"],
    "oceania": ["AU", "NZ"],
}
REGION_LABELS = {"europe": "Europe", "north_america": "North America", "asia": "Asia", "africa": "Africa",
                 "south_america": "South America", "oceania": "Oceania"}
