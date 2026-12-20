"use client";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useState } from "react";
import { RotateCcw } from "lucide-react";
import { useApi } from "@/lib/api";
import type { RegressionSuite, ReleaseHistory, ReleaseReport, TrialReport } from "@/lib/api-types.generated";
import { humanize, short, when } from "@/lib/format";
import { PageHeader } from "./page-header";
import { Badge, type Tone } from "./ui/badge";
import { Button } from "./ui/button";
import { Select } from "./ui/select";
import { Empty, ErrorState, Loading } from "./ui/states";
import { Panel } from "./ui/panel";

const colors: Record<string, Tone> = {
  passed: "ok", fixed: "ok", regressed: "bad", failing: "bad", unstable: "warn", unverified: "warn",
};

function Trials({ label, trials }: { label: string; trials: TrialReport[] }) {
  return <div className="flex flex-wrap items-center gap-2 text-xs">
    <span className="w-20 text-muted">{label}</span>
    {trials.map((t, i) => {
      const item = <Badge tone={t.passed === null ? "warn" : t.passed ? "ok" : "bad"}>
        {i + 1} · {humanize(t.reason)}{t.category && " · " + humanize(t.category)}
      </Badge>;
      return t.trace_id ? (
        <Link key={i} href={"/runs/" + encodeURIComponent(t.trace_id)} className="hover:underline"
          title={"Open run " + t.trace_id} aria-label={label + " run " + (i + 1) + " " + humanize(t.reason)}>{item}</Link>
      ) : <span key={i}>{item}</span>;
    })}
  </div>;
}

function Details({ query, id, suiteId }: { query: string; id: string; suiteId: string }) {
  const { data, error, loading, reload } = useApi<ReleaseReport>("/regression/releases/" + encodeURIComponent(id) + "?" + query);
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (loading || !data) return <Loading />;
  return <Panel title={data.baseline_version + " → " + data.candidate_version}
    eyebrow={"Release " + data.release_id}
    action={<Badge tone={data.passed ? "ok" : "bad"}>{data.passed ? "Passed" : "Blocked"}</Badge>}>
    <p className="text-xs text-muted break-words">{when(data.created_at)} · {data.actor} · Suite {short(data.suite_id)} · {data.tries} trials per version</p>
    {suiteId !== data.suite_id && <p className="mt-2 text-sm text-warn">The suite has changed since this check.</p>}
    <ul className="divide-y divide-line">
      {data.cases.map(c => <li className="space-y-2 py-4" key={c.trace_id}>
        <div className="flex items-center flex-wrap gap-2 text-sm">
          <Badge tone={colors[c.verdict]}>{c.verdict}</Badge>
          <Link className="font-medium hover:underline" href={"/incidents/" + c.incident_id}>{humanize(c.category)}</Link>
          <Link className="text-muted font-mono text-xs underline" href={"/runs/" + encodeURIComponent(c.trace_id)}>
            Source {short(c.trace_id)} · r{c.revision ?? "?"}
          </Link>
        </div>
        <div className="text-xs text-muted break-all">Fixture {c.fixture}</div>
        <Trials label="Baseline" trials={c.baseline} />
        <Trials label="Candidate" trials={c.candidate} />
      </li>)}
    </ul>
  </Panel>;
}

