import { useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import { useQuery } from "@tanstack/react-query";
import { api, type Activity } from "../api";
import { KIND, hue } from "./ActivityFeed";
import { AnimatedNumber } from "./AnimatedNumber";
import { duration } from "./ui";
import { External } from "./icons";
import LazyGlobe from "./LazyGlobe";
import "./research.css";

// The run screen as a live research view. Every row is a step the worker really took, grouped the way a
// person would follow it: each search source is one step, each website is one step. A step that is still
// moving shows what it is doing right now; a finished one folds into one line. Nothing here is simulated:
// when the worker is quiet, the screen is quiet and says for how long.

export type ResearchStat = { label: string; value: number; cls?: string; hint?: string };

type Block = {
  key: string;
  type: "source" | "site" | "note";
  name: string; // the source key or the website
  lines: Activity[];
  first: number; // index of the block's first line, for ordering
  lastAt: number; // ms timestamp of its latest line
};

// A step is "working" while lines keep arriving for it; after this long without one it counts as settled.
const ACTIVE_MS = 12_000;
const SHOWN_BLOCKS = 80;

const at = (l: Activity) => new Date(l.created_at).getTime();
const short = (url: string) => url.replace(/^https?:\/\/(www\.)?/, "").replace(/\/$/, "");
const path = (url: string) => { try { const u = new URL(url); return (u.pathname + u.search) || "/"; } catch { return url; } };
const clock = (iso: string) => new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

// Proof checks (job ads, site code, a customer story) report under their own source but are about a website.
const ABOUT_A_SITE = new Set(["proof", "jobs"]);

function group(lines: Activity[]): Block[] {
  const blocks = new Map<string, Block>();
  let checkedSite: string | null = null; // the website a proof check was last reading, for the verdict that follows
  lines.forEach((l, i) => {
    const source = typeof l.data.source === "string" ? l.data.source : null;
    let site = l.data.site ?? null;
    // A verdict links to where the proof is (a job board, a vendor page); it belongs to the website being checked.
    if (source && ABOUT_A_SITE.has(source)) {
      if (site && blocks.has(`site:${site}`)) checkedSite = site;
      else if (checkedSite) site = checkedSite;
    }
    let key: string, type: Block["type"], name: string;
    if (source && !ABOUT_A_SITE.has(source)) [key, type, name] = [`src:${source}`, "source", source];
    else if (site) [key, type, name] = [`site:${site}`, "site", site];
    else [key, type, name] = [`note:${l.id}`, "note", ""];
    let b = blocks.get(key);
    if (!b) blocks.set(key, (b = { key, type, name, lines: [], first: i, lastAt: 0 }));
    b.lines.push(l);
    b.lastAt = at(l);
  });
  return [...blocks.values()].sort((a, b) => a.first - b.first);
}

// Brahman's record in this run, from the run's own steps: every company it supplied, and for each one the
// run's last decision about it. Served straight from Brahman (all details already proven) counts as proven.
function brahmanTally(lines: Activity[]) {
  const supplied = new Set<string>();
  const verdict = new Map<string, "proven" | "unconfirmed">();
  for (const l of lines) {
    const site = l.data.site;
    if (!site) continue;
    if (l.data.source === "brahman") {
      if (l.data.kind === "queued") supplied.add(site);
      if (l.data.kind === "kept") { supplied.add(site); verdict.set(site, "proven"); }
    } else if (!l.data.source && supplied.has(site) && (l.data.kind === "kept" || l.data.kind === "dropped")) {
      verdict.set(site, l.data.kind === "kept" ? "proven" : "unconfirmed");
    }
  }
  let proven = 0, unconfirmed = 0;
  for (const v of verdict.values()) v === "proven" ? proven++ : unconfirmed++;
  return { supplied: supplied.size, proven, unconfirmed };
}

// Plain words for the job states a person sees while a run is moving.
const STATE_WORDS: Record<string, string> = { planning: "finding companies", queued: "starting to read", running: "reading sites",
  validating_results: "checking rows", waiting_quota: "waiting for free model quota" };

function useSteady<T>(value: T, holdMs: number): T {
  const [shown, setShown] = useState(value);
  const since = useRef(0);
  useEffect(() => {
    if (!holdMs) { setShown(value); return; }
    const wait = since.current + holdMs - Date.now();
    if (wait <= 0) { since.current = Date.now(); setShown(value); return; }
    const t = setTimeout(() => { since.current = Date.now(); setShown(value); }, wait);
    return () => clearTimeout(t);
  }, [value, holdMs]);
  return holdMs ? shown : value;
}

function useNow(on: boolean) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!on) return;
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, [on]);
  return now;
}

