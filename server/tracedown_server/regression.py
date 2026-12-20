"""Trace-backed regression cases and immutable release evaluations.

An incident is already a durable, deduplicated memory of a failure. Read that
projection instead of copying its payload or adding another write to ingest.
Only the trusted test runner knows the business assertion. The server verifies
its trace evidence and computes the gate, never accepting a client verdict.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from typing import Annotated, Optional

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .storage import canonical_json, span_hash

SCHEMA = """
CREATE TABLE IF NOT EXISTS regression_releases (
    project TEXT NOT NULL, agent TEXT NOT NULL, release_id TEXT NOT NULL,
    created_at INTEGER NOT NULL, request_hash TEXT NOT NULL, summary TEXT NOT NULL, report TEXT NOT NULL,
    PRIMARY KEY (project, agent, release_id)
);
CREATE INDEX IF NOT EXISTS regression_history ON regression_releases(project, agent, created_at);
CREATE TABLE IF NOT EXISTS regression_memory (
    project TEXT NOT NULL, agent TEXT NOT NULL, incident_id INTEGER NOT NULL,
    trace_id TEXT NOT NULL, revision INTEGER NOT NULL, evaluations INTEGER NOT NULL,
    last_release TEXT NOT NULL, last_verdict TEXT NOT NULL, last_good_version TEXT,
    PRIMARY KEY (project, agent, incident_id)
);
"""

MAX_CASES = 100
Name = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r"^\S(?:[^\r\n\x00]*\S)?$")]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.:@+-]*$")]


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class RegressionCase(Contract):
    incident_id: int
    category: str
    trace_id: str
    revision: Optional[int]
    ready: bool
    occurrences: int
    evaluations: int
    last_release: Optional[str]
    last_verdict: Optional[str]
    last_good_version: Optional[str]


class RegressionSuite(Contract):
    project: str
    agent: str
    suite_id: str
    cases: list[RegressionCase]


class TrialReport(Contract):
    trace_id: Optional[str]
    assertion: Optional[bool]
    passed: Optional[bool]
    reason: str
    category: Optional[str] = None
    revision: Optional[int] = None
    span_hash: Optional[str] = None


class CaseReport(RegressionCase):
    fixture: str
    verdict: str
    baseline: list[TrialReport]
    candidate: list[TrialReport]
    span_hash: Optional[str] = None


class ReleaseSummary(Contract):
    project: str
    agent: str
    release_id: str
    suite_id: str
    baseline_version: str
    candidate_version: str
    tries: int
    created_at: int
    actor: str
    counts: dict[str, int]
    passed: bool


class ReleaseReport(ReleaseSummary):
    cases: list[CaseReport]


class ReleaseHistory(Contract):
    releases: list[ReleaseSummary]


class Trial(Contract):
    trace_id: Optional[Identifier]
    passed: Optional[bool]
    error: Optional[Identifier] = None


class Case(Contract):
    trace_id: Identifier
    fixture: Identifier
    baseline: list[Trial] = Field(min_length=1, max_length=10)
    candidate: list[Trial] = Field(min_length=1, max_length=10)


class Evaluation(Contract):
    project: Name
    agent: Name
    release_id: Identifier
    suite_id: Identifier
    baseline_version: Identifier
    candidate_version: Identifier
    tries: int = Field(default=3, ge=1, le=10)
    cases: list[Case] = Field(min_length=1, max_length=MAX_CASES)

    @model_validator(mode="after")
    def check_pairs(self):
        if self.baseline_version == self.candidate_version:
            raise ValueError("baseline and candidate must have different version identifiers")
        ids = set()
        for case in self.cases:
            if len(case.baseline) != self.tries or len(case.candidate) != self.tries:
                raise ValueError("every case needs the configured number of paired trials")
            for tid in [case.trace_id, *(t.trace_id for t in case.baseline + case.candidate)]:
                if tid is not None:
                    if tid in ids:
                        raise ValueError("a trace cannot be reused within an evaluation")
                    ids.add(tid)
        return self


class Conflict(ValueError):
    """The client's snapshot or evaluation identity is no longer usable."""


