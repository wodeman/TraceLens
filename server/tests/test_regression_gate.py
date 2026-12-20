"""Exercise the release gate with real SDK replays and the normal ingest path."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

import agent_tracedown as tdn
from agent_tracedown.regression import run_case
from tracedown_server.api import create_app
from tracedown_server.storage import SQLiteStore

BASE = "/api/v1/regression"
SCOPE = {"project": "shop", "agent": "Support"}
HEADERS = {"Authorization": "Bearer owner"}


@pytest.fixture
def lab(monkeypatch):
    from agent_tracedown import tracer
    monkeypatch.setattr(tracer, "_config", tracer._config)
    app = create_app(SQLiteStore(), api_keys=["owner"], queue=False, cache=None)
    app.state.read_only = False
    mem = tdn.MemoryExporter()
    tdn.init(project="shop", exporter=mem)
    with TestClient(app, headers=HEADERS) as client:
        yield client, mem


def ingest(lab, project="shop"):
    c, mem = lab
    pipeline = c.app.state.pipeline
    pipeline.process_blobs(project, mem.blobs)
    pipeline.process_spans(project, mem.spans)
    mem.clear()


def record(lab, msg="wrong refund", agent="Support", project="shop"):
    _, mem = lab
    with tdn.run(agent, input="private customer input") as run:
        run.output("private incorrect result")
        run.fail(msg)
    bundle = {"spans": mem.trace(run.trace_id), "blobs": dict(mem.blobs)}
    ingest(lab, project)
    return bundle


def variant(value):
    def answer(question):
        with tdn.run("Support", input=question) as run:
            n = tdn.tool_call("quote", {}, lambda: pytest.fail("live tool"))
            result = n if value else 120
            run.output(result)
            return result
    return answer


def pair(lab, bundle, baseline=False, candidate=True, tries=2, release_id="build-1"):
    return run_case(bundle, baseline=variant(baseline), candidate=variant(candidate),
                    release_id=release_id, suite_id=suite(lab[0])["suite_id"],
                    baseline_version="v1", candidate_version="v2", check=lambda x: x == 80,
                    fixture="policy-2026", tools={"quote": lambda: 80}, tries=tries)


def suite(client):
    response = client.get(BASE + "/suite", params=SCOPE)
    assert response.status_code == 200, response.text
    return response.json()


def request(lab, *cases, release_id="build-1"):
    ingest(lab)
    return {**SCOPE, "release_id": release_id, "suite_id": suite(lab[0])["suite_id"],
            "baseline_version": "v1", "candidate_version": "v2", "tries": 2, "cases": list(cases)}


def submit(client, payload, status=200):
    r = client.post(BASE + "/releases", json=payload)
    assert r.status_code == status, r.text
    return r.json()


def test_automatic_memory_and_gate(lab):
    client, _ = lab
    first = record(lab)
    record(lab)  # another run of the same defect
    second = record(lab, "wrong currency")
    record(lab, agent="Other")
    record(lab, project="other")
    a, b = suite(client)["cases"]
    assert a["occurrences"] == 2 and b["occurrences"] == 1
    cases = [pair(lab, first), pair(lab, second, True, False)]
    payload = request(lab, *cases)
    report = submit(client, payload)
    assert not report["passed"] and report["counts"] == {"fixed": 1, "regressed": 1}
    assert report["cases"][0]["candidate"][0]["span_hash"]
    assert "private" not in str(report)
    assert submit(client, payload) == report
    memory = suite(client)
    assert memory["suite_id"] == payload["suite_id"]  # reprioritizing does not change case identity
    failed, fixed = memory["cases"]
    assert failed["incident_id"] == b["incident_id"] and failed["last_verdict"] == "regressed"
    assert fixed["evaluations"] == 1 and fixed["last_good_version"] == "v2"
    submit(client, {**payload, "candidate_version": "v3"}, 409)
    submit(client, {**payload, "release_id": "partial", "cases": cases[:1]}, 409)
    ok = submit(client, request(lab, pair(lab, first, release_id="build-2"),
                                pair(lab, second, True, release_id="build-2"), release_id="build-2"))
    assert ok["passed"] and ok["counts"] == {"passed": 1, "fixed": 1}
    history = client.get(BASE + "/releases", params=SCOPE).json()["releases"]
    assert [r["release_id"] for r in history] == ["build-2", "build-1"]
    assert "cases" not in history[0]
    assert client.get(BASE + "/releases/build-1", params=SCOPE).json() == report
    assert client.get(BASE + "/releases/build-1", params={**SCOPE, "project": "other"}).status_code == 404


@pytest.mark.parametrize("defect", ["unknown", "foreign", "missing_check", "fixture", "version", "blocked",
                                    "wrong_source", "input", "not_full", "live", "incomplete", "release", "suite"])
def test_no_green_without_verified_evidence(lab, defect):
    client, mem = lab
    bundle = record(lab)
    case = pair(lab, bundle)
    trial = case["candidate"][0]
    spans = mem.trace(trial["trace_id"])
    root = next(s for s in spans if not s["parent_span_id"])
    attrs = root["attributes"]
    if defect == "unknown":
        trial["trace_id"] = "absent"
    elif defect == "foreign":
        client.app.state.pipeline.process_spans("other", spans)
        mem.spans = [s for s in mem.spans if s["trace_id"] != trial["trace_id"]]
    elif defect == "missing_check":
        trial["passed"] = None
    elif defect == "fixture":
        case["fixture"] = "changed"
    elif defect == "version":
        attrs["tdn.regression.version"] = "old"
    elif defect == "blocked":
        trial.update(error="blocked", passed=None)
    elif defect == "wrong_source":
        attrs["tdn.replay.of"] = "another"
    elif defect in ("release", "suite"):
        attrs["tdn.regression." + defect + "_id"] = "other"
    elif defect == "input":
        root["input_digest"] = "wrong"
    elif defect == "not_full":
        attrs["tdn.replay.mode"] = "exact"
    elif defect == "live":
        next(s for s in spans if s["kind"] == "tool")["attributes"]["tdn.replay.source"] = "live"
    elif defect == "incomplete":
        root["end_time"] = None
    report = submit(client, request(lab, case))
    assert not report["passed"] and report["counts"] == {"unverified": 1}


def test_gate_rejects_inconsistent_or_stale_suites(lab):
    client, _ = lab
    bundle = record(lab)
    case = pair(lab, bundle)
    payload = request(lab, case)
    for change in ({"tries": 0}, {"tries": 3}, {"candidate_version": "v1"}, {"cases": []},
                   {"cases": [case, case]}, {"passed": True}):
        submit(client, {**payload, **change}, 422)
    for flag in ("true", 1):
        bad = deepcopy(payload)
        bad["cases"][0]["candidate"][0]["passed"] = flag
        submit(client, bad, 422)
    bundle["spans"][0]["attributes"]["new"] = "updated"
    client.app.state.pipeline.process_spans("shop", bundle["spans"])
    submit(client, payload, 409)
    assert suite(client)["cases"][0]["evaluations"] == 0
    root = bundle["spans"][0]
    root["status"] = {"code": "OK", "message": ""}
    root["attributes"]["tdn.run.outcome"] = "success"
    client.app.state.pipeline.process_spans("shop", [root])
    assert suite(client)["cases"] == []


def test_gate_concurrent_retry_and_instability(lab):
    client, _ = lab
    case = pair(lab, record(lab))
    case["candidate"][1]["passed"] = False
    payload = request(lab, case)
    with ThreadPoolExecutor(max_workers=3) as workers:
        reports = list(workers.map(lambda _: submit(client, payload), range(3)))
    assert reports[0] == reports[1] == reports[2]
    assert not reports[0]["passed"] and reports[0]["counts"] == {"unstable": 1}
    assert suite(client)["cases"][0]["evaluations"] == 1


def test_release_permissions_and_read_only(lab):
    client, _ = lab
    payload = request(lab, pair(lab, record(lab)))
    directory = client.app.state.directory
    for project, role in [("shop", "viewer"), ("shop", "ingest"), ("other", "developer")]:
        key = directory.create_key(project, role)["key"]
        headers = {"Authorization": f"Bearer {key}"}
        assert client.get(BASE + "/suite", params=SCOPE, headers=headers).status_code == (200 if role == "viewer" else 403)
        assert client.post(BASE + "/releases", json=payload, headers=headers).status_code == 403
    client.app.state.read_only = True
    submit(client, payload, 403)
    assert client.get(BASE + "/releases", params=SCOPE).json()["releases"] == []


def test_gate_sdk_and_http_contract(lab, monkeypatch):
    """Route stdlib requests through FastAPI, including export of every trial."""
    import io
    import urllib.request

    client, _ = lab
    record(lab)
    admin = client.app.state.directory.create_key("shop", "admin")["key"]

    def send(req, timeout):
        assert req.get_header("Authorization") == "Bearer " + admin
        response = client.request(req.get_method(), req.full_url, headers=dict(req.header_items()), content=req.data)
        response.raise_for_status()
        return io.BytesIO(response.content)

    monkeypatch.setattr(urllib.request, "urlopen", send)
    tdn.init(project="shop", endpoint="http://testserver", api_key=admin)
    config = dict(agent="Support", baseline_version="v1", candidate_version="v2",
                  baseline=variant(False), candidate=variant(True))
    with pytest.raises(ValueError, match="empty"):
        tdn.check_release(**{**config, "agent": "Empty"}, release_id="empty", prepare=lambda c: None)
    missing = tdn.check_release(**config, release_id="missing", prepare=lambda case: None)
    assert not missing["passed"] and missing["counts"] == {"unverified": 1}
    assert missing["cases"][0]["baseline"][0]["reason"] == "missing_check"
    spec = {"fixture": "f1", "check": lambda x: x == 80}
    blocked = tdn.check_release(**config, release_id="blocked", prepare=lambda case: spec)
    assert not blocked["passed"] and blocked["counts"] == {"unverified": 1}
    spec["tools"] = {"quote": lambda: 80}
    report = tdn.check_release(**config, release_id="good", prepare=lambda case: spec)
    assert report["passed"] and report["counts"] == {"fixed": 1}
    assert len(report["cases"][0]["candidate"]) == 3
    assert suite(client)["cases"][0]["evaluations"] == 3
    assert client.get("/api/v1/admin/judge", headers={"Authorization": "Bearer " + admin}).status_code == 403
    assert "state" in client.get("/api/v1/admin/judge").json()