function Favicon({ site }: { site: string }) {
  return site
    ? <span className="rs-fav" style={{ "--h": hue(site) } as CSSProperties} title={site}>{site.replace(/^www\./, "")[0]?.toUpperCase()}</span>
    : <span className="rs-fav blank" />;
}

function Spinner() {
  return <span className="rs-spin" aria-hidden />;
}

function Elapsed({ elapsed, since, live, now }: { elapsed: number | null; since: string | null; live: boolean; now: number }) {
  // The API's elapsed time is anchored when it arrives and counted on locally, so the clock moves every second.
  const anchor = useRef<{ at: number; base: number } | null>(null);
  if (elapsed != null && (!anchor.current || Math.abs(anchor.current.base - elapsed) > 2.5)) anchor.current = { at: Date.now(), base: elapsed };
  let s: number | null = elapsed;
  if (live && elapsed != null && anchor.current) s = anchor.current.base + (now - anchor.current.at) / 1000;
  else if (live && elapsed == null && since) s = (now - new Date(since).getTime()) / 1000;
  return <span className="rs-clock mono" aria-label="Elapsed">{s == null ? "0s" : duration(Math.max(0, s))}</span>;
}

// One action inside a step: an icon, what was done, a link to the page when there is one.
function Action({ l, fresh }: { l: Activity; fresh: boolean }) {
  const reduce = useReducedMotion();
  const k = KIND[l.data.kind] ?? KIND.read;
  const url = typeof l.data.url === "string" ? l.data.url : null;
  return (
    <motion.li className={`rs-act k-${k.cls}`} initial={fresh && !reduce ? { opacity: 0, x: -8 } : false}
      animate={{ opacity: 1, x: 0 }} transition={{ duration: 0.25 }}>
      <span className="rs-act-time mono">{clock(l.created_at)}</span>
      <span className={`rs-act-icon ${k.cls}`} aria-label={k.label}>{k.icon}</span>
      <span className="rs-act-msg">{l.message}
        {url && <a href={url} target="_blank" rel="noreferrer noopener" className="rs-open" aria-label="Open page"><External size={11} /></a>}
      </span>
    </motion.li>
  );
}

type Outcome = "working" | "kept" | "dropped" | "open";

// A website's verdict in this run: the last keep or drop the run itself made (not a search source's).
function decisionOf(b: Block) {
  return [...b.lines].reverse().find((l) => !l.data.source && (l.data.kind === "kept" || l.data.kind === "dropped"));
}
function outcomeOf(b: Block, working: boolean): Outcome {
  if (working) return "working";
  const d = decisionOf(b);
  return d ? (d.data.kind === "kept" ? "kept" : "dropped") : "open";
}
const OUTCOME_WORDS: Record<Outcome, string> = { working: "Checking", kept: "Kept", dropped: "Dropped", open: "No decision" };

// The run's reason, without the "Kept example.com (Example):" lead the stream already shows.
function reasonOf(msg: string, site: string) {
  const m = msg.match(/^(Kept|Dropped|Served)\s+\S+(\s+\([^)]*\))?\s*[:-]\s*(.*)$/s);
  const out = m ? m[3] : msg;
  const bare = site.replace(/^www\./, "");
  return out.startsWith(bare) ? out.slice(bare.length).replace(/^\s*[:-]\s*/, "") : out;
}