def _hash(value):
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def suite(store, project: str, agent: str) -> dict:
    # The offending span can belong to a sub-agent. Re-run the owning root.
    # Keep resolved incidents as long as their evidence still exists. A late
    # correction that detaches the last trace removes the case automatically.
    rows = store.query("""
        WITH samples AS (
            SELECT i.id AS incident_id, i.category, r.trace_id, v.revision, v.analyzed_revision,
                   COUNT(*) OVER (PARTITION BY i.id) AS occurrences,
                   ROW_NUMBER() OVER (PARTITION BY i.id ORDER BY r.at, r.trace_id) AS pos
              FROM incidents i JOIN incident_runs r ON r.incident_id=i.id
              JOIN runs a ON a.trace_id=r.trace_id AND a.project=i.project
              LEFT JOIN trace_revisions v ON v.trace_id=r.trace_id
             WHERE i.project=? AND a.agent_name=? AND a.replay_of IS NULL
        )
        SELECT s.incident_id, s.category, s.trace_id, s.revision, s.analyzed_revision,
               s.occurrences, COALESCE(m.evaluations, 0) AS evaluations,
               m.last_release, m.last_verdict, m.last_good_version
          FROM samples s LEFT JOIN regression_memory m
            ON m.project=? AND m.agent=? AND m.incident_id=s.incident_id
           AND m.trace_id=s.trace_id AND m.revision=s.revision
         WHERE s.pos=1 ORDER BY s.incident_id LIMIT ?
    """, (project, agent, project, agent, MAX_CASES + 1))
    if len(rows) > MAX_CASES:
        raise Conflict(f"suite exceeds {MAX_CASES} cases; refusing partial coverage")
    for row in rows:
        row["ready"] = row.pop("analyzed_revision") == row["revision"] and row["revision"] is not None
    # Feedback changes scheduling, never the identity of the cases to cover.
    fingerprint = _hash([project, agent, [(r["incident_id"], r["trace_id"], r["revision"]) for r in rows]])
    priority = {"regressed": 0, "unstable": 1, "failing": 2, "unverified": 3, None: 4}
    rows.sort(key=lambda r: (priority.get(r["last_verdict"], 5), -r["occurrences"], r["incident_id"]))
    return {"project": project, "agent": agent, "suite_id": fingerprint, "cases": rows}


def _evidence(store, project, agent, ids):
    # Do not load another project's spans even if given their IDs. Avoid
    # per-trial database and ClickHouse requests, including on cold routes.
    metadata = {}
    for offset in range(0, len(ids), 400):
        batch = ids[offset:offset + 400]
        rows = store.query(
            "SELECT r.trace_id, v.revision, v.span_hash FROM runs r "
            "JOIN trace_revisions v ON v.trace_id=r.trace_id AND v.analyzed_revision=v.revision "
            "WHERE r.project=? AND r.agent_name=? AND r.trace_id IN (" + ",".join("?" * len(batch)) + ")",
            [project, agent, *batch])
        metadata.update({r["trace_id"]: r for r in rows})
    snapshots = store.get_spans_batch(metadata)
    findings = store.get_findings_batch(metadata)
    valid = {}
    for tid, spans in snapshots.items():
        roots = [s for s in spans if not s["parent_span_id"]]
        meta = metadata[tid]
        if (len(roots) != 1 or not roots[0]["end_time"] or span_hash(spans) != meta["span_hash"]
                or not findings.get(tid)):
            continue
        valid[tid] = (meta, roots[0], spans, findings[tid])
    return valid


def _trial(trial, evidence, source, version, fixture, req):
    # Only store trace references, digests and reason codes in release reports.
    result = {"trace_id": trial.trace_id, "assertion": trial.passed, "passed": None}
    if trial.trace_id not in evidence or source is None:
        return dict(result, reason=trial.error or "missing_evidence")
    meta, root, spans, diagnosis = evidence[trial.trace_id]
    attrs = root["attributes"]
    original = source[1]
    if (attrs.get("tdn.replay.of") != original["trace_id"] or attrs.get("tdn.replay.mode") != "full"
            or attrs.get("tdn.regression.release_id") != req.release_id
            or attrs.get("tdn.regression.suite_id") != req.suite_id
            or attrs.get("tdn.regression.version") != version or attrs.get("tdn.regression.fixture") != fixture
            or not original["input_digest"] or root["input_digest"] != original["input_digest"]):
        return dict(result, reason="mismatched_evidence")
    result.update(revision=meta["revision"], span_hash=meta["span_hash"])
    if any(s["kind"] == "tool" and s["attributes"].get("tdn.replay.source") != "stub" for s in spans):
        return dict(result, reason="unverified_tool")
    if trial.error == "run_error" and root["status"]["code"] == "ERROR":
        return dict(result, passed=False, reason="run_failed")
    if trial.error or trial.passed is None:
        return dict(result, reason=trial.error or "missing_assertion")
    if not trial.passed:
        return dict(result, passed=False, reason="assertion_failed")
    if root["status"]["code"] == "ERROR" or attrs.get("tdn.run.outcome") != "success":
        return dict(result, passed=False, reason="run_failed")
    if not root["output_digest"]:
        return dict(result, reason="missing_output")
    # A green business assertion must not mask a newly detected failure.
    problem = next((f for f in diagnosis["findings"] if f.get("confidence", 0) >= 0.7), None)
    if problem:
        return dict(result, passed=False, reason="diagnostic_failure", category=problem["category"])
    return dict(result, passed=True, reason="passed")


