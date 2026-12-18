import { feature } from "topojson-client";
import type { Topology, GeometryCollection } from "topojson-specification";
import { TLD_TO_ISO } from "./cc";

// A finer grid of dots inside small target countries (the UK, most of Europe): the globe's 64,000 dots give
// the UK only ~30, which turn into a few big blobs once the camera moves in. This samples a much denser
// Fibonacci sphere, but only the latitude band the countries cover, and keeps the points inside their
// Natural Earth borders (the same India point-of-view map the globe is built from).

type Ring = [number, number][];

function inside(lon: number, lat: number, rings: Ring[]) {
  let hit = false;
  for (const ring of rings) {
    for (let i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      const [xi, yi] = ring[i], [xj, yj] = ring[j];
      if ((yi > lat) !== (yj > lat) && lon < ((xj - xi) * (lat - yi)) / (yj - yi) + xi) hit = !hit;
    }
  }
  return hit;
}

// Returns the points and, for each one, the ISO 3166-1 numeric id of the country it fell in, so a site can be
// put on its own country's part of the grid.
export async function fineDots(alpha2: string[], density: number, max = 12000): Promise<{ pts: Float32Array; iso: Int32Array }> {
  const topo = (await import("./countries-50m.json")).default as unknown as Topology<{ countries: GeometryCollection }>;
  const want = new Set(alpha2.map((c) => TLD_TO_ISO[c.toLowerCase()]).filter((n) => n !== undefined));
  const shapes = topo.objects.countries.geometries.filter((g) => want.has(Number(g.id)));
  if (!shapes.length) return { pts: new Float32Array(), iso: new Int32Array() };
  const fc = feature(topo, { type: "GeometryCollection", geometries: shapes });
  const polys: { rings: Ring[]; box: [number, number, number, number]; iso: number }[] = [];
  for (const f of fc.features) {
    const g = f.geometry;
    const list = g.type === "Polygon" ? [g.coordinates] : g.type === "MultiPolygon" ? g.coordinates : [];
    for (const poly of list) {
      const rings = poly as Ring[];
      let a = 180, b = -180, c = 90, d = -90;
      for (const [lon, lat] of rings[0]) { a = Math.min(a, lon); b = Math.max(b, lon); c = Math.min(c, lat); d = Math.max(d, lat); }
      polys.push({ rings, box: [a, b, c, d], iso: Number(f.id) });
    }
  }
  const latMin = Math.min(...polys.map((p) => p.box[2])), latMax = Math.max(...polys.map((p) => p.box[3]));
  const N = Math.round(density);
  const golden = Math.PI * (3 - Math.sqrt(5));
  // y = 1 - 2i/(N-1) on the sphere, so the band of rows to scan comes straight from the latitudes.
  const iFrom = Math.max(0, Math.floor(((1 - Math.sin((latMax * Math.PI) / 180)) * (N - 1)) / 2));
  const iTo = Math.min(N - 1, Math.ceil(((1 - Math.sin((latMin * Math.PI) / 180)) * (N - 1)) / 2));
  const out: number[] = [], iso: number[] = [];
  for (let i = iFrom; i <= iTo && out.length < max * 3; i++) {
    const y = 1 - (2 * i) / (N - 1), r = Math.sqrt(1 - y * y);
    const x = Math.cos(golden * i) * r, z = Math.sin(golden * i) * r;
    // The globe's own convention (latLonToXYZ): x = -sin(phi) cos(theta), z = sin(phi) sin(theta), theta = lon + 180.
    const lon = (Math.atan2(z, -x) * 180) / Math.PI - 180;
    const lonN = lon < -180 ? lon + 360 : lon;
    const lat = (Math.asin(y) * 180) / Math.PI;
    for (const p of polys) {
      if (lonN < p.box[0] || lonN > p.box[1] || lat < p.box[2] || lat > p.box[3]) continue;
      if (inside(lonN, lat, p.rings)) { out.push(x, y, z); iso.push(p.iso); break; }
    }
  }
  return { pts: new Float32Array(out), iso: Int32Array.from(iso) };
}
