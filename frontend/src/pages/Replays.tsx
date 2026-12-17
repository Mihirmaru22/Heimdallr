import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQueries, useQueryClient } from "@tanstack/react-query";
import { api, type Job, type Org, type Page, type Project, type Schema } from "../api";
import { localStorageSet, useSession } from "../session";
import { ago, Badge, duration, ErrorBox, Spinner } from "../components/ui";
import { Play } from "../components/icons";

const LIVE = new Set(["created", "validating", "planning", "queued", "running", "waiting_quota", "validating_results", "exporting"]);
const PER_ORG = 100;

type Row = { job: Job; org: Org };

// Every run in every organization you belong to (your own runs and the benchmark runs alike), newest first,
// each one a click away from its replay. Opening a run in another organization switches to it first.
export default function ReplaysPage() {
  const { me, orgId } = useSession();
  const qc = useQueryClient();
  const navigate = useNavigate();
  const orgs = me?.organizations ?? [];
  const [only, setOnly] = useState<string>("all");
  const [q, setQ] = useState("");

  const jobLists = useQueries({
    queries: orgs.map((o) => ({
      queryKey: ["replays", o.id, "jobs"],
      queryFn: () => api.get<Page<Job>>(`/orgs/${o.id}/jobs?limit=${PER_ORG}`),
      refetchInterval: 15000,
    })),
  });
  const projectLists = useQueries({
    queries: orgs.map((o) => ({
      queryKey: ["projects", o.id],
      queryFn: () => api.get<Page<Project>>(`/orgs/${o.id}/projects?limit=200`),
      staleTime: 60_000,
    })),
  });
  const rows: Row[] = useMemo(() => {
    const out: Row[] = [];
    orgs.forEach((o, i) => (jobLists[i]?.data?.items ?? []).forEach((job) => out.push({ job, org: o })));
    return out.sort((a, b) => b.job.created_at.localeCompare(a.job.created_at));
  }, [orgs, jobLists]);
  const projectName = new Map<string, string>();
  projectLists.forEach((p) => (p.data?.items ?? []).forEach((x) => projectName.set(x.id, x.name)));

  // The question each run answered (schemas don't change, so each is fetched once and kept).
  const schemas = useQueries({
    queries: rows.map(({ job, org }) => ({
      queryKey: ["schema", job.schema_id],
      queryFn: () => api.get<Schema>(`/orgs/${org.id}/schemas/${job.schema_id}`),
      staleTime: Infinity,
    })),
  });
  const question = new Map<string, string>();
  rows.forEach((r, i) => { const s = schemas[i]?.data; if (s) question.set(r.job.id, s.spec?.title || s.nl_request); });

  const needle = q.trim().toLowerCase();
  const shown = rows.filter((r) => (only === "all" || r.org.id === only)
    && (!needle || `${question.get(r.job.id) ?? ""} ${projectName.get(r.job.project_id) ?? ""} ${r.org.name}`.toLowerCase().includes(needle)));

  const open = (r: Row) => {
    const live = LIVE.has(r.job.state);
    const to = `/jobs/${r.job.id}${live ? "" : "?replay=1"}`;
    if (r.org.id !== orgId) {
      localStorageSet("wd_org", r.org.id);
      qc.invalidateQueries();
    }
    navigate(to);
  };

  const loading = jobLists.some((j) => j.isLoading);
  const error = jobLists.find((j) => j.error)?.error;
  return (
    <div className="replays">
      <header className="replays-head">
        <div>
          <h1>Replays</h1>
          <p className="muted">Every run you can see, including benchmark runs, newest first. A finished run replays its real steps in about 10 minutes; a run still going opens live.</p>
        </div>
        <div className="replays-tools">
          <input type="search" placeholder="Search questions" aria-label="Search questions" value={q} onChange={(e) => setQ(e.target.value)} />
          {orgs.length > 1 && (
            <select aria-label="Organization" value={only} onChange={(e) => setOnly(e.target.value)}>
              <option value="all">All organizations</option>
              {orgs.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}
            </select>
          )}
        </div>
      </header>
      {error ? <ErrorBox error={error} /> : null}
      {loading && <p className="muted"><Spinner /> Loading runs…</p>}
      {!loading && shown.length === 0 && <p className="empty">No runs to replay yet.</p>}
      <ol className="replay-list">
        {shown.map((r) => {
          const live = LIVE.has(r.job.state);
          const secs = r.job.finished_at && r.job.created_at
            ? (new Date(r.job.finished_at).getTime() - new Date(r.job.created_at).getTime()) / 1000 : null;
          return (
            <li key={r.job.id}>
              <button type="button" className={`replay-item ${live ? "is-live" : ""}`} onClick={() => open(r)}>
                <span className="replay-main">
                  <b>{question.get(r.job.id) ?? projectName.get(r.job.project_id) ?? "Run"}</b>
                  <small className="muted">
                    {orgs.length > 1 && <span className="replay-org">{r.org.name}</span>}
                    {projectName.get(r.job.project_id) ?? ""} · {ago(r.job.created_at)}
                    {secs != null && <> · ran {duration(secs)}</>}
                    {" · "}<span className="mono">{r.job.counters.fetched ?? 0}</span> pages · <span className="mono">{r.job.counters.extracted ?? 0}</span> rows
                  </small>
                </span>
                <Badge value={r.job.state} />
                <span className={`replay-go ${live ? "live" : ""}`}>{live ? <>Watch live</> : <><Play size={12} /> Replay</>}</span>
              </button>
            </li>
          );
        })}
      </ol>
    </div>
  );
}
