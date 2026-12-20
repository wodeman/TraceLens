# Release checks for a Python agent

Every diagnosed incident supplies one regression case for its project and root
agent. Tracedown remembers the first affected run, the number of occurrences,
the previous verdict and the last candidate that passed that case. A failed or
unstable case moves ahead of healthy cases on the next check. Resolving an
incident keeps it in the suite. Late corrections that remove all affected runs
also remove the case. A changed source revision gets a fresh history in the
suite, while past release reports remain available.

## Try a refund regression locally

Use the SDK and server from this checkout. In one terminal run
`tracedown up --no-open --no-demo --db :memory: --port 7070` for a throwaway
server. In another, from the repository root, run the following separately.

```bash
python examples/release_gate.py
python examples/release_gate.py --regress
```

The first check corrects the quote from 120 to 80 and exits 0. The second
restores the broken behavior and exits 1. Both use simulated billing data.
Open [Release checks](http://127.0.0.1:7070/releases/?project=regression-demo&agent=RefundDemo)
and click a trial to inspect the trace. Choose a file-backed database for
history across restarts.

## Integrate with CI

Call `tdn.init(project=..., endpoint=..., api_key=...)` in the test process
using a dedicated test project. The SDK uses a synchronous HTTP exporter.
In authenticated deployments, the runner needs ingest, payload read, incident
read and regression write permissions. A project admin key currently provides
all four. Keep it in the trusted runner. Do not expose it to untrusted PR code.
Use inline ingestion for the test server. Queued or failed exports that have
not been analyzed cannot count as success.

```python
report = tdn.check_release(
    agent="Support", release_id=build_id,
    baseline_version=base_sha, candidate_version=head_sha,
    baseline=old_agent, candidate=new_agent,
    prepare=prepare_case, tries=3,
)
raise SystemExit(0 if report["passed"] else 1)
```

Use unique build IDs including the attempt number and immutable version labels.
Keep identifiers to 128 characters, starting with a letter, digit or underscore,
followed by those characters or `.-:@+`. Use one to ten paired trials per case.
Each synchronous callback accepts the recorded input, opens one `tdn.run` using
the same agent name and input, calls `run.output(value)` and returns that value.

`prepare_case(case)` is trusted application code. Return a dictionary with
`fixture` (version of the external data and assertion), `check` (a function
returning an actual boolean) and optional `tools` (name to synchronous stub).
Return `None` when no reliable assertion exists. The example in
`examples/release_gate.py` shows both versions and the business assertion.
The service stores labels and checks trace identity. It cannot independently attest to the runner's
code or business assertion. Keep fixtures immutable and reset state for each
call. Never learn an expected answer from the failing response.

The runner alternates the two versions, with a fresh input copy each time.
Only supplied stubs can execute through `tdn.tool_call` in the synchronous
regression context. Full replay still runs your code, model calls, retrieval,
background work and direct I/O. Isolate those dependencies in the test
environment. Use scrubbed inputs. Normal Trace retention, visibility and
export settings apply. A blocked tool, missing evidence or exception cannot
silently pass a release.

## Evidence and decision

- `GET /api/v1/regression/suite?project=shop&agent=Support` returns the ordered
  cases and a fingerprint over the project, agent, incident IDs, source traces
  and revisions. The current limit is 100 distinct cases per agent. Empty,
  incomplete, stale and oversized suites cannot pass.
- `POST /api/v1/regression/releases` verifies the full set, project and agent,
  analyzed span revisions, original input digest, full replay lineage, build,
  version, suite and fixture labels, and tool stubbing. Trial IDs must be
  distinct. An assertion must pass, the run must finish successfully and there
  must be no finding with confidence at least 0.7. Root errors recorded as
  `run_error` count as failures. Missing checks and blocked calls stay unverified.
- Stable pass on both sides gives **passed**. Stable failure followed by stable
  success gives **fixed**. **Regressed**, **failing**, **unstable** and
  **unverified** all block. CI must check the returned `passed` boolean.
  An HTTP 200 alone only means a report was recorded. Fail closed on exceptions.
- `GET /api/v1/regression/releases` and `GET /api/v1/regression/releases/{release_id}`
  use the same project and agent query parameters. Viewers can inspect history.
  Developers and admins can record evaluations. Retrying the identical submission
  returns the original report. A different submission under the same ID returns
  HTTP 409. For a new check, use a fresh ID and fresh replays.

This is an evaluation gate. It never deploys a build, rewrites prompts, trains a
model or changes business rules. Each case tracks its own last passing candidate.
See also [judge fallback](judge-resilience.md) and the package publishing guide
in `RELEASING.md` at the repository root.
