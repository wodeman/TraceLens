import json

import pytest

import agent_tracedown as tdn
from agent_tracedown.regression import run_case


@pytest.fixture
def mem(monkeypatch):
    monkeypatch.setattr(tdn.tracer, "_config", tdn.tracer._config)
    exporter = tdn.MemoryExporter()
    tdn.init(project="regression", exporter=exporter)
    return exporter


@pytest.fixture
def bundle(mem):
    with tdn.run("original", input={"items": ["a"]}) as run:
        run.output(tdn.tool_call("lookup", {"key": "a"}, lambda key: "recorded"))
    source = {"spans": mem.trace(run.trace_id), "blobs": dict(mem.blobs)}
    mem.clear()
    return source


def echo(value):
    with tdn.run("echo", input=value) as run:
        run.output(value)
        return value


def compare(bundle, **overrides):
    options = dict(baseline=echo, candidate=echo, baseline_version="v1", candidate_version="v2",
                   check=lambda _: True, fixture="snapshot:check-1", tries=1)
    return run_case(bundle, **{**options, **overrides})


def test_full_replays_alternate_with_fresh_inputs_and_existing_exporter(bundle, mem):
    original = json.dumps(bundle)
    source = bundle["spans"][-1]  # root is exported last
    calls, real = [], []

    def agent(label):
        def run_once(value):
            with tdn.run("agent", input=value) as run:
                calls.append((label, value["items"].pop()))
                out = tdn.tool_call("lookup", {"key": label}, lambda key: real.append(key))
                run.output(out)
                return out
        return run_once

    result = run_case(bundle, baseline=agent("old"), candidate=agent("new"),
                      baseline_version="v1", candidate_version="v2", fixture="db3:check7",
                      tools={"lookup": lambda key: key.upper()}, check=lambda value: value == "NEW")
    assert calls == [("old", "a"), ("new", "a")] * 3
    assert real == []
    assert json.dumps(bundle) == original
    assert set(result) == {"trace_id", "fixture", "baseline", "candidate"}
    assert result["trace_id"] == source["trace_id"]
    assert result["fixture"] == "db3:check7"
    assert len({s["trace_id"] for s in mem.spans}) == 6
    for side, version, expected in (("baseline", "v1", False), ("candidate", "v2", True)):
        assert len(result[side]) == 3
        for row in result[side]:
            assert row == {"trace_id": row["trace_id"], "passed": expected, "error": None}
            step, root = mem.trace(row["trace_id"])
            attrs = root["attributes"]
            assert attrs["tdn.project"] == "regression"
            assert attrs["tdn.regression.version"] == version
            assert attrs["tdn.regression.fixture"] == result["fixture"]
            assert attrs["tdn.replay.of"] == source["trace_id"]
            assert attrs["tdn.replay.mode"] == "full"
            assert root["input_digest"] == source["input_digest"]
            assert step["attributes"]["tdn.replay.source"] == "stub"
            assert "tdn.regression.version" not in step["attributes"]


def test_check_sees_return_value_and_preserves_capture_settings(bundle, mem):
    config = tdn.init(exporter=mem, capture_content=False, redact=lambda _: "hidden")
    result = compare(bundle, check=lambda value: value == {"items": ["a"]})
    assert all(row["passed"] for row in result["baseline"] + result["candidate"])
    assert mem.blobs == {}
    assert tdn.tracer._config is config


@pytest.mark.parametrize("where", ["before", "inside", "after", "check", "nested"])
def test_block_is_sticky_even_outside_run_and_if_caught(bundle, mem, where):
    real = []

    def blocked():
        try:
            tdn.tool_call("send", {}, lambda: real.append("sent"), raise_on_error=False)
        except tdn.SideEffectBlocked:
            pass

    def agent(value):
        if where == "before":
            blocked()
        with tdn.run("agent", input=value) as run:
            if where == "inside":
                blocked()
            run.output("ok")
        if where == "after":
            blocked()
        if where == "nested":
            with tdn.replay(bundle, mode="full", overrides={"live_tools": True}):
                blocked()
        return "ok"

    def check(value):
        if where == "check" and value == "ok":
            blocked()
        return True

    with tdn.run("outer") as outer:
        result = compare(bundle, baseline=agent, check=check, tries=2)
        assert tdn.current_trace_id() == outer.trace_id
    assert real == []
    assert len(mem.trace(outer.trace_id)) == 1
    for row in result["baseline"]:
        assert row["error"] == "blocked" and row["passed"] is None
        assert len(mem.trace(row["trace_id"])) >= 1
    assert [row["passed"] for row in result["candidate"]] == [True, True]


def test_uncaught_block_before_run_and_normal_replay_is_unchanged(bundle, mem):
    def send(_):
        return tdn.tool_call("send", {}, lambda: "sent")

    result = compare(bundle, baseline=send)
    assert result["baseline"] == [dict(trace_id=None, passed=None, error="blocked")]
    assert send(None) == "sent"
    with tdn.replay(bundle, mode="full"):
        with tdn.run("ordinary") as run:
            assert send(None) == "sent"
    root = mem.trace(run.trace_id)[-1]
    assert not any(key.startswith("tdn.regression.") for key in root["attributes"])


