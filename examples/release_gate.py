"""Offline refund agent against your local Tracedown. Exit 0 passes, exit 1 blocks.

    tracedown up --no-open
    python examples/release_gate.py
    python examples/release_gate.py --regress

The model and the tool are simulated. Only requests to Tracedown are needed.
"""
import argparse
import json
import os
import uuid

import agent_tracedown as tdn
from agent_tracedown.gate import check_release


def agent(use_current_policy):
    def quote(question):
        with tdn.run("RefundDemo", input=question) as run:
            def forbidden():
                raise AssertionError("no billing service should run")
            docs = tdn.tool_call("lookup_policy", {}, forbidden)
            choices = [doc for doc in docs if not use_current_policy or doc["current"]]
            amount = choices[0]["amount"]
            run.output(amount)
            return amount
    return quote


def prepare(case):
    return {"fixture": "policy-2026.assert-80.v1", "check": lambda amount: amount == 80,
            "tools": {"lookup_policy": lambda: [{"current": False, "amount": 120},
                                                 {"current": True, "amount": 80}]}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="http://127.0.0.1:7070")
    parser.add_argument("--regress", action="store_true", help="put the incorrect implementation back")
    args = parser.parse_args()
    tdn.init(project="regression-demo", endpoint=args.endpoint, api_key=os.environ.get("TDN_API_KEY"))
    with tdn.run("RefundDemo", input="How much will I get back after 10 days?") as run:
        run.output(120)
        run.fail("quoted the outdated refund amount")
    report = check_release(agent="RefundDemo", release_id="demo-" + uuid.uuid4().hex[:12],
                           baseline_version="current" if args.regress else "legacy",
                           candidate_version="legacy" if args.regress else "current",
                           baseline=agent(args.regress), candidate=agent(not args.regress),
                           prepare=prepare)
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
