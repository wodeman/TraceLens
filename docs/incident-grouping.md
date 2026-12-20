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

For named tool failures, an additional offline pass recognizes English
and Chinese descriptions of the same cause. For example, `读取超时` and
`ReadTimeout` identify a timeout while waiting for data. A timeout while
establishing the connection gets a separate key. The rules look for the
affected object or phase together with a failure condition. Recognized
equivalents such as a duplicate-key violation and SQLSTATE 23505 share a
label. A generic transport status alone cannot override a different
business code. The detector does not send logs to a translation service.

The parser recognizes codes in labels, brackets and leading error
positions, as well as SQLSTATE values, symbolic system errors and enhanced
SMTP replies. Numeric error numbers can have different meanings across
systems, so the disk and quota rules also require a matching description.
System error names depend in part on the Python host platform. A code-like
reference without a clear label can still be ambiguous.

For SQL unique and foreign key violations, the matching key also includes
recognized constraint names. This keeps two unique constraints on the same
table separate even when both return SQLSTATE 23505. A message without a
recognizable constraint name can form a separate group. The name only
contributes to the scope digest and is omitted from the short cause label.

This pass uses an exact match within the project, agent, category and tool.
The key includes the cause, remaining identifiers and protected operations.
It runs on masked messages of up to 2,048 characters. When several recognized
causes coexist, only a repeat of the same masked message matches. Unknown
descriptions fall back to the existing identifier and template rules.
Wording outside the supported vocabulary can still split incidents.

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

When an exact old signature is seen again and the original example agrees,
the server can attach the new bilingual key to that incident's template.
The public incident ID, signature and timeline stay intact. There is no
background reclassification. If an unfamiliar translation arrives first, it
can start a separate incident before the original wording recurs.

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
