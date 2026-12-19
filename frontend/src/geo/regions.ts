// The countries each region of a question covers. Mirrors REGION_COUNTRIES in backend/app/spec/regions.py,
// which decides where the search looks, so the globe lights up exactly the countries the run searches.
export const REGION_COUNTRIES: Record<string, string[]> = {
  europe: ["GB", "DE", "FR", "ES", "IT", "NL", "BE", "SE", "NO", "DK", "FI", "PL", "IE", "CH", "AT", "PT", "EE",
    "LU", "CZ", "HU", "GR", "RO", "RU", "UA", "SK", "BG", "HR", "LT", "SI", "RS", "LV", "BY", "CY", "IS",
    "BA", "AL", "MT", "MK", "MD", "ME", "MC", "LI", "AD", "SM", "VA"],
  north_america: ["US", "CA", "MX"],
  asia: ["IN", "JP", "CN", "KR", "TW", "SG", "HK", "AE", "IL", "ID", "MY", "TH", "VN", "PH"],
  africa: ["ZA", "NG", "EG", "KE", "MA"],
  south_america: ["BR", "AR", "CL", "CO", "PE"],
  oceania: ["AU", "NZ"],
};

const REGION_NAMES: Record<string, string> = { europe: "Europe", north_america: "North America", asia: "Asia",
  africa: "Africa", south_america: "South America", oceania: "Oceania" };

// Where a question points the globe: its countries when it names any (they win over a region, as in the search),
// else every country of its region. The label is what the legend shows.
export function questionFocus(d: { countries?: string[] | null; region?: string | null } | undefined) {
  const countries = d?.countries ?? [];
  if (countries.length) return { countries, label: countries.join(", "), where: countries.length <= 3 ? countries.join(", ") : `the ${countries.length} asked countries` };
  const region = d?.region ?? "";
  const list = REGION_COUNTRIES[region] ?? [];
  const name = list.length ? REGION_NAMES[region] ?? region : "";
  return { countries: list, label: name ? `${name} · ${list.length} countries searched` : "", where: name };
}
