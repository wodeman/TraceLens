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
import math
import os
import re
import urllib.error
import urllib.request
from itertools import zip_longest
from typing import Any, Callable, Dict, Iterable, List, Optional

JudgeFn = Callable[[str], str]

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

def _post(url: str, headers: Dict[str, str], body: Dict[str, Any], timeout: float = 60) -> Dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:  # keep the provider's explanation
        raise RuntimeError(f"{url}: HTTP {e.code}: {e.read()[:500].decode(errors='replace')}") from None


def openai_judge(model: str, api_key: Optional[str] = None, base_url: Optional[str] = None) -> JudgeFn:
    key = api_key or os.environ.get("OPENAI_API_KEY", "")
    base = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")

    def call(prompt: str) -> str:
        r = _post(f"{base}/chat/completions", {"Authorization": f"Bearer {key}"},
                  {"model": model, "temperature": 0, "messages": [{"role": "user", "content": prompt}]})
        return r["choices"][0]["message"]["content"]
    return call


def anthropic_judge(model: str, api_key: Optional[str] = None) -> JudgeFn:
    key = api_key or os.environ.get("ANTHROPIC_API_KEY", "")

    # Newer models think before answering by default, and thinking counts against
    # max_tokens: a small budget returns no text at all. Leave room for both.
    body = {"model": model, "max_tokens": int(os.environ.get("TDN_JUDGE_MAX_TOKENS", "4000")), "temperature": 0}

    def call(prompt: str) -> str:
        req = dict(body, messages=[{"role": "user", "content": prompt}])
        try:
            r = _post("https://api.anthropic.com/v1/messages", {"x-api-key": key, "anthropic-version": "2023-06-01"}, req)
        except RuntimeError as e:
            if "temperature" not in str(e) or "temperature" not in req:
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
    if provider == "openai":
        return openai_judge(model)
    if provider == "anthropic":
        return anthropic_judge(model)
    raise ValueError(f"unknown judge provider {provider!r}; use openai:<model> or anthropic:<model>")


_default: Dict[str, Optional[JudgeFn]] = {}


def default_judge() -> Optional[JudgeFn]:
    if "fn" not in _default:
        _default["fn"] = from_spec(os.environ.get("TDN_JUDGE"))
    return _default["fn"]
