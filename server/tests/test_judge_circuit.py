"""Offline tests for the server's shared, optional LLM judge."""
import io
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from tracedown_server.rca import analyze, judge, judge_status

VERDICT = '{"step": 1, "category": "incomplete_task", "confidence": 0.95, "explanation": "Stopped early"}'


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = SimpleNamespace(seconds=100.0)
    monkeypatch.setattr(judge, "monotonic", lambda: now.seconds)
    monkeypatch.setattr(judge, "_default", {})
    monkeypatch.setenv("TDN_JUDGE", "openai:test")
    monkeypatch.setenv("TDN_JUDGE_FAILURE_THRESHOLD", "1")
    monkeypatch.setenv("TDN_JUDGE_COOLDOWN_S", "5")
    monkeypatch.setenv("TDN_JUDGE_TIMEOUT_S", "0.25")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://private-host.invalid/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "private-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "private-key")
    monkeypatch.setattr(judge.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("unexpected HTTP request"))
    return now


@pytest.fixture
def failed_run():
    root = {"trace_id": "trace123", "span_id": "root", "parent_span_id": None, "start_time": 0,
            "name": "Agent", "kind": "agent", "status": {"code": "ERROR", "message": "task failed"},
            "input_digest": "input", "attributes": {"tdn.step": 0}}
    child = dict(root, span_id="child", parent_span_id="root", attributes={"tdn.step": 1})
    return [root, child], {"input": "private-prompt"}


def _response(answer):
    return io.BytesIO(json.dumps({"choices": [{"message": {"content": answer}}]}).encode())


def _http_error(code):
    return HTTPError("https://private-host.invalid", code, "private-key", {},
                     io.BytesIO(b"private-body: temperature rejected"))


@pytest.mark.parametrize("spec", ["", "private-key:bad", "openai:"])
def test_disabled_or_invalid_default(monkeypatch, failed_run, caplog, spec):
    monkeypatch.setenv("TDN_JUDGE", spec)
    assert judge.default_judge() is None
    assert judge_status() == {"state": "disabled"}
    assert analyze(*failed_run) == analyze(*failed_run, judge=None)
    assert "private-key" not in caplog.text


@pytest.mark.parametrize("with_rule", [False, True])
def test_shared_outage_keeps_exact_rules_report_and_bypasses_custom_judges(
        monkeypatch, failed_run, caplog, with_rule):
    spans, blobs = failed_run
    if with_rule:
        spans = spans[:1]  # only the root failed, so run_status reports it
    rules = analyze(spans, blobs, judge=None)
    assert bool(rules["root_cause"]) == with_rule
    monkeypatch.setenv("TDN_JUDGE_FAILURE_THRESHOLD", "2")
    send = Mock(side_effect=[TimeoutError("private-prompt"), _http_error(503)])
    monkeypatch.setattr(judge.urllib.request, "urlopen", send)
    assert analyze(spans, blobs) == rules
    assert analyze(spans, blobs) == rules
    assert judge_status() == {
        "state": "open", "consecutive_failures": 2, "skipped_calls": 2, "retry_after_s": 5.0,
    }
    assert send.call_count == 2
    root, fault = (json.loads(c.args[0].data)["messages"][0]["content"] for c in send.call_args_list)
    assert "debugging" in root and "who caused the failure" in fault
    assert all(c.kwargs["timeout"] == 0.25 for c in send.call_args_list)
    assert caplog.text.count("circuit opened") == 1
    assert "private-" not in caplog.text

    before = judge_status()
    assert analyze(*failed_run, judge=lambda _: VERDICT)["root_cause"]["detector"] == "llm_judge"
    assert analyze(spans, blobs, judge=None) == rules
    assert judge_status() == before


def test_success_resets_streak_failed_probe_restarts_cooldown(monkeypatch, clock, failed_run):
    monkeypatch.setenv("TDN_JUDGE_FAILURE_THRESHOLD", "2")
    send = Mock(side_effect=[TimeoutError(), _response(VERDICT), TimeoutError(), _response(" "),
                             _http_error(429), _response(VERDICT), _response(VERDICT)])
    monkeypatch.setattr(judge.urllib.request, "urlopen", send)
    call = judge.default_judge()
    with pytest.raises(TimeoutError):
        call("first")
    assert call("reset") == VERDICT
    assert judge_status()["consecutive_failures"] == 0
    with pytest.raises(TimeoutError):
        call("second")
    with pytest.raises(ValueError):
        call("empty")
    clock.seconds += 4
    with pytest.raises(judge.JudgeCircuitOpen):
        call("too early")
    assert judge_status()["retry_after_s"] == 1
    clock.seconds += 1
    with pytest.raises(RuntimeError, match="HTTP 429") as error:
        call("probe")
    assert "private-" not in str(error.value)
    assert judge_status()["retry_after_s"] == 5
    with pytest.raises(judge.JudgeCircuitOpen):
        call("cooldown restarted")
    clock.seconds += 5
    assert analyze(*failed_run)["root_cause"]["detector"] == "llm_judge"
    assert judge_status()["state"] == "closed"
    assert judge_status()["consecutive_failures"] == 0
    assert call("normal traffic") == VERDICT
    assert send.call_count == 7


