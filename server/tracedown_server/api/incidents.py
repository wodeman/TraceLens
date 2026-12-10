"""Incident management and notification hooks."""
from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException

from .. import incidents
from ..enterprise.rbac import Principal
from ..incidents import hooks
from .deps import actor, need, principal, visible
from .schemas import DbId, HookIn, StatusChange


def router(store, notifier) -> APIRouter:
    api = APIRouter(prefix="/api/v1")

    @api.get("/incidents", tags=["incidents"])
    def list_incidents(project: Optional[str] = None, status: Optional[str] = None,
                       p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "incidents:read", project)
        return {"incidents": [i for i in incidents.list_incidents(store, project, status) if visible(p, i["project"])]}

    def incident_or_404(p: Principal, incident_id: int, permission: str) -> Dict[str, Any]:
        inc = incidents.get(store, incident_id)
        if inc is None:
            raise HTTPException(404, "incident not found")
        need(p, permission, inc["project"])
        return inc

    @api.get("/incidents/{incident_id}", tags=["incidents"])
    def get_incident(incident_id: DbId, p: Principal = Depends(principal)) -> Dict[str, Any]:
        return incident_or_404(p, incident_id, "incidents:read")

    @api.post("/incidents/{incident_id}/status", tags=["incidents"])
    def incident_status(incident_id: DbId, body: StatusChange, p: Principal = Depends(principal)) -> Dict[str, Any]:
        incident_or_404(p, incident_id, "incidents:write")
        try:
            return incidents.set_status(store, incident_id, body.status, actor(p))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    # -------------------------------------------------------------- hooks
    @api.get("/hooks", tags=["incidents"])
    def list_hooks(project: Optional[str] = None, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "hooks:read", project)
        mine = [h for h in hooks.list_hooks(store, project)
                if p.unrestricted or (h["project"] is not None and visible(p, h["project"]))]
        ids = {h["id"] for h in mine}
        return {"hooks": mine, "deliveries": [d for d in hooks.deliveries(store, limit=200) if d["hook_id"] in ids][:20]}

    @api.post("/hooks", tags=["incidents"])
    def create_hook(body: HookIn, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "hooks:manage", body.project)
        try:
            return hooks.create(store, body.kind, body.config, body.events, body.min_severity, body.project, body.name)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @api.delete("/hooks/{hook_id}", tags=["incidents"])
    def delete_hook(hook_id: DbId, p: Principal = Depends(principal)) -> Dict[str, Any]:
        h = hooks.get(store, hook_id)
        if h is None:
            raise HTTPException(404, "hook not found")
        need(p, "hooks:manage", h["project"])
        hooks.delete(store, hook_id)
        return {"deleted": hook_id}

    @api.post("/hooks/{hook_id}/test", tags=["incidents"])
    def test_hook(hook_id: DbId, p: Principal = Depends(principal)) -> Dict[str, Any]:
        h = hooks.get(store, hook_id)
        if h is None:
            raise HTTPException(404, "hook not found")
        need(p, "hooks:manage", h["project"])
        sample = {"id": 0, "title": "Test incident from Tracedown", "severity": "high", "run_count": 1,
                  "root_cause": "This is a test notification.", "suggested_fix": "No action needed.",
                  "category": "test", "agent": "test-agent", "target": None}
        return {"results": notifier.notify("incident.opened", sample, only_hook=hook_id)}

    return api
