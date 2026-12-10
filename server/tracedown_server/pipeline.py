"""The ingest pipeline: what happens to spans after they arrive.

The HTTP API calls it inline (dev profile); the queue workers in
``tracedown_server.queue`` call the same code when ingest goes through Kafka/Redpanda.

For each batch: apply the project's PII policy to payloads, store spans, publish
live events, and reanalyze changed traces that already have a root. Persist the
report, profile and incident assignment together before notifying hooks.
"""
from __future__ import annotations

import hashlib
import os
import threading
from typing import Any, Callable, Dict, List, Optional

from . import drift, incidents, otlp
from .incidents import hooks
from .claims import investigate
from .rca import RunView, analyze


class EventBus:
    """In-process pub/sub for live views (Server-Sent Events). Bounded per subscriber."""

    def __init__(self, max_queue: int = 1000) -> None:
        self._subs: Dict[int, List[Dict[str, Any]]] = {}
        self._cv = threading.Condition()
        self._next = 0
        self.max_queue = max_queue

    def subscribe(self) -> int:
        with self._cv:
            self._next += 1
            self._subs[self._next] = []
            return self._next

    def unsubscribe(self, sid: int) -> None:
        with self._cv:
            self._subs.pop(sid, None)

    def publish(self, event: Dict[str, Any]) -> None:
        with self._cv:
            for q in self._subs.values():
                q.append(event)
                del q[:-self.max_queue]
            self._cv.notify_all()

    def drain(self, sid: int, timeout: float = 15.0) -> List[Dict[str, Any]]:
        with self._cv:
            if not self._subs.get(sid):
                self._cv.wait(timeout)
            items, self._subs[sid] = self._subs.get(sid, []), []
            return items