def _verdict(before, after):
    a, b = ({t["passed"] for t in side} for side in (before, after))
    if None in a or None in b:
        return "unverified"
    if len(a) != 1 or len(b) != 1:
        return "unstable"
    if True in b:
        return "passed" if True in a else "fixed"
    return "regressed" if True in a else "failing"


def _remember(store, req, item):
    store.execute("""
        INSERT INTO regression_memory
        (project, agent, incident_id, trace_id, revision, evaluations, last_release, last_verdict, last_good_version)
        VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (project,agent,incident_id) DO UPDATE SET
        trace_id=excluded.trace_id, revision=excluded.revision, evaluations=excluded.evaluations,
        last_release=excluded.last_release, last_verdict=excluded.last_verdict,
        last_good_version=excluded.last_good_version
    """, (req.project, req.agent, item["incident_id"], item["trace_id"], item["revision"], item["evaluations"] + 1,
          req.release_id, item["verdict"], req.candidate_version if item["verdict"] in ("fixed", "passed")
          else item["last_good_version"]))


def evaluate(store, req: Evaluation, actor: str) -> dict:
    """Atomically record one evaluation. No LLM or agent code runs here."""
    ids = [c.trace_id for c in req.cases]
    ids.extend(t.trace_id for c in req.cases for t in c.baseline + c.candidate if t.trace_id)
    key = (req.project, req.agent, req.release_id)
    fingerprint = _hash(req.model_dump())
    with store.transaction(ids) as tx:
        tx.lock("regression", req.project, req.agent)
        previous = tx.query("SELECT request_hash, report FROM regression_releases "
                            "WHERE project=? AND agent=? AND release_id=?", key)
        if previous:
            if previous[0]["request_hash"] != fingerprint:
                raise Conflict("release_id already used with different evidence")
            return json.loads(previous[0]["report"])
        evidence = _evidence(tx, req.project, req.agent, ids)
        tx.lock("incidents", req.project)
        current = suite(tx, req.project, req.agent)
        submitted = {c.trace_id: c for c in req.cases}
        if (req.suite_id != current["suite_id"]
                or set(submitted) != {r["trace_id"] for r in current["cases"]}):
            raise Conflict("suite changed or coverage incomplete; fetch the suite and rerun")
        results = []
        for row in current["cases"]:
            case = submitted[row["trace_id"]]
            source = evidence.get(case.trace_id)
            if source and source[1]["attributes"].get("tdn.replay.of"):
                source = None
            sides = {}
            for side in ("baseline", "candidate"):
                sides[side] = [_trial(t, evidence, source, getattr(req, side + "_version"), case.fixture, req)
                               for t in getattr(case, side)]
            verdict = _verdict(sides["baseline"], sides["candidate"])
            item = {**row, "fixture": case.fixture, "verdict": verdict, **sides}
            if source:
                item["span_hash"] = source[0]["span_hash"]
            results.append(item)
            if row["ready"]:
                _remember(tx, req, item)
        summary = {**req.model_dump(exclude={"cases"}), "created_at": time.time_ns(), "actor": actor,
                   "counts": dict(Counter(r["verdict"] for r in results)),
                   "passed": bool(results) and all(r["verdict"] in ("fixed", "passed") for r in results)}
        report = ReleaseReport(**summary, cases=results).model_dump(exclude_unset=True)
        tx.execute("INSERT INTO regression_releases(project,agent,release_id,created_at,request_hash,summary,report) "
                   "VALUES (?,?,?,?,?,?,?)", (*key, report["created_at"], fingerprint,
                                              canonical_json(summary), canonical_json(report)))
        return report
