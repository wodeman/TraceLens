"""Group runs into incidents using semantic identifiers and persisted Drain templates.

An incident keeps a timeline of events (opened, escalated, notified, resolved,
regressed) and of affected runs per hour, a rule-based suggested fix, and drives the
notification hooks in ``tracedown_server.incidents.hooks``.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from typing import Any, Dict, List, Optional

from . import drain
from .normalization import normalize

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    project        TEXT,
    signature      TEXT NOT NULL,
    agent          TEXT,
    category       TEXT NOT NULL,
    target         TEXT,
    title          TEXT NOT NULL,
    root_cause     TEXT NOT NULL,
    suggested_fix  TEXT,
    status         TEXT NOT NULL DEFAULT 'open',
    severity       TEXT NOT NULL DEFAULT 'low',
    run_count      INTEGER NOT NULL DEFAULT 0,
    first_seen     INTEGER NOT NULL,
    last_seen      INTEGER NOT NULL,
    resolved_at    INTEGER,
    UNIQUE (project, signature)
);
CREATE TABLE IF NOT EXISTS incident_runs (
    incident_id  INTEGER NOT NULL,
    trace_id     TEXT NOT NULL,
    at           INTEGER NOT NULL,
    PRIMARY KEY (incident_id, trace_id)
);
CREATE TABLE IF NOT EXISTS incident_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id  INTEGER NOT NULL,
    at           INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    detail       TEXT
);
CREATE INDEX IF NOT EXISTS incident_runs_trace ON incident_runs(trace_id);
CREATE INDEX IF NOT EXISTS incident_runs_window ON incident_runs(incident_id, at);
CREATE INDEX IF NOT EXISTS incident_events_kind ON incident_events(incident_id, kind, at);
""" + drain.SCHEMA

SEVERITY_ORDER = ["low", "medium", "high", "critical"]
# Categories that hurt users silently (the run "succeeded") start one level higher.
SILENT = {"hallucination", "stale_source", "prompt_injection"}


# ----------------------------------------------------------------------------- signature

def target_of(finding: Dict[str, Any], span: Optional[Dict[str, Any]]) -> Optional[str]:
    if span is None:
        return None
    a = span["attributes"]
    if span["kind"] == "tool":
        return a.get("gen_ai.tool.name")
    if span["kind"] == "retrieval":
        stale = [c.get("source") for c in a.get("tdn.retrieval.chunks", []) if c.get("stale")]
        return stale[0] if stale else a.get("tdn.retrieval.source")
    if span["kind"] == "llm":
        return a.get("gen_ai.request.model")
    if span["kind"] == "memory":
        return a.get("tdn.memory.key")
    if span["kind"] == "agent":
        return None  # the run as a whole: no narrower target
    return span["name"]


