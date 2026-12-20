"""Authentication and enterprise administration."""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from ..enterprise.rbac import Principal
from ..enterprise.sso import SSOError
from .deps import actor, need, principal, visible
from .schemas import INT64, DbId, KeyIn, RolesIn


def router(store, directory, audit, policies, oidc) -> APIRouter:
    api = APIRouter(prefix="/api/v1")

    @api.get("/policies/pii/{project}", tags=["governance"])
    def get_pii(project: str, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "runs:read", project)
        return {"project": project, "policy": policies.get(project), "redactions": policies.stats(project)}

    @api.put("/policies/pii/{project}", tags=["governance"])
    def put_pii(project: str, policy: Dict[str, Any], p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "policies:manage", project)
        try:
            return {"project": project, "policy": policies.set(project, policy, actor(p))}
        except (ValueError, Exception) as exc:  # re.error from a bad custom pattern
            raise HTTPException(422, str(exc)) from exc

    # -------------------------------------------------------------- admin: users, keys, audit
    @api.get("/admin/judge", tags=["admin"])
    def judge_circuit(p: Principal = Depends(principal)) -> Dict[str, Any]:
        from ..rca.judge import judge_status
        need(p, "audit:read")
        return judge_status()

    @api.get("/me", tags=["admin"])
    def me(p: Principal = Depends(principal)) -> Dict[str, Any]:
        return {**p.public(), "open_mode": directory.open_mode(), "sso": oidc is not None}

    @api.get("/admin/users", tags=["admin"])
    def users(p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "users:manage")
        return {"users": directory.list_users()}

    @api.put("/admin/users/{user_id}/roles", tags=["admin"])
    def set_roles(user_id: DbId, body: RolesIn, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "users:manage")
        try:
            for project, role in body.roles.items():
                directory.set_membership(user_id, project, role)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if body.org_role in ("owner", "member"):
            store.execute("UPDATE users SET org_role=? WHERE id=?", (body.org_role, user_id))
        return {"users": [u for u in directory.list_users() if u["id"] == user_id]}

    @api.post("/admin/users", tags=["admin"])
    def invite(body: Dict[str, Any], p: Principal = Depends(principal)) -> Dict[str, Any]:
        """Pre-create a user (they sign in through SSO)."""
        need(p, "users:manage")
        if "@" not in str(body.get("email", "")):
            raise HTTPException(422, "email required")
        if directory.open_mode():
            raise HTTPException(409, "This server has no login yet (open mode). Adding a user here would lock "
                                     "everyone out until SSO is set up. Set up SSO (TDN_OIDC_ISSUER) or start the "
                                     "server with TDN_API_KEYS first.")
        roles = body.get("roles") or {}
        if not isinstance(roles, dict):
            raise HTTPException(422, "roles must be an object of project: role")
        from ..enterprise.rbac import ROLES
        bad = {r for r in roles.values() if r is not None and r not in ROLES}
        if bad or body.get("org_role", "member") not in ("owner", "member"):
            raise HTTPException(422, f"unknown role(s) {sorted(map(str, bad)) or body.get('org_role')}")
        u = directory.upsert_user(body["email"], body.get("name"), body.get("org_role", "member"))
        for project, role in roles.items():
            directory.set_membership(u["id"], project, role)
        return u

    def no_lockout() -> None:
        if directory.open_mode():
            raise HTTPException(409, "This server has no login yet (open mode). Creating the first key or user here "
                                     "would lock everyone else out. Start the server with an owner key instead, "
                                     "e.g. TDN_API_KEYS=<a long secret> (or set up SSO), then create keys with it.")

    @api.get("/admin/keys", tags=["admin"])
    def list_keys(project: Optional[str] = None, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "keys:manage", project)
        return {"keys": [k for k in directory.list_keys(project) if visible(p, k["project"])]}

    @api.post("/admin/keys", tags=["admin"])
    def create_key(body: KeyIn, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "keys:manage", body.project)
        no_lockout()
        try:
            return directory.create_key(body.project, body.role, body.name, actor(p))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @api.delete("/admin/keys/{key_id}", tags=["admin"])
    def revoke_key(key_id: DbId, p: Principal = Depends(principal)) -> Dict[str, Any]:
        rows = store.query("SELECT project FROM api_keys WHERE id=?", (key_id,))
        if not rows:
            raise HTTPException(404, "key not found")
        need(p, "keys:manage", rows[0]["project"])
        directory.revoke_key(key_id)
        return {"revoked": key_id}

    @api.get("/admin/audit", tags=["admin"])
    def audit_log(project: Optional[str] = None, actor_: Optional[str] = Query(None, alias="actor"),
                  limit: int = Query(100, ge=1, le=1000), before_seq: Optional[int] = Query(None, ge=0, le=INT64),
                  verify: bool = True, p: Principal = Depends(principal)) -> Dict[str, Any]:
        need(p, "audit:read")
        return audit.page(project, actor_, limit, before_seq, verify=verify)

    return api


def auth_router(directory, audit, oidc) -> APIRouter:
    api = APIRouter()

    @api.get("/auth/oidc/login", tags=["auth"])
    def oidc_login():
        if oidc is None:
            raise HTTPException(404, "SSO is not configured (set TDN_OIDC_ISSUER)")
        url, state = oidc.login_url()
        resp = RedirectResponse(url, status_code=302)
        # Bind the login to this browser: the callback must come back with the same cookie,
        # so a callback URL started by someone else cannot sign this browser in (login CSRF).
        resp.set_cookie("tdn_oidc_state", state, httponly=True, samesite="lax", max_age=600,
                        secure=os.environ.get("TDN_PUBLIC_URL", "").startswith("https"))
        return resp

    @api.get("/auth/oidc/callback", tags=["auth"])
    def oidc_callback(request: Request, code: str = "", state: str = "", error: Optional[str] = None):
        if oidc is None:
            raise HTTPException(404, "SSO is not configured")
        ip = request.client.host if request.client else None
        if error:
            audit.append("unauthenticated", "sso login", outcome="denied", ip=ip, detail={"error": error})
            raise HTTPException(401, f"identity provider returned {error}")
        if not state or request.cookies.get("tdn_oidc_state") != state:
            audit.append("unauthenticated", "sso login", outcome="denied", ip=ip, detail={"error": "state mismatch"})
            raise HTTPException(401, "login state does not match this browser; start again at /auth/oidc/login")
        try:
            ident = oidc.callback(code, state)
        except SSOError as exc:
            audit.append("unauthenticated", "sso login", outcome="denied", ip=ip, detail={"error": str(exc)})
            raise HTTPException(401, str(exc)) from exc
        org_role = ident["org_role"] if ident["owner_mapped"] else ("owner" if ident["org_role"] == "owner" else None)
        user = directory.upsert_user(ident["email"], ident["name"], org_role, ident["subject"])
        for project in ident["managed_projects"]:  # IdP groups are the source of truth for mapped projects
            directory.set_membership(user["id"], project, ident["roles"].get(project))
        token = directory.sessions.issue(user["id"], user["email"])
        audit.append(user["email"], "sso login", ip=ip, detail={"groups": ident["groups"]})
        resp = RedirectResponse("/", status_code=302)
        resp.delete_cookie("tdn_oidc_state")
        resp.set_cookie("tdn_session", token, httponly=True, samesite="lax",
                        secure=os.environ.get("TDN_PUBLIC_URL", "").startswith("https"),
                        max_age=directory.sessions.ttl)
        return resp

    @api.post("/auth/logout", tags=["auth"])
    def logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie("tdn_session")
        return resp

    return api
