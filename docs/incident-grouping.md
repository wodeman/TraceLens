# Incident grouping and severity

An incident collects runs with a similar diagnosis. For example, two orders
that triggered the same HTTP 403 in the same tool can share an incident.
An HTTP 500 from that tool goes into a different incident. Grouping runs
after root-cause analysis leaves the diagnosis of each trace intact.

## How a run joins an incident

The server masks variable values such as order numbers, timestamps, UUIDs
and quoted arguments. It retains recognized HTTP statuses, exception classes
and application error codes. The project, agent, failure category, target
and extracted evidence narrow the search. For a named tool, a specific
namespaced business code, a recognized timeout or codec exception, or a
supported HTTP status with matching cause words can bridge different
phrasings. A successful HTTP response can still carry a business error.

The server checks for an exact signature first. For other messages it uses
a fixed-depth Drain index stored in SQLite or PostgreSQL. It selects the
token count and leading-token branch within the evidence group and checks
up to 128 of the newest candidates in that leaf. A match requires at least
three equal tokens at the same positions and at least 70% agreement. Tokens
are separated by whitespace. Messages shorter than four or longer than
128 tokens require an exact match.

The best match keeps its incident ID and generalizes differing tokens to
`<*>`. Wildcards earn no similarity credit. A project lock protects template
updates and run assignments in the same transaction. A corrected diagnosis
can move a trace to a different incident. Removing the last run resolves
the empty incident. A legacy signature can be reused when its original
example also matches the new evidence and template. Previously mixed
historical groups are not split automatically.

These rules can separate translations without a shared error identifier
or group different failures that reuse the same code. Review examples in
the incident timeline. Masking supports grouping only. The original
root-cause text remains accessible and may contain sensitive data.

## Reading current severity

The list and detail APIs expose `template`, `runs_5m`, `runs_1h`, `activity`
and `regressions`. Both windows count distinct assigned runs with timestamps
after the lower boundary and up to the current time. A retry of the same
trace cannot inflate the count. Old backfills and future timestamps stay
outside the current windows.

| Severity | Highest matching threshold |
| --- | --- |
| Critical | 25 runs in 5 minutes or 50 in an hour |
| High | 10 runs in 5 minutes or 20 in an hour |
| Medium | 5 runs in an hour |
| Low | Below those thresholds |

Active hallucination, stale-source and prompt-injection incidents receive
one extra level up to critical. Activity is `burst` at 10 runs in five
minutes. Otherwise, the last hour determines `recurring` at five or more,
`sporadic` at one to four and `quiet` at zero.

The API recalculates severity on reads as time passes. The visible dashboard
refreshes every minute. A quiet incident can remain open, and a new run
dated strictly after resolution reopens it and increments `regressions`.
A duplicate or a late run from before resolution cannot reopen it.