function Checks({ query, selected }: { query: string; selected: string }) {
  const suite = useApi<RegressionSuite>("/regression/suite?" + query);
  const history = useApi<ReleaseHistory>("/regression/releases?" + query);
  const error = suite.error || history.error;
  if (error) return <ErrorState error={error} onRetry={() => { suite.reload(); history.reload(); }} />;
  if (!suite.data || !history.data) return <Loading />;
  const releases = history.data.releases;
  const id = selected || releases[0]?.release_id;
  const cases = suite.data.cases;
  return <div className="grid items-start gap-4 lg:grid-cols-[minmax(260px,1fr)_minmax(0,2fr)]">
    <div className="space-y-4">
      <Panel title="Recent checks" bodyClass="divide-y divide-line">
        {!releases.length && <p className="p-4 text-sm text-muted">Run the Python SDK’s check_release to compare two versions.</p>}
        {releases.map(r => <Link key={r.release_id} href={"/releases?" + query + "&release=" + encodeURIComponent(r.release_id)}
          aria-current={id === r.release_id ? "page" : undefined}
          className="block px-4 py-3 text-sm hover:bg-sunken aria-[current=page]:bg-sunken">
          <div className="flex items-center gap-2">
            <Badge tone={r.passed ? "ok" : "bad"}>{r.passed ? "Passed" : "Blocked"}</Badge>
            <span className="truncate font-medium">{r.release_id}</span>
          </div>
          <div className="mt-1 truncate text-xs text-muted">{when(r.created_at)} · {r.candidate_version}</div>
        </Link>)}
      </Panel>
      <Panel title={"Regression cases (" + cases.length + ")"} bodyClass="divide-y divide-line">
        {!cases.length && <p className="p-4 text-sm text-muted">No incidents for this agent. An empty suite cannot pass.</p>}
        {cases.map(c => <div key={c.trace_id} className="px-4 py-3 text-sm">
          <div className="flex flex-wrap items-center gap-2">
            <Link href={"/incidents/" + c.incident_id} className="font-medium hover:underline">{humanize(c.category)}</Link>
            <Badge tone={c.last_verdict ? colors[c.last_verdict] : "neutral"}>{c.last_verdict || "untested"}</Badge>
          </div>
          <p className="text-xs text-muted mt-1">{c.occurrences} affected · {c.evaluations} checks</p>
          {c.last_good_version && <p className="break-all text-xs text-muted">Last passed on {c.last_good_version}</p>}
          <Link className="underline font-mono text-xs" href={"/runs/" + encodeURIComponent(c.trace_id)}>
            {short(c.trace_id)} · {c.ready ? "r" + c.revision : "pending analysis"}
          </Link>
        </div>)}
      </Panel>
    </div>
    {id ? <Details key={id} query={query} id={id} suiteId={suite.data.suite_id} /> :
      <Empty title="No release checks yet">Each incident contributes one example. Compare both versions on the same inputs to see the verdict and open each replay here.</Empty>}
  </div>;
}

type Facets = { projects: string[]; agents: string[] };

export function Releases() {
  const params = useSearchParams();
  const router = useRouter();
  const [refresh, setRefresh] = useState(0);
  const all = useApi<Facets>("/facets");
  const projects = all.data?.projects || [];
  const project = params.get("project") || projects[0] || "";
  const scoped = useApi<Facets>(project ? "/facets?project=" + encodeURIComponent(project) : null);
  const agents = scoped.data?.agents || [];
  const agent = params.get("agent") || agents[0] || "";
  const query = new URLSearchParams({ project, agent }).toString();
  const error = all.error || scoped.error;
  return <>
    <PageHeader title="Release checks" sub="Compare two versions on recorded failures. Open a trial to inspect its trace."
      action={<Button size="sm" onClick={() => { all.reload(); scoped.reload(); setRefresh(r => r + 1); }}><RotateCcw size={14} />Refresh</Button>} />
    <div className="mb-4 grid grid-cols-2 gap-3 max-w-xl">
      <Select label="Project" value={project} onChange={e => router.replace("/releases?project=" + encodeURIComponent(e.target.value))}>
        {projects.map(p => <option key={p}>{p}</option>)}
      </Select>
      <Select label="Agent" value={agent} onChange={e => router.replace("/releases?" + new URLSearchParams({ project, agent: e.target.value }))}>
        {agents.map(a => <option key={a}>{a}</option>)}
      </Select>
    </div>
    {error ? <ErrorState error={error} onRetry={() => { all.reload(); scoped.reload(); }} /> :
      all.loading || scoped.loading ? <Loading /> : !project || !agent ? <Empty title="No agents yet">Record a run first.</Empty> :
        <Checks key={query + ":" + refresh} query={query} selected={params.get("release") || ""} />}
  </>;
}