class Pipeline:
    def __init__(self, store, notifier: Optional[hooks.Notifier] = None, bus: Optional[EventBus] = None,
                 pii: Optional[Callable[[str, Dict[str, str]], Dict[str, str]]] = None,
                 drift_min_runs: Optional[int] = None) -> None:
        self.store = store
        store.ensure_schema(drift.SCHEMA + incidents.SCHEMA + hooks.SCHEMA + otlp.SCHEMA)
        self.notifier = notifier or hooks.Notifier(store, base_url=os.environ.get("TDN_PUBLIC_URL", ""))
        self.bus = bus or EventBus()
        self.pii = pii
        self.drift_min_runs = drift_min_runs or int(os.environ.get("TDN_DRIFT_MIN_RUNS", "20"))
        url = os.environ.get("TDN_OTLP_FORWARD")
        self.forward = otlp_forwarder(url) if url else None

    # ------------------------------------------------------------------ blobs
    def process_blobs(self, project: str, blobs: Dict[str, str]) -> int:
        bad = [d for d, c in blobs.items() if d != "sha256:" + hashlib.sha256(c.encode("utf-8")).hexdigest()]
        if bad:
            # A digest must name its content; otherwise a client could plant content under
            # a digest another run references.
            raise ValueError(f"{len(bad)} blob(s) do not match their digest, e.g. {bad[0][:20]}…")
        if self.pii:
            blobs = self.pii(project, blobs)
        return self.store.put_blobs(blobs, project)

    # ------------------------------------------------------------------ spans
    def process_spans(self, project: str, spans: List[Dict[str, Any]]) -> Dict[str, Any]:
        changed, pending = self.store.ingest_spans(project, spans)
        for tid, batch in changed.items():
            self.bus.publish({"type": "spans", "trace_id": tid, "project": project,
                              "spans": [{k: s.get(k) for k in ("span_id", "parent_span_id", "name", "kind",
                                                              "start_time", "end_time", "status")} |
                                        {"step": s["attributes"].get("tdn.step")} for s in batch]})
        result = {"accepted": len(spans), "analyzed": [], "incidents": [], "drift": []}
        for tid, revision, snapshot, run in pending:
            try:
                self._finish_run(project, tid, revision, snapshot, run, result)
            finally:
                if self.forward:
                    self._forward_spans(tid, revision, snapshot)
        return result

    def _forward_spans(self, trace_id: str, revision: int, spans: List[Dict[str, Any]]) -> None:
        with self.store.transaction([trace_id]) as store:
            if not store.current_revision(trace_id, revision):
                return
            pending = otlp.claim_spans(store, trace_id, spans)
        if pending:
            self.forward(pending)

    def _finish_run(self, project: str, trace_id: str, revision: int, spans: List[Dict[str, Any]],
                    run: Dict[str, Any], result: Dict[str, Any]) -> None:
        blobs = self.store.get_blobs([d for s in spans for d in (s["input_digest"], s["output_digest"])], project)
        report = analyze(spans, blobs)
        view = RunView(spans, blobs)
        claim_report = investigate(view) if view.output(view.root) is not None else None
        profile = drift.build_profile(spans, report, claim_report)
        rc = report.get("root_cause")
        alerts = []
        rec, reports = None, []
        with self.store.transaction([trace_id]) as store:
            state = store.current_revision(trace_id, revision)
            if not state or state["analyzed_revision"] == revision:
                return
            store.put_findings(trace_id, report, run["started_at"])
            store.set_profile(trace_id, profile)
            incident_report = report if (not run["replay_of"] and rc and
                                         (run["outcome"] == "failure" or rc["category"] in incidents.SILENT)) else None
            rec = incidents.reconcile(store, project, trace_id, incident_report, spans, run["started_at"])
            if rec:
                for event in rec["events"]:
                    if hooks.claim_event(store, event, project, rec["incident"]["id"], trace_id):
                        alerts.append((event, rec["incident"]))

            if not run["replay_of"]:
                agent = run["agent_name"]
                reports = self._maybe_scan_drift(store, project, agent, profile, state["analyzed_revision"] > 0)
                for rep in reports:
                    if (rep["verdict"] == "drift" and rep["previous_verdict"] != "drift" and
                            hooks.claim_event(store, "drift.detected", project, agent,
                                              rep["dimension"], rep["baseline"], rep["candidate"])):
                        alerts.append(("drift.detected", rep))
            store.execute("UPDATE trace_revisions SET analyzed_revision=? WHERE trace_id=?", (revision, trace_id))

        if report["findings"]:
            result["analyzed"].append(trace_id)
        if rec:
            result["incidents"].append(rec["incident"]["id"])
        for rep in reports:
            result["drift"].append(f"{rep['dimension']}:{rep['baseline']}->{rep['candidate']}:{rep['verdict']}")
        self.bus.publish({"type": "run", "trace_id": trace_id, "project": project, "outcome": run["outcome"],
                          "agent": run["agent_name"], "root_cause": (rc or {}).get("label")})
        for event, payload in alerts:
            self.notifier.notify(event, payload, project)
            if event == "drift.detected":
                self.bus.publish({"type": "drift", "agent": run["agent_name"], "headline": payload["headline"],
                                  "project": project})

    def _maybe_scan_drift(self, store, project: str, agent: str, profile: Dict[str, Any],
                          recomputed: bool) -> List[Dict[str, Any]]:
        m = self.drift_min_runs
        for dim, val in profile["dims"].items():
            if val is None:
                continue
            vals = drift.values(store, agent, dim, project)
            if len(vals) >= 2 and (recomputed or
                    (vals[-1]["value"] == val and vals[-1]["runs"] >= m and
                     (vals[-1]["runs"] == m or vals[-1]["runs"] % 10 == 0))):
                return drift.scan_in_transaction(store, agent, project, min_runs=m)
        return []


def otlp_forwarder(url: str, headers: Optional[Dict[str, str]] = None):
    """Forward finished runs to an OpenTelemetry collector, Jaeger, Grafana Tempo or the
    Datadog Agent over OTLP/HTTP JSON (``TDN_OTLP_FORWARD=http://collector:4318/v1/traces``)."""
    import json
    import sys
    import urllib.request

    hdrs = {"Content-Type": "application/json", **(headers or json.loads(os.environ.get("TDN_OTLP_HEADERS", "{}")))}

    def send(spans: List[Dict[str, Any]]) -> None:
        from .otlp import to_otlp_json
        req = urllib.request.Request(url, data=json.dumps(to_otlp_json(spans)).encode(), headers=hdrs, method="POST")
        try:
            urllib.request.urlopen(req, timeout=5).read()
        except OSError as exc:  # forwarding is best effort
            print(f"[tdn] OTLP forward failed: {exc}", file=sys.stderr)

    return send
