"""Skill: ops_triage. Triage inbox messages, requests and KPI anomalies, and draft the right response."""
from __future__ import annotations

import re
from datetime import timedelta

from ops_core import classify_text, first_name
from skills import Skill

REPLY_OPENERS = {
    "complaint": "Thank you for telling us, and I am sorry about this. I am looking into it personally today and will call or write back with a fix.",
    "billing": "Thanks for the note. I am checking the details today and will confirm in writing as soon as I have them.",
    "client": "Thanks for the update. I have this on my desk today and will come back with a clear answer.",
    "lead": "Thanks for getting in touch. We would be glad to help, and I have a few times to offer for a short call.",
    "marketing": "Thanks for thinking of us. I am reviewing the details and will reply shortly.",
    "general": "Thanks for your message. I am looking into it and will follow up shortly.",
}


def email_of(sender: str) -> str:
    m = re.search(r"<([^>]+)>", sender)
    return (m.group(1) if m else sender).strip()


def reply_body(category: str, subject: str, business_name: str, contact: str = "") -> str:
    hello = f"Hi {first_name(contact)}," if contact else "Hi,"
    opener = REPLY_OPENERS.get(category, REPLY_OPENERS["general"])
    return f"{hello}\n\nRegarding '{subject}': {opener}\n\nBest,\n{business_name}"


def run(ctx: dict) -> dict:
    """Batch view: category counts and reply-window status for every message."""
    by_cat: dict[str, int] = {}
    risky = []
    for key, b in ctx["report"]["businesses"].items():
        for m in b["inbox"]:
            by_cat[m["category"]] = by_cat.get(m["category"], 0) + 1
            if m["sla_status"] in ("breach", "at_risk"):
                risky.append({"business": key, "id": m["id"], "subject": m["subject"], "category": m["category"], "sla_status": m["sla_status"]})
    return {"triaged": sum(by_cat.values()), "by_category": by_cat, "at_risk_or_breached": risky}


def _naive_deal_payload(req: dict) -> dict:
    """First-draft Zoho payload built straight from the request text. It is deliberately naive
    (free-text stage, currency string, free-text date) so the agent's self-correction loop has real work."""
    return {
        "Deal_Name": f"{req['company']}: new inquiry", "Stage": "Qualified", "Amount": req["budget"],
        "Closing_Date": req["timeline_text"], "Business_Unit": req["business"], "Account_Name": req["company"],
        "Contact_Name": req["contact"], "Description": req["text"],
    }


def plan(sig: dict, ctx: dict) -> list[dict]:
    kind, data = sig["kind"], sig["data"]
    biz = sig["business"]
    biz_name = ctx["business_names"].get(biz, biz)
    if kind == "kpi_anomaly":
        owner = ctx["report"]["businesses"][biz]["owner"]
        return [{"tool": "zoho.create_task", "args": {
            "Subject": f"Ops review: {data['label']} {data['change_pct']:+}%", "Due_Date": (ctx["as_of"] + timedelta(days=3)).date().isoformat(),
            "Priority": "High" if data["severity"] == "high" else "Normal", "Owner": owner,
            "Description": f"Latest {data['latest']} against 3-week baseline {data['baseline']}. Find the root cause and report back."}}]
    if kind == "inbox_message":
        sender = email_of(data["from"])
        if data["category"] == "urgent":
            calls = [{"tool": "ops.call_task", "args": {"customer": sender, "business": biz, "priority": "High",
                                                        "note": f"{data['subject']} ({data['hours_elapsed']}h old, window {data['sla_hours']}h). Call now."}}]
            if "heat" not in data["subject"].lower():
                calls.append({"tool": "gmail.create_draft", "args": {"to": sender, "subject": f"Re: {data['subject']}", "business": biz,
                                                                    "body": reply_body("client", data["subject"], biz_name)}})
            return calls
        return [{"tool": "gmail.create_draft", "args": {"to": sender, "subject": f"Re: {data['subject']}", "business": biz,
                                                       "body": reply_body(data["category"], data["subject"], biz_name)}}]
    if kind == "incoming_request":
        category, _ = classify_text(data["text"])
        sender = email_of(data["from"])
        if category == "urgent":
            return [{"tool": "ops.call_task", "args": {"customer": sender, "business": biz, "priority": "High",
                                                       "note": f"Request {data['id']} ({data['source']}): {data['text']} Call now."}}]
        calls = []
        if data.get("budget"):
            calls.append({"tool": "zoho.create_deal", "args": _naive_deal_payload(data)})
        calls.append({"tool": "gmail.create_draft", "args": {"to": sender, "subject": "Re: your request", "business": biz,
                                                            "body": reply_body(category, "your request", biz_name, data["contact"])}})
        return calls
    return []


SKILL = Skill(
    name="ops_triage", title="Ops triage",
    description="Classifies inbox messages, incoming requests and KPI anomalies, then stages the right reply draft, call task, CRM deal or ops-review task.",
    handles=("inbox_message", "kpi_anomaly", "incoming_request"), md_dir="ops-triage", run=run, plan=plan,
)
