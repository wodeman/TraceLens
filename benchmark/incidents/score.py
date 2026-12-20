"""Replay fixed, hand-labelled runs through an exported incident implementation."""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import uuid
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
from statistics import mean


HERE = Path(__file__).resolve().parent
SEEDS = (7, 31, 101, 509, 2025)
CORPORA = {
    "dev": ("samples.json", "4b7e72008616054df91cd3c965ef8690e06b3154aafa24bd18313eb65ea2de22"),
    "holdout": ("holdout.json", "224f14e28aa4038ce7a650df022de80f0871d5f890a2360949ca78df13117fa5"),
    "blind-v2": ("blind-v2.json", "43f63147aaa0b7a1f8eef0ead3f6e400edbc4d737cf515269caf755b7b0e6db4"),
    "blind-v3": ("blind-v3.json", "dadab7e1b920e711e0120507099cf4a25ed3b4fcbc93874d286641f9f469a6e8"),
}


def load_samples(split):
    name, digest = CORPORA[split]
    raw = (HERE / name).read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"Frozen {name} changed. Compare revisions with the same corpus.")
    samples = {}
    for block in json.loads(raw):
        scope = {k: block[k] for k in ("slice", "project", "agent", "tool", "category")}
        for label, titles in block["groups"].items():
            for title in titles:
                samples[f"s{len(samples) + 1:03d}"] = {**scope, "label": label, "title": title}
    return samples


def replay(samples, seed, incidents, storage):
    store = storage.SQLiteStore(":memory:")
    store.ensure_schema(incidents.SCHEMA)
    order = list(samples)
    random.Random(seed).shuffle(order)
    assigned = {}
    for step, sid in enumerate(order):
        row = samples[sid]
        tid = uuid.uuid5(uuid.NAMESPACE_URL, "tracedown/incident-benchmark/" + sid).hex
        span_id = tid[:16]
        report = {
            "trace_id": tid, "agent": row["agent"],
            "root_cause": {"span_id": span_id, "category": row["category"], "title": row["title"]},
        }
        spans = [{
            "span_id": span_id, "kind": "tool", "name": row["tool"],
            "attributes": {"gen_ai.tool.name": row["tool"], "tdn.agent.name": row["agent"]},
        }]
        at_ns = (1_750_000_000 + step) * 1_000_000_000
        with store.transaction([tid]):
            result = incidents.reconcile(store, row["project"], tid, report, spans, at_ns)
        if not result or result["incident"]["id"] is None:
            raise ValueError(f"Missing incident for {sid} with seed {seed}")
        assigned[sid] = result["incident"]["id"]
    return assigned


def measure(samples, assigned):
    # Compare IDs directly, including across projects. The scorer adds no scope key.
    labels = defaultdict(set)
    fragments = defaultdict(set)
    sizes = Counter()
    for sid, row in samples.items():
        iid = assigned[sid]
        labels[iid].add(row["label"])
        fragments[row["label"]].add(iid)
        sizes[iid] += 1

    tp = 0
    merges, splits = [], []
    for a, b in combinations(samples, 2):
        same_cause = samples[a]["label"] == samples[b]["label"]
        same_incident = assigned[a] == assigned[b]
        if same_cause and same_incident:
            tp += 1
        elif same_incident:
            merges.append((a, b))
        elif same_cause:
            splits.append((a, b))

    fp, fn = len(merges), len(splits)
    metrics = {
        "samples": len(samples), "tp": tp, "fp": fp, "fn": fn,
        "precision": tp / (tp + fp or 1),
        "recall": tp / (tp + fn or 1),
        "f1": 2 * tp / (2 * tp + fp + fn or 1),
        "cross_project_fp": sum(samples[a]["project"] != samples[b]["project"] for a, b in merges),
        "cross_slice_fp": sum(samples[a]["slice"] != samples[b]["slice"] for a, b in merges),
        "gold_clusters": len(fragments), "predicted_clusters": len(labels),
        "mixed_clusters": sum(len(group) > 1 for group in labels.values()),
        "split_labels": sum(len(group) > 1 for group in fragments.values()),
        "max_labels_per_cluster": max(map(len, labels.values())),
        "max_clusters_per_label": max(map(len, fragments.values())),
        "largest_cluster": max(sizes.values()),
        "singletons": sum(size == 1 for size in sizes.values()),
    }
    return metrics, {"false_merges": merges, "false_splits": splits}


def average(rows):
    return {key: mean(row[key] for row in rows) for key in rows[0]}


