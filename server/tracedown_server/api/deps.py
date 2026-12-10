"""Authentication, permission, and project scope helpers."""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException, Request

from ..enterprise.rbac import Principal


def principal(request: Request) -> Principal:
    p = request.app.state.directory.resolve(request.headers.get("authorization"), request.cookies.get("tdn_session"))
    if p is None:
        raise HTTPException(401, "authentication required: API key (Bearer tdn_...) or SSO session")
    request.state.principal = p
    return p

def need(p: Principal, permission: str, project: Optional[str] = None) -> None:
    if not p.can(permission, project):
        raise HTTPException(403, f"missing permission {permission}" + (f" on project {project}" if project else ""))

def actor(p: Principal) -> str:
    return p.email or p.id


def visible(p: Principal, project: Optional[str]) -> bool:
    allowed = p.projects()
    return allowed is None or project in allowed

def run_project(store, trace_id: str) -> str:
    owner = store.trace_project(trace_id)
    if owner is None:
        raise HTTPException(404, f"run {trace_id} not found")
    return owner

def require_scope(p: Principal, project: Optional[str]) -> None:
    """Cross-project aggregates are for unrestricted principals; others must name a project."""
    if project is None and not p.unrestricted:
        raise HTTPException(400, "pass project=<name>; your access is limited to specific projects")
