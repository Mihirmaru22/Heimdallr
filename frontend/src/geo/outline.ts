import { feature } from "topojson-client";
import type { Topology, GeometryCollection } from "topojson-specification";
import { TLD_TO_ISO } from "./cc";
import { latLonToXYZ } from "./earth";

// The borders and names of a run's target countries, from the same Natural Earth map (India point of view) the
// globe is built from. The globe's own border lines are coarse and faint; these are drawn bright over the
// highlighted land so that next to each other (a Europe question) every country stays readable, and each one
// carries its name.

export interface CountryName { name: string; iso: number; pos: [number, number, number]; size: number }

type Ring = [number, number][];

export async function focusOutline(alpha2: string[], r = 1.004): Promise<{ segments: Float32Array; names: CountryName[] }> {
  const topo = (await import("./countries-50m.json")).default as unknown as Topology<{ countries: GeometryCollection }>;
  const want = new Set(alpha2.map((c) => TLD_TO_ISO[c.toLowerCase()]).filter((n) => n !== undefined));
  const shapes = topo.objects.countries.geometries.filter((g) => want.has(Number(g.id)));
  const out: number[] = [];
  const names: CountryName[] = [];
  if (!shapes.length) return { segments: new Float32Array(), names };
  const fc = feature(topo, { type: "GeometryCollection", geometries: shapes });
  for (const f of fc.features) {
    const g = f.geometry;
    const polys = (g.type === "Polygon" ? [g.coordinates] : g.type === "MultiPolygon" ? g.coordinates : []) as Ring[][];
    let best: Ring | null = null, bestArea = -1;
    for (const poly of polys) {
      for (const ring of poly) {
        for (let i = 1; i < ring.length; i++) {
          // Skip the edge that wraps round the antimeridian (Russia, Fiji) instead of drawing it across the globe.
          if (Math.abs(ring[i][0] - ring[i - 1][0]) > 180) continue;
          out.push(...latLonToXYZ(ring[i - 1][1], ring[i - 1][0], r), ...latLonToXYZ(ring[i][1], ring[i][0], r));
        }
      }
      // The name goes on the main landmass (mainland France, not French Guiana).
      let a = 180, b = -180, c = 90, d = -90;
      for (const [lon, lat] of poly[0]) { a = Math.min(a, lon); b = Math.max(b, lon); c = Math.min(c, lat); d = Math.max(d, lat); }
      const area = (b - a) * (d - c) * Math.cos((((c + d) / 2) * Math.PI) / 180);
      if (area > bestArea) { bestArea = area; best = poly[0]; }
    }
    if (!best) continue;
    // Centre of the main landmass by area (a ragged coast must not pull the name out to sea).
    let A = 0, cx = 0, cy = 0;
    for (let i = 0, j = best.length - 1; i < best.length; j = i++) {
      const [x0, y0] = best[j], [x1, y1] = best[i];
      const k = x0 * y1 - x1 * y0;
      A += k; cx += (x0 + x1) * k; cy += (y0 + y1) * k;
    }
    const lon = A ? cx / (3 * A) : best[0][0], lat = A ? cy / (3 * A) : best[0][1];
    const name = String((f.properties as { name?: string } | null)?.name ?? "");
    const iso = Number(f.id);
    const seen = names.find((n) => n.iso === iso);
    if (seen && seen.size >= bestArea) continue;
    if (seen) names.splice(names.indexOf(seen), 1);
    if (name) names.push({ name, iso, pos: latLonToXYZ(lat, lon, r), size: bestArea });
  }
  names.sort((p, q) => q.size - p.size);
  return { segments: new Float32Array(out), names };
}
