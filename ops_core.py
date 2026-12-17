"""Shared core: sample loaders, deterministic analysis rules, approval queue and report builder.

Everything here is pure Python standard library and works offline on SYNTHETIC sample data.
"""
from __future__ import annotations

import csv
import json
import re
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SAMPLE = ROOT / "sample_data"
DEMO_AS_OF = datetime(2026, 12, 14, 9, 0)
STALL_DAYS = 10
CLOSED_STAGES = {"closed won", "closed lost"}

# metric: (good direction, relative change threshold, label)
KPI_RULES = {
    "leads": ("up", 0.15, "Leads"),
    "booked": ("up", 0.15, "Booked jobs/appointments/calls"),
    "revenue": ("up", 0.15, "Revenue"),
    "first_response_hours": ("down", 0.25, "First response time (hours)"),
    "review_score": ("up", 0.05, "Review/CSAT score"),
    "cost_per_lead": ("down", 0.20, "Cost per lead"),
}

# (category, keywords, SLA hours). Order matters: first match wins.
TRIAGE_RULES = [
    ("noise", ["newsletter", "receipt", "unsubscribe"], None),
    ("urgent", ["no heat", "outage", "emergency", "urgent", "asap"], 4),
    ("complaint", ["terrible", "complaint", "refund", "unhappy", "error"], 24),
    ("client", ["sow", "contract", "contracts", "redline", "redlines", "renewal"], 24),
    ("billing", ["invoice", "billing", "pre-auth", "payment"], 48),
    ("lead", ["quote", "quotes", "new patient", "consult", "pricing", "interested"], 24),
    ("marketing", ["partnership", "webinar", "speaker", "sponsor", "offer"], 72),
]
DEFAULT_SLA = 72


def classify_text(text: str) -> tuple[str, int | None]:
    """Return (category, reply window in hours) for a piece of text. First matching rule wins."""
    text = text.lower()
    for cat, words, hours in TRIAGE_RULES:
        if any(re.search(r"\b" + re.escape(w) + r"\b", text) for w in words):
            return cat, hours
    return "general", DEFAULT_SLA


def load_sample_requests() -> list[dict]:
    return json.loads((SAMPLE / "incoming_requests.json").read_text())["requests"]


def parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def load_businesses() -> list[dict]:
    return json.loads((SAMPLE / "businesses.json").read_text())["businesses"]


def load_sample_deals() -> list[dict]:
    return json.loads((SAMPLE / "zoho_deals.json").read_text())["deals"]


def load_sample_kpis() -> list[dict]:
    with (SAMPLE / "weekly_kpis.csv").open(newline="") as fh:
        return list(csv.DictReader(fh))


def load_sample_messages() -> list[dict]:
    return json.loads((SAMPLE / "gmail_inbox.json").read_text())["messages"]