def test_bad_verdict_is_not_a_service_outage(monkeypatch, failed_run, caplog):
    send = Mock(side_effect=[_response('{"step":999,"category":"other","explanation":"private-text"}'),
                             _response("private-text")])
    monkeypatch.setattr(judge.urllib.request, "urlopen", send)
    assert analyze(*failed_run) == analyze(*failed_run, judge=None)
    assert send.call_count == 2 and judge_status()["state"] == "closed"
    assert "private-" not in caplog.text


def test_anthropic_only_negotiates_temperature_on_parameter_rejection(monkeypatch, clock):
    monkeypatch.setenv("TDN_JUDGE", "anthropic:test")
    monkeypatch.setenv("TDN_JUDGE_MAX_TOKENS", "1200")
    reply = io.BytesIO(b'{"content":[{"text":"hello"},{"text":" world"}]}')
    send = Mock(side_effect=[_http_error(503), _http_error(400), reply, io.BytesIO(b'{"content":[{"text":"ok"}]}')])
    monkeypatch.setattr(judge.urllib.request, "urlopen", send)
    call = judge.default_judge()
    with pytest.raises(RuntimeError, match="HTTP 503"):
        call("outage")
    assert send.call_count == 1 and judge_status()["state"] == "open"
    clock.seconds += 5
    assert call("probe") == "hello world"
    assert judge_status()["consecutive_failures"] == 0
    assert call("next") == "ok"
    bodies = [json.loads(c.args[0].data) for c in send.call_args_list]
    assert [b.get("temperature") for b in bodies] == [0, 0, None, None]
    assert all(b["max_tokens"] == 1200 for b in bodies)
    assert all(c.kwargs["timeout"] == 0.25 for c in send.call_args_list)


def test_invalid_settings_use_finite_defaults(monkeypatch, caplog):
    monkeypatch.setenv("TDN_JUDGE_TIMEOUT_S", "NaN")
    monkeypatch.setenv("TDN_JUDGE_COOLDOWN_S", "-1")
    monkeypatch.setenv("TDN_JUDGE_FAILURE_THRESHOLD", "private-setting")
    send = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(judge.urllib.request, "urlopen", send)
    call = judge.default_judge()
    for _ in range(3):
        with pytest.raises(TimeoutError):
            call("test")
    assert judge_status()["retry_after_s"] == 30
    assert send.call_args.kwargs["timeout"] == 60
    assert "private-setting" not in caplog.text


@pytest.mark.parametrize("probe_fails", [False, True])
def test_only_one_concurrent_caller_probes(monkeypatch, clock, probe_fails):
    release = Event()
    start = Barrier(8)

    def provider(prompt):
        if prompt == "trip":
            raise TimeoutError
        assert release.wait(5)
        if probe_fails:
            raise TimeoutError
        return VERDICT

    monkeypatch.setattr(judge, "from_spec", lambda spec: provider)
    with pytest.raises(TimeoutError):
        judge.default_judge()("trip")
    clock.seconds += 5

    def compete():
        start.wait(5)
        try:
            return judge.default_judge()("probe")
        except judge.JudgeCircuitOpen:
            return "skipped"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = as_completed([pool.submit(compete) for _ in range(8)], timeout=5)
        try:
            assert [next(results).result() for _ in range(7)] == ["skipped"] * 7
            assert judge_status()["state"] == "half_open"
            assert judge_status()["skipped_calls"] == 7
            clock.seconds += 10  # a slow probe owns the slot until it finishes
            with pytest.raises(judge.JudgeCircuitOpen):
                judge.default_judge()("still probing")
        finally:
            release.set()
        if probe_fails:
            with pytest.raises(TimeoutError):
                next(results).result()
            assert judge_status()["state"] == "open"
            assert judge_status()["retry_after_s"] == 5
        else:
            assert next(results).result() == VERDICT
            assert judge_status()["state"] == "closed"


@pytest.mark.parametrize("late_failure", [False, True])
def test_pre_trip_result_cannot_undo_trip_or_recovery(monkeypatch, clock, late_failure):
    entered, release = Event(), Event()

    def provider(prompt):
        if prompt == "slow":
            entered.set()
            assert release.wait(5)
            if late_failure:
                raise TimeoutError
        if prompt == "trip":
            raise TimeoutError
        return VERDICT

    monkeypatch.setattr(judge, "from_spec", lambda spec: provider)
    call = judge.default_judge()
    with ThreadPoolExecutor(max_workers=1) as pool:
        slow = pool.submit(call, "slow")
        try:
            assert entered.wait(5)
            with pytest.raises(TimeoutError):
                call("trip")
            assert judge_status()["state"] == "open"
            if late_failure:
                clock.seconds += 5
                assert call("probe") == VERDICT
                assert judge_status()["state"] == "closed"
            before = judge_status()
        finally:
            release.set()
        if late_failure:
            with pytest.raises(TimeoutError):
                slow.result(timeout=5)
        else:
            assert slow.result(timeout=5) == VERDICT
        assert judge_status() == before
