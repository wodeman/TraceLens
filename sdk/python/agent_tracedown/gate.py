"""Run a project's regression suite locally, using the configured HTTP exporter.

Only the caller supplies code. A server response can select a trace, but cannot
provide an executable assertion, tool or agent entry point.
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from typing import Callable, Optional

from . import tracer
from .exporters import HttpExporter
from .regression import run_case


def _request(exporter: HttpExporter, path: str, body: Optional[dict] = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(exporter.endpoint + "/api/v1/" + path, data=data,
                                     headers={"Content-Type": "application/json"})
    if exporter.api_key:
        request.add_header("Authorization", "Bearer " + exporter.api_key)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def check_release(*, agent: str, release_id: str, baseline_version: str, candidate_version: str,
                  baseline: Callable, candidate: Callable, prepare: Callable, tries: int = 3) -> dict:
    """Evaluate every current incident for this agent and return the server's decision.

    Call tdn.init(project=..., endpoint=...) first. prepare(case) returns a dict
    with a fixture label, a check(result) callable and optional tools stubs, or
    None for a case with no trusted oracle. A missing oracle blocks the release.
    Transport errors and stale suites raise. Only report["passed"] is a green gate.
    """
    exporter = tracer._config.exporter
    if not isinstance(exporter, HttpExporter) or tracer._config.stream:
        raise ValueError("configure tdn.init(endpoint=..., stream=False) for release checks")
    if not callable(prepare) or not isinstance(agent, str) or not agent.strip():
        raise ValueError("an agent name and prepare(case) callback are required")
    ident = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:@+-]{0,127}")
    if any(not isinstance(v, str) or not ident.fullmatch(v) for v in (release_id, baseline_version, candidate_version)):
        raise ValueError("use short release and version identifiers without spaces or slashes")
    if type(tries) is not int or not 1 <= tries <= 10 or baseline_version == candidate_version:
        raise ValueError("use distinct versions and 1 to 10 paired trials per case")
    scope = {"project": exporter.project, "agent": agent}
    suite = _request(exporter, "regression/suite?" + urllib.parse.urlencode(scope))
    if not suite["cases"] or any(suite[k] != v for k, v in scope.items()):
        raise ValueError("no matching regression suite; refusing an empty or unrelated check")
    versions = {"baseline_version": baseline_version, "candidate_version": candidate_version}
    cases = []
    for case in suite["cases"]:
        tid = case["trace_id"]
        if not ident.fullmatch(tid):
            raise ValueError("unsupported source trace identifier")
        spec = prepare(dict(case)) if case["ready"] else None
        if spec is None:
            error = "missing_check" if case["ready"] else "pending_analysis"
            trials = [{"trace_id": None, "passed": None, "error": error} for _ in range(tries)]
            cases.append({"trace_id": tid, "fixture": "unverified", "baseline": trials, "candidate": trials})
            continue
        if not ident.fullmatch(spec["fixture"]):
            raise ValueError("use short fixture identifiers without spaces or slashes")
        bundle = _request(exporter, f"runs/{tid}/bundle")
        if any(s["trace_id"] != tid for s in bundle["spans"]):
            raise ValueError("source trace does not match suite")
        cases.append(run_case(bundle, baseline=baseline, candidate=candidate, tries=tries, **versions,
                              release_id=release_id, suite_id=suite["suite_id"],
                              fixture=spec["fixture"], check=spec.get("check"), tools=spec.get("tools")))
    body = {**scope, **versions, "release_id": release_id, "suite_id": suite["suite_id"],
            "tries": tries, "cases": cases}
    report = _request(exporter, "regression/releases", body)
    if (any(report.get(key) != value for key, value in body.items() if key != "cases")
            or type(report.get("passed")) is not bool):
        raise ValueError("release response does not match the evaluation")
    return report
