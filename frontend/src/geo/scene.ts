import * as THREE from "three";
import { EffectComposer } from "three/examples/jsm/postprocessing/EffectComposer.js";
import { RenderPass } from "three/examples/jsm/postprocessing/RenderPass.js";
import { UnrealBloomPass } from "three/examples/jsm/postprocessing/UnrealBloomPass.js";
import { OutputPass } from "three/examples/jsm/postprocessing/OutputPass.js";
import { buildEarth, earthLines, focusDots, siteDot, type Earth } from "./earth";
import { TLD_TO_ISO } from "./cc";
import { fineDots } from "./fine";
import { focusOutline } from "./outline";

// The research globe (see DESIGN.md). Everything the worker does lands on it:
//   search  -> the source's satellite flashes and fires beams at the ground, a scan ring sweeps the globe
//   read    -> the crawler hops from the last site it read to this one, the site lights up
//   kept    -> a ripple and a pillar at the site, a beam carries it up to "your sheet", a label pops
//   found   -> a burst of sparks at the site
//   dropped -> the site dims and a grey ripple; blocked / failed -> a red ripple
// One requestAnimationFrame loop drives all of it; it pauses off screen and when the tab is hidden.
//
// The moon is Brahman, our own company database. It is not a live source, so it gets no satellite: it lights
// up and sends a beam to each company it hands the run. Its phase is how much of what it supplied this run
// proved true (full moon: everything it supplied was confirmed; a thin crescent: little was).

export interface GlobeSignal { id: number; kind: string; site?: string | null; source?: string | null; at?: string }
// What Brahman did in this run, counted from the run's own steps.
export interface MoonState { supplied: number; proven: number; unconfirmed: number; companies?: number | null }
const BRAHMAN = "brahman";

type SiteState = "seen" | "kept" | "dropped" | "bad";
const STATE_OF: Record<string, SiteState | undefined> = {
  queued: "seen", read: "seen", links: "seen", kept: "kept", found: "kept", records: undefined,
  dropped: "dropped", skipped: "dropped", blocked: "bad", failed: "bad",
};
const RANK: Record<SiteState, number> = { seen: 0, dropped: 1, bad: 2, kept: 3 };

export const STAGE = {
  bg: 0x06070a, core: 0x0a0c11, land: 0xc9d1dd, ocean: 0x1c222b, focus: 0xff7a45, seen: 0xeaf1fb, kept: 0xff7a45,
  found: 0xffc56b, dropped: 0x4a515c, bad: 0xff5b57, search: 0x69b0ff, glow: 0x5d9cff, hop: 0xb8c7dd,
};

const MAX_SITES = 900;
const ARCS = 56;
const SEG = 64;
const RIPPLES = 40;
const BURSTS = 14;
const SPARKS = 22;

const POINT_VERT = /* glsl */ `
attribute vec3 aColor;
attribute float aSize;
attribute float aBorn;
uniform float uTime;
uniform float uBeam;
uniform float uPulse;
uniform float uPixel;
uniform float uHeight;
uniform float uDotScale;
varying vec3 vColor;
varying float vAlpha;
void main() {
  vec4 world = modelMatrix * vec4(position, 1.0);
  vec3 n = normalize(world.xyz);
  float ang = atan(world.x, world.z);
  float d = abs(mod(ang - uBeam + 3.14159, 6.28318) - 3.14159);
  float beam = smoothstep(0.5, 0.0, d);
  float age = aBorn < 0.0 ? 1.0 : clamp((uTime - aBorn) / 0.6, 0.0, 1.0);
  float pop = age * (1.0 + 2.2 * (1.0 - age));
  float pt = uTime - uPulse;
  float lat = asin(clamp(n.y, -1.0, 1.0));
  float ring = (pt > 0.0 && pt < 1.8) ? smoothstep(0.1, 0.0, abs(lat - (1.7 - pt * 1.95))) * (1.0 - pt / 1.8) : 0.0;
  vec3 toCam = normalize(cameraPosition - world.xyz);
  float facing = clamp(dot(n, toCam), 0.0, 1.0);
  vColor = aColor + vec3(0.45, 0.65, 1.0) * ring * 0.9 + vec3(0.15) * beam;
  vAlpha = (0.25 + 0.75 * facing) * (0.75 + 0.25 * beam + ring);
  vec4 mv = viewMatrix * world;
  gl_PointSize = aSize * pop * uDotScale * uPixel * (uHeight / 820.0) * (4.2 / -mv.z) * (1.0 + 0.8 * ring);
  gl_Position = projectionMatrix * mv;
}`;

const POINT_FRAG = /* glsl */ `
varying vec3 vColor;
varying float vAlpha;
void main() {
  float r = length(gl_PointCoord - 0.5);
  if (r > 0.5) discard;
  gl_FragColor = vec4(vColor, smoothstep(0.5, 0.28, r) * vAlpha);
}`;

const GLOW_VERT = /* glsl */ `
varying vec3 vNormal;
varying vec3 vView;
void main() {
  vNormal = normalize(normalMatrix * normal);
  vec4 mv = modelViewMatrix * vec4(position, 1.0);
  vView = normalize(-mv.xyz);
  gl_Position = projectionMatrix * mv;
}`;
// The outer halo is drawn from its back faces: there the view ray meets the normal head-on near the globe and
// side-on at the halo's own edge, so the glow is brightest at the planet and fades out into space.
const HALO_FRAG = /* glsl */ `
uniform vec3 uColor;
uniform float uPower;
uniform float uStrength;
varying vec3 vNormal;
varying vec3 vView;
void main() {
  float t = clamp(-dot(vNormal, vView) / 0.57, 0.0, 1.0);
  gl_FragColor = vec4(uColor, pow(t, uPower) * uStrength);
}`;
const GLOW_FRAG = /* glsl */ `
uniform vec3 uColor;
uniform float uPower;
uniform float uStrength;
varying vec3 vNormal;
varying vec3 vView;
void main() {
  float rim = 1.0 - abs(dot(vNormal, vView));
  gl_FragColor = vec4(uColor, pow(rim, uPower) * uStrength);
}`;

// Brahman's planet: the same glowing dots as the earth. Dots on the side facing its "sun" are gold (the share
// of what Brahman supplied this run that the run proved); the rest stay a dim, cool grey-blue, so the whole
// planet is always visible. Each dot twinkles on its own slow clock, like a database that's alive.
const BRAHMAN_VERT = /* glsl */ `
attribute float aSize;
attribute float aSeed;
uniform float uTime;
uniform float uPixel;
uniform float uHeight;
uniform vec3 uSun;
uniform vec3 uCenter;
uniform float uFlash;
uniform float uUsed;
varying vec3 vColor;
varying float vAlpha;
void main() {
  vec4 world = modelMatrix * vec4(position, 1.0);
  vec3 n = normalize(world.xyz - uCenter);
  vec3 toCam = normalize(cameraPosition - world.xyz);
  float facing = clamp(dot(n, toCam), 0.0, 1.0);
  float lit = smoothstep(-0.08, 0.12, dot(n, uSun)) * uUsed;
  float tw = 0.75 + 0.25 * sin(uTime * (0.6 + aSeed * 1.7) + aSeed * 40.0);
  vec3 dim = vec3(0.55, 0.64, 0.80);
  vec3 gold = vec3(1.0, 0.78, 0.42);
  vColor = mix(dim, gold, lit) * (0.85 + 0.6 * uFlash);
  vAlpha = (0.3 + 0.7 * facing) * mix(0.55, 1.0, lit) * tw;
  vec4 mv = viewMatrix * world;
  gl_PointSize = aSize * mix(1.0, 1.25, lit) * uPixel * (uHeight / 820.0) * (4.2 / -mv.z);
  gl_Position = projectionMatrix * mv;
}`;

interface Arc {
  line: THREE.Line; mat: THREE.LineBasicMaterial; pts: THREE.Vector3[]; t: number; dur: number; tail: number;
  live: boolean; color: THREE.Color; onDone?: () => void;
}
interface Ripple { mesh: THREE.Mesh; mat: THREE.MeshBasicMaterial; t: number; dur: number; size: number; live: boolean }
interface Burst { origin: THREE.Vector3; vel: THREE.Vector3[]; t: number; live: boolean }
interface Satellite {
  name: string; pivot: THREE.Group; node: THREE.Mesh; halo: THREE.Mesh; speed: number; flash: number; label: HTMLDivElement;
}
interface Label { el: HTMLDivElement; local: THREE.Vector3; born: number; ttl: number }

function hashOf(s: string) {
  let h = 2166136261;
  for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
  return (h >>> 0) / 4294967296;
}

