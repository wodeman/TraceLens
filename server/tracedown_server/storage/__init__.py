"""Storage behind one interface.

``SQLiteStore`` is the dev profile: one file, zero services. The production
profile (Postgres for runs/findings, ClickHouse for spans, S3 for blobs)
implements the same methods; DDL lives in ``deploy/sql/``.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, NamedTuple, Optional

TRACE_SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_revisions (
    trace_id          TEXT PRIMARY KEY,
    span_hash         TEXT NOT NULL,
    revision          BIGINT NOT NULL,
    analyzed_revision BIGINT NOT NULL DEFAULT 0
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    trace_id      TEXT PRIMARY KEY,
    project       TEXT NOT NULL,
    agent_name    TEXT,
    outcome       TEXT,
    error         TEXT,
    started_at    INTEGER,
    duration_ms   REAL,
    span_count    INTEGER,
    input_tokens  INTEGER,
    output_tokens INTEGER,
    models        TEXT,
    replay_of     TEXT,
    attributes    TEXT,
    profile       TEXT
);
CREATE INDEX IF NOT EXISTS runs_project_time ON runs(project, started_at DESC);
CREATE TABLE IF NOT EXISTS spans (
    project        TEXT NOT NULL,
    trace_id       TEXT NOT NULL,
    span_id        TEXT NOT NULL,
    parent_span_id TEXT,
    name           TEXT,
    kind           TEXT,
    start_time     INTEGER,
    end_time       INTEGER,
    status_code    TEXT,
    status_message TEXT,
    attributes     TEXT,
    input_digest   TEXT,
    output_digest  TEXT,
    PRIMARY KEY (trace_id, span_id)
);
CREATE TABLE IF NOT EXISTS payloads (
    project  TEXT NOT NULL,
    digest   TEXT NOT NULL,
    content  TEXT NOT NULL,
    PRIMARY KEY (project, digest)
);
-- A trace belongs to the project that sent its first span; others cannot write into it.
CREATE TABLE IF NOT EXISTS trace_owner (
    trace_id  TEXT PRIMARY KEY,
    project   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS findings (
    trace_id   TEXT PRIMARY KEY,
    report     TEXT NOT NULL,
    created_at INTEGER
);
""" + TRACE_SCHEMA


