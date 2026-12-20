#!/usr/bin/env python3
"""Labeled triage quality eval for the rules router (demo mode).

Runs the router and the chosen skill's planner over evals/triage_labeled.json and scores each case on
four labels: skill, workflow (route), priority and planned actions (tool calls, in order).
A case is exactly correct only when all four labels match.

  python3 evals/triage_eval.py            print the report
  python3 evals/triage_eval.py --json     print the report as JSON
  python3 evals/triage_eval.py --write    also write evals/triage_eval_results.json

This measures the deterministic rules router only. Live Claude routing is not evaluated here.
Standard library only, offline.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import run_demo  # noqa: E402
import skills  # noqa: E402
from ops_core import load_businesses, load_sample_deals, load_sample_messages  # noqa: E402

LABELED = Path(__file__).resolve().parent / "triage_labeled.json"
RESULTS = Path(__file__).resolve().parent / "triage_eval_results.json"
FIELDS = ("skill", "workflow", "priority", "actions")


def build_ctx() -> dict:
    """A demo-mode context, so planners see the same deals, messages and report as a real run."""
    with tempfile.TemporaryDirectory() as d:
        report = run_demo.run("demo", Path(d), faults=False)
    businesses = load_businesses()
    return {"as_of": run_demo.DEMO_AS_OF, "mode": "demo", "report": report, "deals": load_sample_deals(),
            "messages": load_sample_messages(), "correlations": report["correlated_insights"],
            "business_names": {b["key"]: b["name"] for b in businesses},
            "reporting": {"docs_append_payload": {"documentId": "EVAL_DOC"}, "docs_text": "weekly brief"}}


def infer_priority(sig: dict, decision: dict) -> str:
    """Priority the pipeline would act on: urgent escalations and breached inbox messages are high, as are
    high-severity KPI anomalies and stalled deals. Mirrors how build_signals and the skills set priority."""
    kind, d = sig["kind"], sig["data"]
    if decision["workflow"] == "urgent_escalation":
        return "high"
    if kind == "inbox_message":
        return "high" if d.get("sla_status") == "breach" else "medium"
    if kind == "stalled_deal":
        return "high" if d.get("severity") == "high" else "medium"
    if kind == "kpi_anomaly":
        return "high"
    return "medium"


def evaluate(cases: list[dict] | None = None) -> dict:
    if cases is None:
        cases = json.loads(LABELED.read_text())["cases"]
    registry = skills.registry()
    ctx = build_ctx()
    rows = []
    for c in cases:
        sig = {"id": c["id"], "kind": c["category"], "business": c["business"], "priority": c["priority"],
               "title": c["title"], "data": c["data"]}
        decision = run_demo.agent_pipeline.route_rules(sig)
        try:
            actions = [call["tool"] for call in registry[decision["skill"]].plan(sig, ctx)]
        except Exception as exc:  # a planner crash is a wrong answer, not a skipped case
            actions = [f"error:{type(exc).__name__}"]
        actual = {"skill": decision["skill"], "workflow": decision["workflow"], "priority": infer_priority(sig, decision), "actions": actions}
        match = {f: actual[f] == c["expected"][f] for f in FIELDS}
        rows.append({"id": c["id"], "category": c["category"], "expected": c["expected"], "actual": actual,
                     "match": match, "exact": all(match.values())})

    def score(subset: list[dict]) -> dict:
        n = len(subset)
        out = {"cases": n, "exact": sum(r["exact"] for r in subset)}
        out["exact_accuracy"] = round(100 * out["exact"] / n, 1) if n else 0.0
        for f in FIELDS:
            out[f + "_accuracy"] = round(100 * sum(r["match"][f] for r in subset) / n, 1) if n else 0.0
        return out

    by_cat = {}
    for r in rows:
        by_cat.setdefault(r["category"], []).append(r)
    return {"router": "rules (demo mode)", "overall": score(rows),
            "by_category": {k: score(v) for k, v in sorted(by_cat.items())},
            "misses": [{"id": r["id"], "expected": r["expected"], "actual": r["actual"]} for r in rows if not r["exact"]],
            "rows": rows}


def format_report(res: dict) -> str:
    o = res["overall"]
    lines = [f"Triage eval ({res['router']}): {o['exact']}/{o['cases']} exact ({o['exact_accuracy']}%)",
             "  per label: " + ", ".join(f"{f} {o[f + '_accuracy']}%" for f in FIELDS),
             "  by category:"]
    for cat, s in res["by_category"].items():
        lines.append(f"    {cat:<18} {s['exact']}/{s['cases']} exact ({s['exact_accuracy']}%)")
    for m in res["misses"]:
        lines.append(f"  miss {m['id']}: expected {m['expected']} got {m['actual']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--json", action="store_true")
    p.add_argument("--write", action="store_true", help="write evals/triage_eval_results.json")
    a = p.parse_args(argv)
    res = evaluate()
    slim = {k: v for k, v in res.items() if k != "rows"}
    print(json.dumps(slim, indent=2) if a.json else format_report(res))
    if a.write:
        RESULTS.write_text(json.dumps(slim, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
