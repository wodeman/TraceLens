"""Root-cause pipeline: detect -> link -> walk back -> rank -> render.

The engine looks for the *earliest step whose bad output flowed into the
failure*. A tool that rejects "Friday" as a date is the symptom; the LLM step
that produced "Friday" is the cause.
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict, deque
from typing import Any, Dict, List, NamedTuple, Optional, Set

from .detectors import DETECTORS, Finding, RunView
from .judge import MAX_TRANSCRIPT_STEPS, default_judge

FINAL = "__final_answer__"
_TRIVIAL = {"true", "false", "null", "none", "text", "user", "assistant", "system"}
_LOG = logging.getLogger(__name__)


def _leaves(value: Any, out: Optional[List[str]] = None, structured: bool = False,
            fields: Optional[Set[str]] = None) -> List[str]:
    out = [] if out is None else out
    if isinstance(value, str):
        v = value.strip()
        if v.startswith(("{", "[")):  # model output that is itself JSON: look inside it too
            try:
                _leaves(json.loads(v), out, structured=True, fields=fields)
            except ValueError:
                pass
        # Short values ("Q3", "EU") only count when they are a whole structured field.
        if (len(v) >= 3 or (structured and len(v) >= 2)) and v.lower() not in _TRIVIAL:
            out.append(v)
            if structured and fields is not None:
                fields.add(v)
    elif isinstance(value, dict):
        for k, v in value.items():
            if k not in ("usage", "finish_reason", "id", "score", "version", "stale"):
                _leaves(v, out, structured=True, fields=fields)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _leaves(v, out, structured=True, fields=fields)
    elif isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) >= 100:
        out.append(str(value))
        if structured and fields is not None:
            fields.add(str(value))
    return out


def build_dataflow(run: RunView) -> Dict[str, Set[str]]:
    """Return ``upstream[span_id] = {span ids whose output appears in this span's input}``.

    The root's final answer is the pseudo-node FINAL.
    """
    return defaultdict(set, {sid: set(edges) for sid, edges in _dataflow_evidence(run).items()})


class _FlowEvidence(NamedTuple):
    source: str
    values: List[str]


_Flow = Dict[str, Dict[str, _FlowEvidence]]
_TEXT = "text substring"


def _dataflow_evidence(run: RunView) -> _Flow:
    upstream: _Flow = defaultdict(dict)
    producers = [s for s in run.spans if s["kind"] in ("llm", "tool", "retrieval", "memory") and s.get("output_digest")]
    consumers = [(s["span_id"], run.step(s), s["input_digest"], run.input(s))
                 for s in run.spans if s.get("input_digest") and s["parent_span_id"]]
    final_text = run.output(run.root)
    if final_text is not None:
        consumers.append((FINAL, 10 ** 9, run.root.get("output_digest"), final_text))
    prepared = []
    for cid, cstep, digest, value in consumers:
        fields: Set[str] = set()
        _leaves(value, fields=fields)
        prepared.append((cid, cstep, digest, fields, json.dumps(value, default=str)))
    for p in producers:
        leaves = list(dict.fromkeys(_leaves(run.output(p))))
        if not leaves:
            continue
        encoded = [(leaf, json.dumps(leaf)) for leaf in leaves]
        pid, pstep = p["span_id"], run.step(p)
        for cid, cstep, digest, fields, ctext in prepared:
            if cstep <= pstep or cid == pid:
                continue
            if digest == p["output_digest"]:
                upstream[cid][pid] = _FlowEvidence("matching payload digest", leaves)
                continue
            exact = [leaf for leaf in leaves if leaf in fields]
            if exact:
                upstream[cid][pid] = _FlowEvidence("structured value match", exact)
                continue
            partial = [leaf for leaf, quoted in encoded if (quoted if len(leaf) < 4 else quoted[1:-1]) in ctext]
            if partial:
                upstream[cid][pid] = _FlowEvidence(_TEXT, partial)
    return upstream


def _ancestors(starts: List[str], upstream: _Flow, *, explicit_only: bool = False) -> List[str]:
    seen, order, q = set(), [], deque(starts)
    while q:
        cur = q.popleft()
        for up, evidence in upstream.get(cur, {}).items():
            if up not in seen and (not explicit_only or evidence.source != _TEXT):
                seen.add(up)
                order.append(up)
                q.append(up)
    return order


_NO_JUDGE = object()


def analyze(spans: List[Dict[str, Any]], blobs: Dict[str, str], judge: Any = _NO_JUDGE) -> Dict[str, Any]:
    """``judge``: a ``callable(prompt) -> str``; default from ``TDN_JUDGE``; ``None`` disables it."""
    if not spans:
        raise ValueError("run has no spans")
    run = RunView(spans, blobs)
    findings: List[Finding] = []
    for det in DETECTORS:
        findings.extend(det(run))
    for i, f in enumerate(findings):
        f.id = f"f{i + 1}"

    upstream = _dataflow_evidence(run)
    root_causes: Dict[str, float] = {}
    by_span: Dict[str, List[Finding]] = defaultdict(list)
    for f in findings:
        by_span[f.span_id].append(f)

    for sym in [f for f in findings if f.symptom]:
        start = FINAL if sym.span_id == run.root["span_id"] else sym.span_id
        anc = _ancestors([start], upstream)
        explicit = set(_ancestors([start], upstream, explicit_only=True))
        same = [g for g in by_span.get(sym.span_id, []) if not g.symptom and g.category == "wrong_tool"]
        flagged = same or [g for sid in anc for g in by_span.get(sid, []) if not g.symptom]
        if flagged:
            rc = min(flagged, key=lambda g: (g.span_id not in explicit, g.step, -g.confidence))
            sym.caused_by = rc.id
            target = "the final answer" if start == FINAL else f"step {sym.step}"
            weak = not same and rc.span_id not in explicit
            if not same:
                source = "inferred data flow (text substring)" if weak else "structured data flow"
                rc.evidence.append(f"{source} links its output to {target}, where the failure surfaced")
            root_causes[rc.id] = max(root_causes.get(rc.id, 1.0), 1.15 if weak else 1.2)
            continue
        # No flagged ancestor: blame the nearest upstream LLM step whose value the failing step used.
        llm_up = [run.by_id[s] for s in anc if s in run.by_id and run.by_id[s]["kind"] == "llm"]
        if llm_up and sym.category in ("invalid_tool_args", "tool_failure"):
            src = max(llm_up, key=lambda s: (s["span_id"] in explicit, run.step(s)))
            sym_span = run.by_id[sym.span_id]
            weak = src["span_id"] not in explicit
            edge = upstream.get(start, {}).get(src["span_id"])
            if edge and not weak and edge.source == _TEXT:
                edge = None  # the stronger path reaches the failing step through an intermediate span
            used = edge.values if edge else []
            offending = next((u for u in used if u in sym_span["status"]["message"]), used[0] if used else None)
            strong = offending is not None and offending in sym_span["status"]["message"]
            if sym.category == "tool_failure" and not strong:
                # Valid arguments and an error that does not mention them: the tool or the service
                # behind it failed (a 500, a timeout). The model is not to blame.
                root_causes[sym.id] = 1.2
                continue
            agent = src["attributes"].get("tdn.agent.name", "agent")
            tool = sym_span["attributes"].get("gen_ai.tool.name", sym_span["name"])
            source = edge.source if edge else _TEXT if weak else "structured match"
            value = f"output {offending!r}" if offending is not None else "output"
            confidence = 0.88 if strong else 0.7
            derived = Finding(
                category="bad_llm_output",
                title=f"{agent} produced {offending!r} at step {run.step(src)}, which {tool}() could not use"
                if offending is not None else f"{agent}'s output at step {run.step(src)} flowed into {tool}()",
                span_id=src["span_id"], step=run.step(src), confidence=confidence - 0.05 if weak else confidence,
                detector="dataflow_walkback",
                evidence=[f"step {run.step(src)} {value} links to step {sym.step} via {source}",
                          f"step {sym.step} error names the same value" if strong else
                          "value reached the failing step through data flow"],
            )
            derived.id = f"f{len(findings) + 1}"
            findings.append(derived)
            sym.caused_by = derived.id
            root_causes[derived.id] = 1.15 if weak else 1.2

    # A content producer (retrieval, memory read) whose output no later step used cannot have
    # caused the failure, however bad it looks: rank it below connected findings.
    consumed = {up for ups in upstream.values() for up in ups}
    unused = {f.id for f in findings if not f.symptom and f.id not in root_causes
              and run.by_id.get(f.span_id, {}).get("kind") in ("retrieval", "memory")
              and f.span_id not in consumed and f.category != "memory_corruption"
              and run.by_id[f.span_id]["attributes"].get("tdn.retrieval.count", 1) != 0}  # empty = the problem
    for f in findings:
        if f.id in unused:
            f.evidence.append("its output was not used by any later step")

    # When a failed run changed state, what it changed is a likelier cause than how it worded
    # the final reply: text-only findings rank below action findings.
    from .detectors import has_side_effects
    declared = {t.get("name"): t for t in (run.root["attributes"].get("tdn.tools.available") or [])
                if isinstance(t, dict)}
    acted = any(s["kind"] == "tool" and s["status"]["code"] != "ERROR" and has_side_effects(s, declared)
                for s in run.spans)

    def base(f: Finding) -> float:
        s = f.confidence * root_causes.get(f.id, 1.0)
        if f.id in unused:
            s *= 0.6
        if f.symptom and f.caused_by:
            s *= 0.8  # the symptom ranks below what caused it
        return min(s, 0.99)

    # Best finding on a tool call: in a run that changed state, the reply's wording ranks below it.
    action_best = max((base(f) for f in findings if f.category != "hallucination"
                       and run.by_id.get(f.span_id, {}).get("kind") == "tool"), default=None)

    def score(f: Finding) -> float:
        s = base(f)
        if acted and f.category == "hallucination":
            s *= 0.7
            if action_best is not None and f.detector != "llm_judge":  # the judge's own reading stands
                s = min(s, max(action_best - 0.01, 0.0))
        return s

    ranked = sorted(findings, key=lambda f: (-score(f), f.step))
    fn = default_judge() if judge is _NO_JUDGE else judge
    upstream_steps = []
    if fn is not None and len(run.spans) > MAX_TRANSCRIPT_STEPS:
        starts = [s["span_id"] for s in reversed(run.spans)
                  if s is not run.root and s["status"]["code"] == "ERROR"]
        starts.extend(f.span_id for f in ranked[:5] if f.span_id != run.root["span_id"])
        starts.append(FINAL)
        explicit = _ancestors(starts, upstream, explicit_only=True)
        upstream_steps = [run.step(run.by_id[sid]) for sid in dict.fromkeys(explicit + _ancestors(starts, upstream))]
    judged = _ask_judge(run, ranked, score, fn, len(findings), upstream_steps)
    if judged is not None:
        findings.append(judged)
        root_causes[judged.id] = 1.2
        ranked = sorted(findings, key=lambda f: (-score(f), f.step))
    out = [dict(f.as_dict(), score=round(score(f), 3), root_cause=f.id in root_causes) for f in ranked]
    report = {
        "trace_id": run.root["trace_id"],
        "agent": run.root["attributes"].get("gen_ai.agent.name", run.root["name"]),
        "outcome": run.root["attributes"].get("tdn.run.outcome",
                                              "failure" if run.root["status"]["code"] == "ERROR" else "success"),
        "findings": out,
        "root_cause": out[0] if out else None,
        "dataflow": {k: sorted(v) for k, v in upstream.items()},
    }
    from .fault import attribute_fault, judge_fault
    report["fault"] = attribute_fault(run, out)
    if report["fault"] is not None and fn is not None and report["fault"]["confidence"] < 0.8:
        focus_steps = [f.step for f in ranked[:5]]
        if report["fault"]["step"] is not None:
            focus_steps.insert(0, report["fault"]["step"])
        judged_fault = judge_fault(run, fn, focus_steps=focus_steps, upstream_steps=upstream_steps)
        if judged_fault is not None:
            judged_fault["rules"] = {k: report["fault"][k] for k in ("verdict", "reason")}
            report["fault"] = judged_fault
    report["stack_trace"] = render_stack_trace(report, run)
    return report


def render_stack_trace(report: Dict[str, Any], run: RunView) -> str:
    """Fixed, pasteable text format (Slack, GitHub issues, terminals)."""
    from datetime import datetime, timezone
    top = report["root_cause"]
    started = datetime.fromtimestamp(run.root["start_time"] / 1e9, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    head = f"  run      {report['trace_id'][:8]}…  {report['agent']}  {started}"
    if top is None:
        return f"No failure detected ({report['outcome']}).\n{head}"
    symptom = next((f for f in report["findings"] if f["symptom"] and f["caused_by"] == top["id"]), None)
    lead = symptom or top

    def frame(f, verb):
        s = run.by_id.get(f["span_id"], run.root)
        agent = s["attributes"].get("tdn.agent.name") or s["attributes"].get("gen_ai.agent.name", "run")
        line = f"  {verb:<10}step {f['step']}  {agent} → {s['name']}"
        detail = s["status"]["message"] if s["status"]["code"] == "ERROR" and verb == "at" else f["title"]
        return f"{line}\n              {detail}"

    lines = [f"AgentFailureException: {lead['label']}", head, frame(lead, "at")]
    if symptom is not None:
        lines.append(frame(top, "caused by"))
    fault = report.get("fault")
    if fault and fault["verdict"] in ("user", "unfinished"):
        who = {"user": "the user, not the agent", "unfinished": "nobody yet: the run was unfinished"}[fault["verdict"]]
        lines.append(f"  fault:      {who}: {fault['reason']}")
    # No number here: scores rank the suspects; they are not the chance of being right.
    lines.append(f"  root cause: {top['label']} (top suspect; check the evidence)")
    for ev in top["evidence"][:3]:
        lines.append(f"  evidence:   {ev}")
    others = [f for f in report["findings"] if f["id"] not in (top["id"], lead["id"])]
    if others:
        lines.append("  also:       " + "; ".join(f"{f['label']} (step {f['step']})" for f in others[:3]))
    lines.append(f"  next:       replay from step {top['step']} with your fix: "
                 f"tdn.replay(bundle, mode=\"from-step\", from_step={top['step']})")
    return "\n".join(lines)


def _ask_judge(run: RunView, ranked: List[Finding], score, fn, n: int, upstream_steps) -> Optional[Finding]:
    from . import judge as J
    failed = run.root["status"]["code"] == "ERROR" or run.root["attributes"].get("tdn.run.outcome") == "failure"
    if fn is None or not failed or (ranked and score(ranked[0]) >= J.WEAK):
        return None
    cands = [f.as_dict() for f in ranked[:5]]
    try:
        verdict = J.parse(fn(J.build_prompt(run, cands, upstream_steps=upstream_steps)))
    except J.JudgeCircuitOpen:
        return None  # the circuit logs the transition once
    except Exception as exc:  # noqa: BLE001 - the judge is optional; rules still answer
        _LOG.warning("LLM judge unavailable for trace %s (%s)", run.root["trace_id"], type(exc).__name__)
        return None
    if verdict is None:
        _LOG.warning("Invalid LLM judge response for trace %s", run.root["trace_id"])
        return None
    span = next((s for s in run.spans if run.step(s) == verdict["step"]), None)
    if span is None:
        _LOG.warning("LLM judge selected an unknown step for trace %s", run.root["trace_id"])
        return None
    # The judge often names the reply where a bad plan was first proposed. If that plan was
    # then carried out, the action that made it real ranks first (it is what changed the
    # world) and the judge's reasoning travels with it: "decided at step 15, done at step 17".
    origin = None
    if span["kind"] == "llm" and verdict["category"] in _ACTION_CATEGORIES:
        from .detectors import has_side_effects
        declared = {t.get("name"): t for t in (run.root["attributes"].get("tdn.tools.available") or [])
                    if isinstance(t, dict)}
        later = [s for s in run.spans if s["kind"] == "tool" and run.step(s) > verdict["step"]
                 and has_side_effects(s, declared)]
        if later:
            origin, span = verdict["step"], min(later, key=run.step)
            verdict = dict(verdict, step=run.step(span))
    f = Finding("judged" if verdict["category"] == "other" else verdict["category"],
                verdict.get("explanation", "")[:300] or "LLM judge verdict", span["span_id"], verdict["step"],
                min(0.9, 0.6 + 0.3 * verdict["confidence"]), "llm_judge",
                [f"LLM judge: {verdict.get('explanation', '')[:300]}",
                 f"judge confidence {verdict['confidence']:.2f}; rule-based top candidate was "
                 + (f"step {ranked[0].step} ({ranked[0].category})" if ranked else "none")])
    if origin is not None:
        f.evidence.insert(0, f"plan first proposed at step {origin}; carried out at step {verdict['step']}")
    f.id = f"f{n + 1}"
    return f


_ACTION_CATEGORIES = {"wrong_tool", "bad_llm_output", "policy_violation"}