export class GlobeScene {
  private host: HTMLElement;
  private labelsLayer: HTMLDivElement;
  private renderer: THREE.WebGLRenderer;
  private composer: EffectComposer;
  private bloom: UnrealBloomPass;
  private scene = new THREE.Scene();
  private camera = new THREE.PerspectiveCamera(32, 1, 0.1, 100);
  // Brahman is drawn in its own pass on top of the earth, placed each frame so that it keeps the size and spot
  // on screen it has in the wide shot, however close the camera moves in on a small country.
  private moonScene = new THREE.Scene();
  private refCam = new THREE.PerspectiveCamera(32, 1, 0.1, 100);
  private earthGroup = new THREE.Group();
  private earth: Earth;
  private uniforms = { uTime: { value: 0 }, uBeam: { value: 0 }, uPulse: { value: -10 }, uPixel: { value: 1 }, uHeight: { value: 800 }, uDotScale: { value: 1 } };
  private dotColor: THREE.BufferAttribute;
  private sitePos: THREE.BufferAttribute;
  private siteColor: THREE.BufferAttribute;
  private siteSize: THREE.BufferAttribute;
  private siteBorn: THREE.BufferAttribute;
  private siteGeo: THREE.BufferGeometry;
  private pillarPos: THREE.BufferAttribute;
  private pillarGeo: THREE.BufferGeometry;
  private pillars = 0;
  private sites = new Map<string, { i: number; state: SiteState; dot: number }>();
  // Small target countries get a finer grid of dots (see fine.ts). Their indexes follow the globe's own, so a
  // site can sit on one like on any other dot.
  private fine: Float32Array | null = null;
  private fineGen = 0;
  private finePts: THREE.Points | null = null;
  // Bright borders and names of the target countries (so neighbours in a Europe question stay apart).
  private outlineGen = 0;
  private outline: THREE.LineSegments | null = null;
  private outlineMat = new THREE.LineBasicMaterial({ color: 0xffb08a, transparent: true, opacity: 0.55, depthWrite: false });
  private countryNames: { el: HTMLDivElement; local: THREE.Vector3; iso: number }[] = [];
  // Countries where the run has found a company; only these get their name on the globe (Ronak, 2026-12-18).
  private named = new Set<number>();
  // Where companies are, when the run has settled it (website host -> two-letter code); otherwise the site's
  // country-code domain (.de, .co.uk) is the only clue.
  private places = new Map<string, string>();
  private fineBy = new Map<number, number[]>();
  private dotSize!: THREE.BufferAttribute;
  private arcs: Arc[] = [];
  private headPos: THREE.BufferAttribute;
  private headColor: THREE.BufferAttribute;
  private ripples: Ripple[] = [];
  private bursts: Burst[] = [];
  private sparkPos: THREE.BufferAttribute;
  private sparkGeo: THREE.BufferGeometry;
  private satellites = new Map<string, Satellite>();
  private vault: THREE.Group;
  private vaultFlash = 0;
  private moon: THREE.Group;
  private moonBody: THREE.Mesh;
  private moonSpin = new THREE.Group();
  private moonUni = { uSun: { value: new THREE.Vector3(0, 0, 1) }, uCenter: { value: new THREE.Vector3() }, uFlash: { value: 0 }, uUsed: { value: 0 } };
  private moonHaloMat!: THREE.ShaderMaterial;
  private moonRimMat!: THREE.ShaderMaterial;
  private coolGlow = new THREE.Color(0x9fb4d6);
  private warmGlow = new THREE.Color(0xffb35c);
  private moonRadius = 0.34;
  private moonShrink = 1; // narrow screens draw the planet smaller
  private moonCompanies: number | null = null;
  private moonLabel: HTMLDivElement;
  private moonFlash = 0;
  private moonPhase = 0.5; // lit fraction shown now, eased toward moonTarget
  private moonTarget = 0.5;
  private moonUsed = false;
  private moonBase = new THREE.Vector3(-0.6, -0.92, 0.35); // set in resize: wide stages put it left of the globe
  // On the run page the globe sits right of and below the centre, so the cards over the top-left and the
  // right rail cover sky, not the target countries.
  private framed: boolean;
  private labels: Label[] = [];
  private lastRead: number | null = null;
  private focus = new Set<number>();
  private focusList: number[] = [];
  // Camera director: with target countries the globe holds still, zoomed onto them; without, it swings round
  // to face each new hit, then drifts until the next one.
  private aim: { rx: number; ry: number } | null = null;
  private aimAt = -10;
  private zoom = 1;
  private zoomNow = 1;
  private lens = 1; // < 1 narrows the field of view for very small target countries
  private userUntil = 0;
  // A kept site pulls the camera in close for a moment, then it eases back out (to the target countries
  // when the run has them).
  private punchUntil = 0;
  private focusAim: { rx: number; ry: number } | null = null;
  private borderMat!: THREE.LineBasicMaterial;
  private coastMat!: THREE.LineBasicMaterial;
  // Adaptive quality: bloom and pixel ratio step down when frames run slow.
  // Horizon framing: the globe is drawn much larger than the view with its top edge at this fraction of the
  // height, like a planet rising, while the canvas stays the size of the view.
  private horizon: number | null = null;
  private quality = 2;
  private useBloom = true;
  private slow = 0;
  private frames = 0;
  private frame = 0;
  private last = 0;
  private visible = true;
  private reduced: boolean;
  private demo: boolean;
  private demoAt = 0;
  private intro = 0;
  private distance = 4.6;
  private drag = { on: false, x: 0, y: 0, vx: 0, vy: 0, rx: 0.35, ry: 0 };
  private cleanup: (() => void)[] = [];
  private tmp = new THREE.Vector3();
  // Cinematography (run page only): a director picks a shot from what the research is doing and the camera
  // glides between shots on springs. Opening: a high, wide crane down onto the earth. Searching: a wide,
  // slow lateral orbit that keeps the satellites in frame. Reading: a closer tracking shot with a faint
  // hand-held sway. A kept site: a quick push-in with a tighter lens, a slight dutch tilt and letterbox bars.
  // Brahman answering: the camera swings toward the moon. A finished run: a slow, wide closing orbit.
  // The globe's centre stays on the same spot of the screen throughout, so the cards never cover it.
  private cine = false;
  private finished = false;
  private shot: Shot = "establish";
  private shotUntil = 0;
  private lastHero = -99;
  private lastMoonShot = -99;
  private lastSearchAt = -99;
  private lastReadAt = -99;
  private heroSide = 1;
  private cam = { yaw: 0.6, pitch: 0.5, roll: 0, fov: 38, zoom: 1.7 };
  private camVel = { yaw: 0, pitch: 0, roll: 0, fov: 0, zoom: 0 };
  private bars: HTMLDivElement | null = null;
  private euler = new THREE.Euler(0, 0, 0, "YXZ");