class TraceOwnershipError(ValueError):
    """Spans for a trace that another project already owns."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, default=str, sort_keys=True, separators=(",", ":"))


def span_hash(spans: List[Dict[str, Any]]) -> str:
    return hashlib.sha256(canonical_json(sorted(spans, key=lambda s: s["span_id"])).encode()).hexdigest()


class TraceSnapshot(NamedTuple):
    trace_id: str
    revision: int
    spans: List[Dict[str, Any]]
    run: Dict[str, Any]


class SpanWrites:
    """Shared ingest bookkeeping for relational and ClickHouse span storage."""

    def _normalize_span(self, s: Dict[str, Any]) -> Dict[str, Any]:
        status = s.get("status", {})
        return {
            "trace_id": s["trace_id"], "span_id": s["span_id"],
            "parent_span_id": s.get("parent_span_id") or None, "name": s["name"], "kind": s["kind"],
            "start_time": s["start_time"], "end_time": s.get("end_time"),
            "status": {"code": status.get("code", "UNSET"), "message": status.get("message", "")},
            "attributes": s.get("attributes", {}),
            "input_digest": s.get("input_digest") or None, "output_digest": s.get("output_digest") or None,
        }

    def put_spans(self, project: str, spans: Iterable[Dict[str, Any]]) -> int:
        spans = list(spans)
        self.ingest_spans(project, spans)
        return len(spans)

    def _has_untracked_spans(self, project: str, trace_id: str) -> bool:
        return False

    def ingest_spans(self, project: str, spans: List[Dict[str, Any]]
                     ) -> tuple[Dict[str, List[Dict[str, Any]]], List[TraceSnapshot]]:
        """Return changed spans and snapshots with analysis still due."""
        incoming = {}
        for span in spans:
            s = self._normalize_span(span)
            incoming.setdefault(s["trace_id"], {})[s["span_id"]] = s
        if not incoming:
            return {}, []

        # Ownership must survive even if an external span write succeeds and
        # the following metadata transaction rolls back.
        self.check_ownership(project, spans)
        pending = []
        with self.transaction(incoming):
            current = self.get_spans_batch(incoming)
            changed = {}
            for tid, batch in incoming.items():
                before = {s["span_id"]: canonical_json(s) for s in current.get(tid, [])}
                delta = [s for sid, s in batch.items() if canonical_json(s) != before.get(sid)]
                if delta:
                    changed[tid] = delta
            if changed:
                self._write_spans(project, [s for batch in changed.values() for s in batch])
                written = self.get_spans_batch(changed)
                current.update({tid: written.get(tid, []) for tid in changed})

            for tid in incoming:
                snapshot = current.get(tid, [])
                if not snapshot:
                    continue
                # The fingerprint also recovers an appended ClickHouse write if the
                # relational transaction failed before it could record that revision.
                state = self.trace_revision(tid)
                if state is None and tid not in changed and not self._has_untracked_spans(project, tid):
                    continue  # an unchanged trace from before revisions were introduced
                fingerprint = span_hash(snapshot)
                if state is None or state["span_hash"] != fingerprint:
                    revision = state["revision"] + 1 if state else 1
                    self.execute(
                        "INSERT INTO trace_revisions(trace_id, span_hash, revision) VALUES (?,?,?) "
                        "ON CONFLICT (trace_id) DO UPDATE SET span_hash=excluded.span_hash, revision=excluded.revision",
                        (tid, fingerprint, revision))
                    self._refresh_run(project, tid, snapshot)
                elif state["analyzed_revision"] == state["revision"]:
                    continue
                else:
                    revision = state["revision"]
                if any(not s["parent_span_id"] for s in snapshot):
                    pending.append(TraceSnapshot(tid, revision, snapshot, self.get_run(tid)))
        return changed, pending

    def trace_revision(self, trace_id: str) -> Optional[Dict[str, Any]]:
        rows = self.query("SELECT * FROM trace_revisions WHERE trace_id=?", (trace_id,))
        return rows[0] if rows else None

    def current_revision(self, trace_id: str, revision: int) -> Optional[Dict[str, Any]]:
        state = self.trace_revision(trace_id)
        return state if state and state["revision"] == revision else None


class SQLiteStore(SpanWrites):
    def __init__(self, path: str = ":memory:") -> None:
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._local = threading.local()
        with self._lock:
            self._db.executescript(SCHEMA)
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(runs)")}
            if "profile" not in cols:  # migrate v0.1 databases
                self._db.execute("ALTER TABLE runs ADD COLUMN profile TEXT")

    # ------------------------------------------------------------------ generic access for feature modules
    def ensure_schema(self, ddl: str) -> None:
        with self._lock:
            self._db.executescript(ddl)

    @contextmanager
    def transaction(self, trace_ids=()):
        # A write transaction coordinates independent connections to the same file.
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            self._local.in_transaction = True
            try:
                yield self
            finally:
                self._local.in_transaction = False

    def lock(self, *key: str) -> None:
        """SQLite already serializes writers for the duration of the transaction."""

    @contextmanager
    def _write(self):
        with self._lock:
            if getattr(self._local, "in_transaction", False):
                yield
            else:
                with self._db:
                    yield

    def execute(self, sql: str, args: Iterable[Any] = ()) -> Optional[int]:
        """Run one statement; for an INSERT, return the new row id (None if nothing was inserted)."""
        with self._write():
            cur = self._db.execute(sql, tuple(args))
            if cur.rowcount == 0 and sql.lstrip()[:6].upper() == "INSERT":
                return None  # ON CONFLICT DO NOTHING skipped it; lastrowid would be stale
            return cur.lastrowid

    def query(self, sql: str, args: Iterable[Any] = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, tuple(args)).fetchall()]

    # ------------------------------------------------------------------ writes
    def put_blobs(self, blobs: Dict[str, str], project: str = "default") -> int:
        """Payloads are stored per project, so one project's content (or its PII policy) never
        decides what another project reads under the same digest."""
        with self._write():
            self._db.executemany("INSERT OR IGNORE INTO payloads(project, digest, content) VALUES (?, ?, ?)",
                                 [(project, d, c) for d, c in blobs.items()])
        return len(blobs)

    def claim_traces(self, project: str, trace_ids: Iterable[str]) -> List[str]:
        """Record ownership of new traces; return the ids already owned by another project."""
        ids = sorted(set(trace_ids))
        with self._write():
            self._db.executemany("INSERT OR IGNORE INTO trace_owner VALUES (?, ?)", [(t, project) for t in ids])
            rows = self._db.execute("SELECT trace_id, project FROM trace_owner "
                                    "WHERE trace_id IN (SELECT value FROM json_each(?))",
                                    (json.dumps(ids),)).fetchall()
        return [r["trace_id"] for r in rows if r["project"] != project]

    def check_ownership(self, project: str, spans: List[Dict[str, Any]]) -> None:
        taken = self.claim_traces(project, (sp["trace_id"] for sp in spans))
        if taken:
            raise TraceOwnershipError(f"trace(s) {', '.join(t[:8] for t in taken)} belong to another project")

    def trace_project(self, trace_id: str) -> Optional[str]:
        rows = self.query("SELECT project FROM trace_owner WHERE trace_id=?", (trace_id,))
        return rows[0]["project"] if rows else None

    def _write_spans(self, project: str, spans: List[Dict[str, Any]]) -> None:
        rows = [(
            project, s["trace_id"], s["span_id"], s.get("parent_span_id"), s["name"], s["kind"],
            s["start_time"], s.get("end_time"), s.get("status", {}).get("code", "UNSET"),
            s.get("status", {}).get("message", ""), json.dumps(s.get("attributes", {}), default=str),
            s.get("input_digest"), s.get("output_digest"),
        ) for s in spans]
        with self._write():
            self._db.executemany("INSERT OR REPLACE INTO spans VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    def _refresh_run(self, project: str, trace_id: str, spans: List[Dict[str, Any]]) -> None:
        roots = [s for s in spans if not s["parent_span_id"]]
        if not roots:
            return  # root arrives last; run row is written then
        root = roots[0]
        a = root["attributes"]
        llm = [s for s in spans if s["kind"] == "llm"]
        tokens_in = sum(int(s["attributes"].get("gen_ai.usage.input_tokens") or 0) for s in llm)
        tokens_out = sum(int(s["attributes"].get("gen_ai.usage.output_tokens") or 0) for s in llm)
        models = sorted({s["attributes"].get("gen_ai.request.model") for s in llm} - {None})
        errors = [s for s in spans if s["status"]["code"] == "ERROR"]
        outcome = a.get("tdn.run.outcome") or ("failure" if errors else "success")
        first_err = root["status"]["message"] or (errors[0]["status"]["message"] if errors else None)
        duration = ((root["end_time"] or root["start_time"]) - root["start_time"]) / 1e6
        with self._write():
            self._db.execute(
                "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,"
                "(SELECT profile FROM runs WHERE trace_id=?))",
                (trace_id, project, a.get("gen_ai.agent.name", root["name"]), outcome, first_err,
                 root["start_time"], duration, len(spans), tokens_in, tokens_out, json.dumps(models),
                 a.get("tdn.replay.of"), json.dumps(a, default=str), trace_id))

    def set_profile(self, trace_id: str, profile: Dict[str, Any]) -> None:
        with self._write():
            self._db.execute("UPDATE runs SET profile=? WHERE trace_id=?", (json.dumps(profile, default=str), trace_id))

    def run_profiles(self, agent: Optional[str] = None, project: Optional[str] = None,
                     since_ns: Optional[int] = None) -> List[Dict[str, Any]]:
        q, args = "SELECT trace_id, project, agent_name, outcome, started_at, profile FROM runs " \
                  "WHERE profile IS NOT NULL AND replay_of IS NULL", []
        for col, val in (("agent_name", agent), ("project", project)):
            if val:
                q += f" AND {col}=?"
                args.append(val)
        if since_ns:
            q += " AND started_at>=?"
            args.append(since_ns)
        rows = self.query(q + " ORDER BY started_at", args)
        for r in rows:
            r["profile"] = json.loads(r["profile"])
        return rows

    def put_findings(self, trace_id: str, report: Dict[str, Any], created_at: int) -> None:
        with self._write():
            self._db.execute("INSERT OR REPLACE INTO findings VALUES (?,?,?)",
                             (trace_id, json.dumps(report, default=str), created_at))

    # ------------------------------------------------------------------ reads
    @staticmethod
    def _span_row(r: sqlite3.Row) -> Dict[str, Any]:
        return {
            "trace_id": r["trace_id"], "span_id": r["span_id"], "parent_span_id": r["parent_span_id"],
            "name": r["name"], "kind": r["kind"], "start_time": r["start_time"], "end_time": r["end_time"],
            "status": {"code": r["status_code"], "message": r["status_message"]},
            "attributes": json.loads(r["attributes"] or "{}"),
            "input_digest": r["input_digest"], "output_digest": r["output_digest"],
        }

    @staticmethod
    def _run_row(r: sqlite3.Row) -> Dict[str, Any]:
        d = dict(r)
        d["models"] = json.loads(d["models"] or "[]")
        d["attributes"] = json.loads(d["attributes"] or "{}")
        d["profile"] = json.loads(d["profile"]) if d.get("profile") else None
        return d

    def get_spans(self, trace_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM spans WHERE trace_id=? ORDER BY start_time, span_id", (trace_id,)).fetchall()
        return [self._span_row(r) for r in rows]

    def get_spans_batch(self, trace_ids: Iterable[str]) -> Dict[str, List[Dict[str, Any]]]:
        ids = list(set(trace_ids))
        if not ids:
            return {}
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM spans WHERE trace_id IN (SELECT value FROM json_each(?)) "
                "ORDER BY trace_id, start_time, span_id", (json.dumps(ids),)).fetchall()
        spans: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            spans.setdefault(r["trace_id"], []).append(self._span_row(r))
        return spans

    def get_run(self, trace_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._db.execute("SELECT * FROM runs WHERE trace_id=?", (trace_id,)).fetchone()
        return self._run_row(r) if r else None

    def list_runs(self, project: Optional[str] = None, agent: Optional[str] = None,
                  outcome: Optional[str] = None, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
        q, args = "SELECT * FROM runs WHERE 1=1", []
        for col, val in (("project", project), ("agent_name", agent), ("outcome", outcome)):
            if val:
                q += f" AND {col}=?"
                args.append(val)
        q += " ORDER BY started_at DESC LIMIT ? OFFSET ?"
        args += [limit, offset]
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        return [self._run_row(r) for r in rows]

    def get_blobs(self, digests: Iterable[str], project: str = "default") -> Dict[str, str]:
        digests = [d for d in set(digests) if d]
        if not digests:
            return {}
        with self._lock:
            rows = self._db.execute(
                f"SELECT digest, content FROM payloads WHERE project=? AND digest IN ({','.join('?' * len(digests))})",
                [project] + digests).fetchall()
        return {r["digest"]: r["content"] for r in rows}

    def get_findings(self, trace_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            r = self._db.execute("SELECT report FROM findings WHERE trace_id=?", (trace_id,)).fetchone()
        return json.loads(r["report"]) if r else None

    def get_findings_batch(self, trace_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        ids = list(set(trace_ids))
        if not ids:
            return {}
        with self._lock:
            rows = self._db.execute(
                "SELECT trace_id, report FROM findings WHERE trace_id IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),)).fetchall()
        return {r["trace_id"]: json.loads(r["report"]) for r in rows}

    def tool_stats(self, project: Optional[str] = None, since_ns: Optional[int] = None) -> List[Dict[str, Any]]:
        """Per tool: calls, errors, error rate, latency p50/p95 (ms)."""
        q = ("SELECT json_extract(attributes, '$.\"gen_ai.tool.name\"') AS tool, status_code, "
             "(COALESCE(end_time, start_time) - start_time) / 1e6 AS ms FROM spans WHERE kind='tool'")
        args: list = []
        if project:
            q += " AND project=?"
            args.append(project)
        if since_ns:
            q += " AND start_time>=?"
            args.append(since_ns)
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for r in self.query(q, args):
            groups.setdefault(r["tool"] or "unknown", []).append(r)
        return [_tool_row(tool, [r["ms"] for r in rows], sum(r["status_code"] == "ERROR" for r in rows))
                for tool, rows in sorted(groups.items(), key=lambda kv: -len(kv[1]))]

    def stats(self, project: Optional[str] = None) -> Dict[str, Any]:
        q = ("SELECT agent_name, COUNT(*) n, SUM(CASE WHEN outcome='failure' THEN 1 ELSE 0 END) failures, AVG(duration_ms) avg_ms, "
             "SUM(input_tokens) tin, SUM(output_tokens) tout FROM runs")
        args: list = []
        if project:
            q += " WHERE project=?"
            args.append(project)
        q += " GROUP BY agent_name ORDER BY n DESC"
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        return {"agents": [{
            "agent": r["agent_name"], "runs": r["n"], "failures": r["failures"],
            "success_rate": round(1 - (r["failures"] or 0) / r["n"], 4) if r["n"] else None,
            "avg_duration_ms": round(r["avg_ms"] or 0, 1),
            "input_tokens": r["tin"] or 0, "output_tokens": r["tout"] or 0,
        } for r in rows]}


def _tool_row(tool: str, latencies: List[float], errors: int) -> Dict[str, Any]:
    xs = sorted(latencies)

    def pct(q):
        if not xs:
            return None
        k = (len(xs) - 1) * q
        lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
        return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 3)

    return {"tool": tool, "calls": len(xs), "errors": errors,
            "error_rate": round(errors / len(xs), 4) if xs else None,
            "latency_ms": {"p50": pct(0.5), "p95": pct(0.95)}}