// A proof line, split for reading: what it is ("Job ad of Iovance Biotherapeutics"), the verdict in brackets
// ("Mentioned"), and the quoted sentence.
export function parseProof(msg: string) {
  const q = msg.match(/"([^"]{8,})"?\s*$/s);
  const quote = q ? q[1].replace(/\s+/g, " ").trim() : null;
  let head = (q ? msg.slice(0, q.index) : msg).replace(/[:\s]+$/, "").replace(/^Proof:?\s*(in\s+)?(an?\s+)?/i, "");
  // "Rejected <url>: <reason>": the link is shown on its own, so the reason is the headline.
  const rej = head.match(/^Rejected\s+\S+?:\s+(.*)$/s);
  if (rej) head = rej[1];
  const v = head.match(/\(([^()]+)\)\s*$/);
  const verdict = v ? v[1] : null;
  if (v) head = head.slice(0, v.index).replace(/[:\s]+$/, "");
  const unreviewed = /\bunreviewed\b/i.test(head);
  head = head.replace(/:\s*unreviewed\s+/i, " names ").replace(/\bunreviewed\s+/i, "");
  return { head: head.charAt(0).toUpperCase() + head.slice(1), verdict, quote, unreviewed };
}

function summary(b: Block, working: boolean): { icon: ReactNode; title: ReactNode; sub?: string; cls: string; outcome?: Outcome } {
  const count = (kind: string) => b.lines.filter((l) => l.data.kind === kind).length;
  const last = b.lines.at(-1)!;
  if (b.type === "note") {
    const k = KIND[last.data.kind] ?? KIND.read;
    return { icon: <span className={`rs-act-icon ${k.cls}`}>{k.icon}</span>, title: last.message, cls: "note" };
  }
  if (b.type === "source") {
    const queued = count("queued");
    const reads = count("read");
    const search = b.lines.find((l) => l.data.kind === "search");
    const yes = count("kept"), no = count("dropped");
    const bits = [reads && `${reads} page${reads === 1 ? "" : "s"} opened`, queued && `${queued} site${queued === 1 ? "" : "s"} lined up`,
      yes && `${yes} proof${yes === 1 ? "" : "s"} accepted`, no && `${no} rejected`].filter(Boolean).join(" · ");
    // A source that only checked proof (no search of its own) is named, not headed by its first verdict.
    const title = search ? search.message : `Proof checks: ${b.name.replace(/_/g, " ")}`;
    return { icon: working ? <Spinner /> : <span className="rs-done info">⌕</span>, title,
      sub: working ? last.message : bits || last.message, cls: "source" };
  }
  const reads = count("read");
  const finds = count("found");
  const decision = decisionOf(b);
  const outcome = outcomeOf(b, working);
  const lastRead = [...b.lines].reverse().find((l) => l.data.kind === "read" && l.data.url);
  const bits = [reads && `${reads} page${reads === 1 ? "" : "s"} read`, finds && `${finds} detail${finds === 1 ? "" : "s"} found`].filter(Boolean).join(" · ");
  const sub = decision ? reasonOf(decision.message, b.name)
    : working ? undefined
    : lastRead ? `Last read ${path(String(lastRead.data.url))}` : undefined;
  return {
    icon: working ? <Spinner /> : <span className={`rs-done ${outcome === "dropped" ? "warn" : outcome === "kept" ? "ok" : "muted"}`}>
      {outcome === "dropped" ? "✕" : outcome === "kept" ? "✓" : "·"}</span>,
    title: <><Favicon site={b.name} /><b>{b.name.replace(/^www\./, "")}</b>{bits && <span className="rs-bits mono">{bits}</span>}</>,
    sub,
    cls: `site ${outcome}`,
    outcome,
  };
}

