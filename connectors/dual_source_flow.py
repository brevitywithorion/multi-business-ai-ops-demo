"""Dual-source connector flow: Google Workspace (Sheets, Gmail) + Zoho CRM in one pass.

gather()    pulls both sources (live APIs when credentials exist, synthetic samples otherwise).
correlate() joins them by business unit and by sender, domain or account name, so a KPI drop,
            an email thread and a Zoho deal show up as one insight instead of three separate alerts.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from datetime import datetime

from ops_core import (
    CLOSED_STAGES, DEMO_AS_OF, http_json, load_sample_deals, load_sample_kpis, load_sample_messages,
)

GENERIC_DOMAINS = {"mail.example"}
ACCOUNT_STOPWORDS = {"household", "residence", "family", "group", "office", "park", "apartments", "school", "court", "plaza"}


# ------------------------------------------------------------------ sources

def live_zoho_deals(warnings: list[str]) -> list[dict] | None:
    need = ["ZOHO_CLIENT_ID", "ZOHO_CLIENT_SECRET", "ZOHO_REFRESH_TOKEN"]
    if any(not os.environ.get(k) for k in need):
        warnings.append("Zoho CRM credentials missing, using sample deals.")
        return None
    accounts = os.environ.get("ZOHO_ACCOUNTS_URL", "https://accounts.zoho.com")
    api = os.environ.get("ZOHO_API_DOMAIN", "https://www.zohoapis.com")
    q = urllib.parse.urlencode({
        "refresh_token": os.environ["ZOHO_REFRESH_TOKEN"],
        "client_id": os.environ["ZOHO_CLIENT_ID"],
        "client_secret": os.environ["ZOHO_CLIENT_SECRET"],
        "grant_type": "refresh_token",
    })
    token = http_json(f"{accounts}/oauth/v2/token?{q}", data=b"")["access_token"]
    fields = "Deal_Name,Stage,Amount,Account_Name,Contact_Name,Owner,Modified_Time,Last_Activity_Time,Business_Unit,Next_Step"
    body = http_json(f"{api}/crm/v6/Deals?fields={fields}&per_page=200",
                     headers={"Authorization": f"Zoho-oauthtoken {token}"})
    deals = []
    for d in body.get("data", []):
        last = d.get("Last_Activity_Time") or d.get("Modified_Time") or ""
        deals.append({
            "id": str(d.get("id")),
            "business": str(d.get("Business_Unit") or "unassigned").lower(),
            "deal_name": d.get("Deal_Name") or "",
            "account": (d.get("Account_Name") or {}).get("name", ""),
            "contact": (d.get("Contact_Name") or {}).get("name", "there"),
            "contact_email": "",
            "stage": d.get("Stage") or "",
            "amount": float(d.get("Amount") or 0),
            "owner": (d.get("Owner") or {}).get("name", ""),
            "last_activity": last[:19],
            "next_step": d.get("Next_Step") or "",
        })
    return deals


def live_sheet_kpis(warnings: list[str]) -> list[dict] | None:
    token, sheet = os.environ.get("GOOGLE_ACCESS_TOKEN"), os.environ.get("KPI_SHEET_ID")
    if not token or not sheet:
        warnings.append("Google Sheets credentials or KPI_SHEET_ID missing, using sample KPIs.")
        return None
    rng = urllib.parse.quote(os.environ.get("KPI_SHEET_RANGE", "KPIs!A1:H500"))
    body = http_json(f"https://sheets.googleapis.com/v4/spreadsheets/{sheet}/values/{rng}",
                     headers={"Authorization": f"Bearer {token}"})
    rows = body.get("values", [])
    if not rows:
        return []
    header = rows[0]
    return [dict(zip(header, r)) for r in rows[1:]]


def live_gmail_messages(warnings: list[str]) -> list[dict] | None:
    token = os.environ.get("GOOGLE_ACCESS_TOKEN")
    mapping = os.environ.get("GMAIL_INBOXES")
    if not token or not mapping:
        warnings.append("Gmail credentials or GMAIL_INBOXES missing, using sample inbox.")
        return None
    auth = {"Authorization": f"Bearer {token}"}
    out = []
    for biz, query in json.loads(mapping).items():
        q = urllib.parse.urlencode({"q": query, "maxResults": 25})
        listing = http_json(f"https://gmail.googleapis.com/gmail/v1/users/me/messages?{q}", headers=auth)
        for ref in listing.get("messages", []):
            m = http_json(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{ref['id']}"
                "?format=metadata&metadataHeaders=Subject&metadataHeaders=From", headers=auth)
            hdr = {h["name"]: h["value"] for h in m.get("payload", {}).get("headers", [])}
            out.append({
                "id": m["id"], "business": biz, "from": hdr.get("From", ""),
                "subject": hdr.get("Subject", ""), "snippet": m.get("snippet", ""),
                "received_at": datetime.fromtimestamp(int(m["internalDate"]) / 1000).isoformat(timespec="seconds"),
            })
    return out


def gather(mode: str, warnings: list[str]) -> dict:
    """Pull both sources in one call. Missing live credentials fall back to samples per source."""
    if mode == "live":
        as_of = datetime.now().replace(microsecond=0)
        deals, kpis, msgs = live_zoho_deals(warnings), live_sheet_kpis(warnings), live_gmail_messages(warnings)
    else:
        as_of, deals, kpis, msgs = DEMO_AS_OF, None, None, None
    origin = lambda live: "live" if live is not None else "sample"
    sources = {
        "google_workspace": {"sheets_rows": 0, "gmail_messages": 0, "sheets_origin": origin(kpis), "gmail_origin": origin(msgs)},
        "zoho_crm": {"deals": 0, "origin": origin(deals)},
    }
    deals = deals if deals is not None else load_sample_deals()
    kpis = kpis if kpis is not None else load_sample_kpis()
    msgs = msgs if msgs is not None else load_sample_messages()
    sources["google_workspace"].update(sheets_rows=len(kpis), gmail_messages=len(msgs))
    sources["zoho_crm"]["deals"] = len(deals)
    return {"as_of": as_of, "deals": deals, "kpi_rows": kpis, "messages": msgs, "sources": sources}


# -------------------------------------------------------------- correlation

def _domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower() if "@" in email else ""


def _account_tokens(account: str) -> list[str]:
    return [t for t in re.findall(r"[a-z]+", account.lower()) if len(t) >= 4 and t not in ACCOUNT_STOPWORDS]


def match_deal(msg: dict, deals: list[dict]) -> tuple[dict, str] | None:
    """Find the Zoho deal a Gmail message belongs to. Exact sender beats domain beats account name."""
    sender = msg["from"].lower()
    for d in deals:
        if d["contact_email"] and d["contact_email"].lower() == sender:
            return d, "exact_sender"
    dom = _domain(sender)
    if dom and dom not in GENERIC_DOMAINS:
        for d in deals:
            if _domain(d["contact_email"]) == dom:
                return d, "same_domain"
    text = f"{msg['subject']} {msg['snippet']}".lower()
    for d in deals:
        if any(re.search(r"\b" + re.escape(t) + r"\b", text) for t in _account_tokens(d["account"])):
            return d, "account_name"
    return None


def _thread_insight(deal: dict, stalled: dict | None, m: dict) -> tuple[str, str, str]:
    amount = f"${deal['amount']:,.0f}"
    breach = m["sla_status"] == "breach"
    if m["category"] == "urgent":
        return ("high", f"{deal['account']} reports a problem ('{m['subject']}', {m['hours_elapsed']}h old) while a {amount} deal is open in {deal['stage']}.",
                "Escalate to the account owner and respond before discussing the deal.")
    if stalled and breach:
        return ("high", f"The unanswered thread '{m['subject']}' ({m['hours_elapsed']}h vs {m['sla_hours']}h window) is likely why the {amount} deal has been idle for {stalled['days_idle']} days.",
                f"Reply to the thread first, then log the activity on deal {deal['id']}.")
    if breach:
        return ("medium", f"Overdue thread '{m['subject']}' is tied to open deal {deal['id']} ({amount}).", "Reply and log the activity on the deal.")
    if m["sla_status"] == "at_risk":
        return ("medium", f"Thread '{m['subject']}' is close to its reply window and belongs to open deal {deal['id']} ({amount}).", "Reply today and log it on the deal.")
    return ("low", f"Fresh inbound from {deal['account']} on open deal {deal['id']} ({amount}).", "Reply with next steps and update the deal's next step.")


def correlate(report: dict, deals: list[dict], messages: list[dict]) -> list[dict]:
    """Join Gmail, Sheets KPIs and Zoho deals for each business unit into correlated insights."""
    stalled_by_id = {d["id"]: d for b in report["businesses"].values() for d in b["stalled_deals"]}
    triaged = {m["id"]: m for b in report["businesses"].values() for m in b["inbox"]}
    open_deals = [d for d in deals if d["stage"].lower() not in CLOSED_STAGES]
    out: list[dict] = []

    for msg in messages:
        t = triaged.get(msg["id"])
        if not t:
            continue
        hit = match_deal(msg, [d for d in open_deals if d["business"] == msg["business"]])
        if not hit:
            continue
        deal, how = hit
        severity, insight, action = _thread_insight(deal, stalled_by_id.get(deal["id"]), t)
        out.append({
            "kind": "thread_to_deal", "business": msg["business"], "severity": severity,
            "join": {"business_unit": msg["business"], "match": how},
            "sources": {"gmail": [msg["id"]], "zoho_crm": [deal["id"]], "google_sheets": []},
            "insight": insight, "recommended_action": action,
        })

    negative_funnel = {"leads", "booked", "revenue", "cost_per_lead"}
    for key, b in report["businesses"].items():
        flags = b["kpi_findings"]
        neg = [f for f in flags if f["direction"] == "negative"]
        pos = [f for f in flags if f["direction"] == "positive"]
        stalled = b["stalled_deals"]
        risky = [m for m in b["inbox"] if m["sla_status"] in ("breach", "at_risk")]
        if not flags or not stalled:
            continue
        value = sum(d["amount"] for d in stalled)
        names = ", ".join(f"{f['label']} {f['change_pct']:+}%" for f in (neg or pos)[:3])
        response_flags = [f for f in neg if f["metric"] in ("first_response_hours", "review_score")]
        funnel_flags = [f for f in neg if f["metric"] in negative_funnel]
        if response_flags:
            sev, kind_text = "high", (f"Slow service signals ({names}) line up with {len(risky)} messages near or past their window and {len(stalled)} stalled deals (${value:,.0f}). Response time is the likely common cause.")
            action = "Fix first-response coverage this week, then re-engage the stalled deals."
        elif funnel_flags:
            sev, kind_text = "high", (f"Top of funnel is soft ({names}) while {len(stalled)} deals (${value:,.0f}) sit idle. Both ends of the pipeline need attention.")
            action = "Re-engage the stalled deals now and run a demand push to refill the funnel."
        else:
            sev, kind_text = "medium", (f"Demand is up ({names}) but {len(stalled)} deals (${value:,.0f}) are stalled. Capacity to convert, not demand, is the constraint.")
            action = "Assign follow-up owners for the stalled deals before spending more on lead generation."
        out.append({
            "kind": "kpi_mail_deal", "business": key, "severity": sev,
            "join": {"business_unit": key, "match": "business_unit"},
            "sources": {"google_sheets": [f["metric"] for f in (neg or pos)], "gmail": [m["id"] for m in risky], "zoho_crm": [d["id"] for d in stalled]},
            "insight": kind_text, "recommended_action": action,
        })

    rank = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda c: (rank[c["severity"]], c["business"], c["kind"], c["sources"]["zoho_crm"]))
    for n, c in enumerate(out, 1):
        c["id"] = f"C-{n:03d}"
    return out
