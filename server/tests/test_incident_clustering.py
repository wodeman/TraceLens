"""Cross-worker grouping, lifecycle, and compatibility on either metadata backend."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tracedown_server import incidents
from tracedown_server.api import create_app
from tracedown_server.storage import SQLiteStore

MIN = 60_000_000_000


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=1_800_000_000_000_000_000)
    monkeypatch.setattr(incidents, "time", SimpleNamespace(time_ns=lambda: state.now))
    return state


@pytest.fixture
def store():
    db = SQLiteStore()
    db.ensure_schema(incidents.SCHEMA)
    return db


def sample(tid, title, agent="Bot", tool="search", category="tool_failure"):
    report = {"trace_id": str(tid), "agent": agent,
              "root_cause": {"span_id": "s", "category": category, "title": title}}
    span = {"span_id": "s", "kind": "tool", "attributes": {"gen_ai.tool.name": tool}}
    return report, [span]


def add(store, tid, title="search() failed: HTTP 403", *, project="p", at=None, **params):
    return incidents.record(store, project, *sample(tid, title, **params), at_ns=at)


def test_template_generalizes_across_connections_and_preserves_id(tmp_path):
    path = str(tmp_path / "incidents.sqlite")
    a, b = SQLiteStore(path), SQLiteStore(path)
    for store in (a, b):
        store.ensure_schema(incidents.SCHEMA)
    first = add(a, "a", "upstream worker amber returned an invalid payload")["incident"]
    second = add(b, "b", "upstream worker indigo returned an invalid payload")["incident"]
    third = add(a, "c", "upstream worker teal returned an invalid payload")["incident"]
    assert first["id"] == second["id"] == third["id"]
    assert first["signature"] == third["signature"]
    assert third["template"] == "upstream worker <*> returned an invalid payload"
    assert third["run_count"] == 3
    assert incidents.list_incidents(b)[0]["template"] == third["template"]


def test_concurrent_first_arrivals_choose_one_cluster(tmp_path):
    path = str(tmp_path / "race.sqlite")
    a, b = SQLiteStore(path), SQLiteStore(path)
    for store in (a, b):
        store.ensure_schema(incidents.SCHEMA)

    def submit(i):
        name = ("rose", "amber", "indigo", "jade")[i % 4]
        return add((a, b)[i % 2], i, f"lookup worker {name} failed to connect")

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(submit, range(12)))
    assert sum("incident.opened" in r["events"] for r in results) == 1
    assert len({r["incident"]["id"] for r in results}) == 1
    assert incidents.list_incidents(a)[0]["run_count"] == 12


@pytest.mark.parametrize("left,right", [
    ("HTTP 403", "HTTP 500"), ("code=E1001", "code=E1002"),
    ("PermissionError", "ConnectionError"), ("read", "write"),
    ("accepted", "denied"),
    ("above threshold", "below threshold"), ("reason AUTHORIZED", "reason REVOKED"),
    ("expected 'open' got 'closed'", "expected 'closed' got 'open'"),
    ("预期“借” 实际“贷”", "预期“贷” 实际“借”"),
])
def test_strong_evidence_blocks_near_identical_templates(store, left, right):
    def item(tid, value):
        return add(store, tid, f"checkout worker returned a response with {value} for order 123")["incident"]
    assert item(1, left)["id"] != item(2, right)["id"]


def test_scope_and_short_messages_do_not_collapse(store):
    rows = [add(store, "x", "wrong refund", **scope)["incident"] for scope in
            ({}, {"tool": "pay"}, {"agent": "Alice"}, {"project": "other"}, {"category": "wrong_tool"})]
    rows.append(add(store, "y", "wrong currency")["incident"])
    assert len({r["id"] for r in rows}) == len(rows)


def test_arbitrary_quoted_payload_is_not_an_operation(store):
    first = add(store, 1, "expected 'secret value' but got 'new order'")["incident"]
    second = add(store, 2, "expected 'other value' but got 'late order'")["incident"]
    assert first["id"] == second["id"]
    assert first["template"] == "expected <v> but got <v>"


@pytest.mark.parametrize("one,two", [
    ("HTTP 200 code=AUTH-317", "登录失败 [AUTH-317]"),
    ("ReadTimeout: 2.3 seconds", "连接已建立，读取时出现 ReadTimeout"),
    ("HTTP 401: refresh token expired", "POST /login 返回 401，令牌已过期"),
])
def test_specific_tool_faults_can_bridge_wording_but_never_tool_boundaries(store, one, two):
    first = add(store, "a", one)["incident"]["id"]
    assert add(store, "b", two)["incident"]["id"] == first
    assert add(store, "c", two, tool="other")["incident"]["id"] != first


@pytest.mark.parametrize("one,two", [
    ("HTTP 401: token expired", "HTTP 401: token has not expired"),
    ("HTTP 403: IP block", "HTTP 403: invalid signature"),
    ("HTTP 409 code=AUTH-317", "HTTP 503 code=AUTH-317"),
    ("ValueError: path", "ValueError: date"),
    ("code=INV-17 above threshold", "code=INV-17 below threshold"),
    ("read rejected with code=INV-17", "write rejected with code=INV-17"),
    ("code=INV-17 expected 'debit'", "code=INV-17 expected 'credit'"),
    ("request rejected because window opens at 10:00", "request rejected because window closed at 10:00"),
])
def test_ambiguous_or_conflicting_tool_errors_keep_their_context(store, one, two):
    assert add(store, "a", one)["incident"]["id"] != add(store, "b", two)["incident"]["id"]


@pytest.mark.parametrize("one,two", [
    ("timed out during TCP handshake", "请求发出前建连超时"),
    ("ReadTimeout while waiting for data", "已连接，等待响应超时"),
    ("SQLSTATE 23505", "插入失败，主键重复"),
    ("disk full, cannot persist job", "磁盘空间不足，写入中断"),
    ("SSL certificate expired", "证书已过期"),
    ("cannot import: file not found", "加载失败，找不到文件"),
    ("HTTP 403 invalid signature", "签名不匹配，HTTP 403"),
    ("HTTP 404: object missing", "HTTP 404，对象不存在"),
    ("reason=PAYLOAD_TOO_LARGE", "文件体积超限"),
    ("code=ERR_SYNC_45 retry failed", "远端报错 code=ERR_SYNC_45"),
    ("HTTP 422 validation failed code=FORM-729", "表单提交失败，错误码 FORM-729，HTTP 422"),
    ("SMTP reply: 550 5.7.1 blocked", "发送失败（550 5.7.1）"),
    ("Failed: UnknownHostException", "域名解析失败"),
    ("SQLSTATE 23502", "写入时违反非空约束"),
    ("Cannot write: [Errno 28] no space left on device", "存储写入失败 ENOSPC"),
    ("BIZ-901: upstream failed", "操作未完成（BIZ-901）"),
])
def test_bilingual_match_is_order_independent_and_project_local(store, one, two):
    for idx, (left, right) in enumerate(((one, two), (two, one))):
        project = f"workspace{idx}"
        a = add(store, f"a{idx}", left, project=project)["incident"]
        b = add(store, f"b{idx}", right, project=project)["incident"]
        assert a["id"] == b["id"] and b["run_count"] == 2
        assert a["template"] == b["template"]
    assert len(incidents.list_incidents(store)) == 2


@pytest.mark.parametrize("first,second", [
    ("HTTP 403: signature mismatch", "HTTP 403: token expired"),
    ("HTTP 401: token expired", "HTTP 403: token expired"),
    ("read file: permission denied", "write file: permission denied"),
    ("token expired", "令牌未过期"),
    ("ConnectTimeout", "读取超时"),
    ("certificate expired", "token expired"),
    ("duplicate key", "foreign key violation"),
    ("payload too large", "图片像素超限"),
    ("disk full", "disk full and certificate expired"),
    ("code=E7341 disk full", "code=E7342 disk full"),
    ("code=E7341 disk full", "code=E7341 token expired"),
    ("code=SYNC-31 disk full", "code=SYNC-31 token expired"),
    ("code=VALIDATION_ERROR name", "code=VALIDATION_ERROR age"),
    ("550 5.7.1 failure", "550 5.1.1 failure"),
    ("HTTP 403 link expired", "HTTP 403 access denied"),
    ("SocketTimeoutException on read", "SocketTimeoutException on connect"),
    ("SQLSTATE 23503", "SQLSTATE 23502"),
    ("read timeout", "read timeout and connect timeout"),
    ("ReadTimeout: certificate expired", "ReadTimeout: token expired"),
    ("code=INF-121 token expired and disk full", "code=INF-121 certificate expired and disk full"),
    ("code=E7341 expected 'read'", "code=E7341 expected 'write'"),
    ("request timeout", "task timed out"),
])
def test_bilingual_match_keeps_cause_direction_and_identifiers(store, first, second):
    assert add(store, "a", first)["incident"]["id"] != add(store, "b", second)["incident"]["id"]


def test_semantic_scope_requires_one_named_tool_and_agent(store):
    for scope in ({"tool": None}, {"agent": None}, {"category": "wrong_tool"}):
        assert add(store, "a", "连接超时", **scope)["incident"]["id"] != \
            add(store, "b", "ConnectTimeout", **scope)["incident"]["id"]


def test_semantic_adoption_keeps_public_id_and_signature(store, clock):
    # Signature and existing template for this example at revision 6ffc6c8.
    signature = "v2:6a8c904a461b21d67455094ed2b5c500c7278fd59a752c63d7a61ead9c5e3a80"
    iid = store.execute("INSERT INTO incidents(project, signature, agent, category, target, title, root_cause, "
                        "first_seen, last_seen, run_count) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        ("p", signature, "Bot", "tool_failure", "search", "Old timeout",
                         "ReadTimeout waiting for data", clock.now, clock.now, 1))
    store.execute("INSERT INTO incident_runs(incident_id, trace_id, at) VALUES (?,?,?)", (iid, "first", clock.now))
    store.execute("INSERT INTO incident_templates(incident_id,scope,token_count,branch,tokens) VALUES (?,?,?,?,?)",
                  (iid, "old-scope", 1, "old-branch", '["ReadTimeout"]'))
    incidents.set_status(store, iid, "resolved")
    clock.now += MIN
    assert add(store, "second", "ReadTimeout waiting for data")["events"] == ["incident.regressed"]
    row = add(store, "third", "连接已建立，读取超时")["incident"]
    assert row["id"] == iid and row["signature"] == signature
    assert row["regressions"] == 1 and row["run_count"] == 3
    assert row["template"] == "read timeout"


def test_natural_language_template_does_not_invent_a_machine_code(store):
    row = add(store, "x", "disk full")["incident"]
    assert row["template"] == "disk capacity"
    assert "ENOSPC" not in row["root_cause"]


@pytest.mark.parametrize("code,suffix", [("23505", "key"), ("23503", "fkey")])
def test_same_sqlstate_preserves_violated_constraint(store, code, suffix):
    first = add(store, 1, f'SQLSTATE {code}: constraint "orders_region_{suffix}"')["incident"]
    other = add(store, 2, f'SQLSTATE {code}: constraint "orders_carrier_{suffix}"')["incident"]
    again = add(store, 3, f"写入失败 {code} on orders_region_{suffix}")["incident"]
    assert first["id"] == again["id"] != other["id"]
    assert "orders_region" not in first["template"]


def test_constraint_name_isolated_from_rejected_value(store):
    first = add(store, 1, 'SQLSTATE 23505 constraint "uq_login" value "one"')["incident"]
    again = add(store, 2, 'SQLSTATE 23505 constraint "uq_login" value "another_key"')["incident"]
    other = add(store, 3, 'SQLSTATE 23505 constraint "uq_handle" value "one"')["incident"]
    assert first["id"] == again["id"] != other["id"]


def test_late_correction_replaces_assignment_and_expires_empty_incident(store, clock):
    old = add(store, "x")["incident"]
    report, spans = sample("x", "search() failed: HTTP 500")
    with store.transaction(["x"]) as tx:
        new = incidents.reconcile(tx, "p", "x", report, spans, clock.now)["incident"]
    assert new["id"] != old["id"] and new["runs_5m"] == 1
    cleared = incidents.get(store, old["id"])
    assert cleared["status"] == "resolved" and cleared["runs_1h"] == 0
    assert cleared["activity"] == "quiet" and cleared["run_count"] == 0


def test_rollback_does_not_publish_partial_template(store, clock):
    original = add(store, "a", "backend worker amber failed to connect")["incident"]
    with pytest.raises(RuntimeError):
        with store.transaction(["b"]) as tx:
            pending = incidents.reconcile(tx, "p", "b", *sample("b", "backend worker teal failed to connect"),
                                          clock.now)
            assert "<*>" in pending["incident"]["template"]
            raise RuntimeError("rollback")
    assert incidents.get(store, original["id"], with_timeline=False) == original


def test_real_pipeline_groups_into_distinct_regression_cases(store, clock):
    from tracedown_server.pipeline import Pipeline
    from tracedown_server import regression
    pipeline = Pipeline(store)
    store.ensure_schema(regression.SCHEMA)

    def trace(tid, worker, code):
        root = {"trace_id": tid, "span_id": "1" * 16, "parent_span_id": None,
                "kind": "agent", "name": "Bot", "start_time": clock.now, "end_time": clock.now + 100,
                "status": {"code": "OK", "message": ""}, "attributes": {"tdn.step": 0}}
        child = {**root, "span_id": "2" * 16, "parent_span_id": root["span_id"], "name": "lookup",
                 "kind": "tool", "attributes": {"tdn.step": 1, "gen_ai.tool.name": "lookup"},
                 "status": {"code": "ERROR", "message": f"worker {worker} failed with HTTP {code}"}}
        return pipeline.process_spans("shop", [root, child])["incidents"][0]

    first = trace("a"*32, "red", 403)
    assert trace("b"*32, "blue", 403) == first
    second = trace("c"*32, "red", 500)
    assert second != first
    cases = regression.suite(store, "shop", "Bot")["cases"]
    assert [(c["incident_id"], c["occurrences"]) for c in cases] == [(first, 2), (second, 1)]
    incidents.set_status(store, first, "resolved")
    assert len(regression.suite(store, "shop", "Bot")["cases"]) == 2


def test_legacy_reuse_requires_same_semantics(store):
    iid = store.execute("INSERT INTO incidents(project, signature, agent, category, target, title, root_cause, "
                        "first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?,?)",
                        ("p", "tool_failure | Bot | search | search() failed: HTTP <n>", "Bot", "tool_failure",
                         "search", "legacy", "search() failed: HTTP 403", 1, 1))
    assert add(store, "new", "search() failed: HTTP 500")["incident"]["id"] != iid
    assert add(store, "original")["incident"]["id"] == iid
    assert len(incidents.list_incidents(store)) == 2


def test_rolling_windows_decay_without_another_write_and_re_escalate(store, clock):
    events = []
    for i in range(25):
        rec = add(store, i)
        events.extend(rec["events"])
        if i == 0:
            assert rec["incident"]["activity"] == "sporadic"
        if i == 9:
            assert rec["incident"]["activity"] == "burst" and rec["incident"]["severity"] == "high"
    assert events == ["incident.opened"] + ["incident.escalated"] * 3
    inc = rec["incident"]
    assert inc["severity"] == "critical" and inc["runs_5m"] == 25
    clock.now += 5 * MIN
    row = incidents.get(store, inc["id"])
    assert (row["activity"], row["severity"], row["runs_5m"], row["runs_1h"]) == ("recurring", "high", 0, 25)
    clock.now += 55 * MIN
    row = incidents.list_incidents(store)[0]
    assert (row["severity"], row["activity"], row["runs_1h"], row["run_count"]) == ("low", "quiet", 0, 25)
    for i in range(5):
        rec = add(store, 50+i)
    assert rec["events"] == ["incident.escalated"]
    assert rec["incident"]["severity"] == "medium"


def test_window_counts_and_corrections_are_idempotent(store, clock):
    for i in range(5):
        inc = add(store, i)["incident"]
    assert inc["severity"] == "medium"
    assert not add(store, 4)["events"]
    assert not add(store, 4, at=clock.now - 61 * MIN)["events"]
    assert add(store, 5, at=clock.now + MIN)["incident"]["runs_1h"] == 4
    inc = incidents.get(store, inc["id"])
    assert inc["run_count"] == 6 and inc["severity"] == "low"
    assert sum(e["kind"] == "escalated" for e in inc["timeline"]["events"]) == 1


def test_silent_and_sustained_failures_use_the_hour_window(store, clock):
    assert add(store, "silent", "claim unsupported", category="hallucination")["incident"]["severity"] == "medium"
    for i in range(50):
        inc = add(store, i, at=clock.now-i*MIN)["incident"]
    assert (inc["activity"], inc["severity"], inc["runs_5m"], inc["runs_1h"]) == ("recurring", "critical", 5, 50)
    clock.now += 61*MIN
    assert all(i["severity"] == "low" for i in incidents.list_incidents(store))


def test_old_backfill_and_duplicate_do_not_reopen_resolved_incident(store, clock):
    inc = add(store, "a")["incident"]
    incidents.set_status(store, inc["id"], "resolved")
    clock.now += MIN
    assert not add(store, "a", at=clock.now-MIN)["events"]
    late = add(store, "b", at=clock.now-2*MIN)
    assert late["events"] == [] and late["incident"]["status"] == "resolved"
    regression = add(store, "c")
    assert regression["events"] == ["incident.regressed"]
    assert regression["incident"]["regressions"] == 1 and regression["incident"]["status"] == "open"
    assert not add(store, "c")["events"]


def test_api_exposes_current_template_and_time_window(store, clock):
    with TestClient(create_app(store, queue=False, cache=None, api_keys=[])) as c:
        for i in range(10):
            add(store, i, f"HTTP 503 on order {i} in queue")
        inc = c.get("/api/v1/incidents").json()["incidents"][0]
        assert inc["activity"] == "burst" and inc["runs_5m"] == 10 and "503" in inc["template"]
        clock.now += 61 * MIN
        detail = c.get("/api/v1/incidents/" + str(inc["id"])).json()
        assert detail["activity"] == "quiet" and detail["runs_1h"] == 0
        assert detail["template"] == inc["template"] and detail["regressions"] == 0