  constructor(host: HTMLElement, opts: { demo?: boolean; labels?: boolean; horizon?: number; framed?: boolean } = {}) {
    this.host = host;
    this.demo = !!opts.demo;
    this.framed = !!opts.framed;
    this.horizon = opts.horizon ?? null;
    this.reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    this.renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: "high-performance" });
    // The horizon globe on the public pages is decoration: a lower pixel ratio keeps them light.
    this.renderer.setPixelRatio(Math.min(this.horizon != null ? 1.25 : 1.5, window.devicePixelRatio));
    // The composer's targets skip colour management on clear, so hand it the linear value.
    this.renderer.setClearColor(new THREE.Color(STAGE.bg).convertSRGBToLinear(), 1);
    this.renderer.domElement.setAttribute("aria-hidden", "true");
    host.appendChild(this.renderer.domElement);
    this.labelsLayer = document.createElement("div");
    this.labelsLayer.className = "globe-labels";
    this.labelsLayer.setAttribute("aria-hidden", "true");
    if (opts.labels === false) this.labelsLayer.style.display = "none";
    host.appendChild(this.labelsLayer);
    this.uniforms.uPixel.value = this.renderer.getPixelRatio();

    this.scene.add(this.earthGroup);
    this.earthGroup.rotation.set(0.35, 0, 0);
    this.earth = buildEarth();

    // Stars far behind.
    const starGeo = new THREE.BufferGeometry();
    const stars = new Float32Array(1800 * 3);
    for (let i = 0; i < 1800; i++) {
      const v = new THREE.Vector3().randomDirection().multiplyScalar(18 + Math.random() * 14);
      stars.set([v.x, v.y, v.z], i * 3);
    }
    starGeo.setAttribute("position", new THREE.BufferAttribute(stars, 3));
    this.scene.add(new THREE.Points(starGeo, new THREE.PointsMaterial({ color: 0x8a96aa, size: 0.045, transparent: true, opacity: 0.55, depthWrite: false })));

    // The solid core hides the far side's dots, so the globe reads as a ball.
    const core = new THREE.Mesh(new THREE.SphereGeometry(0.992, 64, 48), new THREE.MeshBasicMaterial({ color: STAGE.core }));
    core.renderOrder = 0;
    this.earthGroup.add(core);

    // Atmosphere: a fresnel halo outside, a faint rim inside.
    const halo = new THREE.Mesh(new THREE.SphereGeometry(1.22, 64, 48), new THREE.ShaderMaterial({
      vertexShader: GLOW_VERT, fragmentShader: HALO_FRAG, side: THREE.BackSide, transparent: true, depthWrite: false,
      blending: THREE.AdditiveBlending,
      uniforms: { uColor: { value: new THREE.Color(STAGE.glow) }, uPower: { value: 2.6 }, uStrength: { value: 0.55 } },
    }));
    halo.scale.setScalar(1);
    this.scene.add(halo);
    const rim = new THREE.Mesh(new THREE.SphereGeometry(1.005, 64, 48), new THREE.ShaderMaterial({
      vertexShader: GLOW_VERT, fragmentShader: GLOW_FRAG, transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
      uniforms: { uColor: { value: new THREE.Color(STAGE.glow) }, uPower: { value: 3.5 }, uStrength: { value: 0.22 } },
    }));
    this.earthGroup.add(rim);

    // Graticule.
    const grat: number[] = [];
    const R = 1.002;
    for (let lat = -60; lat <= 60; lat += 30) {
      for (let k = 0; k < 96; k++) {
        const a = (k / 96) * Math.PI * 2, b = ((k + 1) / 96) * Math.PI * 2, c = Math.cos((lat * Math.PI) / 180), y = Math.sin((lat * Math.PI) / 180);
        grat.push(Math.cos(a) * c * R, y * R, Math.sin(a) * c * R, Math.cos(b) * c * R, y * R, Math.sin(b) * c * R);
      }
    }
    for (let lon = 0; lon < 180; lon += 30) {
      for (let k = 0; k < 96; k++) {
        const a = (k / 96) * Math.PI * 2, b = ((k + 1) / 96) * Math.PI * 2, t = (lon * Math.PI) / 180;
        grat.push(Math.cos(a) * Math.cos(t) * R, Math.sin(a) * R, Math.cos(a) * Math.sin(t) * R,
          Math.cos(b) * Math.cos(t) * R, Math.sin(b) * R, Math.cos(b) * Math.sin(t) * R);
      }
    }
    const gratGeo = new THREE.BufferGeometry();
    gratGeo.setAttribute("position", new THREE.Float32BufferAttribute(grat, 3));
    this.earthGroup.add(new THREE.LineSegments(gratGeo, new THREE.LineBasicMaterial({ color: 0x8fa3c0, transparent: true, opacity: 0.07, depthWrite: false })));

    const pointMat = () => new THREE.ShaderMaterial({ vertexShader: POINT_VERT, fragmentShader: POINT_FRAG, uniforms: this.uniforms, transparent: true, depthWrite: false });

    // Earth dots.
    const n = this.earth.country.length;
    const dotGeo = new THREE.BufferGeometry();
    dotGeo.setAttribute("position", new THREE.BufferAttribute(this.earth.positions, 3));
    this.dotColor = new THREE.BufferAttribute(new Float32Array(n * 3), 3);
    const dotSize = new Float32Array(n);
    for (let i = 0; i < n; i++) dotSize[i] = this.earth.country[i] >= 0 ? 2.2 : 0.65;
    dotGeo.setAttribute("aColor", this.dotColor);
    this.dotSize = new THREE.BufferAttribute(dotSize, 1);
    dotGeo.setAttribute("aSize", this.dotSize);
    dotGeo.setAttribute("aBorn", new THREE.BufferAttribute(new Float32Array(n).fill(-1), 1));
    this.earthGroup.add(new THREE.Points(dotGeo, pointMat()));
    this.paintDots();

    // Coastlines and country borders: faint from afar, clearer when the camera moves in. The opaque core
    // hides the far side.
    const lines = earthLines(1.003);
    const lineObj = (pos: Float32Array, mat: THREE.LineBasicMaterial) => {
      const g = new THREE.BufferGeometry();
      g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
      this.earthGroup.add(new THREE.LineSegments(g, mat));
    };
    this.coastMat = new THREE.LineBasicMaterial({ color: 0x9fbbe0, transparent: true, opacity: 0.2, depthWrite: false });
    this.borderMat = new THREE.LineBasicMaterial({ color: 0xc8d6ea, transparent: true, opacity: 0.1, depthWrite: false });
    lineObj(lines.coast, this.coastMat);
    lineObj(lines.borders, this.borderMat);

    // Sites and pillars.
    this.siteGeo = new THREE.BufferGeometry();
    this.sitePos = new THREE.BufferAttribute(new Float32Array(MAX_SITES * 3), 3);
    this.siteColor = new THREE.BufferAttribute(new Float32Array(MAX_SITES * 3), 3);
    this.siteSize = new THREE.BufferAttribute(new Float32Array(MAX_SITES), 1);
    this.siteBorn = new THREE.BufferAttribute(new Float32Array(MAX_SITES), 1);
    this.siteGeo.setAttribute("position", this.sitePos);
    this.siteGeo.setAttribute("aColor", this.siteColor);
    this.siteGeo.setAttribute("aSize", this.siteSize);
    this.siteGeo.setAttribute("aBorn", this.siteBorn);
    this.siteGeo.setDrawRange(0, 0);
    this.earthGroup.add(new THREE.Points(this.siteGeo, pointMat()));
    this.pillarGeo = new THREE.BufferGeometry();
    this.pillarPos = new THREE.BufferAttribute(new Float32Array(MAX_SITES * 6), 3);
    this.pillarGeo.setAttribute("position", this.pillarPos);
    this.pillarGeo.setDrawRange(0, 0);
    this.earthGroup.add(new THREE.LineSegments(this.pillarGeo, new THREE.LineBasicMaterial({
      color: STAGE.kept, transparent: true, opacity: 0.85, blending: THREE.AdditiveBlending, depthWrite: false })));

    // Arc pool (scene space) and their glowing heads.
    for (let i = 0; i < ARCS; i++) {
      const geo = new THREE.BufferGeometry();
      geo.setAttribute("position", new THREE.BufferAttribute(new Float32Array((SEG + 1) * 3), 3));
      const mat = new THREE.LineBasicMaterial({ transparent: true, opacity: 0.9, blending: THREE.AdditiveBlending, depthWrite: false });
      const line = new THREE.Line(geo, mat);
      line.visible = false;
      line.frustumCulled = false;
      this.scene.add(line);
      this.arcs.push({ line, mat, pts: [], t: 0, dur: 1, tail: 0.3, live: false, color: new THREE.Color() });
    }
    const headGeo = new THREE.BufferGeometry();
    this.headPos = new THREE.BufferAttribute(new Float32Array(ARCS * 3).fill(999), 3);
    this.headColor = new THREE.BufferAttribute(new Float32Array(ARCS * 3), 3);
    headGeo.setAttribute("position", this.headPos);
    headGeo.setAttribute("aColor", this.headColor);
    headGeo.setAttribute("aSize", new THREE.BufferAttribute(new Float32Array(ARCS).fill(5.5), 1));
    headGeo.setAttribute("aBorn", new THREE.BufferAttribute(new Float32Array(ARCS).fill(-1), 1));
    const heads = new THREE.Points(headGeo, new THREE.ShaderMaterial({
      vertexShader: POINT_VERT.replace("float facing = clamp(dot(n, toCam), 0.0, 1.0);", "float facing = 1.0;"),
      fragmentShader: POINT_FRAG, uniforms: this.uniforms, transparent: true, depthWrite: false, blending: THREE.AdditiveBlending }));
    heads.frustumCulled = false;
    this.scene.add(heads);

    // Ripples (earth space).
    const ringGeo = new THREE.RingGeometry(0.82, 1, 48);
    for (let i = 0; i < RIPPLES; i++) {
      const mat = new THREE.MeshBasicMaterial({ transparent: true, opacity: 0, side: THREE.DoubleSide, blending: THREE.AdditiveBlending, depthWrite: false });
      const mesh = new THREE.Mesh(ringGeo, mat);
      mesh.visible = false;
      this.earthGroup.add(mesh);
      this.ripples.push({ mesh, mat, t: 0, dur: 1, size: 0.1, live: false });
    }

    // Spark bursts (earth space).
    this.sparkGeo = new THREE.BufferGeometry();
    this.sparkPos = new THREE.BufferAttribute(new Float32Array(BURSTS * SPARKS * 3).fill(999), 3);
    const sparkColor = new Float32Array(BURSTS * SPARKS * 3);
    const gold = new THREE.Color(STAGE.found);
    for (let i = 0; i < BURSTS * SPARKS; i++) sparkColor.set([gold.r, gold.g, gold.b], i * 3);
    this.sparkGeo.setAttribute("position", this.sparkPos);
    this.sparkGeo.setAttribute("aColor", new THREE.BufferAttribute(sparkColor, 3));
    this.sparkGeo.setAttribute("aSize", new THREE.BufferAttribute(new Float32Array(BURSTS * SPARKS).fill(3.2), 1));
    this.sparkGeo.setAttribute("aBorn", new THREE.BufferAttribute(new Float32Array(BURSTS * SPARKS).fill(-1), 1));
    const sparks = new THREE.Points(this.sparkGeo, new THREE.ShaderMaterial({ vertexShader: POINT_VERT, fragmentShader: POINT_FRAG,
      uniforms: this.uniforms, transparent: true, depthWrite: false, blending: THREE.AdditiveBlending }));
    sparks.frustumCulled = false;
    this.earthGroup.add(sparks);
    for (let i = 0; i < BURSTS; i++) this.bursts.push({ origin: new THREE.Vector3(), vel: Array.from({ length: SPARKS }, () => new THREE.Vector3()), t: 0, live: false });

    // The vault: where kept sites go (your spreadsheet). It has no counter of its own; the run screen's
    // numbers are the one place totals are shown.
    this.vault = new THREE.Group();
    this.vault.position.set(1.62, 0.92, 0.1);
    const vRing = new THREE.Mesh(new THREE.TorusGeometry(0.11, 0.008, 12, 64), new THREE.MeshBasicMaterial({ color: STAGE.kept }));
    vRing.rotation.x = Math.PI / 2;
    const vCore = new THREE.Mesh(new THREE.OctahedronGeometry(0.045, 0), new THREE.MeshBasicMaterial({ color: 0xffe2cf, wireframe: true }));
    this.vault.add(vRing, vCore);
    this.scene.add(this.vault);

    // Brahman, our company database, as a second planet drawn like the earth: a ball of glowing dots with a
    // dark core, a warm atmosphere and a thin ring of smaller dots. It grows with the database.
    this.moon = new THREE.Group();
    this.moon.position.copy(this.moonBase);
    this.moonBody = new THREE.Mesh(new THREE.SphereGeometry(0.985, 48, 32), new THREE.MeshBasicMaterial({ color: STAGE.core }));
    const N = 2600, RING = 1800;
    const pos = new Float32Array((N + RING) * 3), size = new Float32Array(N + RING), seed = new Float32Array(N + RING);
    const golden = Math.PI * (3 - Math.sqrt(5));
    for (let i = 0; i < N; i++) {
      const y = 1 - (2 * (i + 0.5)) / N, r = Math.sqrt(1 - y * y), a = i * golden;
      pos.set([Math.cos(a) * r, y, Math.sin(a) * r], i * 3);
      size[i] = 2.1;
      seed[i] = hashOf("b" + i);
    }
    for (let j = 0; j < RING; j++) {
      const a = hashOf("ra" + j) * Math.PI * 2, rr = 1.5 + Math.pow(hashOf("rr" + j), 1.6) * 0.45;
      pos.set([Math.cos(a) * rr, (hashOf("ry" + j) - 0.5) * 0.03, Math.sin(a) * rr], (N + j) * 3);
      size[N + j] = 0.6;
      seed[N + j] = hashOf("s" + j);
    }
    const bGeo = new THREE.BufferGeometry();
    bGeo.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    bGeo.setAttribute("aSize", new THREE.BufferAttribute(size, 1));
    bGeo.setAttribute("aSeed", new THREE.BufferAttribute(seed, 1));
    const bPts = new THREE.Points(bGeo, new THREE.ShaderMaterial({ vertexShader: BRAHMAN_VERT, fragmentShader: POINT_FRAG,
      uniforms: { ...this.uniforms, ...this.moonUni }, transparent: true, depthWrite: false }));
    bPts.frustumCulled = false;
    const bRim = new THREE.Mesh(new THREE.SphereGeometry(1.005, 48, 32), new THREE.ShaderMaterial({
      vertexShader: GLOW_VERT, fragmentShader: GLOW_FRAG, transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
      uniforms: { uColor: { value: new THREE.Color(0xffc777) }, uPower: { value: 4 }, uStrength: { value: 0.1 } },
    }));
    this.moonRimMat = bRim.material as THREE.ShaderMaterial;
    this.moonHaloMat = new THREE.ShaderMaterial({
      vertexShader: GLOW_VERT, fragmentShader: HALO_FRAG, side: THREE.BackSide, transparent: true, depthWrite: false,
      blending: THREE.AdditiveBlending,
      uniforms: { uColor: { value: new THREE.Color(0x9fb4d6) }, uPower: { value: 3 }, uStrength: { value: 0.2 } },
    });
    const bHalo = new THREE.Mesh(new THREE.SphereGeometry(1.22, 48, 32), this.moonHaloMat);
    // The ring is tilted like a planet's; the ball spins slowly inside it.
    this.moonSpin.add(this.moonBody, bPts);
    this.moonSpin.rotation.set(0.42, 0, 0.18);
    this.moon.add(this.moonSpin, bRim, bHalo);
    this.moon.scale.setScalar(this.moonRadius);
    this.moonScene.add(this.moon);
    this.moonLabel = this.makeLabel("moon", "Brahman");
    this.setMoon(null);
    // Only the run page has a Brahman to show; the public pages' decorative globes leave the moon out.
    if (this.horizon != null || this.demo) { this.moon.visible = false; this.moonLabel.style.display = "none"; }

    this.composer = new EffectComposer(this.renderer);
    this.composer.addPass(new RenderPass(this.scene, this.camera));
    const moonPass = new RenderPass(this.moonScene, this.camera);
    moonPass.clear = false;
    moonPass.clearDepth = true;
    this.composer.addPass(moonPass);
    this.bloom = new UnrealBloomPass(new THREE.Vector2(256, 256), 0.5, 0.2, 0.6);
    this.composer.addPass(this.bloom);
    this.composer.addPass(new OutputPass());

    this.cine = this.framed && this.horizon == null && !this.demo && !this.reduced;
    if (this.cine) {
      this.bars = document.createElement("div");
      this.bars.className = "globe-bars";
      this.bars.setAttribute("aria-hidden", "true");
      host.appendChild(this.bars);
    }

    this.bindEvents();
    this.resize();
    if (this.demo) this.seedDemo();
    this.schedule();
    if (this.reduced) this.render();
  }

  // --- public ---------------------------------------------------------------------------------------

  setFocus(alpha2: string[]) {
    this.focus = focusDots(this.earth, alpha2);
    this.focusList = [...this.focus];
    if (this.focus.size) {
      // Hold still facing the target countries, zoomed so they fill the view.
      const c = new THREE.Vector3();
      for (const i of this.focus) c.add(this.dotLocal(i));
      c.normalize();
      let spread = 0;
      const angles = this.focusList.map((i) => this.dotLocal(i).angleTo(c)).sort((a, b) => a - b);
      spread = angles[Math.floor(angles.length * 0.9)] ?? 0;
      this.aim = this.focusAim = this.rotationFacing(c);
      // Small countries (the UK, most of Europe) get a close shot that fills the view; big ones stay wide.
      const want = 0.13 + spread * 2.4;
      // Wider targets (a continent, the US, India): close enough that their edge sits at about 70% of the
      // half-height of the view (32 degree lens), instead of the whole globe.
      const aspect = this.camera.aspect || 1;
      const fit = (Math.cos(spread) + Math.sin(spread) / (0.7 * Math.tan((16 * Math.PI) / 180) * Math.min(1, aspect))) / this.distance;
      this.zoom = Math.max(0.27, Math.min(1, want, fit));
      // Tiny countries (the Netherlands, Switzerland, Belgium) would need the camera inside the globe; a longer
      // lens brings them the rest of the way.
      this.lens = Math.max(0.45, Math.min(1, want / 0.27));
      this.drag.vx = this.drag.vy = 0;
    } else {
      this.aim = this.focusAim = null;
      this.zoom = 1;
      this.lens = 1;
    }
    this.setFine(alpha2);
    this.setOutline(alpha2);
    this.replaceSites();
    this.paintDots();
    this.render();
  }

  private setOutline(alpha2: string[]) {
    const gen = ++this.outlineGen;
    if (this.outline) { this.earthGroup.remove(this.outline); this.outline.geometry.dispose(); this.outline = null; }
    for (const n of this.countryNames) n.el.remove();
    this.countryNames = [];
    if (!this.focus.size || this.horizon != null || this.demo) return;
    focusOutline(alpha2).then(({ segments, names }) => {
      if (gen !== this.outlineGen) return;
      const g = new THREE.BufferGeometry();
      g.setAttribute("position", new THREE.BufferAttribute(segments, 3));
      this.outline = new THREE.LineSegments(g, this.outlineMat);
      this.earthGroup.add(this.outline);
      {
        this.countryNames = names.map((n) => ({ el: this.makeLabel("country", n.name), local: new THREE.Vector3(...n.pos), iso: n.iso }));
      }
      if (!this.frame && this.composer) this.render();
    }).catch(() => {});
  }

  // A finished run (not a replay) gets the slow closing orbit instead of the working shots.
  setFinished(done: boolean) {
    this.finished = done;
  }

  // Swap the fine grid for the current target countries: built in the background only when the shot is
  // close, while the coarse dots of those countries step aside.
  private setFine(alpha2: string[]) {
    const gen = ++this.fineGen;
    if (this.finePts) { this.earthGroup.remove(this.finePts); this.finePts.geometry.dispose(); this.finePts = null; }
    this.fine = null;
    this.fineBy.clear();
    const sizes = this.dotSize.array as Float32Array;
    for (let i = 0; i < sizes.length; i++) sizes[i] = this.earth.country[i] >= 0 ? 2.2 : 0.65;
    this.dotSize.needsUpdate = true;
    if (!this.focus.size || this.zoom >= 0.7 || this.horizon != null || this.demo) return;
    const density = (this.earth.country.length / (this.zoom * this.zoom * this.lens * this.lens)) * 1.1;
    fineDots(alpha2, density).then(({ pts, iso }) => {
      if (gen !== this.fineGen || !pts.length) return;
      this.fine = pts;
      iso.forEach((c, k) => { if (!this.fineBy.has(c)) this.fineBy.set(c, []); this.fineBy.get(c)!.push(k); });
      const n = pts.length / 3;
      const g = new THREE.BufferGeometry();
      g.setAttribute("position", new THREE.BufferAttribute(pts, 3));
      const col = new Float32Array(n * 3), size = new Float32Array(n).fill(1.7);
      const c = new THREE.Color(STAGE.focus);
      for (let i = 0; i < n; i++) col.set([c.r, c.g, c.b], i * 3);
      g.setAttribute("aColor", new THREE.BufferAttribute(col, 3));
      g.setAttribute("aSize", new THREE.BufferAttribute(size, 1));
      g.setAttribute("aBorn", new THREE.BufferAttribute(new Float32Array(n).fill(-1), 1));
      this.finePts = new THREE.Points(g, new THREE.ShaderMaterial({ vertexShader: POINT_VERT, fragmentShader: POINT_FRAG,
        uniforms: this.uniforms, transparent: true, depthWrite: false }));
      this.earthGroup.add(this.finePts);
      for (const i of this.focus) sizes[i] = 0;
      this.dotSize.needsUpdate = true;
      this.replaceSites();
      if (!this.frame && this.composer) this.render();
    }).catch(() => {});
  }

  // Brahman's tally for this run: the lit share of the moon is proven / (proven + unconfirmed).
  setMoon(m: MoonState | null) {
    // Size grows with the database: ~0.36 of the earth's radius at 4 lakh companies, ~0.44 at 1 crore.
    this.moonCompanies = m?.companies ?? null;
    const n = this.moonCompanies;
    this.moonRadius = n ? Math.min(0.5, 0.26 + 0.06 * Math.log10(Math.max(1e4, n) / 1e4)) : 0.34;
    this.moon.scale.setScalar(this.moonRadius * this.moonShrink);
    const decided = m ? m.proven + m.unconfirmed : 0;
    this.moonUsed = !!m && m.supplied > 0;
    this.moonTarget = decided ? m!.proven / decided : this.moonUsed ? 0.5 : 0.08;
    const name = n ? `Brahman · ${companiesWords(n)}` : "Brahman";
    const lines = !m || !m.supplied ? [name, "not asked in this run"]
      : !decided ? [name, `${m.supplied} supplied, checking`]
      : [name, `${m.proven} of ${decided} supplied proven · ${Math.round((m.proven / decided) * 100)}%`];
    this.moonLabel.innerHTML = "<b></b><span></span>";
    this.moonLabel.querySelector("b")!.textContent = lines[0];
    this.moonLabel.querySelector("span")!.textContent = lines[1];
    this.moonLabel.classList.toggle("idle", !this.moonUsed);
    if (!this.frame && this.composer) this.render();
  }

  // The earth rotation (rx, ry) that brings a local point to the front, taking the short way round.
  private rotationFacing(p: THREE.Vector3) {
    const ry = Math.atan2(-p.x, p.z);
    const rx = Math.atan2(p.y, Math.hypot(p.x, p.z));
    const wrap = (a: number) => a - Math.round(a / (Math.PI * 2)) * Math.PI * 2;
    return { rx: Math.max(-0.9, Math.min(1.2, rx)), ry: this.drag.ry + wrap(ry - this.drag.ry) };
  }

  // Sites placed before the target countries were known move onto them (only sites without a country code).
  private replaceSites() {
    this.pillars = 0;
    for (const [site, s] of this.sites) {
      s.dot = this.pickDot(site);
      const p = this.dotLocal(s.dot).multiplyScalar(1.012);
      this.sitePos.setXYZ(s.i, p.x, p.y, p.z);
      if (s.state === "kept") this.pillar(site, s.dot);
    }
    this.sitePos.needsUpdate = true;
    this.pillarGeo.setDrawRange(0, this.pillars * 2);
    this.renameCountries();
  }

  private pillar(site: string, dot: number) {
    const base = this.dotLocal(dot);
    const h = 1.04 + 0.05 + hashOf(site) * 0.1;
    this.pillarPos.setXYZ(this.pillars * 2, base.x, base.y, base.z);
    this.pillarPos.setXYZ(this.pillars * 2 + 1, base.x * h, base.y * h, base.z * h);
    this.pillarPos.needsUpdate = true;
    this.pillars++;
    this.pillarGeo.setDrawRange(0, this.pillars * 2);
  }

  private bumpVault() {
    this.vaultFlash = 1;
  }

  feed(sig: GlobeSignal, animate: boolean) {
    const fx = animate && !this.reduced;
    if (sig.source === BRAHMAN) { this.feedMoon(sig, fx); return; }
    if (sig.kind === "search") {
      if (fx) this.lastSearchAt = this.uniforms.uTime.value;
      if (fx) this.uniforms.uPulse.value = this.uniforms.uTime.value;
      const sat = sig.source ? this.satellite(sig.source) : null;
      if (sat && fx) {
        sat.flash = 1;
        const from = sat.node.getWorldPosition(new THREE.Vector3());
        const pool = this.focus.size ? [...this.focus] : this.earth.land;
        const shots = 3 + Math.floor(Math.random() * 3);
        for (let k = 0; k < shots; k++) {
          const dot = pool[Math.floor(Math.random() * pool.length)];
          this.arc(from, this.dotWorld(dot), STAGE.search, 1.1 + Math.random() * 0.5, 0.35, k * 0.08);
        }
      }
      if (sig.site && fx) this.ripple(this.siteLocal(sig.site), STAGE.search, 0.09, 1.4);
      return;
    }
    if (sig.kind === "records") { if (fx) this.vaultFlash = 1; return; }
    const state = STATE_OF[sig.kind];
    if (!state || !sig.site) return;
    const s = this.light(sig.site, state, fx);
    if (!s) return;
    if (!fx) return;
    const local = this.dotLocal(s.dot);
    // No target countries: swing round to each hit. A kept site always wins; reads at most every 1.6 s.
    const t = this.uniforms.uTime.value;
    if (sig.kind === "read") this.lastReadAt = t;
    if (sig.kind === "kept" && this.horizon == null) {
      this.aim = this.rotationFacing(local);
      this.aimAt = t;
      this.punchUntil = t + 2.6;
      // The full hero shot at most every 7 s, so a burst of keeps doesn't turn into a strobe.
      if (this.cine && t - this.lastHero > 7) {
        this.shot = "hero";
        this.shotUntil = t + 3.2;
        this.lastHero = t;
        this.heroSide = -this.heroSide;
        this.punchUntil = t + 3.2;
      }
    } else if (!this.focus.size && t > this.punchUntil && t - this.aimAt > 1.6) {
      this.aim = this.rotationFacing(local);
      this.aimAt = t;
    }
    if (sig.kind === "read" || sig.kind === "queued") {
      if (this.lastRead !== null && this.lastRead !== s.dot && sig.kind === "read") {
        this.arc(this.dotWorld(this.lastRead), this.dotWorld(s.dot), STAGE.hop, 0.9, 0.5);
      }
      if (sig.kind === "read") this.lastRead = s.dot;
      this.ripple(local, STAGE.seen, 0.045, 0.9);
    } else if (sig.kind === "kept") {
      this.ripple(local, STAGE.kept, 0.16, 1.6);
      this.ripple(local, STAGE.kept, 0.09, 1.1, 0.25);
      this.arc(this.dotWorld(s.dot), this.vault.getWorldPosition(new THREE.Vector3()), STAGE.kept, 1.3, 0.45, 0, () => {
        this.bumpVault();
        this.vaultFlash = 1;
      });
      this.siteLabel(sig.site, local);
    } else if (sig.kind === "found") {
      this.burst(local);
    } else if (state === "dropped") {
      this.ripple(local, STAGE.dropped, 0.07, 1.0);
    } else if (state === "bad") {
      this.ripple(local, STAGE.bad, 0.1, 1.2);
    }
  }

  // Brahman's steps come from the moon: a beam to each company it supplies, a gold one for each it serves
  // with every detail already proven.
  private feedMoon(sig: GlobeSignal, fx: boolean) {
    if (fx) this.moonFlash = 1;
    const t = this.uniforms.uTime.value;
    if (fx && this.cine && this.moon.visible && t - this.lastMoonShot > 12 && t > this.shotUntil) {
      this.shot = "moon";
      this.shotUntil = t + 2.8;
      this.lastMoonShot = t;
    }
    const state = STATE_OF[sig.kind];
    if (!sig.site || !state) return;
    const s = this.light(sig.site, state, fx);
    if (!s || !fx) return;
    const from = this.moonBody.getWorldPosition(new THREE.Vector3());
    if (sig.kind === "kept") {
      this.arc(from, this.dotWorld(s.dot), STAGE.found, 1.2, 0.4);
      this.ripple(this.dotLocal(s.dot), STAGE.kept, 0.12, 1.4, 0.9);
      this.siteLabel(sig.site, this.dotLocal(s.dot));
    } else {
      this.arc(from, this.dotWorld(s.dot), 0xf3e6d2, 1.0 + Math.random() * 0.4, 0.3);
    }
  }

  render() {
    if (this.useBloom) this.composer.render();
    else {
      this.renderer.render(this.scene, this.camera);
      this.renderer.autoClear = false;
      this.renderer.clearDepth();
      this.renderer.render(this.moonScene, this.camera);
      this.renderer.autoClear = true;
    }
    this.placeLabels();
  }

  dispose() {
    this.stop();
    this.cleanup.forEach((f) => f());
    this.scene.traverse((o) => {
      const m = o as THREE.Mesh;
      m.geometry?.dispose();
      (Array.isArray(m.material) ? m.material : [m.material]).forEach((x) => x?.dispose());
    });
    this.composer.dispose();
    this.renderer.dispose();
    this.renderer.domElement.remove();
    this.labelsLayer.remove();
    this.bars?.remove();
  }

  // --- building blocks ------------------------------------------------------------------------------

  private paintDots() {
    const land = new THREE.Color(STAGE.land), ocean = new THREE.Color(STAGE.ocean), focus = new THREE.Color(STAGE.focus);
    const dim = land.clone().multiplyScalar(0.55);
    const n = this.earth.country.length;
    for (let i = 0; i < n; i++) {
      const c = this.earth.country[i] < 0 ? ocean : this.focus.has(i) ? focus : this.focus.size ? dim : land;
      this.dotColor.setXYZ(i, c.r, c.g, c.b);
    }
    this.dotColor.needsUpdate = true;
  }

  private dotLocal(dot: number) {
    const coarse = this.earth.country.length;
    if (dot >= coarse && this.fine) {
      const k = (dot - coarse) * 3;
      return new THREE.Vector3(this.fine[k], this.fine[k + 1], this.fine[k + 2]);
    }
    const p = this.earth.positions;
    return new THREE.Vector3(p[dot * 3], p[dot * 3 + 1], p[dot * 3 + 2]);
  }
  private dotWorld(dot: number) {
    return this.earthGroup.localToWorld(this.dotLocal(dot).multiplyScalar(1.01));
  }
  private siteLocal(site: string) {
    return this.dotLocal(this.pickDot(site));
  }
  // Where a site sits: as siteDot, but inside a small target country on its fine grid, so sites spread across
  // the country instead of stacking on its few coarse dots.
  // The country a site is in, when known: settled by the run, else its country-code domain.
  private siteIso(site: string): number | undefined {
    const host = site.toLowerCase().replace(/^www\./, "");
    const cc = this.places.get(host) ?? host.split(".").pop() ?? "";
    return TLD_TO_ISO[cc.toLowerCase()];
  }

  private pickDot(site: string) {
    const iso = this.siteIso(site);
    const own = iso !== undefined ? this.earth.byCountry.get(iso) : undefined;
    const d = own?.length ? own[Math.floor(hashOf(site) * own.length)] : siteDot(this.earth, site, this.focusList);
    if (!this.fine || !this.fine.length || !this.focus.has(d)) return d;
    // On the fine grid, stay inside the same country: a German site never lands in the UK.
    const c = this.earth.country[d];
    const pool = c >= 0 ? this.fineBy.get(this.earth.ids[c]) : undefined;
    if (!pool?.length) return d;
    return this.earth.country.length + pool[Math.floor(hashOf(site + "#fine") * pool.length)];
  }

  // Run-settled company countries (finished runs): sites move onto their real country and it gets named.
  setPlaces(places: Record<string, string>) {
    this.places = new Map(Object.entries(places).map(([h, c]) => [h.toLowerCase().replace(/^www\./, ""), c]));
    this.replaceSites();
    if (!this.frame && this.composer) this.render();
  }

  private renameCountries() {
    this.named.clear();
    for (const [site, s] of this.sites) {
      if (s.state !== "kept") continue;
      const iso = this.siteIso(site);
      if (iso !== undefined) this.named.add(iso);
    }
  }

  private light(site: string, state: SiteState, fx: boolean) {
    let s = this.sites.get(site);
    if (!s) {
      if (this.sites.size >= MAX_SITES) return null;
      const dot = this.pickDot(site);
      s = { i: this.sites.size, state, dot };
      this.sites.set(site, s);
      const p = this.dotLocal(dot).multiplyScalar(1.012);
      this.sitePos.setXYZ(s.i, p.x, p.y, p.z);
      this.sitePos.needsUpdate = true;
      this.siteBorn.setX(s.i, fx ? this.uniforms.uTime.value : -1);
      this.siteBorn.needsUpdate = true;
      this.siteGeo.setDrawRange(0, this.sites.size);
    } else if (RANK[state] < RANK[s.state]) {
      return s;
    }
    const nowKept = state === "kept" && s.state !== "kept";
    if (nowKept) this.pillar(site, s.dot);
    s.state = state;
    if (nowKept) this.renameCountries();
    const col = new THREE.Color(state === "kept" ? STAGE.kept : state === "dropped" ? STAGE.dropped : state === "bad" ? STAGE.bad : STAGE.seen);
    this.siteColor.setXYZ(s.i, col.r, col.g, col.b);
    this.siteSize.setX(s.i, state === "kept" ? 8 : state === "seen" ? 5 : 3.6);
    this.siteColor.needsUpdate = true;
    this.siteSize.needsUpdate = true;
    return s;
  }

  private arc(from: THREE.Vector3, to: THREE.Vector3, color: number, dur: number, tail: number, delay = 0, onDone?: () => void) {
    const a = this.arcs.find((x) => !x.live) ?? this.arcs.reduce((m, x) => (x.t > m.t ? x : m));
    const mid = from.clone().add(to).multiplyScalar(0.5);
    const lift = Math.max(from.length(), to.length(), 1) + 0.18 + from.distanceTo(to) * 0.32;
    mid.normalize().multiplyScalar(lift);
    const curve = new THREE.QuadraticBezierCurve3(from.clone(), mid, to.clone());
    a.pts = curve.getPoints(SEG);
    const attr = a.line.geometry.getAttribute("position") as THREE.BufferAttribute;
    a.pts.forEach((p, i) => attr.setXYZ(i, p.x, p.y, p.z));
    attr.needsUpdate = true;
    a.line.geometry.setDrawRange(0, 0);
    a.color.set(color);
    a.mat.color.copy(a.color);
    a.t = -delay / dur;
    a.dur = dur;
    a.tail = tail;
    a.live = true;
    a.onDone = onDone;
    a.line.visible = true;
  }

  private ripple(local: THREE.Vector3, color: number, size: number, dur: number, delay = 0) {
    const r = this.ripples.find((x) => !x.live) ?? this.ripples.reduce((m, x) => (x.t > m.t ? x : m));
    const p = local.clone().normalize().multiplyScalar(1.004);
    r.mesh.position.copy(p);
    r.mesh.lookAt(p.clone().multiplyScalar(2));
    r.mat.color.set(color);
    r.t = -delay;
    r.dur = dur;
    r.size = size;
    r.live = true;
    r.mesh.visible = true;
    r.mesh.scale.setScalar(0.0001);
  }

  private burst(local: THREE.Vector3) {
    const b = this.bursts.find((x) => !x.live) ?? this.bursts.reduce((m, x) => (x.t > m.t ? x : m));
    b.origin.copy(local).normalize().multiplyScalar(1.015);
    const n = b.origin.clone().normalize();
    b.vel.forEach((v) => v.randomDirection().multiplyScalar(0.18 + Math.random() * 0.22).add(n.clone().multiplyScalar(0.28)));
    b.t = 0;
    b.live = true;
  }

  private makeLabel(cls: string, text: string) {
    const el = document.createElement("div");
    el.className = `globe-label ${cls}`;
    el.innerHTML = `<span></span>`;
    el.querySelector("span")!.textContent = text;
    this.labelsLayer.appendChild(el);
    return el;
  }

  private satellite(name: string) {
    let sat = this.satellites.get(name);
    if (sat) return sat;
    if (this.satellites.size >= 8) return [...this.satellites.values()][hashOf(name) * this.satellites.size | 0];
    const pivot = new THREE.Group();
    const h = hashOf(name);
    pivot.rotation.set((h - 0.5) * 1.6, h * Math.PI * 2, (hashOf(name + "z") - 0.5) * 1.2);
    const r = 1.42 + (this.satellites.size % 3) * 0.1;
    const orbit = new THREE.LineLoop(new THREE.BufferGeometry().setFromPoints(
      Array.from({ length: 128 }, (_, i) => new THREE.Vector3(Math.cos((i / 128) * Math.PI * 2) * r, 0, Math.sin((i / 128) * Math.PI * 2) * r))),
      new THREE.LineBasicMaterial({ color: STAGE.search, transparent: true, opacity: 0.16, depthWrite: false }));
    const node = new THREE.Mesh(new THREE.SphereGeometry(0.014, 16, 12), new THREE.MeshBasicMaterial({ color: 0xcfe5ff }));
    node.position.set(r, 0, 0);
    const halo = new THREE.Mesh(new THREE.RingGeometry(0.026, 0.032, 32), new THREE.MeshBasicMaterial({
      color: STAGE.search, transparent: true, opacity: 0.8, side: THREE.DoubleSide, blending: THREE.AdditiveBlending, depthWrite: false }));
    node.add(halo);
    const spin = new THREE.Group();
    spin.add(orbit, node);
    pivot.add(spin);
    this.scene.add(pivot);
    const label = this.makeLabel("sat", name);
    sat = { name, pivot: spin, node, halo, speed: 0.12 + h * 0.18, flash: 0, label };
    this.satellites.set(name, sat);
    return sat;
  }

  private siteLabel(site: string, local: THREE.Vector3) {
    const el = this.makeLabel("site", site.replace(/^www\./, ""));
    this.labels.push({ el, local: local.clone().multiplyScalar(1.12), born: this.uniforms.uTime.value, ttl: 7 });
    while (this.labels.length > 7) this.labels.shift()!.el.remove();
  }

  private placeLabels() {
    const w = this.host.clientWidth, h = this.host.clientHeight;
    const camDir = this.camera.position.clone().normalize();
    const put = (el: HTMLElement, world: THREE.Vector3, show: boolean, opacity = 1) => {
      const p = this.tmp.copy(world).project(this.camera);
      el.style.transform = `translate(${((p.x + 1) / 2) * w}px, ${((1 - p.y) / 2) * h}px)`;
      el.style.opacity = show ? String(opacity) : "0";
    };
    // Wide stages: above the planet, where the legend along the bottom can't run into it. Narrow ones: under it,
    // since the earth sits above.
    if (this.moon.visible) {
      const r = this.moon.scale.x;
      const above = this.moonShrink === 1 && this.framed;
      put(this.moonLabel, this.moon.position.clone().add(new THREE.Vector3(0, above ? r * 1.3 : -r * 1.75, 0)), true, 1);
      this.moonLabel.classList.toggle("above", above);
    }
    // Country names, biggest country first; a name that would sit on top of one already shown waits its turn.
    const taken: [number, number, number][] = [];
    for (const n of this.countryNames) {
      if (!this.named.has(n.iso)) { n.el.style.opacity = "0"; continue; }
      const wp = this.earthGroup.localToWorld(n.local.clone());
      const facing = wp.clone().normalize().dot(camDir);
      const p = this.tmp.copy(wp).project(this.camera);
      const x = ((p.x + 1) / 2) * w, y = ((1 - p.y) / 2) * h, half = n.el.offsetWidth / 2 + 6;
      const clash = taken.some(([tx, ty, th]) => Math.abs(tx - x) < th + half && Math.abs(ty - y) < 16);
      const show = this.named.has(n.iso) && facing > 0.2 && !clash;
      if (show) taken.push([x, y, half]);
      n.el.style.transform = `translate(${x}px, ${y}px)`;
      n.el.style.opacity = show ? String(Math.min(1, (facing - 0.2) * 4)) : "0";
    }
    for (const sat of this.satellites.values()) {
      const wp = sat.node.getWorldPosition(new THREE.Vector3());
      const behind = wp.clone().normalize().dot(camDir) < -0.2 && wp.length() < 2;
      put(sat.label, wp, !behind, 0.9);
    }
    const now = this.uniforms.uTime.value;
    this.labels = this.labels.filter((l) => {
      const age = now - l.born;
      if (age > l.ttl) { l.el.remove(); return false; }
      const wp = this.earthGroup.localToWorld(l.local.clone());
      const facing = wp.clone().normalize().dot(camDir) > 0.15;
      put(l.el, wp, facing, Math.min(1, age * 3, (l.ttl - age) / 1.2));
      return true;
    });
  }

  // --- loop -----------------------------------------------------------------------------------------

  private step = (now: number) => {
    this.frame = 0;
    const raw = now - this.last;
    const dt = Math.min(0.05, raw / 1000);
    this.last = now;
    const t = (this.uniforms.uTime.value += dt);
    this.uniforms.uBeam.value = (t * 0.45) % (Math.PI * 2);

    // Camera intro, then a slow drift; dragging takes over rotation with inertia.
    this.intro = Math.min(1, this.intro + dt / 1.8);
    const e = 1 - Math.pow(1 - this.intro, 3);
    const punching = t < this.punchUntil;
    if (!punching && this.punchUntil > 0) {
      this.punchUntil = 0;
      if (this.focusAim) this.aim = this.focusAim;
    }
    // The cinematic hero shot narrows the lens as well, so it moves in less far than the plain push-in.
    const zoomTo = punching ? Math.min(this.zoom * 0.82, this.cine ? 0.64 : 0.5) : this.zoom;
    this.zoomNow += (zoomTo - this.zoomNow) * (1 - Math.exp(-dt * (punching ? 2.2 : 1.3)));
    const close = Math.max(0, Math.min(1, (1 - this.zoomNow) / 0.5));
    // Dots are sized for the wide shot; up close they'd grow into blobs, so they shrink as the camera moves in.
    this.uniforms.uDotScale.value = Math.max(0.42, Math.min(1, this.zoomNow * 1.15));
    this.coastMat.opacity = 0.2 + 0.3 * close;
    this.borderMat.opacity = 0.1 + 0.35 * close;
    if (this.cine) this.direct(t, dt);
    else {
      const dist = this.distance * this.zoomNow * (1.45 - 0.45 * e);
      this.camera.position.set(0, 0.25 * this.zoomNow, dist);
      this.camera.lookAt(0, 0.08 * this.zoomNow, 0);
      if (Math.abs(this.camera.fov - 32 * this.lens) > 0.001) { this.camera.fov = 32 * this.lens; this.camera.updateProjectionMatrix(); }
    }
    if (!this.drag.on) {
      if (this.aim && t > this.userUntil) {
        const k = 1 - Math.exp(-dt * (punching ? 3.4 : this.focus.size ? 1.8 : 3.4));
        this.drag.rx += (this.aim.rx - this.drag.rx) * k;
        this.drag.ry += (this.aim.ry - this.drag.ry) * k;
        this.drag.vx = this.drag.vy = 0;
        // Without target countries, let go once the hit faces the camera and drift until the next one.
        if (!this.focus.size && !punching && Math.abs(this.aim.ry - this.drag.ry) < 0.01 && Math.abs(this.aim.rx - this.drag.rx) < 0.01) this.aim = null;
      } else {
        this.drag.ry += dt * (this.focus.size ? 0 : 0.06) + this.drag.vy;
        this.drag.rx += this.drag.vx;
        this.drag.vx *= 0.94;
        this.drag.vy *= 0.94;
        if (!this.focus.size) this.drag.rx += (0.35 - this.drag.rx) * 0.01;
      }
    }
    this.drag.rx = Math.max(-0.9, Math.min(1.2, this.drag.rx));
    this.earthGroup.rotation.set(this.drag.rx, this.drag.ry, 0);

    for (const sat of this.satellites.values()) {
      sat.pivot.rotation.y += dt * sat.speed;
      sat.flash = Math.max(0, sat.flash - dt * 1.6);
      sat.node.scale.setScalar(1 + sat.flash * 1.1);
      (sat.halo.material as THREE.MeshBasicMaterial).opacity = 0.3 + sat.flash * 0.6;
      sat.halo.lookAt(this.camera.position);
    }
    // The moon: phase eases to the current share proven; it bobs slowly and flashes when Brahman answers.
    this.moonPhase += (this.moonTarget - this.moonPhase) * (1 - Math.exp(-dt * 1.5));
    const phi = Math.PI * (1 - this.moonPhase); // 0 = sun behind the camera (all gold), PI = behind the planet (none)
    const toCam = this.camera.position.clone().sub(this.moon.position).normalize();
    const side = new THREE.Vector3().crossVectors(new THREE.Vector3(0, 1, 0), toCam).normalize();
    this.moonUni.uSun.value.copy(toCam.multiplyScalar(Math.cos(phi)).add(side.multiplyScalar(Math.sin(phi)))).normalize();
    this.moonFlash = Math.max(0, this.moonFlash - dt * 1.2);
    this.moonUni.uFlash.value = this.moonFlash;
    this.moonUni.uUsed.value += ((this.moonUsed ? 1 : 0) - this.moonUni.uUsed.value) * (1 - Math.exp(-dt * 2));
    this.placeMoon(t);
    this.moonUni.uCenter.value.copy(this.moon.position);
    this.moonSpin.rotation.y += dt * 0.05;
    // The atmosphere warms from a cool grey-blue to gold as Brahman proves more of what it supplied.
    const warm = this.moonPhase * this.moonUni.uUsed.value;
    this.moonHaloMat.uniforms.uColor.value.copy(this.coolGlow).lerp(this.warmGlow, warm);
    this.moonHaloMat.uniforms.uStrength.value = 0.18 + 0.2 * warm + this.moonFlash * 0.4;
    this.moonRimMat.uniforms.uColor.value.copy(this.coolGlow).lerp(this.warmGlow, warm);
    this.vaultFlash = Math.max(0, this.vaultFlash - dt * 1.4);
    this.vault.scale.setScalar(1 + this.vaultFlash * 0.6);
    this.vault.rotation.y += dt * 0.6;

    // Arcs: a comet runs from start to end, its tail following.
    this.arcs.forEach((a, i) => {
      if (!a.live) return;
      a.t += dt / a.dur;
      if (a.t < 0) { a.line.geometry.setDrawRange(0, 0); this.headPos.setXYZ(i, 999, 999, 999); return; }
      const head = Math.min(1, a.t), tailEnd = Math.max(0, a.t - a.tail);
      const s = Math.floor(tailEnd * SEG), e2 = Math.ceil(head * SEG);
      a.line.geometry.setDrawRange(s, Math.max(0, e2 - s + 1));
      a.mat.opacity = a.t > 1 ? Math.max(0, 1 - (a.t - 1) / a.tail) * 0.9 : 0.9;
      if (a.t <= 1) {
        const p = a.pts[Math.min(SEG, Math.round(head * SEG))];
        this.headPos.setXYZ(i, p.x, p.y, p.z);
        this.headColor.setXYZ(i, Math.min(1, a.color.r + 0.3), Math.min(1, a.color.g + 0.3), Math.min(1, a.color.b + 0.3));
      } else {
        this.headPos.setXYZ(i, 999, 999, 999);
        if (a.onDone) { a.onDone(); a.onDone = undefined; }
      }
      if (a.t > 1 + a.tail) { a.live = false; a.line.visible = false; }
    });
    this.headPos.needsUpdate = true;
    this.headColor.needsUpdate = true;

    for (const r of this.ripples) {
      if (!r.live) continue;
      r.t += dt;
      if (r.t < 0) continue;
      const k = r.t / r.dur;
      if (k >= 1) { r.live = false; r.mesh.visible = false; continue; }
      r.mesh.scale.setScalar(0.004 + r.size * (1 - Math.pow(1 - k, 3)));
      r.mat.opacity = (1 - k) * 0.95;
    }

    this.bursts.forEach((b, bi) => {
      if (!b.live) return;
      b.t += dt;
      const k = b.t / 1.3;
      for (let j = 0; j < SPARKS; j++) {
        const idx = bi * SPARKS + j;
        if (k >= 1) { this.sparkPos.setXYZ(idx, 999, 999, 999); continue; }
        const v = b.vel[j];
        const ease = 1 - Math.pow(1 - k, 2);
        this.sparkPos.setXYZ(idx, b.origin.x + v.x * ease * 0.35, b.origin.y + v.y * ease * 0.35, b.origin.z + v.z * ease * 0.35);
      }
      if (k >= 1) b.live = false;
    });
    this.sparkPos.needsUpdate = true;

    if (this.demo && t > this.demoAt) this.demoTick(t);
    this.adapt(raw);
    this.render();
    this.schedule();
  };

  // Where Brahman would appear in the wide shot (the same camera, pulled back to zoom 1 with the normal lens),
  // then the same screen spot and size from the real camera, nearer to it so it stays in front of the earth.
  private placeMoon(t: number) {
    const base = this.tmp.set(this.moonBase.x, this.moonBase.y + Math.sin(t * 0.35) * 0.02, this.moonBase.z);
    const size = this.moonRadius * this.moonShrink;
    const k = Math.min(1, this.zoomNow);
    if (k > 0.98 && this.lens > 0.98) { this.moon.position.copy(base); this.moon.scale.setScalar(size); return; }
    this.camera.updateMatrixWorld();
    // The wide shot's camera: the director's current angles at zoom 1, looking at the globe's centre.
    this.refCam.copy(this.camera);
    const look = new THREE.Vector3(0, 0.08, 0);
    const tilt = this.cine ? new THREE.Euler(-this.cam.pitch, this.cam.yaw, 0) : new THREE.Euler();
    this.refCam.position.set(0, 0.25 - look.y, this.distance * (this.cine ? this.cam.zoom : 1)).applyEuler(tilt).add(look);
    this.refCam.up.set(0, 1, 0);
    this.refCam.lookAt(look);
    if (this.cine) this.refCam.rotateZ(this.cam.roll);
    this.refCam.fov = this.cine ? this.cam.fov : 32;
    this.refCam.updateProjectionMatrix();
    this.refCam.updateMatrixWorld();
    const refDepth = base.distanceTo(this.refCam.position);
    const ndc = base.clone().project(this.refCam);
    const dir = new THREE.Vector3(ndc.x, ndc.y, 0.5).unproject(this.camera).sub(this.camera.position).normalize();
    const depth = refDepth * k;
    this.moon.position.copy(this.camera.position).addScaledVector(dir, depth);
    const half = (deg: number) => Math.tan((deg * Math.PI) / 360);
    this.moon.scale.setScalar((size * depth * half(this.camera.fov)) / (refDepth * half(this.refCam.fov)));
  }

  // The director: choose the shot, ease the camera toward it, and place the camera.
  private direct(t: number, dt: number) {
    if (t > this.shotUntil && (this.shot === "hero" || this.shot === "moon")) this.shot = "track";
    if (this.shot !== "hero" && this.shot !== "moon") {
      this.shot = t < 4.5 && !this.finished ? "establish"
        : this.finished ? "finale"
        : t - this.lastReadAt < 5 ? "track"
        : t - this.lastSearchAt < 8 ? "survey"
        : "track";
    }
    // Hand-held sway: a few slow, unrelated sines, felt more than seen.
    const sway = this.shot === "finale" || this.shot === "establish" ? 0 : 1;
    const hy = sway * (0.004 * Math.sin(t * 0.83) + 0.0025 * Math.sin(t * 1.91 + 1.3));
    const hp = sway * (0.003 * Math.sin(t * 0.67 + 2.1) + 0.002 * Math.sin(t * 1.53));
    let to: { yaw: number; pitch: number; roll: number; fov: number; zoom: number };
    let ease = 2.2; // seconds to settle
    switch (this.shot) {
      case "establish": to = { yaw: 0.05, pitch: 0.08, roll: 0, fov: 32, zoom: 1 }; ease = 1.6; break;
      case "survey": to = { yaw: 0.16 * Math.sin(t * 0.07), pitch: 0.14, roll: 0, fov: 33, zoom: 1.1 }; ease = 2.6; break;
      case "hero": to = { yaw: this.heroSide * 0.13, pitch: -0.04, roll: this.heroSide * 0.035, fov: 29, zoom: 1.05 }; ease = 0.55; break;
      case "moon": to = { yaw: -0.13, pitch: -0.02, roll: -0.012, fov: 31, zoom: 1.12 }; ease = 0.8; break;
      case "finale": to = { yaw: 0.22 * Math.sin(t * 0.045), pitch: 0.16 + 0.06 * Math.sin(t * 0.031), roll: 0, fov: 33, zoom: 1.06 }; ease = 3; break;
      default: to = { yaw: 0.08 * Math.sin(t * 0.09 + 1), pitch: 0.04, roll: 0.006 * Math.sin(t * 0.29), fov: 31, zoom: 0.96 }; ease = 2.2;
    }
    for (const k of ["yaw", "pitch", "roll", "fov", "zoom"] as const) {
      const [x, v] = smoothDamp(this.cam[k], to[k], this.camVel[k], ease, dt);
      this.cam[k] = x;
      this.camVel[k] = v;
    }
    const z = this.zoomNow * this.cam.zoom;
    const reach = Math.pow(Math.min(1, this.zoomNow), 1.5);
    // The camera sits a little above the target and looks slightly down; up close that would push a small
    // country to the bottom edge, so the lift shrinks with the zoom too.
    // Close up, the stage's offset puts the target low on the screen; aiming a touch below the globe's centre
    // lifts it back into the open area between the cards.
    const lift = 0.07 * this.distance * z * (1 - reach);
    const look = this.tmp.set(0, 0.08 * this.zoomNow * reach - lift, 0);
    // Orbiting moves the point under the camera across the globe; up close (a small country) the view is only
    // a few degrees wide, so the orbit shrinks with the zoom or the country would slide out of frame.
    this.euler.set(-(this.cam.pitch + hp) * reach, (this.cam.yaw + hy) * reach, 0);
    this.camera.position.set(0, 0.25 * this.zoomNow * reach - look.y, this.distance * z).applyEuler(this.euler).add(look);
    this.camera.lookAt(look);
    this.camera.rotateZ(this.cam.roll);
    const fov = this.cam.fov * this.lens;
    if (Math.abs(this.camera.fov - fov) > 0.001) {
      this.camera.fov = fov;
      this.camera.updateProjectionMatrix();
    }
    this.bars?.classList.toggle("on", this.shot === "hero" || this.shot === "moon");
  }

  // Frames slower than ~45 fps for two seconds drop the bloom, then the pixel ratio.
  private adapt(ms: number) {
    if (this.quality === 0) return;
    this.frames++;
    if (ms > 22) this.slow++;
    if (this.frames < 120) return;
    if (this.slow > 60) {
      this.quality--;
      if (this.quality === 1) this.useBloom = false;
      else { this.renderer.setPixelRatio(1); this.resize(); }
    }
    this.frames = this.slow = 0;
  }

  private schedule() {
    if (!this.reduced && this.visible && !document.hidden && !this.frame) {
      this.last = performance.now();
      this.frame = requestAnimationFrame(this.step);
    }
  }
  private stop() {
    if (this.frame) cancelAnimationFrame(this.frame);
    this.frame = 0;
  }

  private resize = () => {
    const w = this.host.clientWidth || 1, h = this.host.clientHeight || 1;
    this.moonShrink = w < 900 ? 0.6 : 1;
    this.moon?.scale.setScalar(this.moonRadius * this.moonShrink);
    this.renderer.setSize(w, h, false);
    this.composer.setSize(w, h);
    this.bloom.resolution.set(w / 2, h / 2);
    this.camera.aspect = w / h;
    // Keep the whole globe in view on tall, narrow screens.
    this.distance = w / h < 1 ? 4.6 / Math.max(0.55, w / h) : 4.6;
    let k = 1;
    if (this.framed && this.horizon == null && w >= 900) {
      // Move the globe right and down: its centre lands at about (60%, 64%) of the stage.
      this.camera.setViewOffset(w, h, -0.1 * w, -0.14 * h, w, h);
      // The open sky left of the globe, under the status card.
      this.moonBase.set(-2.25, -0.05, 0.35);
    } else if (this.horizon == null) {
      this.camera.clearViewOffset();
      // Narrow screens: a smaller planet tucked below-left of the earth.
      this.moonBase.set(-0.78, -1.12, 0.35);
    }
    if (this.horizon != null) {
      // Globe about 1.3x the view's width; at k = 1 it spans ~0.76 of the height with its top at ~0.12.
      k = Math.max(2, (1.3 * w) / (0.76 * h));
      this.distance = 4.6;
      this.camera.setViewOffset(w * k, h * k, (w * k - w) / 2, 0.12 * k * h - this.horizon * h, w, h);
    }
    this.uniforms.uHeight.value = h * k;
    this.camera.updateProjectionMatrix();
    if (!this.frame) this.render();
  };

  private bindEvents() {
    const el = this.host;
    const ro = new ResizeObserver(this.resize);
    ro.observe(el);
    const io = new IntersectionObserver(([en]) => { this.visible = en.isIntersecting; if (this.visible) this.schedule(); else this.stop(); });
    io.observe(el);
    const onVis = () => (document.hidden ? this.stop() : this.schedule());
    document.addEventListener("visibilitychange", onVis);
    const down = (e: PointerEvent) => { this.drag.on = true; this.drag.x = e.clientX; this.drag.y = e.clientY; el.setPointerCapture(e.pointerId); el.classList.add("dragging"); };
    const move = (e: PointerEvent) => {
      if (!this.drag.on) return;
      const dx = (e.clientX - this.drag.x) / el.clientWidth, dy = (e.clientY - this.drag.y) / el.clientHeight;
      this.drag.x = e.clientX; this.drag.y = e.clientY;
      this.drag.ry += dx * 3; this.drag.rx += dy * 2;
      this.drag.vy = dx * 3 * 0.5; this.drag.vx = dy * 2 * 0.5;
      if (this.reduced) { this.earthGroup.rotation.set(this.drag.rx, this.drag.ry, 0); this.render(); }
    };
    const up = () => { this.drag.on = false; el.classList.remove("dragging"); this.userUntil = this.uniforms.uTime.value + 4; };
    el.addEventListener("pointerdown", down);
    el.addEventListener("pointermove", move);
    el.addEventListener("pointerup", up);
    el.addEventListener("pointercancel", up);
    this.cleanup.push(() => {
      ro.disconnect(); io.disconnect(); document.removeEventListener("visibilitychange", onVis);
      el.removeEventListener("pointerdown", down); el.removeEventListener("pointermove", move);
      el.removeEventListener("pointerup", up); el.removeEventListener("pointercancel", up);
    });
  }

  // --- illustration mode (pages without a run) -----------------------------------------------------

  private demoSites = Array.from({ length: 220 }, (_, i) => {
    const tlds = ["com", "de", "in", "co.uk", "fr", "jp", "com.br", "com.au", "ca", "it", "es", "nl", "ch", "se", "kr", "mx", "za", "sg", "com", "com", "io"];
    return `site${i}.${tlds[i % tlds.length]}`;
  });
  private demoSources = ["SearXNG", "Wikidata", "GLEIF", "SEC EDGAR", "News"];

  private seedDemo() {
    for (let i = 0; i < 60; i++) {
      const site = this.demoSites[i];
      this.light(site, i % 4 === 0 ? "kept" : i % 4 === 1 ? "dropped" : "seen", false);
    }
    this.demoSources.slice(0, 3).forEach((s) => this.satellite(s));
  }

  private demoTick(t: number) {
    this.demoAt = t + 0.25 + Math.random() * 0.5;
    const roll = Math.random();
    const site = this.demoSites[Math.floor(Math.random() * this.demoSites.length)];
    const kind = roll < 0.1 ? "search" : roll < 0.6 ? "read" : roll < 0.75 ? "kept" : roll < 0.85 ? "found" : roll < 0.95 ? "dropped" : "blocked";
    const source = this.demoSources[Math.floor(Math.random() * this.demoSources.length)];
    this.feed({ id: 0, kind, site: kind === "search" ? null : site, source }, true);
  }
}

type Shot = "establish" | "survey" | "track" | "hero" | "moon" | "finale";

// A critically damped spring (as in game cameras): eases in and out with no overshoot, and keeps its speed
// when the target moves mid-flight, so one shot flows into the next without a jolt.
function smoothDamp(x: number, to: number, v: number, time: number, dt: number): [number, number] {
  const w = 2 / Math.max(0.0001, time);
  const k = w * dt;
  const e = 1 / (1 + k + 0.48 * k * k + 0.235 * k * k * k);
  const d = x - to;
  const tmp = (v + w * d) * dt;
  const nv = (v - w * tmp) * e;
  return [to + (d + tmp) * e, nv];
}

// A database size the way it's said in India: "4.2 lakh companies", "1.3 crore companies".
function companiesWords(n: number): string {
  if (n >= 1e7) return `${(n / 1e7).toFixed(n >= 1e8 ? 0 : 1)} crore companies`;
  if (n >= 1e5) return `${(n / 1e5).toFixed(n >= 1e6 ? 0 : 1)} lakh companies`;
  return `${n.toLocaleString("en-IN")} companies`;
}
