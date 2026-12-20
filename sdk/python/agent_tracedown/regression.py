"""Compare two synchronous agents on the same recorded input."""
from __future__ import annotations

import contextvars
import inspect
from collections.abc import Callable, Mapping
from copy import deepcopy
from typing import Any, Optional

from . import tracer


def _require_sync(fn: Callable, name: str) -> None:
    if not callable(fn) or any(
        inspect.iscoroutinefunction(f) or inspect.isasyncgenfunction(f) or inspect.isgeneratorfunction(f)
        for f in (fn, fn.__call__)
    ):
        raise ValueError(f"{name} must be a synchronous callable")


def _invoke(fn: Callable, value: Any) -> Any:
    result = fn(value)
    # A synchronous wrapper can still return an unawaited coroutine.
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError("expected a synchronous result")
    return result


def _source(bundle: dict) -> dict:
    spans = bundle.get("spans") if isinstance(bundle, dict) else None
    if not isinstance(spans, list) or not all(
        isinstance(s, dict) and "parent_span_id" in s and isinstance(s.get("attributes"), dict)
        for s in spans
    ):
        raise ValueError("expected SDK spans")
    roots = [s for s in spans if s["parent_span_id"] is None]
    if len(roots) != 1:
        raise ValueError("expected exactly one source root")
    trace_id = roots[0].get("trace_id")
    if not isinstance(trace_id, str) or not trace_id.strip() or any(s.get("trace_id") != trace_id for s in spans):
        raise ValueError("expected a single source trace")
    return roots[0]


def _result(trace_id=None, passed=None, error=None) -> dict:
    return {"trace_id": trace_id, "passed": passed if error is None else None, "error": error}


def _attempt(bundle, fn, version, fixture, check, tools, input_value, release_id, suite_id) -> dict:
    # Each invocation owns a copy_context(). Keep the caller's application
    # context, but don't attach stray tool calls to an enclosing SDK run.
    tracer._run.set(None)
    tracer._span.set(None)
    with tracer.replay(bundle, mode="full", overrides={"tools": tools, "live_tools": []}):
        replay = tracer._pending_replay.get()
        attempt = tracer._Regression(replay, version, fixture, release_id=release_id, suite_id=suite_id)
        tracer._regression.set(attempt)
        passed = error = None
        try:
            value = _invoke(fn, deepcopy(input_value))
        except Exception:
            error = "callback_error"
        else:
            root = attempt.root
            if root is None:
                error = "no_run"
            elif root.end_time is None or root.status_code == "ERROR":
                error = "run_error"
            elif not root.input_digest:
                error = "missing_input"
            elif not root.output_digest:
                error = "missing_output"
            elif len(replay.runs) == 1 and not attempt.blocked:
                try:
                    passed = _invoke(check, value)
                    if type(passed) is not bool:
                        error = "invalid_check"
                except Exception:
                    error = "check_error"

        # Check these last. A callback or check can swallow SideEffectBlocked
        # or start another run, and an ambiguous trace ID is unusable.
        if attempt.blocked:
            error = "blocked"
        elif len(replay.runs) > 1:
            error = "multiple_runs"
        trace_id = replay.runs[0] if len(replay.runs) == 1 else None
        return _result(trace_id, passed, error)


def run_case(bundle: dict, *, baseline: Callable[[Any], Any], candidate: Callable[[Any], Any],
             baseline_version: str, candidate_version: str, check: Callable[[Any], bool],
             fixture: str, tools: Optional[Mapping[str, Callable]] = None, tries: int = 3,
             release_id: Optional[str] = None, suite_id: Optional[str] = None) -> dict:
    """Alternate baseline and candidate full replays of one SDK trace, 1–10 times each.

    Each synchronous callback gets a fresh copy of the recorded root input. Open
    exactly one ``tdn.run(..., input=value)``, record the result with ``run.output``
    and return it. ``check(result)`` must return a real bool. The two version
    labels must be distinct. ``fixture`` names the caller's dependency snapshot
    and check version. It is a label only. For release submissions use short
    identifiers without spaces or slashes, e.g. ``v2`` and ``policy-2026:check3``.

    In this synchronous context only supplied ``tools`` stubs may execute through
    ``tdn.tool_call``. Isolate model calls, other external dependencies and work
    in separate threads or processes yourself. Full replay runs those live.

    For a release, check_release binds each trial to both release_id and suite_id.
    Standalone runs without these labels cannot qualify as release evidence.
    The returned dict contains the source ``trace_id``, ``fixture`` and two lists
    (``baseline``, ``candidate``) of {trace_id, passed, error}. False is a failed
    business check. An unavailable verdict has passed=None and a short error
    code. A missing input or a None check skips both agents and returns such
    rows. Invalid configuration or ambiguous source traces raise ValueError.
    Replays use the current SDK exporter. Their IDs do not prove delivery.
    """
    if type(tries) is not int or not 1 <= tries <= 10:
        raise ValueError("tries must be an integer from 1 to 10")
    for name, label in (("baseline_version", baseline_version), ("candidate_version", candidate_version),
                        ("fixture", fixture)):
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"{name} must be a non-empty string")
    if baseline_version.strip() == candidate_version.strip():
        raise ValueError("baseline_version and candidate_version must differ")
    _require_sync(baseline, "baseline")
    _require_sync(candidate, "candidate")
    if check is not None:
        _require_sync(check, "check")
    if tools is not None and not isinstance(tools, Mapping):
        raise ValueError("tools must map tool names to stubs")
    stubs = dict(tools) if tools is not None else {}
    for name, fn in stubs.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool names must be non-empty strings")
        _require_sync(fn, "tool stub")

    root = _source(bundle)
    result = {"trace_id": root["trace_id"], "fixture": fixture, "baseline": [], "candidate": []}
    try:
        input_value = tracer._get_blob(bundle.get("blobs", {}), root.get("input_digest"), 0)
    except (tracer.ReplayDivergence, ValueError, TypeError, RecursionError):
        input_value = None
    if input_value is None or check is None:
        error = "missing_input" if input_value is None else "missing_check"
        for side in ("baseline", "candidate"):
            result[side] = [_result(error=error) for _ in range(tries)]
        return result

    for _ in range(tries):
        for side, fn, version in (("baseline", baseline, baseline_version), ("candidate", candidate, candidate_version)):
            row = contextvars.copy_context().run(_attempt, bundle, fn, version, fixture, check, stubs,
                                                 input_value, release_id, suite_id)
            result[side].append(row)
    return result
