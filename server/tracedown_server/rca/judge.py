"""LLM judge: a semantic second opinion when the rules have no direct evidence.

Rules catch crashes, loops, stale sources and contradicted numbers. They cannot tell
that the agent exchanged the *wrong* valid item, or cancelled when the customer asked
to change the date. For a failed run whose best finding is weak, the judge reads a
compact transcript (request, each agent turn, each tool call and result, the outcome)
and names the step where the run went wrong and why.

Enable it with ``TDN_JUDGE=openai:<model>`` (``OPENAI_API_KEY``; ``OPENAI_BASE_URL`` for
compatible servers such as vLLM or Ollama) or ``TDN_JUDGE=anthropic:<model>``
(``ANTHROPIC_API_KEY``). Any ``callable(prompt) -> str`` works too.

The judge's answer is a finding like any other: ``detector="llm_judge"``, its own
explanation as evidence, and confidence capped at 0.9.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import urllib.error
import urllib.request
from itertools import zip_longest
from threading import Lock
from time import monotonic
from typing import Any, Callable, Dict, Iterable, List, Optional

JudgeFn = Callable[[str], str]
_LOG = logging.getLogger(__name__)

CATEGORIES = {
    "wrong_tool": "the agent called a tool/action it should not have (wrong action for the request or policy)",
    "bad_llm_output": "right action, wrong argument value (wrong item, order, date, amount, payment method)",
    "incomplete_task": "the agent stopped before doing everything the user asked",
    "policy_violation": "the action broke a stated rule (e.g. no confirmation, not allowed for this case)",
    "hallucination": "the final reply states something false or unsupported",
    "other": "none of the above",
}
WEAK = 0.8  # call the judge when the best rule finding is below this score
MAX_TRANSCRIPT_STEPS = 120


def _clip(v: Any, n: int = 300) -> str:
    s = v if isinstance(v, str) else json.dumps(v, default=str)
    return s if len(s) <= n else s[: n - 1] + "…"


def _transcript_indices(run, limit: int, focus_steps, upstream_steps):
    if len(run.spans) <= limit:
        return range(len(run.spans))
    if limit <= 0:
        return ()

    by_step: Dict[int, List[int]] = {}
    for i, span in enumerate(run.spans):
        by_step.setdefault(run.step(span), []).append(i)
    errors = [i for i in range(len(run.spans) - 1, -1, -1)
              if run.spans[i]["status"]["code"] == "ERROR"]
    focus = [i for step in focus_steps for i in by_step.get(step, ())]
    upstream = [i for step in upstream_steps for i in by_step.get(step, ())]
    end = len(run.spans)
    boundary = min(8, limit // 4)
    evidence = [i for pair in zip_longest(upstream, errors[1:]) for i in pair if i is not None]
    anchors = list(dict.fromkeys([*errors[:1], *focus, *evidence, end - 1, 0]))
    selected = set(range(boundary)) | set(range(end - boundary, end))
    # Include the salient spans first, then expand their neighborhoods together.
    for radius in range(end):
        for i in anchors:
            for near in (i - radius, i + radius):
                if 0 <= near < end:
                    selected.add(near)
                    if len(selected) == limit:
                        return sorted(selected)
    return sorted(selected)


def transcript(run, max_steps: int = MAX_TRANSCRIPT_STEPS, *, focus_steps: Iterable[int] = (),
               upstream_steps: Iterable[int] = ()) -> str:
    """Keep original step numbers around failures, rule candidates, and upstream evidence."""
    lines = [f"REQUEST: {_clip(run.input(run.root), 600)}"]
    indices = _transcript_indices(run, max_steps, focus_steps, upstream_steps)
    next_index = 0

    def omit(start, end):
        first, last = run.step(run.spans[start]), run.step(run.spans[end - 1])
        where = f"step {first}" if first == last else f"steps {first}–{last}"
        lines.append(f"[Omitted {end - start} span(s) at {where}]")

    for i in indices:
        if i > next_index:
            omit(next_index, i)
        next_index = i + 1
        s = run.spans[i]
        st = run.step(s)
        if s["kind"] == "llm":
            inp = run.input(s)
            if isinstance(inp, list):
                for m in inp:
                    if isinstance(m, dict) and m.get("role") == "user":
                        lines.append(f"[{st}] USER: {_clip(m.get('content'), 400)}")
            out = run.output(s)
            text = out.get("text") if isinstance(out, dict) else out
            if text:
                lines.append(f"[{st}] AGENT SAYS: {_clip(text, 400)}")
            elif out:
                lines.append(f"[{st}] LLM {s['name']}: {_clip(out, 400)}")
        elif s["kind"] == "tool":
            name = s["attributes"].get("gen_ai.tool.name", s["name"])
            res = s["status"]["message"] if s["status"]["code"] == "ERROR" else _clip(run.output(s), 250)
            lines.append(f"[{st}] TOOL {name}({_clip(run.input(s), 300)}) -> {res}")
        elif s is not run.root:
            lines.append(f"[{st}] {s['kind'].upper()} {s['name']}: {_clip(run.output(s), 200)}")
        if s["kind"] != "tool" and s["status"]["code"] == "ERROR":
            lines.append(f"[{st}] ERROR {s['name']}: {_clip(s['status']['message'])}")
    if next_index < len(run.spans):
        omit(next_index, len(run.spans))
    lines.append(f"OUTCOME: {run.root['status']['message'] or run.root['attributes'].get('tdn.run.outcome')}")
    lines.append(f"FINAL REPLY: {_clip(run.output(run.root), 500)}")
    return "\n".join(lines)


def build_prompt(run, candidates: List[Dict[str, Any]], *, upstream_steps=()) -> str:
    candidates = candidates[:5]
    cats = "\n".join(f"- {k}: {v}" for k, v in CATEGORIES.items())
    cand = "\n".join(f"- step {c['step']}: {c['label']} ({c['title'][:120]})" for c in candidates) or "- none"
    context = transcript(run, focus_steps=[c["step"] for c in candidates], upstream_steps=upstream_steps)
    return (
        "You are debugging a failed AI agent run. Find the EARLIEST step where the agent went wrong "
        "(the root cause, not where the failure became visible).\n\n"
        f"Categories:\n{cats}\n\nAutomatic checks flagged (may be wrong):\n{cand}\n\n"
        f"Run transcript:\n{context}\n\n"
        'Answer with JSON only: {"step": <int>, "category": "<category>", "confidence": <0..1>, '
        '"explanation": "<one sentence>"}'
    )


def parse(answer: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"\{.*\}", answer, re.S) if isinstance(answer, str) else None
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
        confidence = float(d.get("confidence", 0.5))
    except (TypeError, ValueError, OverflowError):
        return None
    if (type(d.get("step")) is not int or not isinstance(d.get("category"), str)
            or d["category"] not in CATEGORIES or not math.isfinite(confidence)
            or not isinstance(d.get("explanation", ""), str)):
        return None
    d["confidence"] = max(0.0, min(confidence, 1.0))
    return d


# ----------------------------------------------------------------------------- providers (stdlib HTTP)

def _positive_env(name: str, default: int | float) -> int | float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw) if isinstance(default, int) else float(raw)
        if value > 0 and (isinstance(value, int) or math.isfinite(value)):
            return value
    except ValueError:
        pass
    _LOG.warning("Invalid %s, using %s", name, default)
    return default


class _TemperatureRejected(RuntimeError):
    """The provider rejected the optional sampling setting."""


def _post(url: str, headers: Dict[str, str], body: Dict[str, Any], timeout: float = 60) -> Dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        # A URL or error body can echo credentials, the prompt or model output.
        with e:
            if e.code in (400, 422) and b"temperature" in e.read(500).lower():
                raise _TemperatureRejected("Judge provider rejected temperature") from None
        raise RuntimeError(f"Judge provider HTTP {e.code}") from None


def openai_judge(model: str, api_key: Optional[str] = None, base_url: Optional[str] = None) -> JudgeFn:
    key = api_key or os.environ.get("OPENAI_API_KEY", "")
    base = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    timeout = _positive_env("TDN_JUDGE_TIMEOUT_S", 60.0)

    def call(prompt: str) -> str:
        r = _post(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"},
                  {"model": model, "temperature": 0, "messages": [{"role": "user", "content": prompt}]},
                  timeout=timeout)
        return r["choices"][0]["message"]["content"]
    return call


def anthropic_judge(model: str, api_key: Optional[str] = None) -> JudgeFn:
    key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")
    timeout = _positive_env("TDN_JUDGE_TIMEOUT_S", 60.0)

    # Newer models think before answering by default, and thinking counts against
    # max_tokens: a small budget returns no text at all. Leave room for both.
    body = {"model": model, "max_tokens": int(os.environ.get("TDN_JUDGE_MAX_TOKENS", "4000")), "temperature": 0}

    def call(prompt: str) -> str:
        req = dict(body, messages=[{"role": "user", "content": prompt}])
        try:
            r = _post("https://api.anthropic.com/v1/messages",
                      {"x-api-key": key, "anthropic-version": "2023-06-01"}, req, timeout=timeout)
        except _TemperatureRejected:
            if "temperature" not in req:
                raise
            body.pop("temperature", None)  # newer models fix their own sampling settings
            return call(prompt)
        return "".join(b.get("text", "") for b in r.get("content", []))
    return call


def from_spec(spec: Optional[str]) -> Optional[JudgeFn]:
    """``openai:gpt-4.1-mini`` / ``anthropic:claude-sonnet-4-5`` / None."""
    if not spec:
        return None
    provider, _, model = spec.partition(":")
    if not model.strip():
        raise ValueError("missing judge model; use openai:<model> or anthropic:<model>")
    if provider == "openai":
        return openai_judge(model)
    if provider == "anthropic":
        return anthropic_judge(model)
    raise ValueError("unknown judge provider; use openai:<model> or anthropic:<model>")


# ----------------------------------------------------------------------------- server default

class JudgeCircuitOpen(RuntimeError):
    """This call was skipped during cooldown or while another thread probed."""


class _JudgeCircuit:
    """One process-local circuit shared by the root-cause and fault prompts."""

    def __init__(self, call: JudgeFn):
        self._call = call
        self._threshold = _positive_env("TDN_JUDGE_FAILURE_THRESHOLD", 3)
        self._cooldown = _positive_env("TDN_JUDGE_COOLDOWN_S", 30.0)
        self._lock = Lock()
        self._state = "closed"
        self._generation = 0
        self._failures = 0
        self._skipped = 0
        self._retry_at = 0.0

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "state": self._state,
                "consecutive_failures": self._failures,
                "skipped_calls": self._skipped,
                "retry_after_s": max(0.0, self._retry_at - monotonic()) if self._state == "open" else 0.0,
            }

    def __call__(self, prompt: str) -> str:
        with self._lock:
            if self._state == "half_open" or (self._state == "open" and monotonic() < self._retry_at):
                self._skipped += 1
                raise JudgeCircuitOpen("LLM judge circuit open")
            if self._state == "open":
                self._state = "half_open"
            generation = self._generation

        # Never hold the lock during I/O. A nonempty answer still needs the
        # task-specific parser, but a bad verdict is not a service outage.
        success = False
        try:
            answer = self._call(prompt)
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("Judge provider returned no text")
            success = True
            return answer
        finally:
            self._finish(generation, success)

    def _finish(self, generation: int, success: bool) -> None:
        with self._lock:
            # Calls admitted before a trip must not undo it, extend its
            # cooldown or change the outcome of a later probe.
            if generation != self._generation:
                return
            if success:
                self._failures = 0
                if self._state == "closed":
                    return
                self._state = "closed"
            else:
                self._failures += 1
                if self._state == "closed" and self._failures < self._threshold:
                    return
                self._state = "open"
                self._retry_at = monotonic() + self._cooldown
            self._generation += 1

        if success:
            _LOG.info("LLM judge circuit closed after successful probe")
        else:
            _LOG.warning("LLM judge circuit opened for %s seconds, using rules", self._cooldown)


_default: Dict[str, Optional[_JudgeCircuit]] = {}
_default_lock = Lock()


def default_judge() -> Optional[_JudgeCircuit]:
    with _default_lock:
        if "fn" not in _default:
            try:
                call = from_spec(os.environ.get("TDN_JUDGE"))
            except ValueError:
                _LOG.warning("Invalid TDN_JUDGE configuration, using rules")
                call = None
            _default["fn"] = _JudgeCircuit(call) if call is not None else None
        return _default["fn"]


def judge_status() -> Dict[str, Any]:
    """Snapshot the server default without contacting the provider or claiming a probe."""
    judge = default_judge()
    return judge.status() if judge is not None else {"state": "disabled"}