def _evidence(report: Dict[str, Any], spans_by_id: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    rc = report.get("root_cause")
    if not rc:
        return None
    span = spans_by_id.get(rc["span_id"])
    target = target_of(rc, span)
    agent = (span or {}).get("attributes", {}).get("tdn.agent.name") or report.get("agent")
    return {"category": rc["category"], "agent": agent, "target": target,
            "title": rc["title"], "label": rc.get("label", rc["category"])}


def signature(report: Dict[str, Any], spans_by_id: Dict[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Readable per-run signature. The stable incident key is the seed of the learned template."""
    sig = _evidence(report, spans_by_id)
    if sig:
        sig["signature"] = " | ".join([sig["category"], str(sig["agent"]), str(sig["target"]), normalize(sig["title"])])
    return sig


# ----------------------------------------------------------------------------- suggested fixes

def suggest_fix(category: str, target: Optional[str], finding: Dict[str, Any]) -> str:
    t = target or "the component"
    ev = " ".join(finding.get("evidence", []))
    m = re.search(r"which (\w+)\(\)", finding.get("title", ""))
    consumer = f"{m.group(1)}()" if m else "the next step"
    fixes = {
        "prompt_injection": f"Content from {t} carries instructions for the model, and the agent acted on them. "
                            f"Pass fetched content to the model as quoted data, not instructions; require "
                            f"confirmation before tools that send data out; and allow-list recipients.",
        "stale_source": f"Remove or re-index {t}: it is marked superseded but still ranks first. Add a version "
                        f"filter to the retriever so superseded documents are excluded.",
        "retrieval_failure": f"Check the {t} index for the query terms in the evidence; add documents or a "
                             f"fallback answer when the best score is below threshold.",
        "bad_llm_output": f"Output from {t} is passed to {consumer} unvalidated. Constrain the output (JSON schema / "
                          f"structured output), state the expected format in the prompt, or normalize the value "
                          f"before the call. Then replay a failing run from the LLM step to confirm.",
        "invalid_tool_args": f"Arguments to {t} fail its schema. Give the model the schema as a function "
                             f"definition and validate before calling.",
        "tool_failure": f"{t} is failing. Check its availability and error budget; add retries with backoff for "
                        f"transient errors and a user-facing fallback.",
        "loop": f"The agent repeats {t} with identical arguments. Add a stop condition: dedupe identical calls, "
                f"cap retries, and tell the model when a call returned nothing.",
        "context_window": "Prompts are near the context limit. Summarize or trim history and retrieved chunks, "
                          "or move to a model with a larger window.",
        "hallucination": "Answers contain claims that no source supports. Require citations for numbers, lower "
                         "temperature, and add a post-answer check against tool results"
                         + (" (the answer contradicts a tool result)" if "contradicted" in ev else "") + ".",
        "memory_corruption": f"Memory key {t} reads back a different value than was written. Check concurrent "
                             f"writers and serialization of that key.",
        "planning_failure": "The planner picks an option whose precondition failed. Make the precondition an "
                            "explicit check before the decision step.",
        "wrong_tool": f"The agent called {t} where another tool fits the request. Clarify tool descriptions and "
                      f"add negative examples to the system prompt.",
        "unhandled_error": "An exception escapes the agent. Catch it at the step boundary and record the step "
                           "that raised it.",
        "reported_failure": "Runs are reported as failed without a detected cause. Add retrieval/tool "
                            "instrumentation around the steps before the answer so the engine has evidence.",
    }
    return fixes.get(category, "Inspect the root-cause step in an affected run and replay it with a fix.")


# ----------------------------------------------------------------------------- persistence

_MINUTE = 60 * 10**9


def _activity(category: str, short: int, hour: int) -> tuple[str, str]:
    """Both windows end at the same wall clock. Old backfills cannot create a current burst."""
    if short >= 25 or hour >= 50:
        level = 3
    elif short >= 10 or hour >= 20:
        level = 2
    else:
        level = int(hour >= 5)
    if category in SILENT and hour:
        level = min(3, level + 1)
    activity = "burst" if short >= 10 else "recurring" if hour >= 5 else "sporadic" if hour else "quiet"
    return SEVERITY_ORDER[level], activity


def _views(store, where, args, now):
    # Recompute on reads too. Quiet periods need no job, writes or fake timeline events.
    rows = store.query(
        """SELECT i.*, t.tokens,
            (SELECT COUNT(*) FROM incident_runs r WHERE r.incident_id=i.id AND r.at>? AND r.at<=?) AS runs_5m,
            (SELECT COUNT(*) FROM incident_runs r WHERE r.incident_id=i.id AND r.at>? AND r.at<=?) AS runs_1h,
            (SELECT COUNT(*) FROM incident_events e WHERE e.incident_id=i.id AND e.kind='regressed') AS regressions
           FROM incidents i LEFT JOIN incident_templates t ON t.incident_id=i.id WHERE """ + where,
        (now - 5 * _MINUTE, now, now - 60 * _MINUTE, now, *args))
    for row in rows:
        raw = row.pop("tokens")
        row["template"] = drain.render(raw) if raw else normalize(row["root_cause"])
        row["severity"], row["activity"] = _activity(row["category"], row["runs_5m"], row["runs_1h"])
    return rows


def _refresh(store, iid: int, now: int, *, new_at: Optional[int] = None):
    """A new membership increments once. Corrections can remove either time boundary."""
    if new_at is None:
        stats = store.query("SELECT COUNT(*) n, MIN(at) first_seen, MAX(at) last_seen "
                            "FROM incident_runs WHERE incident_id=?", (iid,))[0]
        store.execute("UPDATE incidents SET run_count=?, first_seen=COALESCE(?, first_seen), "
                      "last_seen=COALESCE(?, last_seen) WHERE id=?",
                      (stats["n"], stats["first_seen"], stats["last_seen"], iid))
    else:
        store.execute("UPDATE incidents SET run_count=run_count+1, "
                      "first_seen=CASE WHEN run_count=0 OR first_seen>? THEN ? ELSE first_seen END, "
                      "last_seen=CASE WHEN run_count=0 OR last_seen<? THEN ? ELSE last_seen END WHERE id=?",
                      (new_at, new_at, new_at, new_at, iid))
    inc = _views(store, "i.id=?", (iid,), now)[0]
    store.execute("UPDATE incidents SET severity=? WHERE id=?", (inc["severity"], iid))
    return inc


def _event(store, incident_id: int, kind: str, detail: Any = None) -> None:
    store.execute("INSERT INTO incident_events(incident_id, at, kind, detail) VALUES (?,?,?,?)",
                  (incident_id, time.time_ns(), kind, json.dumps(detail, default=str) if detail is not None else None))


def reconcile(store, project: str, trace_id: str, report: Optional[Dict[str, Any]],
              spans: List[Dict[str, Any]], at_ns: int) -> Optional[Dict[str, Any]]:
    """Replace the trace's previous incident assignment inside the analysis transaction."""
    store.lock("incidents", project)
    rec = _record(store, project, report, spans, at_ns) if report else None
    keep = rec["incident"]["id"] if rec else None
    old = store.query(
        "SELECT i.id FROM incidents i JOIN incident_runs r ON i.id=r.incident_id "
        "WHERE r.trace_id=? AND i.project=?", (trace_id, project))
    for row in old:
        iid = row["id"]
        if iid == keep:
            continue
        store.execute("DELETE FROM incident_runs WHERE incident_id=? AND trace_id=?", (iid, trace_id))
        summary = _refresh(store, iid, time.time_ns())
        _event(store, iid, "run_detached", {"trace_id": trace_id})
        if not summary["run_count"]:
            store.execute("UPDATE incidents SET status='resolved', resolved_at=? "
                          "WHERE id=? AND status<>'resolved'", (time.time_ns(), iid))
    return rec


def record(store, project: str, report: Dict[str, Any], spans: List[Dict[str, Any]],
           at_ns: Optional[int] = None) -> Optional[Dict[str, Any]]:
    """Standalone equivalent for callers outside the ingest transaction."""
    with store.transaction([report["trace_id"]]) as tx:
        tx.lock("incidents", project)
        return _record(tx, project, report, spans, at_ns)


def _record(store, project, report, spans, at_ns):
    sig = _evidence(report, {s["span_id"]: s for s in spans})
    if not sig:
        return None
    now = time.time_ns()
    at = at_ns if at_ns is not None else now
    tid = report["trace_id"]
    message = drain.Message.build(project, sig)
    iid = message.match(store, project, sig)
    events: List[str] = []
    if iid is None:
        iid = store.execute(
            "INSERT INTO incidents(project, signature, agent, category, target, title, root_cause, suggested_fix, "
            "status, severity, run_count, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (project, message.seed, sig["agent"], sig["category"], sig["target"],
             f"{sig['agent']}: {sig['label']}" + (f" in {sig['target']}" if sig["target"] else ""),
             sig["title"], suggest_fix(sig["category"], sig["target"], report["root_cause"]),
             "open", "low", 0, at, at))
        message.remember(store, iid)
        _event(store, iid, "opened", {"trace_id": tid})
        events.append("incident.opened")
    linked = store.query("SELECT at FROM incident_runs WHERE incident_id=? AND trace_id=?", (iid, tid))
    if linked and linked[0]["at"] == at:
        return {"incident": _views(store, "i.id=?", (iid,), now)[0], "events": []}
    if not events and not linked:
        previous = store.query("SELECT status, resolved_at FROM incidents WHERE id=?", (iid,))[0]
        if previous["status"] == "resolved" and at > (previous["resolved_at"] or 0):
            store.execute("UPDATE incidents SET status='open', resolved_at=NULL WHERE id=?", (iid,))
            _event(store, iid, "regressed", {"trace_id": tid})
            events.append("incident.regressed")
    store.execute("INSERT INTO incident_runs(incident_id, trace_id, at) VALUES (?,?,?) "
                  "ON CONFLICT (incident_id, trace_id) DO UPDATE SET at=excluded.at", (iid, tid, at))
    inc = _refresh(store, iid, now, new_at=None if linked else at)
    # Compare against the same window without this arrival. The persisted level
    # may still reflect yesterday's burst when traffic starts again.
    if not linked and not events and inc["status"] != "resolved" and now - 60 * _MINUTE < at <= now:
        before, _ = _activity(inc["category"], inc["runs_5m"] - int(at > now - 5 * _MINUTE),
                              inc["runs_1h"] - 1)
        if SEVERITY_ORDER.index(inc["severity"]) > SEVERITY_ORDER.index(before):
            _event(store, iid, "escalated", {"from": before, "to": inc["severity"], "runs": inc["run_count"]})
            events.append("incident.escalated")
    return {"incident": inc, "events": events}


def set_status(store, incident_id: int, status: str, actor: str = "user") -> Dict[str, Any]:
    if status not in ("open", "acknowledged", "resolved"):
        raise ValueError("status must be open, acknowledged or resolved")
    with store.transaction() as tx:
        project = tx.query("SELECT project FROM incidents WHERE id=?", (incident_id,))[0]["project"]
        tx.lock("incidents", project)
        tx.execute("UPDATE incidents SET status=?, resolved_at=? WHERE id=?",
                   (status, time.time_ns() if status == "resolved" else None, incident_id))
        _event(tx, incident_id, status, {"by": actor})
        return get(tx, incident_id)


def list_incidents(store, project: Optional[str] = None, status: Optional[str] = None) -> List[Dict[str, Any]]:
    q, args = "1=1", []
    if project:
        q += " AND i.project=?"
        args.append(project)
    if status:
        q += " AND i.status=?"
        args.append(status)
    rows = _views(store, q, args, time.time_ns())
    return sorted(rows, key=lambda r: (-SEVERITY_ORDER.index(r["severity"]), -r["last_seen"], r["id"]))


def get(store, incident_id: int, with_timeline: bool = True) -> Optional[Dict[str, Any]]:
    rows = _views(store, "i.id=?", (incident_id,), time.time_ns())
    if not rows:
        return None
    inc = rows[0]
    if not with_timeline:
        return inc
    runs = store.query("SELECT trace_id, at FROM incident_runs WHERE incident_id=? ORDER BY at", (incident_id,))
    events = store.query("SELECT at, kind, detail FROM incident_events WHERE incident_id=? ORDER BY at, id",
                         (incident_id,))
    for e in events:
        e["detail"] = json.loads(e["detail"]) if e["detail"] else None
    per_hour = Counter((r["at"] // (3600 * 10 ** 9)) * 3600 for r in runs)
    inc["timeline"] = {
        "events": events,
        "runs_per_hour": [{"hour_unix": h, "runs": n} for h, n in sorted(per_hour.items())],
    }
    inc["affected_runs"] = [r["trace_id"] for r in runs[-50:]]
    return inc
