"""Regression suite, release gate and history. The runner stays in the agent process."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query

from .. import regression
from ..cache import unwrap
from ..enterprise.rbac import Principal
from ..regression import Evaluation, Identifier, Name
from .deps import actor, need, principal


def router(store) -> APIRouter:
    api = APIRouter(prefix="/api/v1/regression", tags=["regression"])
    db = unwrap(store)  # evidence checks require a fresh read, not a cached trace
    db.ensure_schema(regression.SCHEMA)

    @api.get("/suite", response_model=regression.RegressionSuite)
    def suite(project: Name, agent: Name, p: Principal = Depends(principal)) -> dict:
        need(p, "incidents:read", project)
        try:
            return regression.suite(db, project, agent)
        except regression.Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.post("/releases", response_model=regression.ReleaseReport, response_model_exclude_unset=True)
    def evaluate(body: Evaluation, p: Principal = Depends(principal)) -> dict:
        need(p, "regression:write", body.project)
        try:
            return regression.evaluate(db, body, actor(p))
        except regression.Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @api.get("/releases", response_model=regression.ReleaseHistory)
    def history(project: Name, agent: Name, limit: int = Query(20, ge=1, le=100),
                p: Principal = Depends(principal)) -> dict:
        need(p, "incidents:read", project)
        rows = db.query("SELECT summary FROM regression_releases WHERE project=? AND agent=? "
                        "ORDER BY created_at DESC, release_id DESC LIMIT ?", (project, agent, limit))
        return {"releases": [json.loads(r["summary"]) for r in rows]}

    @api.get("/releases/{release_id}", response_model=regression.ReleaseReport, response_model_exclude_unset=True)
    def release(release_id: Identifier, project: Name, agent: Name, p: Principal = Depends(principal)) -> dict:
        need(p, "incidents:read", project)
        rows = db.query("SELECT report FROM regression_releases WHERE project=? AND agent=? AND release_id=?",
                        (project, agent, release_id))
        if not rows:
            raise HTTPException(404, "release not found")
        return json.loads(rows[0]["report"])

    return api
