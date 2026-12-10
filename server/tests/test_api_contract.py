"""Regression tests for async request work and the generated HTTP response contract."""
import asyncio
import subprocess
import sys
from pathlib import Path
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient

from tracedown_server.api import create_app, ingest
from tracedown_server.storage import SQLiteStore

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("operation", ["parse", "pipeline", "audit"])
def test_slow_import_work_does_not_block_healthcheck(monkeypatch, operation):
    app = create_app(SQLiteStore(":memory:"), api_keys=["owner"], queue=False, cache=None)
    app.state.read_only = False
    sample = (ROOT / "examples" / "imports" / "langfuse-trace.json").read_bytes()

    async def exercise():
        entered = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        target, method = {
            "parse": (ingest, "parse_text"),
            "pipeline": (app.state.pipeline, "process_spans"),
            "audit": (app.state.audit, "append"),
        }[operation]
        original = getattr(target, method)

        def slow(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), f"{operation} blocked the event loop"
            return original(*args, **kwargs)

        monkeypatch.setattr(target, method, slow)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            task = asyncio.create_task(client.post("/api/v1/import", content=sample,
                                                   headers={"Authorization": "Bearer owner"}))
            try:
                await asyncio.wait_for(entered.wait(), timeout=3)
                health = await asyncio.wait_for(client.get("/healthz"), timeout=3)
                assert health.status_code == 200
                assert not task.done()
            finally:
                release.set()
                result = await task
        assert result.status_code == 200
        assert result.json()["runs"][0]["trace_id"]

    asyncio.run(exercise())
    entry, = app.state.audit.list()
    assert (entry["action"], entry["outcome"]) == ("POST /api/v1/import", "ok")


def test_generated_types_match_core_response_models():
    app = create_app(SQLiteStore(":memory:"), queue=False, cache=None)
    paths = app.openapi()["paths"]
    for path, method, model in (
        ("/api/v1/runs", "get", "RunList"),
        ("/api/v1/runs/{trace_id}", "get", "RunDetail"),
        ("/api/v1/runs/{trace_id}/analyze", "post", "Report"),
        ("/api/v1/runs/{trace_id}/replay", "post", "ReplayPlan"),
    ):
        success = paths[path][method]["responses"]["200"]["content"]["application/json"]["schema"]
        assert success == {"$ref": f"#/components/schemas/{model}"}

    check = subprocess.run([sys.executable, str(ROOT / "server" / "scripts" / "generate_api_types.py"), "--check"],
                           capture_output=True, text=True, encoding="utf-8")
    assert check.returncode == 0, check.stderr


def test_core_responses_preserve_missing_and_null_fields():
    store = SQLiteStore(":memory:")
    app = create_app(store, queue=False, cache=None)
    client = TestClient(app)
    sample = (ROOT / "examples" / "imports" / "langfuse-trace.json").read_bytes()
    trace_id = client.post("/api/v1/import", content=sample).json()["runs"][0]["trace_id"]
    url = f"/api/v1/runs/{trace_id}"

    legacy = store.get_findings(trace_id)
    legacy.pop("fault")
    legacy["root_cause"].pop("score")
    store.put_findings(trace_id, legacy, 0)

    summary, = client.get("/api/v1/runs").json()["runs"]
    assert summary["fault"] is None and summary["root_cause"] == legacy["root_cause"]
    assert "profile" not in summary and "attributes" not in summary
    detail = client.get(url).json()
    assert "root_cause" not in detail["run"]
    assert detail["findings"] == legacy
    assert detail["tree"]
    assert all(("cost_usd" in span) == (span["kind"] == "llm") for span in detail["spans"])

    plan = client.post(f"{url}/replay", json={"mode": "exact", "overrides": {"example": None}}).json()
    assert plan["from_step"] is None and plan["overrides"] == {"example": None}
    assert plan["source_trace_id"] == trace_id

    store.put_spans("default", [{
        "trace_id": "incomplete", "span_id": "child", "parent_span_id": "pending-root",
        "name": "child", "kind": "tool", "start_time": 1,
    }])
    incomplete = client.get("/api/v1/runs/incomplete").json()
    assert incomplete["run"] is None and incomplete["findings"] is None
    assert len(incomplete["spans"]) == 1 and incomplete["tree"] == []