@pytest.mark.parametrize("verdict", [1, 0, None, "true", [True]])
def test_check_must_return_a_bool(bundle, verdict):
    result = compare(bundle, check=lambda _: verdict)
    for row in result["baseline"] + result["candidate"]:
        assert row["trace_id"] and row["passed"] is None and row["error"] == "invalid_check"


@pytest.mark.parametrize("stream", [False, True])
def test_exceptions_are_private_and_do_not_stop_later_attempts(bundle, mem, stream):
    tdn.init(exporter=mem, stream=stream)

    def fail(*args, **kwargs):
        raise ValueError("private details")

    def agent(value):
        with tdn.run("agent", input=value):
            tdn.llm_call(fail, prompt="prompt", model="model")

    result = compare(bundle, baseline=agent, check=fail, tries=2)
    for side, error in (("baseline", "callback_error"), ("candidate", "check_error")):
        assert [row["error"] for row in result[side]] == [error, error]
        assert all(row["trace_id"] and row["passed"] is None for row in result[side])
    assert "private details" not in json.dumps([result, mem.spans, mem.blobs])
    assert tdn.current_trace_id() is None


def test_run_count_includes_additional_runs_in_check(bundle):
    def twice(value):
        echo(value)
        return echo(value)

    result = compare(bundle, baseline=lambda v: v, candidate=twice)
    assert result["baseline"] == [dict(trace_id=None, passed=None, error="no_run")]
    assert result["candidate"] == [dict(trace_id=None, passed=None, error="multiple_runs")]
    result = compare(bundle, check=lambda value: bool(echo(value)))
    assert result["candidate"] == [dict(trace_id=None, passed=None, error="multiple_runs")]


@pytest.mark.parametrize("error", ["missing_output", "missing_input", "run_error"])
def test_incomplete_or_failed_run_cannot_pass(bundle, error):
    def agent(value):
        with tdn.run("agent", input=None if error == "missing_input" else value) as run:
            if error != "missing_output":
                run.output(True)
            if error == "run_error":
                run.fail("failed")
            return True

    [row] = compare(bundle, baseline=agent)["baseline"]
    assert row["trace_id"] and row["passed"] is None and row["error"] == error


@pytest.mark.parametrize("missing", ["digest", "blob", "invalid_json", "check"])
def test_unusable_input_or_missing_check_skips_agents(bundle, mem, missing):
    root = bundle["spans"][-1]
    if missing == "digest":
        root["input_digest"] = None
    elif missing == "blob":
        bundle["blobs"].clear()
    elif missing == "invalid_json":
        bundle["blobs"][root["input_digest"]] = "private invalid json"
    check = None if missing == "check" else bool
    result = compare(bundle, check=check, tries=10)
    error = "missing_check" if missing == "check" else "missing_input"
    assert result["baseline"] == result["candidate"] == [dict(trace_id=None, passed=None, error=error)] * 10
    assert mem.spans == []


@pytest.mark.parametrize("value", [False, 0, "", [], {}])
def test_falsey_recorded_inputs_are_valid(mem, value):
    echo(value)
    bundle = {"spans": list(mem.spans), "blobs": dict(mem.blobs)}
    result = compare(bundle, check=lambda actual: type(actual) is type(value) and actual == value)
    assert result["baseline"][0]["passed"] is True


@pytest.mark.parametrize("config", [
    {"tries": True}, {"tries": 1.0}, {"tries": 0}, {"tries": 11},
    {"baseline_version": " "}, {"candidate_version": 2}, {"candidate_version": "v1"},
    {"fixture": ""}, {"fixture": {}}, {"tools": []}, {"tools": {"x": 1}},
    {"baseline": None}, {"candidate": "agent"}, {"check": "check"},
])
def test_bad_configuration_rejected_before_invocation(bundle, mem, config):
    with pytest.raises(ValueError):
        compare(bundle, **config)
    assert mem.spans == []


def test_async_callbacks_and_ambiguous_sources_are_rejected_before_invocation(bundle, mem):
    async def async_fn(value):
        return value

    for key in ("baseline", "candidate", "check"):
        with pytest.raises(ValueError):
            compare(bundle, **{key: async_fn})
    child, root = bundle["spans"]
    for spans in ([], [child], [root, root], [root, {**child, "trace_id": "other"}]):
        with pytest.raises(ValueError):
            compare({**bundle, "spans": spans})
    assert mem.spans == []


def test_sync_wrapper_cannot_pass_with_unawaited_result(bundle):
    async def later():
        return True

    def agent(value):
        echo(value)
        return later()

    result = compare(bundle, baseline=agent, check=lambda _: later())
    assert result["baseline"][0]["error"] == "callback_error"
    assert result["candidate"][0]["error"] == "check_error"
