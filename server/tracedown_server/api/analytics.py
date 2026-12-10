"""Aggregate analytics, drift, and pricing."""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse

from .. import analytics, drift
from ..enterprise.rbac import Principal
from .deps import need, principal, require_scope, visible


def router(store, cached) -> APIRouter:
    api = APIRouter(prefix="/api/v1")

    @api.get("/analytics", tags=["analytics"])
    def get_analytics(project: Optional[str] = None, agent: Optional[str] = None, days: int = Query(7, ge=1, le=90),
                      p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "metrics:read", project)
        require_scope(p, project)
        return cached("analytics", lambda: analytics.overview(store, project, agent, days), project=project,
                      args=(agent, days))

    @api.get("/metrics/agents", tags=["analytics"])
    def agent_metrics(project: Optional[str] = None, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "metrics:read", project)
        require_scope(p, project)
        return store.stats(project)

    @api.get("/settings/prices", tags=["analytics"])
    def get_prices(p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "metrics:read")
        return analytics.get_prices(store)

    @api.get("/settings/prices/overrides", tags=["analytics"])
    def get_price_overrides(p: Principal = Depends(principal)) -> Dict[str, Any]:
        """Only the prices saved through the API (not the built-in table or TDN_PRICES)."""
        need(p, "metrics:read")
        return analytics.user_prices(store)

    @api.put("/settings/prices", tags=["analytics"])
    def put_prices(prices: Dict[str, Dict[str, Any]], p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "policies:manage")
        try:
            return analytics.set_prices(store, prices)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    # -------------------------------------------------------------- drift
    @api.get("/drift/values", tags=["drift"])
    def drift_values(agent: str, dimension: str, project: Optional[str] = None,
                     p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "drift:read", project)
        require_scope(p, project)
        if dimension not in drift.DIMENSIONS:
            raise HTTPException(422, f"dimension must be one of {drift.DIMENSIONS}")
        return {"agent": agent, "dimension": dimension, "values": drift.values(store, agent, dimension, project)}

    @api.get("/drift/compare", tags=["drift"])
    def drift_compare(agent: str, dimension: str, a: str, b: str, project: Optional[str] = None,
                      min_runs: int = 20, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "drift:read", project)
        require_scope(p, project)
        try:
            return drift.compare(drift.cohort(store, agent, dimension, a, project),
                                 drift.cohort(store, agent, dimension, b, project), dimension=dimension,
                                 baseline_value=a, candidate_value=b, agent=agent, min_runs=min_runs)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @api.get("/drift/reports", tags=["drift"])
    def drift_reports(agent: Optional[str] = None, verdict: Optional[str] = None,
                      p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "drift:read")
        return {"reports": [r for r in drift.list_reports(store, agent, verdict) if visible(p, r["project"])]}

    @api.post("/drift/scan", tags=["drift"])
    def drift_scan(agent: str, project: Optional[str] = None, min_runs: int = 20,
                   p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "analysis:run", project)
        require_scope(p, project)
        return {"reports": drift.scan(store, agent, project, min_runs)}

    return api


def metrics_router(store) -> APIRouter:
    api = APIRouter()

    @api.get("/metrics", response_class=PlainTextResponse, tags=["analytics"])
    def prometheus(project: Optional[str] = None, p: Principal = Depends(principal)) -> str:
        need(p, "metrics:read", project)
        require_scope(p, project)
        return analytics.prometheus(store, project)

    return api
