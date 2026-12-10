"""Analysis and side effects follow the latest complete trace snapshot."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
from time import time_ns
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from tracedown_server import incidents, pipeline
from tracedown_server.api import create_app
from tracedown_server.storage import SQLiteStore


@pytest.fixture
def spans():
    start = time_ns()
    root = {
        "trace_id": "a" * 32, "span_id": "1" * 16, "parent_span_id": None,
        "kind": "agent", "name": "Bot", "start_time": start, "end_time": start + 10_000_000,
        "status": {"code": "OK", "message": ""}, "attributes": {"tdn.step": 0},
    }
    child = {
        **root, "span_id": "2" * 16, "parent_span_id": root["span_id"], "kind": "tool", "name": "search",
        "start_time": start + 1, "status": {"code": "ERROR", "message": "service unavailable"},
        "attributes": {"tdn.step": 1, "gen_ai.tool.name": "search"},
    }
    return root, child


@pytest.mark.parametrize("root_first", [True, False])
def test_late_root_or_child_reanalyzes_once(spans, monkeypatch, root_first):
    store = SQLiteStore()
    ingest = pipeline.Pipeline(store)
    analyzer = Mock(wraps=pipeline.analyze)
    monkeypatch.setattr(pipeline, "analyze", analyzer)
    root, child = spans
    trace_id = root["trace_id"]
    first, second = (root, child) if root_first else (child, root)

    assert ingest.process_spans("demo", [first])["analyzed"] == []
    assert analyzer.call_count == int(root_first)
    assert (store.get_findings(trace_id) is not None) == root_first
    result = ingest.process_spans("demo", [second, second])
    assert result["accepted"] == 2 and result["analyzed"] == [trace_id]
    assert analyzer.call_count == 1 + int(root_first)
    assert store.get_findings(trace_id)["root_cause"]["span_id"] == child["span_id"]
    features = store.get_run(trace_id)["profile"]["features"]
    assert features["steps"] == 1 and features["outcome"] == "failure"


def test_clean_reanalysis_replaces_findings_and_detaches_incident(spans):
    store = SQLiteStore()
    app = create_app(store=store)
    client = TestClient(app)
    root, child = spans
    trace_id = root["trace_id"]
    path = f"/api/v1/runs/{trace_id}"
    store.put_spans("demo", [root])
    assert client.get(path).json()["findings"] is None

    ingest = app.state.pipeline
    incident_id, = ingest.process_spans("demo", [child])["incidents"]
    assert client.get(path).json()["findings"]["root_cause"]
    recovered = {**child, "status": {"code": "OK", "message": ""}}
    assert ingest.process_spans("demo", [recovered])["analyzed"] == []
    report = client.get(path).json()["findings"]
    assert report["findings"] == [] and report["root_cause"] is None
    incident = incidents.get(store, incident_id)
    assert incident["run_count"] == 0 and incident["affected_runs"] == []
    assert incident["status"] == "resolved"


def test_duplicate_and_same_cause_revisions_do_not_notify_or_resend(spans, monkeypatch):
    store = SQLiteStore()
    notifier = Mock()
    ingest = pipeline.Pipeline(store, notifier=notifier)
    ingest.forward = Mock()
    analyzer = Mock(wraps=pipeline.analyze)
    monkeypatch.setattr(pipeline, "analyze", analyzer)
    root, child = spans
    root["status"] = {"code": "ERROR", "message": "run failed"}
    trace_id = root["trace_id"]

    first = ingest.process_spans("demo", [root, root, child])
    incident_id, = first["incidents"]
    assert first["analyzed"] == [trace_id] and analyzer.call_count == 1
    incidents.set_status(store, incident_id, "resolved")
    duplicate = deepcopy([root, child])
    # JSON object key order does not change stored span data.
    duplicate[1]["attributes"] = dict(reversed(list(child["attributes"].items())))
    assert ingest.process_spans("demo", duplicate) == {
        "accepted": 2, "analyzed": [], "incidents": [], "drift": [],
    }
    assert analyzer.call_count == 1

    late = {**child, "span_id": "3" * 16, "kind": "decision", "name": "decision",
            "status": {"code": "OK", "message": ""}, "attributes": {"tdn.step": 2}}
    assert ingest.process_spans("demo", [late])["analyzed"] == [trace_id]
    assert analyzer.call_count == 2 and notifier.notify.call_count == 1
    assert incidents.get(store, incident_id)["status"] == "resolved"
    assert len(incidents.list_incidents(store, "demo")) == 1
    forwarded = [[s["span_id"] for s in args[0]] for args, _ in ingest.forward.call_args_list]
    assert forwarded == [[root["span_id"], child["span_id"]], [late["span_id"]]]


def test_changed_signature_reassigns_only_the_changed_trace(spans):
    store = SQLiteStore()
    notifier = Mock()
    ingest = pipeline.Pipeline(store, notifier=notifier)
    root, child = spans
    trace_id = root["trace_id"]
    old_id, = ingest.process_spans("demo", [root, child])["incidents"]
    sibling = "b" * 32
    assert ingest.process_spans("demo", [{**s, "trace_id": sibling} for s in spans])["incidents"] == [old_id]

    changed = {**child, "name": "lookup", "attributes": {"tdn.step": 1, "gen_ai.tool.name": "lookup"}}
    new_id, = ingest.process_spans("demo", [changed])["incidents"]
    assert old_id != new_id
    assert incidents.get(store, old_id)["affected_runs"] == [sibling]
    assert incidents.get(store, old_id)["run_count"] == 1
    assert incidents.get(store, new_id)["affected_runs"] == [trace_id]
    assert [args[0] for args, _ in notifier.notify.call_args_list] == ["incident.opened", "incident.opened"]


def test_drift_report_refreshes_at_same_cohort_size_without_repeat_alert(spans):
    from tracedown_server import drift

    store = SQLiteStore()
    notifier = Mock()
    ingest = pipeline.Pipeline(store, notifier=notifier, drift_min_runs=1)
    root, child = spans
    baseline = {**root, "attributes": {"tdn.release": "v1"}}
    baseline_tool = {**child, "status": root["status"]}
    ingest.process_spans("demo", [baseline, baseline_tool])

    candidate = {**root, "trace_id": "b" * 32, "start_time": root["start_time"] + 1000,
                 "attributes": {"tdn.release": "v2"}}
    same_tool = {**baseline_tool, "trace_id": candidate["trace_id"]}
    different_tool = {**same_tool, "name": "lookup", "attributes": {"gen_ai.tool.name": "lookup"}}
    ingest.process_spans("demo", [candidate, different_tool])
    assert drift.list_reports(store)[0]["verdict"] == "drift"
    ingest.process_spans("demo", [same_tool])
    assert drift.list_reports(store)[0]["verdict"] == "no_drift"
    ingest.process_spans("demo", [different_tool])
    assert drift.list_reports(store)[0]["verdict"] == "drift"
    assert [args[0] for args, _ in notifier.notify.call_args_list] == ["drift.detected"]


@pytest.mark.parametrize("latest_first", [False, True])
def test_stale_snapshot_cannot_publish_after_newer_span_write(tmp_path, spans, monkeypatch, latest_first):
    path = str(tmp_path / "shared.sqlite")
    first, second = SQLiteStore(path), SQLiteStore(path)
    notifier = Mock()
    old_worker = pipeline.Pipeline(first, notifier=notifier)
    new_worker = pipeline.Pipeline(second, notifier=notifier)
    root, child = spans
    trace_id = root["trace_id"]
    old_started, unblock_old = Event(), Event()
    new_started, unblock_new = Event(), Event()
    real_analyze = pipeline.analyze

    def paused(snapshot, blobs):
        if snapshot[-1]["status"]["code"] == "ERROR":
            old_started.set()
            assert unblock_old.wait(10)
        else:
            new_started.set()
            assert unblock_new.wait(10)
        return real_analyze(snapshot, blobs)

    monkeypatch.setattr(pipeline, "analyze", paused)
    corrected = {**child, "status": {"code": "OK", "message": ""}}
    with ThreadPoolExecutor(2) as threads:
        old = threads.submit(old_worker.process_spans, "demo", [root, child])
        try:
            assert old_started.wait(10)
            new = threads.submit(new_worker.process_spans, "demo", [corrected])
            assert new_started.wait(10)
            if latest_first:
                unblock_new.set()
                new.result(timeout=10)
            unblock_old.set()
            assert old.result(timeout=10)["analyzed"] == []
            if not latest_first:
                assert second.get_findings(trace_id) is None
                unblock_new.set()
                new.result(timeout=10)
        finally:
            unblock_old.set()
            unblock_new.set()
    assert second.get_findings(trace_id)["findings"] == []
    assert second.get_run(trace_id)["profile"]["features"]["root_cause"] is None
    assert incidents.list_incidents(second, "demo") == []
    notifier.notify.assert_not_called()


def test_failed_analysis_is_retried_without_reforwarding(spans, monkeypatch):
    store = SQLiteStore()
    ingest = pipeline.Pipeline(store)
    ingest.forward = Mock()
    real_analyze = pipeline.analyze
    analyzer = Mock(side_effect=[RuntimeError("analysis interrupted"), real_analyze(list(spans), {})])
    monkeypatch.setattr(pipeline, "analyze", analyzer)
    with pytest.raises(RuntimeError, match="analysis interrupted"):
        ingest.process_spans("demo", list(spans))
    assert ingest.process_spans("demo", list(spans))["analyzed"] == [spans[0]["trace_id"]]
    assert analyzer.call_count == 2 and ingest.forward.call_count == 1
