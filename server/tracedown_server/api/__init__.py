"""HTTP API.

* ``/v1/*``      ingest (TDN JSON and OTLP/HTTP JSON)
* ``/api/v1/*``  query, analysis, replay, claims, drift, incidents, analytics, admin
* ``/auth/*``    OpenID Connect single sign-on
* ``/metrics``   Prometheus

Every route checks a permission (see ``enterprise.rbac``) against the project the data
belongs to. State-changing calls and payload reads are written to the audit log.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .. import __version__, analytics as analytics_service
from ..cache import RateLimiter, cache_from_env, wrap_store
from ..enterprise import queue_from_env
from ..enterprise.audit import AuditLog
from ..enterprise.pii import PolicyEngine
from ..enterprise.rbac import Directory, Principal
from ..enterprise.sso import OIDC
from ..incidents import hooks
from ..pipeline import Pipeline
from ..storage import SQLiteStore
from . import analytics as analytics_routes
from . import enterprise, incidents, ingest, regression, runs
from .deps import actor
from .ingest import IMPORT_LIMIT as IMPORT_LIMIT, IMPORT_MAX_RUNS as IMPORT_MAX_RUNS
from .schemas import (
    INT64 as INT64, MAX_BODY_BYTES, MAX_SPANS_PER_REQUEST as MAX_SPANS_PER_REQUEST,
    BlobBatch as BlobBatch, DbId as DbId, Feedback as Feedback, HookIn as HookIn,
    KeyIn as KeyIn, ReplayRequest as ReplayRequest, RolesIn as RolesIn,
    SpanBatch as SpanBatch, SpanIn as SpanIn, StatusChange as StatusChange,
)

log = logging.getLogger("tracedown")
# The full web app, exported as static files (web/scripts/build-static.mjs) and shipped in the
# wheel. TDN_WEB_DIR points elsewhere; an empty value turns it off.
WEB = Path(os.environ.get("TDN_WEB_DIR", "") or Path(__file__).resolve().parent.parent / "web")
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HOST_HEADER = re.compile(r"^(?:\[([0-9a-f:.]+)\]|([a-z0-9.-]+))(?::\d{1,5})?$")
# The only writes a read-only server accepts: re-running the analysis of a run, and planning a replay.
_READ_ONLY_ALLOWED = re.compile(r"^/api/v1/runs/[^/]+/(analyze|replay)$")
NO_WEB_APP = ("Tracedown is running, but this copy has no web app built in. The API is at /api/v1 "
              "(documented at /docs).\n\nPackages from PyPI include the web app. In a source checkout, "
              "build it once with:  node web/scripts/build-static.mjs\nor run it separately: "
              "cd web && npm install && npm run dev\n")
READ_ONLY_MESSAGE = ("This is a read-only demo. To diagnose your own runs, install Tracedown: "
                     "pip install agent-tracedown-server && tracedown up")
_API_PREFIXES = ("api/", "v1/", "auth/", "healthz", "metrics", "docs", "redoc", "openapi.json")
_DETAIL_ROUTES = ("runs", "incidents")  # one prerendered page each, at <route>/_/


def _web_file(path: str) -> Optional[Path]:
    """Map a browser path to a file in the exported web app, or None."""
    parts = [p for p in path.split("/") if p not in ("", ".", "..")]
    if len(parts) >= 2 and parts[0] in _DETAIL_ROUTES:
        parts[1] = "_"  # /runs/<any id>/... -> /runs/_/...
    f = WEB.joinpath(*parts) if parts else WEB
    if f.is_dir():
        f = f / "index.html"
    elif not f.exists() and f.with_suffix(".html").exists():
        f = f.with_suffix(".html")
    try:
        f.resolve().relative_to(WEB.resolve())
    except ValueError:
        return None
    return f if f.is_file() else None


def web_available() -> bool:
    return os.environ.get("TDN_WEB_DIR", None) != "" and (WEB / "index.html").is_file()


def create_app(store: Optional[SQLiteStore] = None, api_keys: Optional[List[str]] = None,
               notifier_transport=None, oidc: Optional[OIDC] = None, queue=None,
               require_auth: Optional[bool] = None, cache: Any = "env") -> FastAPI:
    if store is None:
        from ..enterprise import storage_from_env
        path = os.environ.get("TDN_DB", "agent_tracedown.db")
        store = storage_from_env(path) or SQLiteStore(path)
    # TDN_REDIS_URL: shared read cache, live feed across replicas, shared ingest rate limits.
    cache = cache_from_env() if cache == "env" else cache
    store = wrap_store(store, cache)
    store.ensure_schema(analytics_service.SCHEMA)
    policies = PolicyEngine(store)
    notifier = hooks.Notifier(store, base_url=os.environ.get("TDN_PUBLIC_URL", ""),
                              **({"transport": notifier_transport} if notifier_transport else {}))
    pipeline = Pipeline(store, notifier=notifier, pii=policies, bus=cache.event_bus() if cache else None)
    limiter = RateLimiter(int(os.environ.get("TDN_INGEST_RATE_LIMIT", "0")), cache)

    def cached(name: str, fn, project: Optional[str] = None, args: tuple = (), ttl: int = 30):
        return cache.get_or_set(name, fn, project=project, args=args, ttl=ttl) if cache else fn()

    def rate_limit(p: Principal) -> None:
        if not limiter.allow(p.id):
            raise HTTPException(429, f"ingest rate limit: {limiter.per_minute} requests per minute")
    directory = Directory(store, static_keys=api_keys, require_auth=require_auth)
    audit = AuditLog(store)
    oidc = oidc if oidc is not None else OIDC.from_env()
    # queue=False forces inline processing; None reads TDN_KAFKA_BOOTSTRAP / TDN_QUEUE.
    ingest_queue = None if queue is False else queue if queue is not None else queue_from_env(pipeline.process_spans)

    app = FastAPI(title="Tracedown", version=__version__, description="The flight recorder for AI agents.")

    @app.exception_handler(sqlite3.OperationalError)
    async def sqlite_error(request: Request, exc: sqlite3.OperationalError):
        log.error("database error on %s %s: %s", request.method, request.url.path, exc)
        if "readonly" in str(exc):
            return JSONResponse(status_code=503, content={"detail": (
                "The database file cannot be written. If it is in a OneDrive, iCloud, Dropbox or Google Drive "
                "folder, the sync client may have locked it: restart with a local path, for example "
                "`tracedown up --db ~/.tracedown/tracedown.db`. Otherwise check the file's permissions.")})
        return JSONResponse(status_code=500, content={"detail": f"database error: {exc}"})

    @app.exception_handler(UnicodeEncodeError)
    @app.exception_handler(OverflowError)
    @app.exception_handler(RecursionError)
    async def bad_input(request: Request, exc: Exception):
        reason = {"UnicodeEncodeError": "text that is not valid Unicode (an unpaired surrogate)",
                  "OverflowError": "a number too large to store",
                  "RecursionError": "data nested too deeply"}[type(exc).__name__]
        return JSONResponse(status_code=422, content={"detail": f"The request contains {reason}."})

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception):
        log.exception("unexpected error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={
            "detail": f"Internal error ({type(exc).__name__}: {str(exc)[:200]}). The full error is in the server's log."})
    app.state.store, app.state.pipeline, app.state.directory, app.state.audit = store, pipeline, directory, audit
    app.state.cache = cache

    # Read-only mode, for a public demo: anyone can look and re-run the analysis, nobody can
    # write. `tracedown up --read-only` switches it on after loading the demo runs.
    app.state.read_only = os.environ.get("TDN_READ_ONLY") == "1"

    # While `tracedown up --read-only` loads its demo runs, only the loader (which knows this token)
    # gets in; everyone else waits for read-only mode, so nothing can be written in between.
    app.state.loading_token = None

    @app.middleware("http")
    async def read_only_guard(request: Request, call_next):
        path = request.url.path
        token = app.state.loading_token
        if token is not None and path != "/healthz" \
                and request.headers.get("authorization") != f"Bearer {token}":
            return JSONResponse({"detail": "Tracedown is starting up. Try again in a few seconds."},
                                status_code=503, headers={"Retry-After": "5"})
        if app.state.read_only:
            if path.startswith("/api/v1/admin/"):
                return JSONResponse({"detail": READ_ONLY_MESSAGE}, status_code=403)
            if request.method not in ("GET", "HEAD", "OPTIONS") and not _READ_ONLY_ALLOWED.match(path):
                return JSONResponse({"detail": READ_ONLY_MESSAGE}, status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def audit_mutations(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if app.state.read_only:
            return response  # nothing is written, and refused attempts must not fill the database
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and (path.startswith("/api/") or path.startswith("/auth/")):
            p = getattr(request.state, "principal", None)
            await run_in_threadpool(
                audit.append, actor(p) if p else "unauthenticated", f"{request.method} {path}",
                ip=request.client.host if request.client else None,
                outcome="ok" if response.status_code < 400 else f"http_{response.status_code}",
            )
        return response

    @app.middleware("http")
    async def body_limit(request: Request, call_next):
        """Refuse request bodies over TDN_MAX_BODY_MB (default 20 MB); /import has its own 5 MB limit."""
        if request.method in ("POST", "PUT", "PATCH"):
            size = request.headers.get("content-length")
            if size is not None and size.isdigit() and int(size) > MAX_BODY_BYTES:
                return JSONResponse({"detail": f"request body too large: {int(size) // 1024 // 1024} MB, the limit is "
                                               f"{MAX_BODY_BYTES // 1024 // 1024} MB (TDN_MAX_BODY_MB)"},
                                    status_code=413)
            if size is None:  # chunked: count as it arrives
                receive, seen = request._receive, [0]

                async def counted():
                    msg = await receive()
                    seen[0] += len(msg.get("body", b""))
                    if seen[0] > MAX_BODY_BYTES:
                        raise HTTPException(413, "request body too large")
                    return msg
                request._receive = counted
        return await call_next(request)

    # Open mode (no keys, no users) trusts whoever can reach the server. Two checks keep that to
    # the machine itself: a browser page from another site cannot send writes (Origin must match
    # Host), and when the server listens on localhost only, requests must name a local host, which
    # stops DNS rebinding. TDN_ALLOWED_HOSTS adds names (comma-separated); "*" turns the host check off.
    # TDN_BIND_HOST is set by `tracedown up` and `tracedown-server` to the address they listen on.
    app.state.allowed_hosts = LOCAL_HOSTS if os.environ.get("TDN_BIND_HOST", "") in LOCAL_HOSTS else None

    def _hostname(value: str) -> Optional[str]:
        """The host part of a Host header, or None when it is not a plain host[:port]."""
        m = _HOST_HEADER.match(value.strip().lower())
        return (m.group(1) or m.group(2)) if m else None

    @app.middleware("http")
    async def open_mode_guard(request: Request, call_next):
        if not await run_in_threadpool(directory.open_mode):
            return await call_next(request)
        host = request.headers.get("host", "")
        allowed = app.state.allowed_hosts
        extra = {h.strip().lower() for h in os.environ.get("TDN_ALLOWED_HOSTS", "").split(",") if h.strip()}
        if allowed is not None and "*" not in extra and _hostname(host) not in (set(allowed) | extra):  # None too
            return JSONResponse({"detail": f"Host {host!r} is not allowed. Open this server as localhost, or add "
                                           "the name to TDN_ALLOWED_HOSTS."}, status_code=421)
        origin = request.headers.get("origin")
        if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
            from urllib.parse import urlparse
            o = urlparse(origin)
            same = (o.netloc or "").lower() == host.lower()
            both_local = (o.hostname or "") in LOCAL_HOSTS and _hostname(host) in LOCAL_HOSTS  # `npm run dev`
            if origin == "null" or not (same or both_local):
                return JSONResponse({"detail": "Cross-site request refused: this server has no login, so it only "
                                               "accepts changes from its own pages."}, status_code=403)
        return await call_next(request)

    @app.get("/healthz", tags=["ops"])
    def healthz() -> Dict[str, Any]:
        return {"status": "ok", "version": __version__, "read_only": bool(app.state.read_only)}

    app.include_router(analytics_routes.metrics_router(store))
    app.include_router(enterprise.auth_router(directory, audit, oidc))
    app.include_router(ingest.router(store, pipeline, ingest_queue, rate_limit))
    app.include_router(runs.router(store, audit, pipeline, cached))
    app.include_router(ingest.import_router(store, pipeline, rate_limit))
    app.include_router(analytics_routes.router(store, cached))
    app.include_router(incidents.router(store, notifier))
    app.include_router(regression.router(store))
    app.include_router(enterprise.router(store, directory, audit, policies, oidc))
    if web_available():
        @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
        def web(path: str, request: Request):
            if path.startswith(_API_PREFIXES):
                raise HTTPException(404, "not found")
            if path and not path.endswith("/") and "." not in path.rsplit("/", 1)[-1]:
                query = ("?" + request.url.query) if request.url.query else ""
                # Leading slashes or backslashes would make "//evil.example" an off-site redirect.
                local = "/" + path.lstrip("/\\")
                return RedirectResponse(local + "/" + query, status_code=308)  # the export uses trailing slashes
            f = _web_file(path)
            if f is None:
                missing = WEB / "404.html"
                return FileResponse(missing, status_code=404) if missing.is_file() else \
                    PlainTextResponse("not found", status_code=404)
            # Hashed assets never change; pages must pick up a new build at once.
            cache = "public, max-age=31536000, immutable" if path.startswith("_next/static/") else "no-cache"
            return FileResponse(f, headers={"Cache-Control": cache})
    else:
        @app.get("/", include_in_schema=False)
        def index() -> PlainTextResponse:
            return PlainTextResponse(NO_WEB_APP)

    return app