def bilingual_pairs(samples, assigned):
    # The bilingual fixtures mix Chinese prose with English identifiers.
    # Only compare titles on opposite sides of this language boundary.
    chinese = {k for k, row in samples.items() if re.search(r"[\u4e00-\u9fff]", row["title"])}
    english = samples.keys() - chinese
    tp = fp = fn = 0
    for a in chinese:
        for b in english:
            same = samples[a]["label"] == samples[b]["label"]
            linked = assigned[a] == assigned[b]
            tp += linked and same
            fp += linked and not same
            fn += same and not linked
    return {"zh": len(chinese), "en": len(english), "tp": tp, "fp": fp, "fn": fn,
            "precision": tp / (tp + fp or 1), "recall": tp / (tp + fn or 1),
            "f1": 2 * tp / (2 * tp + fp + fn or 1)}


def evaluate(samples, incidents, storage):
    slices = defaultdict(dict)
    for sid, row in samples.items():
        slices[row["slice"]][sid] = row

    runs = []
    errors = {"false_merges": defaultdict(list), "false_splits": defaultdict(list)}
    for seed in SEEDS:
        assigned = replay(samples, seed, incidents, storage)
        overall, mistakes = measure(samples, assigned)
        for kind, pairs in mistakes.items():
            for pair in pairs:
                errors[kind][pair].append(seed)
        runs.append({
            "seed": seed, "overall": overall,
            "bilingual": bilingual_pairs(samples, assigned),
            "by_slice": {name: measure(subset, assigned)[0] for name, subset in slices.items()},
            "order": list(assigned), "incident_ids": assigned,
        })
    return {
        "mean": average([run["overall"] for run in runs]),
        "mean_bilingual": average([run["bilingual"] for run in runs]),
        "mean_by_slice": {
            name: average([run["by_slice"][name] for run in runs]) for name in slices
        },
        "order_sensitive_pairs": sum(
            len(seeds) < len(SEEDS) for pairs in errors.values() for seeds in pairs.values()
        ),
        "errors": {
            kind: [{"pair": pair, "seeds": seeds} for pair, seeds in pairs.items()]
            for kind, pairs in errors.items()
        },
        "samples": samples, "runs": runs,
    }


def display(result):
    def line(name, m):
        print(f"{name:<12} {m['precision']:7.3f} {m['recall']:7.3f} {m['f1']:7.3f}"
              f" {m['fp']:7g} {m['fn']:7g} {m['predicted_clusters']:6g}/{m['gold_clusters']:<4g}"
              f" {m['mixed_clusters']:6g} {m['split_labels']:6g} {m['singletons']:6g}")

    print("                 Prec  Recall      F1      FP      FN   Pred/Gold  Mixed  Split   Solo")
    for run in result["runs"]:
        line(f"seed {run['seed']}", run["overall"])
    line("mean", result["mean"])
    cross = result["mean_bilingual"]
    if cross["zh"] and cross["en"]:
        print(f"Only Chinese-English pairs: TP {cross['tp']:g}, FP {cross['fp']:g}, "
              f"FN {cross['fn']:g}, F1 {cross['f1']:.2%}")
    print()
    for name, metrics in result["mean_by_slice"].items():
        line(name, metrics)
    m = result["mean"]
    print(f"\nMean cross-project FP {m['cross_project_fp']:g}, cross-slice FP {m['cross_slice_fp']:g}."
          f" Order-sensitive pairs {result['order_sensitive_pairs']}.")

    for kind, errors in result["errors"].items():
        print(f"\n{kind} ({len(errors)} distinct pairs across seeds)")
        shown = set()
        for error in sorted(errors, key=lambda e: -len(e["seeds"])):
            pair = error["pair"]
            rows = [result["samples"][sid] for sid in pair]
            slices = tuple(sorted({row["slice"] for row in rows}))
            if slices in shown:
                continue
            shown.add(slices)
            print(f"  {'/'.join(slices)}  {len(error['seeds'])}/{len(SEEDS)} seeds")
            for sid, row in zip(pair, rows):
                print(f"    {sid} [{row['project']}/{row['label']}] {row['title']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=CORPORA, default="dev")
    parser.add_argument("--root", type=Path, default=HERE.parents[1],
                        help="repository or archive root containing server/tracedown_server")
    parser.add_argument("--json", type=Path, help="write all assignments, scores and errors")
    args = parser.parse_args()
    root = args.root.resolve()
    package = root / "server" / "tracedown_server"
    if not package.is_dir():
        parser.error(f"Missing package directory {package}")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(package.parent))
    from tracedown_server import incidents, storage

    for module in (incidents, storage):
        if package not in Path(module.__file__).resolve().parents:
            parser.error(f"Imported {module.__file__} from outside {package}")

    result = evaluate(load_samples(args.split), incidents, storage)
    result["split"] = args.split
    result["corpus_sha256"] = CORPORA[args.split][1]
    result["implementation_sha256"] = {p.name: hashlib.sha256(p.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                                       for p in sorted((package / "incidents").glob("*.py"))}
    display(result)
    if args.json:
        args.json.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