function Step({ b, working, freshFrom, calm = false, proof }: { b: Block; working: boolean; freshFrom: number; calm?: boolean; proof?: Activity }) {
  const reduce = useReducedMotion();
  const [open, setOpen] = useState(false);
  const s = summary(b, working);
  if (b.type === "note") {
    return <motion.li className="rs-step note" initial={reduce ? false : { opacity: 0 }} animate={{ opacity: 1 }}>
      {s.icon}<span>{s.title}</span></motion.li>;
  }
  // While a step works, its newest actions stream underneath it; once settled it folds to one line.
  const tail = working ? b.lines.filter((l) => l.data.kind !== "queued").slice(-4) : open ? b.lines : [];
  const lined = b.type === "source" ? b.lines.filter((l) => l.data.kind === "queued" && l.data.site).map((l) => l.data.site as string) : [];
  return (
    <motion.li className={`rs-step ${s.cls}`} layout={!reduce && !calm ? "position" : false}
      initial={reduce ? false : { opacity: 0, y: 10 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.3 }}>
      <button type="button" className="rs-head" onClick={() => setOpen((o) => !o)} aria-expanded={working || open}>
        <span className="rs-icon">{s.icon}</span>
        <span className="rs-title">
          <span className={working ? "rs-shimmer" : ""}>{s.title}</span>
          {s.sub && <span className="rs-sub">{s.sub}</span>}
        </span>
        <span className="rs-right">
          {s.outcome && <span className={`rs-pill ${s.outcome}`}>{OUTCOME_WORDS[s.outcome]}</span>}
          {!working && <span className="rs-more muted small">{open ? "hide steps" : `${b.lines.length} step${b.lines.length === 1 ? "" : "s"}`}</span>}
        </span>
      </button>
      {proof && !working && (() => {
        const p = parseProof(proof.message);
        const url = typeof proof.data.url === "string" ? proof.data.url : null;
        return p.quote ? (
          <div className="rs-inline-proof">
            <blockquote className="rs-quote">“{p.quote.length > 200 ? `${p.quote.slice(0, 200)}…` : p.quote}”</blockquote>
            <span className="rs-proof-src mono">{p.verdict ? `${p.verdict} · ` : ""}{url ? <a href={url} target="_blank" rel="noreferrer noopener">{short(url).split("/")[0]} <External size={11} /></a> : null}</span>
          </div>
        ) : null;
      })()}
      {lined.length > 0 && (working || !open) && (
        <div className="rs-stack" aria-label="Sites lined up">
          {lined.slice(0, 14).map((site) => <Favicon key={site} site={site} />)}
          {lined.length > 14 && <span className="muted small mono">+{lined.length - 14}</span>}
        </div>
      )}
      {tail.length > 0 && (
        <ul className="rs-acts">
          <AnimatePresence initial={false}>
            {tail.map((l) => <Action key={l.id} l={l} fresh={l.id > freshFrom} />)}
          </AnimatePresence>
          {working && b.lines.at(-1)?.data.kind === "read" && (
            <li className="rs-act opening"><span className="rs-act-time" /><Spinner />
              <span className="rs-act-msg rs-shimmer">Opening {short(String(b.lines.at(-1)!.data.url ?? ""))}</span></li>
          )}
        </ul>
      )}
    </motion.li>
  );
}

// A replay of a finished run: its stored lines handed in one by one, sped up. `now` is the recorded time reached.
export type ResearchReplay = { now: number; speed: number; progress: number; recordedMs: number; replayMs: number };

