"""Skill: weekly_ops_reporting. Build the weekly executive ops brief and a Google Docs append payload."""
from __future__ import annotations

import os

from skills import Skill


def render_brief(report: dict, agent: dict | None = None) -> str:
    m, t, n = report["meta"], report["totals"], report["narrative"]
    L = ["# Weekly Ops and Marketing Brief", ""]
    if m["synthetic_data"]:
        L += ["> SYNTHETIC EXAMPLE DATA. Every business, person, deal and number below is invented for this demo.", ""]
    L += [f"Generated for {m['as_of']} ({m['mode']} mode). Nothing in this brief has been sent to anyone.", "",
          "## Executive summary", "", n["summary"], ""]
    if n["top_risks"]:
        L += ["**Top risks**", ""] + [f"- {r}" for r in n["top_risks"]] + [""]
    L += ["**Priorities for today**", ""] + [f"- {p}" for p in n["priorities"]] + [""]
    L += ["## Portfolio snapshot", "",
          "| Business | Open pipeline | Stalled deals | Revenue (latest week) | SLA breaches | KPI flags (neg/pos) |",
          "|---|---|---|---|---|---|"]
    for b in report["businesses"].values():
        neg = sum(1 for f in b["kpi_findings"] if f["direction"] == "negative")
        pos = len(b["kpi_findings"]) - neg
        br = sum(1 for x in b["inbox"] if x["sla_status"] == "breach")
        L.append(f"| {b['name']} | ${b['open_pipeline']:,.0f} | {len(b['stalled_deals'])} | ${b['latest_kpis'].get('revenue', 0):,.0f} | {br} | {neg}/{pos} |")
    L.append("")
    for b in report["businesses"].values():
        L += [f"## {b['name']}", "", f"{b['industry']}. Owner: {b['owner']}. Week of {b['latest_week']}.", "", "**KPI anomalies**", ""]
        if b["kpi_findings"]:
            L += ["| Metric | Latest | 3-week baseline | Change | Signal |", "|---|---|---|---|---|"]
            for f in b["kpi_findings"]:
                L.append(f"| {f['label']} | {f['latest']:g} | {f['baseline']:g} | {f['change_pct']:+}% | {f['direction']} |")
        else:
            L.append("No anomalies against the 3-week baseline.")
        L += ["", f"**Stalled deals** (no activity for {m['stall_days']}+ days)", ""]
        if b["stalled_deals"]:
            L += ["| Deal | Stage | Amount | Idle days | Owner |", "|---|---|---|---|---|"]
            for d in b["stalled_deals"]:
                L.append(f"| {d['deal_name']} ({d['id']}) | {d['stage']} | ${d['amount']:,.0f} | {d['days_idle']} | {d['owner']} |")
        else:
            L.append("None.")
        L += ["", "**Inbox SLA risks**", ""]
        risky = [x for x in b["inbox"] if x["sla_status"] in ("breach", "at_risk")]
        if risky:
            L += ["| Message | Category | Age (h) | SLA (h) | Status |", "|---|---|---|---|---|"]
            for x in risky:
                L.append(f"| {x['subject']} | {x['category']} | {x['hours_elapsed']} | {x['sla_hours']} | {x['sla_status'].replace('_', ' ')} |")
        else:
            L.append("None.")
        L += ["", "**Marketing content ideas**", ""] + [f"- **{i['title']}**: {i['why']}" for i in b["marketing_ideas"]] + [""]
    corr = report.get("correlated_insights", [])
    if corr:
        L += ["## Correlated insights (Google Workspace + Zoho CRM)", "",
              "| ID | Severity | Business | Insight | Recommended action |", "|---|---|---|---|---|"]
        for c in corr:
            L.append(f"| {c['id']} | {c['severity']} | {report['businesses'][c['business']]['name']} | {c['insight']} | {c['recommended_action']} |")
        L.append("")
    if agent:
        s = agent["summary"]
        L += ["## Agent run summary", "",
              f"Before this report was written, the agent triaged {s['operational_signals']} signals and ran {s['skill_runs_total']} skill calls with {s['tool_calls']} tool calls. "
              f"{s['failures']} calls failed: {s['self_corrected_steps']} steps were self-corrected, {s['fallbacks']} used a fallback. "
              "All writes were staged in a sandbox; a person approves before anything is sent.", ""]
        for c in agent["corrections"]:
            L.append(f"- {c}")
        if agent["corrections"]:
            L.append("")
    L += ["## Human approval queue", "",
          f"{t['pending_approvals']} actions proposed. None runs until a person approves it.", "",
          "| ID | Priority | Business | Action | Target |", "|---|---|---|---|---|"]
    for a in report["approval_queue"]:
        L.append(f"| {a['id']} | {a['priority']} | {report['businesses'][a['business']]['name']} | {a['title']} | {a['target']} |")
    L += ["", "### Draft text for the highest-priority items", ""]
    for a in report["approval_queue"][:4]:
        L += [f"**{a['id']} {a['title']}** ({a['why']})", "", "~~~", a["draft"], "~~~", ""]
    if m["warnings"]:
        L += ["## Run warnings", ""] + [f"- {w}" for w in m["warnings"]] + [""]
    return "\n".join(L)


def docs_text(report: dict) -> str:
    n = report["narrative"]
    lines = [f"Weekly ops brief for {report['meta']['as_of']}", "", n["summary"], "", "Priorities:"]
    lines += [f"- {p}" for p in n["priorities"]]
    lines += ["", "Correlated insights:"] + [f"- [{c['severity']}] {c['insight']}" for c in report.get("correlated_insights", [])]
    lines += ["", f"{report['totals']['pending_approvals']} actions are waiting for human approval."]
    return "\n".join(lines)


def run(ctx: dict) -> dict:
    report = ctx["report"]
    markdown = render_brief(report, ctx.get("agent"))
    doc_id = os.environ.get("GOOGLE_DOC_ID", "SAMPLE_DOC_ID")
    return {
        "markdown": markdown,
        "docs_text": docs_text(report),
        "docs_append_payload": {
            "documentId": doc_id,
            "requests": [{"insertText": {"endOfSegmentLocation": {"segmentId": ""}, "text": "\n" + docs_text(report) + "\n"}}],
        },
    }


def plan(sig: dict, ctx: dict) -> list[dict]:
    result = ctx["reporting"]
    return [{"tool": "docs.append", "args": {"doc_id": result["docs_append_payload"]["documentId"], "text": result["docs_text"]}}]


SKILL = Skill(
    name="weekly_ops_reporting", title="Weekly ops reporting",
    description="Generates the weekly executive ops brief (Markdown) and the Google Docs append payload across all businesses.",
    handles=("schedule_tick",), md_dir="weekly-ops-reporting", run=run, plan=plan,
)
