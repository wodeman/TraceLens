# When the LLM judge is unavailable

Set `TDN_JUDGE=openai:<model>` or `TDN_JUDGE=anthropic:<model>` to enable the
optional [judge](CONFIGURATION.md). Leave it unset for local rules only.
The server reads the default judge settings once per process. Restart workers
after changing them.

| Environment variable | Default | Meaning |
| --- | ---: | --- |
| `TDN_JUDGE_TIMEOUT_S` | 60 | Socket timeout in seconds for each provider request |
| `TDN_JUDGE_FAILURE_THRESHOLD` | 3 | Consecutive failed judge calls before opening the circuit |
| `TDN_JUDGE_COOLDOWN_S` | 30 | Seconds to wait before allowing one probe |

Use positive, finite seconds and a positive integer threshold. Invalid settings
in this table fall back to their defaults and produce a warning.

Root-cause and fault attribution share a circuit. A single analysis can ask
both questions, so it can count twice. Timeouts, provider errors, malformed
response envelopes and missing text count as failures. Nonempty text resets
the failure count. Both checks still validate their own answers. An invalid
verdict or a failed call leaves that check's rules in place and adds no
outage finding.

While the circuit is open, calls skip the provider. After cooldown the next
eligible call becomes the only probe. Other callers keep using rules until
the probe succeeds or starts another cooldown. Earlier calls can finish, but
their late results cannot change the circuit. Each worker probes independently.

## Operating notes

- The timeout applies to socket operations. A full analysis can take longer.
  There is no general retry. Anthropic can resend once without `temperature`
  when the provider rejects that parameter.
- `analyze(..., judge=None)` disables the judge. An explicitly passed callable
  or a judge built with `from_spec()` bypasses the default circuit. The two
  built-in HTTP providers still read `TDN_JUDGE_TIMEOUT_S`.
- The server logs a warning on opening and an info message on recovery.
  Judge diagnostics omit prompts, model text, credentials and provider URLs.
  A valid verdict can still appear as evidence in the report.
- Call `tracedown_server.rca.judge_status()` in the worker for a local
  snapshot. It returns `state` (`disabled`, `closed`, `open` or `half_open`).
  An enabled judge also reports `consecutive_failures`, cumulative
  `skipped_calls` and `retry_after_s`. Reading the snapshot never sends a
  probe. An organization owner can inspect the same snapshot via
  `GET /api/v1/admin/judge` on a writable server. The HTTP report schema is unchanged.

Run the offline tests from the repository root with
`python -m pytest -q server/tests/test_judge_circuit.py`.