export default function Research({ lines, live, state, title, question, elapsed, createdAt, focus, stats, summary: done, actions, crumbs, replay = null, focusLabel, places }: {
  lines: Activity[]; live: boolean; focus: string[]; focusLabel?: string; places?: Record<string, string>; state: string; title: string; question?: string; elapsed: number | null;
  createdAt: string | null; stats: ResearchStat[]; summary?: string; actions: ReactNode; crumbs: ReactNode; replay?: ResearchReplay | null;
}) {
  const tick = useNow(live);
  // A replay looks like a live run (spinners, steps streaming in), on the recorded clock.
  const moving = live || !!replay;
  const now = replay ? replay.now : tick;
  // Sped up, a step that worked for 12 recorded seconds would flash by and the list would flicker as steps
  // open and fold; keep each one open for about 4 s of the replay.
  const activeMs = replay ? Math.max(ACTIVE_MS, replay.speed * 4000) : ACTIVE_MS;
  const blocks = useMemo(() => group(lines), [lines]);
  // The globe draws the same lines: a beam per search, a dot per page read, a flare per site kept.
  // In a replay every line is new to the viewer, so it is handed over without its old timestamp and animates.
  // Brahman's size for its planet: Postgres's own estimate, refreshed every 10 minutes on the server.
  const brahman = useQuery({ queryKey: ["brahman-stats"], queryFn: () => api.get<{ companies: number | null }>("/brahman/stats"),
    staleTime: 600_000, retry: false });
  const bTally = useMemo(() => brahmanTally(lines), [lines]);
  const moon = useMemo(() => ({ ...bTally, companies: brahman.data?.companies ?? null }), [bTally, brahman.data?.companies]);
  const signals = useMemo(() => lines.map((l) => ({ id: l.id, kind: l.data.kind, site: l.data.site,
    source: (l.data.source as string | undefined) ?? null, at: replay ? undefined : l.created_at })), [lines, replay != null]);
  const [all, setAll] = useState(false);
  const [follow, setFollow] = useState(true);
  const box = useRef<HTMLDivElement>(null);
  // Lines already on screen when the page opened are history; only newer ones animate in.
  const firstSeen = useRef<number | null>(null);
  if (firstSeen.current == null && (lines.length || !moving)) firstSeen.current = lines.at(-1)?.id ?? 0;

  const isWorking = (b: Block) => moving && b.type !== "note" && now - b.lastAt < activeMs;
  const working = blocks.filter(isWorking);
  // Filter the websites by outcome, so a person can go straight to what was kept or why things were dropped.
  const [filter, setFilter] = useState<"all" | Outcome>("all");
  const siteBlocks = blocks.filter((b) => b.type === "site");
  const outcomes = new Map(siteBlocks.map((b) => [b.key, outcomeOf(b, isWorking(b))]));
  const tally = (o: Outcome) => siteBlocks.filter((b) => outcomes.get(b.key) === o).length;
  const tabs: { key: "all" | Outcome; label: string; n: number }[] = [
    { key: "all", label: "All steps", n: blocks.length },
    { key: "kept", label: "Kept", n: tally("kept") },
    { key: "dropped", label: "Dropped", n: tally("dropped") },
    { key: "working", label: "Checking now", n: tally("working") },
    { key: "open", label: "No decision", n: tally("open") },
  ];
  const filtered = filter === "all" ? blocks : siteBlocks.filter((b) => outcomes.get(b.key) === filter);
  const hidden = all ? 0 : Math.max(0, filtered.length - SHOWN_BLOCKS);
  const shown = hidden ? filtered.slice(hidden) : filtered;
  // In a replay several lines can land each second; the headline holds each one for at least 1.2 s so it reads.
  const current = useSteady(lines.at(-1), replay ? 1200 : 0);
  const quiet = current ? Math.max(0, Math.round((now - at(current)) / 1000)) : 0;

  const searchReads = lines.filter((l) => l.data.source && l.data.kind === "read").length;
  const evidence = lines.filter((l) => l.data.source && (l.data.kind === "kept" || l.data.kind === "dropped"));
  // The accepted proof for each kept website, quoted right under it in the stream.
  // Job-ad and proof checks are already grouped under the website they're about; other sources name the site.
  const isProof = (l: Activity) => !!l.data.source && l.data.kind === "kept" && /"/.test(l.message);
  const proofFor = (b: Block) => [...b.lines].reverse().find(isProof) ?? [...evidence].reverse().find((l) => isProof(l) && l.data.site === b.name);
  const accepted = evidence.filter((l) => l.data.kind === "kept").length;
  const sources = blocks.filter((b) => b.type === "source").length;
  const sites = blocks.filter((b) => b.type === "site").length;

  useEffect(() => {
    if (follow && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [lines, follow, now]);

  return (
    <section className="rs" aria-label="Live research">
      <div className="rs-stage force-dark">
      <LazyGlobe signals={signals} focus={focus} framed moon={moon} finished={!moving} places={places} className="rs-globe" />
      <div className="rs-scrim" aria-hidden />
      <div className="rs-stage-grid">
      <header className="rs-top">
        <div className="rs-title-block">
          {crumbs}
          {/* A title cut from the question would say the same thing twice: show the question once, in full on hover. */}
          {question && question.startsWith(title.replace(/[.…\s]+$/, ""))
            ? <h1 title={question}>{question}</h1>
            : <><h1 title={title}>{title}</h1>
              {question && question !== title && <p className="rs-question" title={question}>“{question}”</p>}</>}
        </div>
        <div className="rs-top-right">
          <span className={`rs-state ${moving ? "is-live" : ""}`}><span className="rs-state-dot" aria-hidden />
            {replay ? `replay · ${replay.speed < 10 ? replay.speed.toFixed(1) : Math.round(replay.speed)}× speed` : STATE_WORDS[state] ?? state.replace(/_/g, " ")}</span>
          {replay
            ? <Elapsed elapsed={createdAt ? Math.max(0, (replay.now - new Date(createdAt).getTime()) / 1000) : null} since={null} live={false} now={now} />
            : <Elapsed elapsed={elapsed} since={createdAt} live={live} now={now} />}
          <div className="rs-actions">{actions}</div>
        </div>
      </header>

      <div className="rs-now" aria-live="polite">
        {moving ? <Spinner /> : <span className="rs-done ok">✓</span>}
        <div className="rs-now-body">
          <span className="rs-now-label">
            {replay && <span className="rs-replay-tag">Replay of the recorded run, {duration(replay.recordedMs / 1000)} shown in {duration(replay.replayMs / 1000)} · </span>}
            {moving ? (working.length > 1 ? `Working on ${working.length} things at once` : "Working") : "Finished"}
            {live && current && <span className="mono"> · last step {quiet}s ago</span>}
          </span>
          <span className={`rs-now-text ${moving ? "rs-shimmer" : ""}`}>
            {moving ? current?.message ?? "Getting the plan ready…" : done ?? current?.message ?? "No steps were recorded."}
          </span>
          {replay && <span className="rs-replay-bar" aria-hidden><span style={{ width: `${replay.progress * 100}%` }} /></span>}
        </div>
        <div className="rs-tally mono" aria-label="So far">
          <span><b><AnimatedNumber value={sources} /></b> sources</span>
          <span><b><AnimatedNumber value={sites} /></b> websites</span>
          <span><b><AnimatedNumber value={accepted} /></b>/<AnimatedNumber value={evidence.length} /> proofs accepted</span>
        </div>
      </div>
      <div className="rs-rail-card rs-progress" aria-label="In progress">
        <span className="rs-label">In progress</span>
        {working.length === 0 && <p className="muted small">{moving ? "Nothing moving this second." : "Nothing running."}</p>}
        <ul className="rs-lanes">
          <AnimatePresence initial={false}>
            {working.filter((b) => b.type === "site").slice(-8).map((b) => {
              const read = [...b.lines].reverse().find((l) => l.data.kind === "read" && l.data.url);
              return (
                <motion.li key={b.key} className="rs-lane" initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }}
                  exit={{ opacity: 0, height: 0 }}>
                  <Favicon site={b.name} />
                  <span className="rs-lane-body"><b>{b.name.replace(/^www\./, "")}</b>
                    <span className="mono muted">{read ? path(String(read.data.url)) : KIND[b.lines.at(-1)!.data.kind]?.label ?? ""}</span>
                  </span>
                  <span className="rs-bar" aria-hidden />
                </motion.li>
              );
            })}
            {working.filter((b) => b.type === "source").map((b) => (
              <motion.li key={b.key} className="rs-lane" initial={{ opacity: 0, height: 0 }} animate={{ opacity: 1, height: "auto" }} exit={{ opacity: 0, height: 0 }}>
                <span className="rs-fav src">⌕</span>
                <span className="rs-lane-body"><b>{(b.lines.find((l) => l.data.kind === "search") ?? b.lines[0]).message}</b></span>
                <span className="rs-bar" aria-hidden />
              </motion.li>
            ))}
          </AnimatePresence>
        </ul>
      </div>
      <div className="rs-legend" aria-hidden>
        <span><i className="lg search" />search</span><span><i className="lg seen" />page read</span><span><i className="lg kept" />kept</span>
        <span><i className="lg found" />detail found</span><span><i className="lg dropped" />dropped</span>
        <span title="Brahman, our own company database. Its gold dots show how much of what it supplied in this run was proven."><i className="lg moon" />Brahman planet: gold = share proven</span>
        {focus.length > 0 && <span><i className="lg focus" />{focusLabel || focus.join(", ")}</span>}
      </div>
      </div>
      </div>

      <div className="rs-body">
        <div className="rs-stream-wrap">
          <div className="rs-tabs" role="tablist" aria-label="Show steps">
            {tabs.map((t) => (t.n > 0 || t.key === "all" || t.key === filter) && (
              <button key={t.key} type="button" role="tab" aria-selected={filter === t.key}
                className={`rs-tab ${t.key} ${filter === t.key ? "on" : ""}`} onClick={() => setFilter(t.key)}>
                {t.label}<span className="mono">{t.n.toLocaleString()}</span>
              </button>
            ))}
          </div>
          <div className="rs-stream" ref={box} role="log" aria-live="off" tabIndex={0}
            onScroll={(e) => { const el = e.currentTarget; setFollow(el.scrollHeight - el.scrollTop - el.clientHeight < 60); }}>
            {hidden > 0 && <button type="button" className="rs-earlier" onClick={() => setAll(true)}>Show {hidden.toLocaleString()} earlier steps</button>}
            {shown.length === 0 && <p className="rs-empty">{live ? <><Spinner /> Waiting for the first step…</> : "No steps were recorded for this run."}</p>}
            <ol className="rs-steps">
              {shown.map((b) => <Step key={b.key} b={b} working={isWorking(b)} freshFrom={firstSeen.current ?? 0} calm={!!replay}
                proof={b.type === "site" && outcomes.get(b.key) === "kept" ? proofFor(b) : undefined} />)}
            </ol>
          </div>
          {!follow && <button type="button" className="rs-jump" onClick={() => setFollow(true)}>Jump to latest ↓</button>}
        </div>

        <aside className="rs-rail" aria-label="Run totals">
          {stats.length > 0 && <div className="rs-rail-card">
            <span className="rs-label">Totals</span>
            {state === "planning" && <p className="muted small rs-note">These count the company websites the run reads.
              They start once the search above has picked the companies; the searches have opened {searchReads.toLocaleString()} page{searchReads === 1 ? "" : "s"} so far.</p>}
            <dl className="rs-stats">
              {stats.map(({ label, value, cls = "", hint }) => (
                <div key={label} className={`rs-stat ${cls}`} title={hint}><dt>{label}</dt><dd className="mono"><AnimatedNumber value={value} /></dd></div>
              ))}
            </dl>
          </div>}
          {evidence.length > 0 && (
            <div className="rs-rail-card">
              <span className="rs-label">Latest proof <span className="mono">{accepted} accepted · {evidence.length - accepted} rejected</span></span>
              <ul className="rs-proofs">
                {evidence.slice(-5).reverse().map((l) => {
                  const p = parseProof(l.message);
                  const url = typeof l.data.url === "string" ? l.data.url : null;
                  const yes = l.data.kind === "kept";
                  return (
                    <li key={l.id} className={`rs-proof ${yes ? "yes" : "no"}`}>
                      <div className="rs-proof-top">
                        <span className={`rs-pill ${yes ? "kept" : "dropped"}`}>{yes ? "Accepted" : "Rejected"}</span>
                        {p.verdict && <span className="rs-chip">{p.verdict}</span>}
                        {p.unreviewed && <span className="rs-chip warn" title="Kept on the rules alone: the free model didn't review it">not model-reviewed</span>}
                      </div>
                      <p className="rs-proof-head">{p.head}</p>
                      {p.quote && <blockquote className="rs-quote">“{p.quote.length > 220 ? `${p.quote.slice(0, 220)}…` : p.quote}”</blockquote>}
                      {url && <a href={url} target="_blank" rel="noreferrer noopener" className="rs-proof-src mono">{short(url).split("/")[0]} <External size={11} /></a>}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
        </aside>
      </div>
    </section>
  );
}
