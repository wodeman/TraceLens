# Incident grouping benchmark

Run the same scorer and fixtures against each exported server. Only Python's
standard library and the selected server package are needed. From the repository
root in PowerShell, run

```powershell
$dir = Join-Path $env:TEMP ("incidents-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $dir | Out-Null
git archive --format=tar --output="$dir/base.tar" c4e2ef4 -- server/tracedown_server
tar -xf "$dir/base.tar" -C $dir
python -I -B -X utf8 benchmark/incidents/score.py --root $dir --split dev --json "$dir/dev.json"
python -I -B -X utf8 benchmark/incidents/score.py --root $dir --split holdout --json "$dir/holdout.json"
```

Point `--root` at another directory containing `server/tracedown_server` for
the next run. It defaults to the repository containing the scorer. Omit
`--json` for console output only. Use distinct output paths for each revision.
Python 3.12 CI archives both scores alongside the revision and JUnit report.
There is no incident F1 release threshold.

## Frozen labels

The development set (`samples.json`, the default) has 182 synthetic traces,
51 causes and 283 same-cause pairs. The separately authored bilingual set
(`--split holdout`) has 80 traces, 20 causes and 125 same-cause pairs across
nine projects. Each block records the scenario's reasoning in `basis`.
Every globally unique group name is one cause. Repeated titles are separate
traces. The scorer checks a SHA-256 digest of the fixture with LF line endings.

The first blind evaluation used revision `6449ee6`. Error analysis informed
the rules in `d39d6f1`, so subsequent runs on this split measure regression
against known cases. Use fresh, unseen labels to estimate generalization.

The same fault can recur with different IDs, times, quoted inputs or temporary
tokens. Distinct response codes, exception classes and opposite outcomes
in these scenarios require different fixes. The mixed cases vary both kinds
of evidence at once. Identical messages can belong to different projects,
agents or tools. Labels and scenario notes never enter the server.

## Reading the scores

Seeds 7, 31, 101, 509 and 2025 each shuffle all traces into a fresh in-memory
SQLite store at one-second intervals. Each trace gets one transaction. Its
group is the incident ID returned by `reconcile` at arrival. Later changes
to earlier assignments are outside this test.

Precision, recall and F1 count unordered trace pairs. FP counts pairs wrongly
joined and FN counts pairs wrongly separated. A zero denominator scores zero.
The mean averages the five runs. Each slice scores only its internal pairs.
Overall scores also include cross-slice and cross-project errors.

Pred/Gold compares incident and cause counts. Mixed counts incidents covering
multiple causes, Split counts causes spread over multiple incidents, and Solo
counts one-trace incidents. JSON includes sizes, assignments, replay orders and
every wrong pair with its failing seeds. Look up pair IDs in `samples` for the
original titles. Order-sensitive pairs changed grouping across seeds.

These cases stress known ambiguities. Their frequencies do not estimate live traffic.
