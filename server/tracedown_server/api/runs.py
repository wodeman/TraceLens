"""Run queries, analysis, replay, and visualization."""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse, StreamingResponse

from .. import analytics, pricing
from ..claims import investigate
from ..enterprise.rbac import Principal
from ..rca import RunView, analyze
from ..replay import MODES, diff, plan
from .deps import actor, need, principal, run_project, visible
from .schemas import INT64, Feedback, ReplayPlan, ReplayRequest, Report, RunDetail, RunList
from .views import build_graph, build_tree, merge_graphs


def router(store, audit, pipeline, cached) -> APIRouter:
    api = APIRouter(prefix="/api/v1")

    def spans_for(p: Principal, trace_id: str, permission: str = "runs:read") -> List[Dict[str, Any]]:
        need(p, permission, run_project(store, trace_id))
        spans = store.get_spans(trace_id)
        if not spans:
            raise HTTPException(404, f"run {trace_id} not found")
        return spans

    def blobs_for(spans: List[Dict[str, Any]]) -> Dict[str, str]:
        if not spans:
            return {}
        project = store.trace_project(spans[0]["trace_id"]) or "default"
        return store.get_blobs([d for s in spans for d in (s["input_digest"], s["output_digest"])], project)

    def analysis(spans: List[Dict[str, Any]]) -> Dict[str, Any]:
        trace_id = spans[0]["trace_id"]
        with store.transaction([trace_id]) as writer:
            spans = writer.get_spans(trace_id)
            report = analyze(spans, blobs_for(spans))
            writer.put_findings(trace_id, report, time.time_ns())
        return report

    @api.get("/facets", tags=["runs"])
    def facets(project: Optional[str] = None, p: Principal = Depends(principal)) -> Dict[str, Any]:
        """Projects this caller can see, and the agents in them (or in one project), for filter menus."""
        need(p, "runs:read", project)
        rows = [r for r in store.query("SELECT DISTINCT project, agent_name FROM runs") if visible(p, r["project"])]
        return {"projects": sorted({r["project"] for r in rows if r["project"]}),
                "agents": sorted({r["agent_name"] for r in rows
                                  if r["agent_name"] and (project is None or r["project"] == project)})}

    @api.get("/runs", response_model=RunList, response_model_exclude_unset=True, tags=["runs"])
    def list_runs(project: Optional[str] = None, agent: Optional[str] = None, outcome: Optional[str] = None,
                  limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0, le=INT64), p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "runs:read", project)
        runs = [r for r in store.list_runs(project, agent, outcome, limit, offset) if visible(p, r["project"])]
        prices = analytics.get_prices(store)
        findings = store.get_findings_batch([r["trace_id"] for r in runs])
        for r in runs:
            r.update(pricing.run_cost_from_profile(r.get("profile"), prices, r.get("started_at")))
            f = findings.get(r["trace_id"])
            r["root_cause"] = f["root_cause"] if f else None
            r["fault"] = f.get("fault") if f else None
            claims = ((r.get("profile") or {}).get("features") or {}).get("claims")
            r["hallucination_score"] = claims["hallucination_score"] if claims else None
            r.pop("attributes", None)
            r.pop("profile", None)
        return {"runs": runs}

    @api.get("/runs/{trace_id}", response_model=RunDetail, response_model_exclude_unset=True, tags=["runs"])
    def get_run(trace_id: str, p: Principal = Depends(principal)) -> Dict[str, Any]:
        spans = spans_for(p, trace_id)
        run = store.get_run(trace_id)
        prices = analytics.get_prices(store)
        for s in spans:
            if s["kind"] == "llm":
                s["cost_usd"], s["cost_source"] = pricing.span_cost(s, prices)
        if run is not None:
            run = {**run, **pricing.run_cost_from_spans(spans, prices)}
        return {"run": run, "spans": spans, "tree": build_tree(spans), "findings": store.get_findings(trace_id)}

    @api.get("/runs/{trace_id}/bundle", tags=["replay"])
    def get_bundle(trace_id: str, request: Request, p: Principal = Depends(principal)) -> Dict[str, Any]:
        """Everything the SDK needs to replay the run (includes payload content)."""
        spans = spans_for(p, trace_id, "payloads:read")
        if not request.app.state.read_only:  # a public demo must not grow its database on every read
            audit.append(actor(p), "read payloads (bundle)", trace_id, run_project(store, trace_id),
                         request.client.host if request.client else None)
        return {"spans": spans, "blobs": blobs_for(spans)}

    @api.get("/runs/{trace_id}/fix-check", tags=["replay"])
    def fix_check(trace_id: str, replay: str, user_test: Optional[bool] = None,
                  p: Principal = Depends(principal)) -> Dict[str, Any]:
        """Did the replay ``replay`` fix run ``trace_id``? See tracedown_server/fixes.py."""
        from .. import fixes
        original = analysis(spans_for(p, trace_id))
        replay_spans = spans_for(p, replay)
        rep = analysis(replay_spans)
        root = next((s for s in replay_spans if not s["parent_span_id"]), replay_spans[0])
        if root["attributes"].get("tdn.replay.of") not in (None, trace_id):
            raise HTTPException(400, f"run {replay} is a replay of another run")
        return {"original": trace_id, "replay": replay, **fixes.check(original, rep, user_test)}

    @api.get("/runs/{trace_id}/suggestions", tags=["replay"])
    def suggestions(trace_id: str, p: Principal = Depends(principal)) -> Dict[str, Any]:
        """Suggested fixes, and for those Tracedown can try itself, the replay recipe."""
        from .. import fixes
        spans = spans_for(p, trace_id)
        report = store.get_findings(trace_id) or analysis(spans)
        replays = []
        for row in store.query("SELECT trace_id FROM runs WHERE replay_of = ? ORDER BY started_at DESC LIMIT 30",
                               [trace_id]):
            r_spans = store.get_spans(row["trace_id"])
            if not r_spans:
                continue
            root = next((s for s in r_spans if not s["parent_span_id"]), r_spans[0])
            r_report = store.get_findings(row["trace_id"]) or analysis(r_spans)
            replays.append({"trace_id": row["trace_id"], "suggestion": root["attributes"].get("tdn.replay.suggestion"),
                            "check": fixes.check(report, r_report)})
        return {"trace_id": trace_id,
                **fixes.with_results(fixes.suggest(report, spans, blobs_for(spans)), replays)}

    @api.get("/runs/{trace_id}/graph", tags=["visualization"])
    def get_graph(trace_id: str, p: Principal = Depends(principal)) -> Dict[str, Any]:
        return build_graph(spans_for(p, trace_id))

    @api.post("/runs/{trace_id}/analyze", response_model=Report, response_model_exclude_unset=True, tags=["analysis"])
    def analyze_run(trace_id: str, p: Principal = Depends(principal)) -> Dict[str, Any]:
        return analysis(spans_for(p, trace_id, "analysis:run"))

    @api.get("/runs/{trace_id}/stacktrace", response_class=PlainTextResponse, tags=["analysis"])
    def stacktrace(trace_id: str, p: Principal = Depends(principal)) -> str:
        spans = spans_for(p, trace_id)
        report = store.get_findings(trace_id) or analyze(spans, blobs_for(spans))
        return report["stack_trace"]

    @api.get("/runs/{trace_id}/claims", tags=["analysis"])
    def claims(trace_id: str, p: Principal = Depends(principal)) -> Dict[str, Any]:
        """Hallucination investigator: claims, attribution, labels and heatmap segments."""
        spans = spans_for(p, trace_id, "payloads:read")
        return investigate(RunView(spans, blobs_for(spans)))

    @api.post("/runs/{trace_id}/replay", response_model=ReplayPlan, response_model_exclude_unset=True, tags=["replay"])
    def replay_plan(trace_id: str, req: ReplayRequest, p: Principal = Depends(principal)) -> Dict[str, Any]:
        spans = spans_for(p, trace_id, "replay:plan")
        if req.mode not in MODES:
            raise HTTPException(422, f"mode must be one of {MODES}")
        try:
            return plan(spans, blobs_for(spans), req.mode, req.from_step, req.overrides)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @api.post("/runs/{trace_id}/feedback", tags=["runs"])
    def feedback(trace_id: str, fb: Feedback, p: Principal = Depends(principal)) -> Dict[str, Any]:
        """Late user feedback (thumbs up/down) from the agent's own UI; needs an ingest key."""
        project = run_project(store, trace_id)
        if not (p.can("ingest", project) or p.can("incidents:write", project)):
            raise HTTPException(403, "missing permission ingest")
        run = store.get_run(trace_id)
        if run is None:
            raise HTTPException(409, "run has not finished yet; send feedback after its root span arrives")
        prof = run.get("profile") or {}
        if prof:
            prof["features"]["feedback"] = fb.score
            store.set_profile(trace_id, prof)
        return {"trace_id": trace_id, "feedback": fb.score}

    @api.get("/diff", tags=["replay"])
    def diff_runs(a: str, b: str, p: Principal = Depends(principal)) -> Dict[str, Any]:
        sa, sb = spans_for(p, a), spans_for(p, b)
        return diff(sa, sb, blobs_for(sa), blobs_for(sb))

    @api.get("/blobs/{digest}", tags=["runs"])
    def get_blob(digest: str, request: Request, trace_id: str = Query(..., description="run the payload belongs to"),
                 p: Principal = Depends(principal)) -> Dict[str, Any]:
        project = run_project(store, trace_id)
        need(p, "payloads:read", project)
        spans = store.get_spans(trace_id)
        if digest not in {d for sp in spans for d in (sp["input_digest"], sp["output_digest"])}:
            raise HTTPException(404, "blob not found in this run")
        found = store.get_blobs([digest], project)
        if digest not in found:
            raise HTTPException(404, "blob not found")
        if not request.app.state.read_only:
            audit.append(actor(p), "read payload", digest, project, request.client.host if request.client else None)
        try:
            return {"digest": digest, "content": json.loads(found[digest])}
        except ValueError:
            return {"digest": digest, "content": found[digest]}

    # -------------------------------------------------------------- multi-agent visualization
    @api.get("/agents/{agent}/graph", tags=["visualization"])
    def agent_network(agent: str, project: Optional[str] = None, limit: int = Query(200, ge=1, le=2000),
                      p: Principal = Depends(principal)) -> Dict[str, Any]:
        """The agent network across recent runs: call counts, error rates, handoffs."""
        need(p, "runs:read", project)
        runs = [r for r in store.list_runs(project, agent, None, limit, 0)
                if visible(p, r["project"]) and not r["replay_of"]]
        visible_ids = tuple(r["trace_id"] for r in runs)

        def graph():
            spans = store.get_spans_batch(visible_ids)
            return merge_graphs([build_graph(spans.get(t, [])) for t in visible_ids], runs=len(visible_ids))

        return cached("agent_graph", graph, project=project, args=(agent, visible_ids))

    @api.get("/live", tags=["visualization"])
    def live(request: Request, project: Optional[str] = None, p: Principal = Depends(principal)):
        """Server-Sent Events: spans as they arrive, finished runs, drift alerts."""
        need(p, "runs:read", project)
        sid = pipeline.bus.subscribe()

        def stream():
            try:
                yield "retry: 3000\n\n"
                while True:
                    events = pipeline.bus.drain(sid, timeout=15)
                    if not events:
                        yield ": keep-alive\n\n"
                    for e in events:
                        ep = e.get("project")
                        if not visible(p, ep) or (project and ep != project):
                            continue  # an event without a project is only shown to unrestricted principals
                        yield f"event: {e['type']}\ndata: {json.dumps(e, default=str)}\n\n"
            finally:
                pipeline.bus.unsubscribe(sid)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return api
