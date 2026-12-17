"""Skill: crm_hygiene. Audit Zoho CRM deals across businesses and produce structured cleanup actions."""
from __future__ import annotations

from datetime import timedelta

from ops_core import CLOSED_STAGES, STALL_DAYS, first_name, parse_dt
from skills import Skill


def _iso(ctx: dict, days: int) -> str:
    return (ctx["as_of"] + timedelta(days=days)).date().isoformat()


def audit(ctx: dict) -> list[dict]:
    """Flag open deals that are stale, have no next step, or have no amount."""
    stall = ctx.get("stall_days", STALL_DAYS)
    entries = []
    for d in ctx["deals"]:
        if d["stage"].lower() in CLOSED_STAGES:
            continue
        issues = []
        idle = None
        if d.get("last_activity"):
            idle = int((ctx["as_of"] - parse_dt(d["last_activity"])).total_seconds() / 86400)
            if idle >= stall:
                issues.append({"code": "stale", "detail": f"{idle} days without activity"})
        if not str(d.get("next_step", "")).strip():
            issues.append({"code": "missing_next_step", "detail": "No next step recorded"})
        if not float(d.get("amount") or 0):
            issues.append({"code": "missing_amount", "detail": "Amount is zero or empty"})
        if not issues:
            continue
        stale = any(i["code"] == "stale" for i in issues)
        severity = "high" if stale and (idle >= 14 or float(d["amount"]) >= 40000) else ("medium" if stale else "low")
        entries.append({
            "deal_id": d["id"], "business": d["business"], "deal_name": d["deal_name"], "account": d["account"],
            "owner": d["owner"], "stage": d["stage"], "amount": float(d["amount"]), "days_idle": idle,
            "issues": issues, "severity": severity,
        })
    rank = {"high": 0, "medium": 1, "low": 2}
    entries.sort(key=lambda e: (rank[e["severity"]], -(e["days_idle"] or 0), e["deal_id"]))
    return entries


def cleanup_actions(entries: list[dict], ctx: dict) -> list[dict]:
    actions = []
    for e in entries:
        for i in e["issues"]:
            kind = {"stale": "follow_up", "missing_next_step": "set_next_step", "missing_amount": "set_amount"}[i["code"]]
            actions.append({"deal_id": e["deal_id"], "business": e["business"], "action": kind, "owner": e["owner"],
                            "due": _iso(ctx, 2 if kind == "follow_up" else 5), "reason": i["detail"],
                            "priority": "High" if e["severity"] == "high" else "Normal"})
    return actions


def run(ctx: dict) -> dict:
    entries = audit(ctx)
    open_deals = [d for d in ctx["deals"] if d["stage"].lower() not in CLOSED_STAGES]
    count = lambda code: sum(1 for e in entries for i in e["issues"] if i["code"] == code)
    return {
        "audit": entries,
        "actions": cleanup_actions(entries, ctx),
        "summary": {
            "deals_audited": len(open_deals), "deals_flagged": len(entries), "stale": count("stale"),
            "missing_next_step": count("missing_next_step"), "missing_amount": count("missing_amount"),
            "pipeline_at_risk": sum(e["amount"] for e in entries if any(i["code"] == "stale" for i in e["issues"])),
        },
    }


def _find_deal(ctx: dict, text: str, company: str) -> dict | None:
    hay = f"{company} {text}".lower()
    for d in ctx["deals"]:
        if d["account"] and d["account"].lower() in hay:
            return d
    return None


def _thread_for(ctx: dict, deal_id: str) -> dict | None:
    for c in ctx.get("correlations", []):
        if c["kind"] == "thread_to_deal" and deal_id in c["sources"]["zoho_crm"]:
            msg_id = c["sources"]["gmail"][0]
            return next((m for m in ctx["messages"] if m["id"] == msg_id), None)
    return None


def plan(sig: dict, ctx: dict) -> list[dict]:
    kind, data = sig["kind"], sig["data"]
    if kind == "stalled_deal":
        deal = next(d for d in ctx["deals"] if d["id"] == data["deal_id"])
        thread = _thread_for(ctx, deal["id"])
        greeting = f"Hi {first_name(deal['contact'])},"
        if thread:
            body = (f"{greeting}\n\nThank you for your note on '{thread['subject']}'. I have asked the team to reply in full today so "
                    f"{deal['deal_name']} can keep moving.\n\nThanks,\n{deal['owner']}")
        else:
            body = (f"{greeting}\n\nFollowing up on {deal['deal_name']}. Next step on our side: {deal['next_step'] or 'confirm timing'}. "
                    f"Would a short call this week help move it forward?\n\nThanks,\n{deal['owner']}")
        calls = []
        if deal.get("contact_email"):
            calls.append({"tool": "gmail.create_draft", "args": {"to": deal["contact_email"], "subject": f"Checking in on {deal['deal_name']}", "body": body, "business": deal["business"]}})
        calls.append({"tool": "zoho.create_task", "args": {
            "Subject": f"Follow up: {deal['deal_name']}", "What_Id": deal["id"], "Due_Date": _iso(ctx, 2),
            "Priority": "High" if data["severity"] == "high" else "Normal", "Owner": deal["owner"],
            "Description": "Stale deal: " + "; ".join(i["detail"] for i in data["issues"])}})
        return calls
    if kind == "deal_data_gap":
        gaps = [i["detail"] for i in data["issues"]]
        return [{"tool": "zoho.create_task", "args": {
            "Subject": f"Fix deal data: {data['deal_name']}", "What_Id": data["deal_id"], "Due_Date": _iso(ctx, 5),
            "Priority": "Normal", "Owner": data["owner"], "Description": "; ".join(gaps)}}]
    if kind == "incoming_request":
        deal = _find_deal(ctx, data["text"], data.get("company", ""))
        subject = f"Clean up deal: {deal['deal_name']}" if deal else "Clean up deal (account not matched)"
        args = {"Subject": subject, "Due_Date": _iso(ctx, 2), "Priority": "Normal",
                "Owner": deal["owner"] if deal else "", "Description": data["text"]}
        if deal:
            args["What_Id"] = deal["id"]
        return [{"tool": "zoho.create_task", "args": args}]
    return []


SKILL = Skill(
    name="crm_hygiene", title="CRM hygiene",
    description="Audits Zoho CRM deals across businesses, flags stale or incomplete deals and produces structured cleanup and follow-up actions.",
    handles=("stalled_deal", "deal_data_gap", "incoming_request"), md_dir="crm-hygiene", run=run, plan=plan,
)
