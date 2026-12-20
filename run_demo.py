#!/usr/bin/env python3
"""Multi-business ops and reporting demo, v2: an agentic pipeline with self-correction.

Pulls a CRM pipeline (Zoho), weekly KPIs (Sheets) and an ops inbox (Gmail) in one dual-source flow, correlates
them per business unit, then lets an agent triage every signal, run the right skill, repair failed tool calls
and write a weekly brief, a JSON report and a full run trace. Nothing is ever sent: every outbound action is
staged in a sandbox and queued for human approval.

  python3 run_demo.py --demo     zero keys, deterministic rules and templates (default)
  python3 run_demo.py --live     real sources, Claude narrative and Claude tool-use routing and repair (needs ANTHROPIC_API_KEY)
  python3 run_demo.py --live --router rules
                                 real sources with the deterministic rules router and template narrative (no Anthropic key)

All bundled sample data is SYNTHETIC example data.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import agent_pipeline
import skills
from connectors import dual_source_flow
from ops_core import (  # noqa: F401  (re-exported for callers and tests)
    DEMO_AS_OF, STALL_DAYS, build_report, http_json, load_businesses, load_sample_requests, template_narrative,
)
from skills.weekly_ops_reporting import render_brief  # noqa: F401

ROOT = Path(__file__).resolve().parent

NARRATIVE_SYSTEM = (
    "You are an operations analyst for a portfolio of small businesses. "
    "You receive a JSON analysis computed from CRM, KPI and inbox data. "
    "Write a short executive narrative. Never invent numbers that are not in the input. "
    "Never claim any email was sent: all outbound actions are pending human approval. "
    "Reply with JSON only: {\"summary\": str, \"top_risks\": [str], \"priorities\": [str]}."
)


def claude_narrative(report: dict, warnings: list[str]) -> dict:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise SystemExit("--live needs ANTHROPIC_API_KEY")
    slim = json.loads(json.dumps(report))
    for it in slim["approval_queue"]:
        it.pop("draft", None)
    payload = {
        "model": os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5"),
        "max_tokens": 1500,
        "system": NARRATIVE_SYSTEM,
        "messages": [{"role": "user", "content": json.dumps(slim)}],
    }
    try:
        body = http_json("https://api.anthropic.com/v1/messages", data=json.dumps(payload).encode(),
                         headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        return parse_narrative(body["content"][0]["text"])
    except Exception as exc:  # fall back, never fail the whole report
        warnings.append(f"Claude narrative failed ({type(exc).__name__}), used template narrative.")
        return template_narrative(report)


def parse_narrative(text: str) -> dict:
    data = json.loads(text[text.index("{"): text.rindex("}") + 1])
    return {"summary": str(data["summary"]), "top_risks": [str(x) for x in data["top_risks"]],
            "priorities": [str(x) for x in data["priorities"]]}


def post_webhook(report: dict, warnings: list[str]) -> None:
    url = os.environ.get("OPS_WEBHOOK_URL")
    if not url:
        return
    try:
        http_json(url, data=json.dumps(report).encode(), headers={"content-type": "application/json"})
    except Exception as exc:
        warnings.append(f"Webhook post failed ({type(exc).__name__}).")


def write_outputs(out_dir: Path, report: dict, result: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    trace = result["trace"]
    dump = lambda name, obj: (out_dir / name).write_text(json.dumps(obj, indent=2) + "\n")
    dump("ops_report.json", report)
    dump("run_trace.json", trace)
    dump("staged_actions.json", result["staged"])
    dump("docs_append_payload.json", result["reporting"]["docs_append_payload"])
    # retry_queue.json is written by the pipeline itself (persistent deferred queue, reloaded on the next run).
    (out_dir / "weekly_ops_brief.md").write_text(result["reporting"]["markdown"] + "\n")
    # Loaded by dashboard/index.html with a plain script tag, so it also works when opened from disk (file://).
    (out_dir / "dashboard_data.js").write_text("window.OPS_DATA = " + json.dumps({"report": report, "trace": trace}) + ";\n")


def run(mode: str, out_dir: Path, stall_days: int = STALL_DAYS, faults: bool = True, router: str | None = None) -> dict:
    """router: None picks the mode default (Claude for live, rules for demo); "rules" or "claude" forces one."""
    router = router or ("claude" if mode == "live" else "rules")
    if router == "claude" and not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("--live with the Claude router needs ANTHROPIC_API_KEY (or use --router rules)")
    warnings: list[str] = []
    businesses = load_businesses()
    data = dual_source_flow.gather(mode, warnings)
    report = build_report(mode, data["as_of"], businesses, data["deals"], data["kpi_rows"], data["messages"], stall_days, warnings)
    report["correlated_insights"] = dual_source_flow.correlate(report, data["deals"], data["messages"])
    report["sources"] = data["sources"]
    report["narrative"] = claude_narrative(report, warnings) if router == "claude" else template_narrative(report)
    report["skills"] = skills.describe()
    ctx = {
        "as_of": data["as_of"], "mode": mode, "stall_days": stall_days, "report": report, "deals": data["deals"],
        "messages": data["messages"], "kpi_rows": data["kpi_rows"], "requests": load_sample_requests(),
        "correlations": report["correlated_insights"], "business_names": {b["key"]: b["name"] for b in businesses},
    }
    result = agent_pipeline.run_pipeline(ctx, mode, agent_pipeline.DEMO_FAULTS if faults else {}, warnings,
                                         retry_queue_path=out_dir / "retry_queue.json", router=router)
    # Fuzzy (closest-match) picklist repairs go into the approval queue with their before/after diff and need explicit sign-off.
    queue = report["approval_queue"]
    for item in result["signoffs"]:
        queue.append(dict(item))
    for n, it in enumerate(queue, 1):
        it["id"] = f"A-{n:03d}"
    report["totals"]["pending_approvals"] = len(queue)
    report["retry_queue"] = result["retry_queue"]
    report["agent_run"] = {k: v for k, v in result["trace"]["summary"].items()}
    report["staged_counts"] = {k: len(v) for k, v in result["staged"].items()}
    report["crm_audit_summary"] = result["crm_audit"]["summary"]
    report["meta"]["warnings"] = warnings
    write_outputs(out_dir, report, result)
    if mode == "live":
        post_webhook(report, warnings)
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--demo", action="store_true", help="offline, deterministic, no keys (default)")
    g.add_argument("--live", action="store_true", help="real sources, Claude narrative, Claude tool-use routing and repair")
    p.add_argument("--out", default=str(ROOT / "output"))
    p.add_argument("--router", choices=["rules", "claude"], default=None,
                   help="routing and repair engine; default is claude for --live and rules for --demo. "
                        "--live --router rules reads real sources without ANTHROPIC_API_KEY")
    p.add_argument("--stall-days", type=int, default=STALL_DAYS)
    p.add_argument("--no-faults", action="store_true", help="do not inject the demo failures into the sandbox")
    a = p.parse_args(argv)
    out = Path(a.out)
    report = run("live" if a.live else "demo", out, a.stall_days, faults=not a.no_faults, router=a.router)
    t, ag = report["totals"], report["agent_run"]
    print(f"[{report['meta']['mode']}] {t['businesses']} businesses | pipeline ${t['open_pipeline']:,.0f} | "
          f"{t['stalled_deals']} stalled deals | {t['sla_breaches']} SLA breaches, {t['sla_at_risk']} at risk | "
          f"{t['negative_kpi_flags']} negative KPI flags | {t['pending_approvals']} actions awaiting approval")
    print(f"agent: {ag['operational_signals']} signals, {ag['tool_calls']} tool calls, {ag['failures']} failures, "
          f"{ag['self_corrected_steps']} self-corrected, {ag['fallbacks']} fallback | health: {ag['health']}")
    print(f"{len(report['correlated_insights'])} correlated insights (Google Workspace x Zoho CRM)")
    rq = report["retry_queue"]
    print(f"retry queue: {rq['pending']} pending ({rq['carried_over']} carried over from the previous run, "
          f"{rq['resolved_since_last_run']} resolved since), saved to {out}/retry_queue.json")
    print(f"wrote {out}/ weekly_ops_brief.md, ops_report.json, run_trace.json, staged_actions.json, docs_append_payload.json, dashboard_data.js, retry_queue.json")
    for w in report["meta"]["warnings"]:
        print("warning:", w, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
