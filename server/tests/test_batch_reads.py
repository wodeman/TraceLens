from copy import deepcopy
from unittest.mock import Mock

import agent_tracedown as tdn
from fastapi.testclient import TestClient

from tracedown_server.api import create_app
from tracedown_server.api.views import build_graph, merge_graphs
from tracedown_server.enterprise.clickhouse import ClusterRouter, with_clickhouse_spans
from tracedown_server.storage import SQLiteStore


def _record(store, project, tool, *, started_at=None, **attrs):
    mem = tdn.MemoryExporter()
    tdn.init(exporter=mem)
    with tdn.run("Bot", **attrs) as run:
        tdn.tool_call(tool, {}, lambda: "ok")
    if started_at is not None:
        for span in mem.spans:
            span["start_time"] = started_at + span["attributes"]["tdn.step"]
            span["end_time"] = span["start_time"] + 1
    store.put_spans(project, mem.spans)
    return run.trace_id


def test_relational_batch_reads_match_single_reads():
    store = SQLiteStore(":memory:")
    a = _record(store, "a", "one")
    b = _record(store, "b", "two")
    store.put_findings(a, {"root_cause": {"category": "test"}}, 0)
    ids = [b, a, a, *(f"{i:032x}" for i in range(1997))]
    assert store.get_spans_batch(iter(ids)) == {t: store.get_spans(t) for t in (a, b)}
    assert store.get_findings_batch(iter(ids)) == {a: store.get_findings(a)}
    assert store.get_spans_batch([]) == store.get_findings_batch([]) == {}


def test_list_and_graph_batch_only_visible_traces_and_keep_graph_cache_isolated(monkeypatch):
    store = SQLiteStore(":memory:")
    a = _record(store, "a", "first", started_at=10)
    hidden = _record(store, "b", "other", started_at=20)
    recent = _record(store, "a", "second", started_at=30)
    _record(store, "a", "replay", started_at=40, **{"tdn.replay.of": a})
    cause, fault = {"category": "test"}, {"verdict": "test"}
    store.put_findings(recent, {"root_cause": cause, "fault": fault}, 0)
    expected_graph = merge_graphs([build_graph(store.get_spans(t)) for t in (recent, a)], runs=2)

    find_batch = Mock(wraps=store.get_findings_batch)
    span_batch = Mock(wraps=store.get_spans_batch)
    find_one = Mock(side_effect=AssertionError("per-trace finding read"))
    span_one = Mock(side_effect=AssertionError("per-trace span read"))
    monkeypatch.setattr(store, "get_findings_batch", find_batch)
    monkeypatch.setattr(store, "get_spans_batch", span_batch)
    monkeypatch.setattr(store, "get_findings", find_one)
    monkeypatch.setattr(store, "get_spans", span_one)

    class Cache:
        def __init__(self):
            self.data = {}

        def event_bus(self):
            return None

        def get_or_set(self, name, fn, *, project, args, ttl):
            key = (name, project, args)
            if key not in self.data:
                self.data[key] = fn()
            return deepcopy(self.data[key])

    app = create_app(store=store, api_keys=["bootstrap"], queue=False, cache=Cache())
    client = TestClient(app)
    viewers = {p: {"Authorization": "Bearer " + app.state.directory.create_key(p, "viewer")["key"]}
               for p in ("a", "b")}

    response = client.get("/api/v1/runs", params={"limit": 3, "offset": 1}, headers=viewers["a"])
    assert response.status_code == 200
    runs = response.json()["runs"]
    assert [r["trace_id"] for r in runs] == [recent, a]
    assert runs[0]["root_cause"] == cause and runs[0]["fault"] == fault
    assert runs[1]["root_cause"] is None and runs[1]["fault"] is None
    assert all("profile" not in r and "attributes" not in r for r in runs)
    find_batch.assert_called_once_with([recent, a])
    find_one.assert_not_called()

    url = "/api/v1/agents/Bot/graph"
    assert client.get(url, headers=viewers["a"]).json() == expected_graph
    span_batch.assert_called_once_with((recent, a))
    other = client.get(url, headers=viewers["b"]).json()
    assert other["runs"] == 1
    assert [n["id"] for n in other["nodes"]] == ["agent:Bot", "tool:other"]
    span_batch.assert_called_with((hidden,))
    assert client.get(url, headers=viewers["a"]).json() == expected_graph
    assert span_batch.call_count == 2
    assert client.get(url, params={"project": "b"}, headers=viewers["a"]).status_code == 403
    span_one.assert_not_called()


def test_clickhouse_batch_reads_warm_and_cold_routes(chdb_client, monkeypatch):
    router = ClusterRouter({"clusters": {"us": {"database": "batch_us"}, "eu": {"database": "batch_eu"}},
                            "routes": {"eu": "eu"}}, client_factory=lambda _: chdb_client)
    store = with_clickhouse_spans(SQLiteStore(":memory:"), router)
    us = _record(store, "us", "one")
    eu = _record(store, "eu", "two")
    another = _record(store, "eu", "three")
    store.put_findings(eu, {"root_cause": None}, 0)
    expected = {t: store.get_spans(t) for t in (us, eu, another)}
    # An exporter retry must not duplicate spans, and other replicas may have no routing entry.
    store.put_spans("eu", expected[eu])
    router._trace_home.pop(eu)
    router._trace_home.pop(us)
    query = Mock(wraps=chdb_client.query)
    monkeypatch.setattr(chdb_client, "query", query)
    assert store.get_spans_batch([us, eu, another, eu, "missing"]) == expected
    assert query.call_count == 2
    assert store.get_findings_batch([us, eu]) == {eu: store.get_findings(eu)}