def http_json(url: str, headers: dict | None = None, data: bytes | None = None, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def analyze_deals(deals: list[dict], as_of: datetime, stall_days: int) -> dict[str, list[dict]]:
    by_biz: dict[str, list[dict]] = {}
    for d in deals:
        if d["stage"].lower() in CLOSED_STAGES or not d.get("last_activity"):
            continue
        idle = (as_of - parse_dt(d["last_activity"])).total_seconds() / 86400
        if idle < stall_days:
            continue
        priority = "high" if idle >= 14 or float(d["amount"]) >= 40000 else "medium"
        by_biz.setdefault(d["business"], []).append({
            **{k: d[k] for k in ("id", "deal_name", "account", "contact", "contact_email", "stage", "amount", "owner", "next_step")},
            "days_idle": int(idle),
            "priority": priority,
        })
    for items in by_biz.values():
        items.sort(key=lambda x: (-x["days_idle"], x["id"]))
    return by_biz


def open_pipeline(deals: list[dict]) -> dict[str, float]:
    out: dict[str, float] = {}
    for d in deals:
        if d["stage"].lower() not in CLOSED_STAGES:
            out[d["business"]] = out.get(d["business"], 0) + float(d["amount"])
    return out


def analyze_kpis(rows: list[dict]) -> dict[str, dict]:
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(r["business"], []).append(r)
    result = {}
    for biz, items in grouped.items():
        items.sort(key=lambda r: r["week_start"])
        series = []
        for r in items:
            leads = float(r["leads"])
            series.append({
                "week_start": r["week_start"], "leads": leads, "booked": float(r["booked"]),
                "revenue": float(r["revenue"]), "first_response_hours": float(r["first_response_hours"]),
                "review_score": float(r["review_score"]),
                "cost_per_lead": round(float(r["ad_spend"]) / leads, 2) if leads else 0.0,
            })
        latest, prior = series[-1], series[-4:-1] or series[:-1]
        findings = []
        for metric, (good, threshold, label) in KPI_RULES.items():
            base = sum(p[metric] for p in prior) / len(prior) if prior else 0
            if not base:
                continue
            change = (latest[metric] - base) / base
            if abs(change) < threshold:
                continue
            positive = (change > 0) == (good == "up")
            findings.append({
                "metric": metric, "label": label, "latest": round(latest[metric], 2),
                "baseline": round(base, 2), "change_pct": round(change * 100, 1),
                "direction": "positive" if positive else "negative",
                "severity": "info" if positive else ("high" if abs(change) >= 2 * threshold else "medium"),
            })
        findings.sort(key=lambda f: (f["direction"] != "negative", -abs(f["change_pct"])))
        result[biz] = {"latest_week": latest["week_start"], "latest": latest, "findings": findings}
    return result


def triage_messages(messages: list[dict], as_of: datetime) -> dict[str, list[dict]]:
    by_biz: dict[str, list[dict]] = {}
    for m in messages:
        category, sla = classify_text(f"{m['subject']} {m['snippet']}")
        elapsed = (as_of - parse_dt(m["received_at"])).total_seconds() / 3600
        if sla is None:
            status = "none"
        elif elapsed > sla:
            status = "breach"
        elif elapsed >= 0.75 * sla:
            status = "at_risk"
        else:
            status = "ok"
        by_biz.setdefault(m["business"], []).append({
            "id": m["id"], "from": m["from"], "subject": m["subject"], "category": category,
            "sla_hours": sla, "hours_elapsed": round(elapsed, 1), "sla_status": status,
        })
    order = {"breach": 0, "at_risk": 1, "ok": 2, "none": 3}
    for items in by_biz.values():
        items.sort(key=lambda x: (order[x["sla_status"]], x["id"]))
    return by_biz


def marketing_ideas(kpi: dict, triaged: list[dict]) -> list[dict]:
    ideas = []
    by_metric = {f["metric"]: f for f in kpi["findings"]}
    leads = by_metric.get("leads")
    if leads and leads["direction"] == "negative":
        ideas.append({"title": "Seasonal demand recovery push",
                      "why": f"Leads are down {abs(leads['change_pct'])}% against the 3-week baseline.",
                      "draft": "Short email and SMS to past customers with a seasonal checklist and a limited-slot booking link."})
    if leads and leads["direction"] == "positive":
        ideas.append({"title": "Amplify what is working",
                      "why": f"Leads are up {leads['change_pct']}% against the 3-week baseline.",
                      "draft": "LinkedIn post and short case-study teaser that capture the new inbound interest, plus a gated checklist."})
    review = by_metric.get("review_score")
    if review and review["direction"] == "negative":
        ideas.append({"title": "Service recovery note, pause review requests",
                      "why": f"Review score fell {abs(review['change_pct'])}%. Fix the cause before asking for more reviews.",
                      "draft": "Personal apology email to affected patients, then restart review requests after the wait-time issue is resolved."})
    cpl = by_metric.get("cost_per_lead")
    if cpl and cpl["direction"] == "negative":
        ideas.append({"title": "Ad spend review",
                      "why": f"Cost per lead is up {cpl['change_pct']}%.",
                      "draft": "Pause the weakest campaign, refresh ad copy, and re-test one new offer for a week."})
    for m in triaged:
        if m["category"] == "marketing" and m["sla_status"] in ("at_risk", "breach") and "webinar" in m["subject"].lower():
            ideas.append({"title": "Speaking slot as a content engine",
                          "why": "An open speaker invitation is close to its response window.",
                          "draft": "Accept the invitation, then turn the talk into a post series and a follow-up lead magnet."})
    if not ideas:
        ideas.append({"title": "Steady-state content", "why": "No strong marketing signal this week.",
                      "draft": "One customer story and one how-to post."})
    return ideas[:3]


def first_name(name: str) -> str:
    parts = name.replace("Dr.", "").replace("Principal", "").split()
    return parts[0] if parts else "there"


def build_queue(biz_reports: dict[str, dict], names: dict[str, str]) -> list[dict]:
    items = []
    for biz, rep in biz_reports.items():
        name = names.get(biz, biz)
        for m in rep["inbox"]:
            if m["sla_status"] not in ("breach", "at_risk"):
                continue
            if m["category"] == "urgent" and "heat" in m["subject"].lower():
                items.append({"business": biz, "kind": "phone_call_task", "priority": "high",
                              "title": f"Call back now: {m['subject']}",
                              "why": f"Safety-related request, {m['hours_elapsed']}h old against a {m['sla_hours']}h SLA. Email is not enough.",
                              "target": f"Phone call to {m['from']}",
                              "draft": "Dispatch the on-call technician and call the customer. Do not rely on email."})
                continue
            prio = "high" if m["sla_status"] == "breach" else "medium"
            items.append({"business": biz, "kind": "gmail_draft", "priority": prio,
                          "title": f"Reply draft: {m['subject']}",
                          "why": f"{m['category'].title()} message, {m['hours_elapsed']}h old, SLA {m['sla_hours']}h ({m['sla_status'].replace('_', ' ')}).",
                          "target": f"Gmail draft to {m['from']}",
                          "draft": f"Hi,\n\nThanks for reaching out about: {m['subject']}. We are looking into it today and will follow up with specifics shortly.\n\nBest,\n{name}"})
        for d in rep["stalled_deals"]:
            items.append({"business": biz, "kind": "gmail_draft", "priority": d["priority"],
                          "title": f"Follow-up on {d['deal_name']}",
                          "why": f"{d['days_idle']} days without activity, {d['stage']}, ${d['amount']:,.0f}.",
                          "target": f"Gmail draft to {d['contact_email'] or d['contact']}, plus Zoho task on deal {d['id']}",
                          "draft": f"Subject: Checking in on {d['deal_name']}\n\nHi {first_name(d['contact'])},\n\nFollowing up on {d['deal_name']}. Next step on our side: {d['next_step'] or 'confirm timing'}. Would a short call this week help move it forward?\n\nThanks,\n{d['owner']}"})
        for f in rep["kpi_findings"]:
            if f["direction"] == "negative" and f["severity"] == "high":
                items.append({"business": biz, "kind": "zoho_task", "priority": "medium",
                              "title": f"Ops review: {f['label']} {f['change_pct']:+}%",
                              "why": f"Latest {f['latest']} against baseline {f['baseline']}.",
                              "target": f"Zoho task for {rep['owner']}",
                              "draft": f"Review why {f['label'].lower()} moved {f['change_pct']:+}% and report root cause by Friday."})
        for idea in rep["marketing_ideas"]:
            items.append({"business": biz, "kind": "content_draft", "priority": "low",
                          "title": f"Content: {idea['title']}", "why": idea["why"],
                          "target": "Google Docs content calendar", "draft": idea["draft"]})
    rank = {"high": 0, "medium": 1, "low": 2}
    items.sort(key=lambda i: (rank[i["priority"]], i["kind"] != "phone_call_task", i["business"], i["title"]))
    for n, it in enumerate(items, 1):
        it["id"] = f"A-{n:03d}"
        it["requires_approval"] = True
        it["status"] = "pending_approval"
    return items


def template_narrative(report: dict) -> dict:
    t = report["totals"]
    risks = []
    for biz in report["businesses"].values():
        for m in biz["inbox"]:
            if m["sla_status"] == "breach":
                risks.append(f"{biz['name']}: SLA breach on '{m['subject']}' ({m['hours_elapsed']}h vs {m['sla_hours']}h).")
        for f in biz["kpi_findings"]:
            if f["direction"] == "negative" and f["severity"] == "high":
                risks.append(f"{biz['name']}: {f['label']} {f['change_pct']:+}% vs 3-week baseline.")
    top_deals = sorted((d for b in report["businesses"].values() for d in b["stalled_deals"]), key=lambda d: -d["amount"])[:2]
    priorities = ["Clear the safety-related and breached customer messages first."]
    priorities += [f"Re-engage {d['account']} ({d['deal_name']}, ${d['amount']:,.0f}, idle {d['days_idle']} days)." for d in top_deals]
    summary = (f"{t['businesses']} businesses, ${t['open_pipeline']:,.0f} open pipeline, of which {t['stalled_deals']} deals "
               f"(${t['stalled_value']:,.0f}) are stalled. {t['sla_breaches']} messages breached SLA and {t['sla_at_risk']} are at risk. "
               f"{t['negative_kpi_flags']} KPI flags need attention and {t['pending_approvals']} actions await human approval.")
    return {"summary": summary, "top_risks": risks[:6], "priorities": priorities}


def build_report(mode: str, as_of: datetime, businesses: list[dict], deals: list[dict], kpi_rows: list[dict],
                 messages: list[dict], stall_days: int, warnings: list[str]) -> dict:
    stalled = analyze_deals(deals, as_of, stall_days)
    pipeline = open_pipeline(deals)
    kpis = analyze_kpis(kpi_rows)
    inbox = triage_messages(messages, as_of)
    biz_reports = {}
    for b in businesses:
        k = b["key"]
        kpi = kpis.get(k, {"latest_week": "", "latest": {}, "findings": []})
        triaged = inbox.get(k, [])
        biz_reports[k] = {
            "name": b["name"], "industry": b["industry"], "owner": b["owner"],
            "open_pipeline": pipeline.get(k, 0.0),
            "latest_kpis": kpi["latest"], "latest_week": kpi["latest_week"],
            "kpi_findings": kpi["findings"],
            "stalled_deals": stalled.get(k, []),
            "inbox": triaged,
            "marketing_ideas": marketing_ideas(kpi, triaged),
        }
    names = {b["key"]: b["name"] for b in businesses}
    queue = build_queue(biz_reports, names)
    allb = list(biz_reports.values())
    totals = {
        "businesses": len(allb),
        "open_pipeline": sum(b["open_pipeline"] for b in allb),
        "stalled_deals": sum(len(b["stalled_deals"]) for b in allb),
        "stalled_value": sum(d["amount"] for b in allb for d in b["stalled_deals"]),
        "sla_breaches": sum(1 for b in allb for m in b["inbox"] if m["sla_status"] == "breach"),
        "sla_at_risk": sum(1 for b in allb for m in b["inbox"] if m["sla_status"] == "at_risk"),
        "negative_kpi_flags": sum(1 for b in allb for f in b["kpi_findings"] if f["direction"] == "negative"),
        "positive_kpi_flags": sum(1 for b in allb for f in b["kpi_findings"] if f["direction"] == "positive"),
        "pending_approvals": len(queue),
    }
    return {
        "meta": {"mode": mode, "as_of": as_of.isoformat(timespec="minutes"), "stall_days": stall_days,
                 "synthetic_data": mode == "demo", "warnings": warnings,
                 "note": "Nothing is sent automatically. Every outbound action is pending human approval."},
        "totals": totals, "businesses": biz_reports, "approval_queue": queue,
    }
