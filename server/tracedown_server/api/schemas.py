"""Request and response schemas for the HTTP API."""
from __future__ import annotations

import os
from typing import Annotated, Any, Dict, List, Literal, Optional

from fastapi import Path as PathParam
from pydantic import BaseModel, ConfigDict, Field, field_validator
from typing_extensions import NotRequired, TypedDict


INT64 = 2 ** 63 - 1
MAX_SPANS_PER_REQUEST = int(os.environ.get("TDN_MAX_SPANS_PER_REQUEST", "10000"))
MAX_BODY_BYTES = int(float(os.environ.get("TDN_MAX_BODY_MB", "20")) * 1024 * 1024)
DbId = Annotated[int, PathParam(ge=0, le=INT64)]
_INT_ATTRS = ("tdn.step", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens")


class SpanIn(BaseModel):
    trace_id: str = Field(min_length=1, max_length=128)
    span_id: str = Field(min_length=1, max_length=128)
    parent_span_id: Optional[str] = Field(None, max_length=128)
    name: str = Field(max_length=1000)
    kind: str = Field(max_length=32)
    start_time: int = Field(ge=0, le=INT64)
    end_time: Optional[int] = Field(None, ge=0, le=INT64)
    status: Dict[str, Any] = Field(default_factory=lambda: {"code": "UNSET", "message": ""})
    attributes: Dict[str, Any] = Field(default_factory=dict)
    input_digest: Optional[str] = Field(None, max_length=200)
    output_digest: Optional[str] = Field(None, max_length=200)

    @field_validator("attributes")
    @classmethod
    def _numbers_are_numbers(cls, v: Dict[str, Any]) -> Dict[str, Any]:
        for k in _INT_ATTRS:
            x = v.get(k)
            if x is not None and (isinstance(x, bool) or not isinstance(x, int) or not 0 <= x <= INT64):
                raise ValueError(f"{k} must be a whole number between 0 and 2^63-1")
        return v


class SpanBatch(BaseModel):
    project: str = Field("default", min_length=1, max_length=200)
    spans: List[SpanIn] = Field(max_length=MAX_SPANS_PER_REQUEST)


class BlobBatch(BaseModel):
    project: str = "default"
    blobs: Dict[str, str]


class ReplayRequest(BaseModel):
    mode: str = "exact"
    from_step: Optional[int] = None
    overrides: Dict[str, Any] = Field(default_factory=dict)


class Feedback(BaseModel):
    score: float
    comment: Optional[str] = None


class StatusChange(BaseModel):
    status: str


class HookIn(BaseModel):
    kind: str
    config: Dict[str, Any]
    events: Optional[List[str]] = None
    min_severity: str = "medium"
    project: Optional[str] = None
    name: Optional[str] = None


class KeyIn(BaseModel):
    project: str
    role: str = "ingest"
    name: Optional[str] = None


class RolesIn(BaseModel):
    roles: Dict[str, Optional[str]]
    org_role: Optional[str] = None


class ResponseModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class RootCause(TypedDict):
    id: str
    category: str
    label: str
    title: str
    span_id: str
    step: int | None
    confidence: float
    detector: str
    evidence: list[str]
    symptom: bool
    caused_by: str | None
    score: NotRequired[float]
    root_cause: NotRequired[bool]


class FindingPreview(TypedDict, total=False):
    """Run summaries also surface partial diagnoses stored by older producers."""

    category: str
    label: str
    title: str
    step: int | None
    id: str
    span_id: str
    confidence: float
    detector: str
    evidence: list[str]
    symptom: bool
    caused_by: str | None
    score: float
    root_cause: bool


class FaultRules(ResponseModel):
    verdict: str
    reason: str


class FaultPreview(TypedDict, total=False):
    verdict: str
    confidence: float
    step: int | None
    reason: str
    hints: list[str]
    source: str
    rules: FaultRules


class Fault(TypedDict):
    verdict: Literal["agent", "user", "unfinished", "unclear"]
    confidence: float
    step: int | None
    reason: str
    hints: NotRequired[list[str]]
    source: NotRequired[str]
    rules: NotRequired[FaultRules]


class Report(ResponseModel):
    trace_id: str
    # RCA echoes these two attributes from the trace, including explicitly supplied nulls.
    agent: Any
    outcome: Any
    findings: list[RootCause]
    root_cause: RootCause | None
    dataflow: dict[str, list[str]]
    fault: Fault | None = None
    stack_trace: str


class RunFields(ResponseModel):
    trace_id: str
    project: str
    agent_name: str | None
    outcome: str
    error: str | None
    started_at: int
    duration_ms: float
    span_count: int
    input_tokens: int
    output_tokens: int
    models: list[str | int | float | bool]
    replay_of: str | None
    cost_usd: float | None
    cost_complete: bool
    unpriced_calls: int


class RunSummary(RunFields):
    root_cause: FindingPreview | None
    fault: FaultPreview | None
    hallucination_score: float | None


class RunList(ResponseModel):
    runs: list[RunSummary]


class RunRecord(RunFields):
    attributes: dict[str, Any]
    profile: dict[str, Any] | None


class SpanStatus(TypedDict):
    code: str | None
    message: str | None


class Span(TypedDict):
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str
    start_time: int
    end_time: int | None
    status: SpanStatus
    attributes: dict[str, Any]
    input_digest: str | None
    output_digest: str | None
    cost_usd: NotRequired[float | None]
    cost_source: NotRequired[Literal["reported", "computed"] | None]


class TreeNode(TypedDict):
    span_id: str
    name: str
    kind: str
    step: int | None
    status: str | None
    children: list[TreeNode]


class RunDetail(ResponseModel):
    run: RunRecord | None
    spans: list[Span]
    tree: list[TreeNode]
    findings: Report | None


class ReplayStep(ResponseModel):
    step: int | None
    kind: Literal["llm", "tool", "retrieval", "memory"]
    name: str
    source: Literal["recorded", "live"]


class ReplayPlan(ResponseModel):
    source_trace_id: str
    mode: Literal["exact", "from-step", "swap", "full"]
    from_step: int | None
    overrides: dict[str, Any]
    steps: list[ReplayStep]
    recorded: int
    live: int
    replayable: bool
    missing_payload_steps: list[int | None]
    sdk_snippet: str
