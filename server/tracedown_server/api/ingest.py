"""Span ingest and uploaded trace exports."""
from __future__ import annotations

import os
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from ..enterprise.rbac import Principal
from ..importers import UnknownFormat, import_any, import_otlp, parse_text
from ..storage import TraceOwnershipError
from .deps import need, principal
from .schemas import BlobBatch, SpanBatch

IMPORT_LIMIT = int(os.environ.get("TDN_IMPORT_LIMIT_KB", "5120")) * 1024  # pasted exports
IMPORT_MAX_RUNS = 50


def router(store, pipeline, ingest_queue, rate_limit) -> APIRouter:
    api = APIRouter(prefix="/v1", tags=["ingest"])

    @api.post("/ingest/spans")
    def ingest_spans(batch: SpanBatch, response: Response, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "ingest", batch.project)
        rate_limit(p)
        spans = [s.model_dump() for s in batch.spans]
        try:
            store.check_ownership(batch.project, spans)
            if ingest_queue is not None:
                response.status_code = 202
                return {"accepted": ingest_queue.publish(batch.project, spans), "queued": True}
            return pipeline.process_spans(batch.project, spans)
        except TraceOwnershipError as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.post("/ingest/blobs")
    def ingest_blobs(batch: BlobBatch, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "ingest", batch.project)
        rate_limit(p)
        try:
            return {"accepted": pipeline.process_blobs(batch.project, batch.blobs)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @api.post("/traces")
    def ingest_otlp(body: Dict[str, Any], project: str = "default", p: Principal = Depends(principal)) -> Dict[str, Any]:
        """OTLP/HTTP JSON receiver: any agent emitting OTel GenAI spans works without the TDN SDK."""
        need(p, "ingest", project)
        rate_limit(p)
        try:
            accepted = 0
            for _, spans, blobs in import_otlp([body]):
                if blobs:
                    pipeline.process_blobs(project, blobs)
                accepted += pipeline.process_spans(project, spans)["accepted"]
            return {"accepted": accepted}
        except TraceOwnershipError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise HTTPException(422, f"not a valid OTLP/JSON export: {exc}") from exc

    return api


def import_router(store, pipeline, rate_limit) -> APIRouter:
    api = APIRouter(prefix="/api/v1")

    @api.post("/import", tags=["ingest"])
    async def import_export(request: Request, project: str = "pasted", format: str = "auto",
                            p: Principal = Depends(principal)) -> Dict[str, Any]:
        """Diagnose a pasted or uploaded export: Langfuse, OTLP/JSON or a Tracedown bundle."""
        need(p, "ingest", project)
        await run_in_threadpool(rate_limit, p)
        raw = await request.body()
        if len(raw) > IMPORT_LIMIT:
            raise HTTPException(413, f"export too large: {len(raw) // 1024} KB, the limit is {IMPORT_LIMIT // 1024} KB")
        return await run_in_threadpool(_import_export, store, pipeline, raw, project, format)

    return api


def _import_export(store, pipeline, raw: bytes, project: str, format: str) -> Dict[str, Any]:
    try:
        fmt, runs = import_any(parse_text(raw.decode("utf-8", errors="replace")), format)
    except (UnknownFormat, KeyError, TypeError, IndexError, AttributeError, RecursionError) as exc:
        raise HTTPException(422, f"could not read this export: {str(exc)[:300]}") from exc
    if not runs:
        raise HTTPException(422, "the export holds no runs")
    out = []
    try:
        for trace_id, spans, blobs in runs[:IMPORT_MAX_RUNS]:
            if blobs:
                pipeline.process_blobs(project, blobs)
            store.check_ownership(project, spans)
            pipeline.process_spans(project, spans)
            run = store.get_run(trace_id) or {}
            found = store.get_findings(trace_id) or {}
            rc = found.get("root_cause") or {}
            out.append({"trace_id": trace_id, "agent": run.get("agent_name"), "outcome": run.get("outcome"),
                        "root_cause": rc.get("label"), "step": rc.get("step")})
    except TraceOwnershipError as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"format": fmt, "project": project, "runs": out, "skipped": max(0, len(runs) - IMPORT_MAX_RUNS)}
