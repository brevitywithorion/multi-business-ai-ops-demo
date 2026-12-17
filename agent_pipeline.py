"""Agentic ops pipeline with self-correction.

For every signal (inbox message, incoming request, stalled deal, deal data gap, KPI anomaly, weekly schedule tick)
the agent: 1) triages it and picks a skill and workflow, 2) asks the skill for a plan of tool calls,
3) executes each call against a sandbox, and 4) when a call fails it reads the error, diagnoses it, repairs the
payload or backs off or falls back, retries, and records every step in a structured trace.

Demo mode routes with deterministic rules. Live mode (ANTHROPIC_API_KEY) asks Claude to route and to repair
payloads through Messages API tool use, and falls back to the rules if a call fails.
All writes go to an in-memory sandbox (drafts, tasks, deals, call tasks, doc appends). Nothing is sent.
"""
from __future__ import annotations

import difflib
import json
import os
import re
from datetime import date, datetime, timedelta

import skills
from ops_core import classify_text, http_json

MAX_ATTEMPTS = 5
MAX_TRANSIENT_FAILURES = 3
ZOHO_STAGES = ["Qualification", "Needs Analysis", "Proposal Sent", "Negotiation", "Closed Won", "Closed Lost"]
PRIORITIES = ["High", "Normal", "Low"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STAGE_ALIASES = {"qualified": "Qualification", "new": "Qualification", "lead": "Qualification", "qualify": "Qualification",
                 "proposal": "Proposal Sent", "quote sent": "Proposal Sent", "negotiating": "Negotiation",
                 "won": "Closed Won", "lost": "Closed Lost"}
SEASONS = {"spring": (3, 20), "summer": (6, 21), "fall": (9, 22), "autumn": (9, 22), "winter": (12, 21)}
CLEANUP_WORDS = ("clean up", "cleanup", "clean-up")

# Faults the sandbox injects in demo mode, keyed by (signal id, tool). They stand in for real-world flakiness.
DEMO_FAULTS = {
    ("SIG-REQ-R-902", "gmail.create_draft"): {"times": 1, "error": {
        "code": "RATE_LIMIT_EXCEEDED", "message": "Too many requests. Retry after 30 seconds.", "status": 429, "retry_after": 30}},
    ("SIG-REQ-R-903", "zoho.create_task"): {"times": 99, "error": {
        "code": "SERVICE_UNAVAILABLE", "message": "Zoho CRM is temporarily unavailable.", "status": 503}},
}

ROUTER_SYSTEM = (
    "You route operations signals for a portfolio of small businesses. Pick exactly one skill by calling its tool. "
    "ops_triage handles inbox messages, incoming requests (urgent, leads, general) and KPI anomalies. "
    "crm_hygiene handles stalled deals, deal data gaps and requests to clean up a deal. "
    "weekly_ops_reporting handles the weekly schedule tick. Include a short workflow name and a one-sentence reason."
)
REPAIR_SYSTEM = (
    "A CRM or email API rejected a payload. Read the error and return the corrected payload by calling the tool. "
    "Change only the field the error names. Use valid picklist values, numbers for amounts and ISO dates (YYYY-MM-DD). "
    "Never invent contact details."
)


class ToolError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, details: dict | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.details, self.retry_after = details or {}, retry_after

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "status": self.status,
                "details": self.details, "retry_after": self.retry_after}


# ------------------------------------------------------------------ sandbox

class Sandbox:
    """In-memory stand-in for Zoho CRM, Gmail and Docs. Validates payloads like the real APIs do."""

    def __init__(self, business_keys: set[str], faults: dict | None = None):
        self.business_keys = business_keys
        self.faults = {k: {"times": v["times"], "error": v["error"]} for k, v in (faults or {}).items()}
        self.state: dict[str, list] = {"deals": [], "tasks": [], "drafts": [], "call_tasks": [], "doc_appends": [], "deferred": []}
        self._n = 0

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}_{self._n:04d}"

    def call(self, tool: str, args: dict, signal_id: str) -> dict:
        fault = self.faults.get((signal_id, tool))
        if fault and fault["times"] > 0:
            fault["times"] -= 1
            raise ToolError(**fault["error"])
        return getattr(self, "_" + tool.replace(".", "_"))(args)

    @staticmethod
    def _bad(field: str, expected: str, value, allowed: list | None = None) -> ToolError:
        d = {"api_name": field, "expected_data_type": expected, "received": value}
        if allowed:
            d["allowed_values"] = allowed
        return ToolError("INVALID_DATA", f"invalid data: {field} must be {expected}", 400, d)

    def _zoho_create_deal(self, a: dict) -> dict:
        if not str(a.get("Deal_Name", "")).strip():
            raise ToolError("MANDATORY_NOT_FOUND", "required field not found: Deal_Name", 400, {"api_name": "Deal_Name", "expected_data_type": "text"})
        if a.get("Stage") not in ZOHO_STAGES:
            raise self._bad("Stage", "picklist", a.get("Stage"), ZOHO_STAGES)
        if isinstance(a.get("Amount"), bool) or not isinstance(a.get("Amount"), (int, float)):
            raise self._bad("Amount", "double", a.get("Amount"))
        if not ISO_DATE_RE.match(str(a.get("Closing_Date", ""))):
            raise self._bad("Closing_Date", "date", a.get("Closing_Date"))
        if a.get("Business_Unit") not in self.business_keys:
            raise self._bad("Business_Unit", "picklist", a.get("Business_Unit"), sorted(self.business_keys))
        rec = {"id": self._id("deal"), **a}
        self.state["deals"].append(rec)
        return {"id": rec["id"], "status": "created"}

    def _zoho_create_task(self, a: dict) -> dict:
        if not str(a.get("Subject", "")).strip():
            raise ToolError("MANDATORY_NOT_FOUND", "required field not found: Subject", 400, {"api_name": "Subject", "expected_data_type": "text"})
        if not ISO_DATE_RE.match(str(a.get("Due_Date", ""))):
            raise self._bad("Due_Date", "date", a.get("Due_Date"))
        if a.get("Priority") not in PRIORITIES:
            raise self._bad("Priority", "picklist", a.get("Priority"), PRIORITIES)
        rec = {"id": self._id("task"), **a}
        self.state["tasks"].append(rec)
        return {"id": rec["id"], "status": "created"}

    def _gmail_create_draft(self, a: dict) -> dict:
        if not EMAIL_RE.match(str(a.get("to", ""))):
            raise ToolError("invalidArgument", "Invalid To header", 400, {"api_name": "to", "expected_data_type": "email", "received": a.get("to")})
        for f in ("subject", "body"):
            if not str(a.get(f, "")).strip():
                raise ToolError("invalidArgument", f"Missing {f}", 400, {"api_name": f, "expected_data_type": "text"})
        rec = {"id": self._id("draft"), **a, "sent": False}
        self.state["drafts"].append(rec)
        return {"id": rec["id"], "status": "draft_created", "sent": False}

    def _ops_call_task(self, a: dict) -> dict:
        if not str(a.get("customer", "")).strip() or not str(a.get("note", "")).strip():
            raise ToolError("INVALID_DATA", "customer and note are required", 400, {"api_name": "customer", "expected_data_type": "text"})
        rec = {"id": self._id("call"), **a}
        self.state["call_tasks"].append(rec)
        return {"id": rec["id"], "status": "call_task_created"}

    def _docs_append(self, a: dict) -> dict:
        if not a.get("doc_id") or not a.get("text"):
            raise ToolError("INVALID_DATA", "doc_id and text are required", 400, {"api_name": "doc_id", "expected_data_type": "text"})
        rec = {"id": self._id("docappend"), "doc_id": a["doc_id"], "chars": len(a["text"])}
        self.state["doc_appends"].append(rec)
        return {"id": rec["id"], "status": "appended"}

    def defer(self, tool: str, args: dict, signal_id: str, reason: str) -> dict:
        rec = {"id": self._id("deferred"), "tool": tool, "args": args, "signal_id": signal_id, "reason": reason,
               "retry_via": "n8n retry queue or the next scheduled run"}
        self.state["deferred"].append(rec)
        return {"id": rec["id"], "status": "deferred"}


# ----------------------------------------------------------- claude (live)

class ClaudeAgent:
    """Routing and payload repair through Claude Messages API tool use."""

    def __init__(self, key: str, model: str):
        self.key, self.model = key, model

    @classmethod
    def from_env(cls) -> "ClaudeAgent | None":
        key = os.environ.get("ANTHROPIC_API_KEY")
        return cls(key, os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5")) if key else None

    def _post(self, payload: dict) -> dict:
        return http_json("https://api.anthropic.com/v1/messages", data=json.dumps(payload).encode(),
                         headers={"x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"})

    def route(self, sig: dict, registry: dict) -> dict | None:
        tools = [{"name": f"run_{s.name}", "description": s.description,
                  "input_schema": {"type": "object", "properties": {"workflow": {"type": "string"}, "reason": {"type": "string"}},
                                   "required": ["workflow", "reason"]}} for s in registry.values()]
        slim = {"kind": sig["kind"], "business": sig["business"], "title": sig["title"], "priority": sig["priority"]}
        body = self._post({"model": self.model, "max_tokens": 300, "system": ROUTER_SYSTEM, "tools": tools,
                           "tool_choice": {"type": "any"}, "messages": [{"role": "user", "content": json.dumps(slim)}]})
        for block in body.get("content", []):
            if block.get("type") == "tool_use" and str(block.get("name", "")).removeprefix("run_") in registry:
                inp = block.get("input", {})
                return {"skill": block["name"].removeprefix("run_"), "workflow": str(inp.get("workflow", "")),
                        "reason": str(inp.get("reason", "")), "router": "claude", "confidence": None}
        return None

    def repair(self, tool: str, args: dict, err: ToolError) -> tuple[dict, str] | None:
        tools = [{"name": "submit_repaired_payload", "description": "Submit the corrected payload.",
                  "input_schema": {"type": "object", "properties": {"payload": {"type": "object"}, "explanation": {"type": "string"}},
                                   "required": ["payload", "explanation"]}}]
        user = json.dumps({"tool": tool, "payload": args, "error": err.as_dict()})
        body = self._post({"model": self.model, "max_tokens": 600, "system": REPAIR_SYSTEM, "tools": tools,
                           "tool_choice": {"type": "tool", "name": "submit_repaired_payload"},
                           "messages": [{"role": "user", "content": user}]})
        for block in body.get("content", []):
            if block.get("type") == "tool_use" and isinstance(block.get("input", {}).get("payload"), dict):
                return block["input"]["payload"], str(block["input"].get("explanation", ""))
        return None


# ------------------------------------------------------------------ routing

def route_rules(sig: dict) -> dict:
    kind, d = sig["kind"], sig["data"]
    def pick(skill: str, workflow: str, reason: str) -> dict:
        return {"skill": skill, "workflow": workflow, "reason": reason, "router": "rules", "confidence": 1.0}
    if kind == "schedule_tick":
        return pick("weekly_ops_reporting", "weekly_digest", "Weekly schedule tick: build the executive brief and append it to the shared doc.")
    if kind == "stalled_deal":
        return pick("crm_hygiene", "deal_followup", f"Deal idle for {d['days_idle']} days ({d['severity']} severity): follow up and log a task.")
    if kind == "deal_data_gap":
        return pick("crm_hygiene", "deal_data_fix", "Open deal is missing required data: ask the owner to fix it.")
    if kind == "kpi_anomaly":
        return pick("ops_triage", "kpi_ops_review", f"{d['label']} moved {d['change_pct']:+}% against baseline: open an ops review for the owner.")
    if kind == "inbox_message":
        wf = "urgent_escalation" if d["category"] == "urgent" else "reply_draft"
        return pick("ops_triage", wf, f"{d['category']} message, {d['sla_status'].replace('_', ' ')} ({d['hours_elapsed']}h of {d['sla_hours']}h window).")
    text = d["text"].lower()
    if any(w in text for w in CLEANUP_WORDS):
        return pick("crm_hygiene", "deal_cleanup_request", "Request asks for a CRM cleanup of a named deal.")
    category, _ = classify_text(d["text"])
    if category == "urgent":
        return pick("ops_triage", "urgent_escalation", "Urgent language and a possible safety issue: create a call task, not an email.")
    if category == "lead" or d.get("budget"):
        return pick("ops_triage", "lead_intake", "New inquiry: create a CRM deal when a budget is given, and draft a reply.")
    return pick("ops_triage", "reply_draft", "General request: draft a reply.")


def decide(sig: dict, registry: dict, claude: ClaudeAgent | None, warnings: list[str], fallback_count: list[int]) -> dict:
    if claude:
        try:
            got = claude.route(sig, registry)
            if got:
                return got
        except Exception:
            pass
        fallback_count[0] += 1
    return route_rules(sig)


# ------------------------------------------------------------------ signals

def build_signals(ctx: dict) -> list[dict]:
    report = ctx["report"]
    sigs: list[dict] = []
    for r in ctx["requests"]:
        urgent = classify_text(r["text"])[0] == "urgent"
        sigs.append({"id": f"SIG-REQ-{r['id']}", "kind": "incoming_request", "business": r["business"], "priority": "high" if urgent else "medium",
                     "title": f"{r['source']}: {r['text'][:80]}", "data": r})
    for key, b in report["businesses"].items():
        for m in b["inbox"]:
            if m["sla_status"] in ("breach", "at_risk"):
                sigs.append({"id": f"SIG-MSG-{m['id']}", "kind": "inbox_message", "business": key,
                             "priority": "high" if m["sla_status"] == "breach" else "medium", "title": m["subject"], "data": m})
    for e in ctx["crm_audit"]["audit"]:
        stale = any(i["code"] == "stale" for i in e["issues"])
        sigs.append({"id": f"SIG-{'DEAL' if stale else 'GAP'}-{e['deal_id']}", "kind": "stalled_deal" if stale else "deal_data_gap",
                     "business": e["business"], "priority": "high" if e["severity"] == "high" else "medium", "title": e["deal_name"], "data": e})
    for key, b in report["businesses"].items():
        for f in b["kpi_findings"]:
            if f["direction"] == "negative" and f["severity"] == "high":
                sigs.append({"id": f"SIG-KPI-{key}-{f['metric']}", "kind": "kpi_anomaly", "business": key, "priority": "high",
                             "title": f"{f['label']} {f['change_pct']:+}%", "data": f})
    return sigs


# ---------------------------------------------------------------- self-correction

def diagnose(err: ToolError, transient_failures: int) -> dict:
    d = err.details
    if err.status == 429 or err.code in ("RATE_LIMIT_EXCEEDED", "TOO_MANY_REQUESTS"):
        return {"class": "rate_limited", "strategy": "backoff_retry", "reason": f"HTTP 429: the server asked us to wait {err.retry_after or 'a moment'}s."}
    if err.status >= 500:
        if transient_failures >= MAX_TRANSIENT_FAILURES:
            return {"class": "transient", "strategy": "fallback", "reason": f"{transient_failures} transient failures in a row: stop retrying and defer the action."}
        return {"class": "transient", "strategy": "retry", "reason": f"HTTP {err.status} is transient: retry with exponential backoff."}
    if d.get("api_name"):
        return {"class": "validation", "strategy": "repair_payload",
                "reason": f"Field {d['api_name']} was rejected (expected {d.get('expected_data_type')}, got {d.get('received')!r})."}
    return {"class": "unknown", "strategy": "fallback", "reason": "Unrecognised error: defer to a human."}


def parse_amount(value) -> float | int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    m = re.search(r"(\d+(?:\.\d+)?)\s*([km])?", str(value).lower().replace(",", ""))
    if not m:
        return None
    n = float(m.group(1)) * {"k": 1000, "m": 1_000_000}.get(m.group(2) or "", 1)
    return int(n) if n == int(n) else n


def parse_date(value, as_of: datetime) -> tuple[str, str]:
    s = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%b %d %Y", "%B %d %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat(), "parse_date_format"
        except ValueError:
            pass
    for word, (month, day) in SEASONS.items():
        if word in s.lower():
            year = as_of.year if date(as_of.year, month, day) > as_of.date() else as_of.year + 1
            return date(year, month, day).isoformat(), f"season_{word}_start"
    return (as_of + timedelta(days=30)).date().isoformat(), "default_close_date_30d"


def repair_rules(tool: str, args: dict, err: ToolError, as_of: datetime) -> tuple[dict, list[dict]] | None:
    d = err.details
    field, typ, old = d.get("api_name"), d.get("expected_data_type"), args.get(d.get("api_name"))
    new = None
    if typ == "picklist" and d.get("allowed_values"):
        allowed = d["allowed_values"]
        alias = STAGE_ALIASES.get(str(old).strip().lower())
        if alias in allowed:
            new, rule = alias, "picklist_alias"
        else:
            close = difflib.get_close_matches(str(old), allowed, n=1, cutoff=0.5)
            new, rule = (close[0], "picklist_closest_match") if close else (None, "")
    elif typ in ("double", "integer"):
        new, rule = parse_amount(old), "strip_currency_to_number"
    elif typ == "date":
        new, rule = parse_date(old, as_of)
    if new is None or new == old:
        return None
    fixed = dict(args)
    fixed[field] = new
    return fixed, [{"field": field, "from": old, "to": new, "rule": rule}]


def attempt_repair(tool: str, args: dict, err: ToolError, as_of: datetime, claude: ClaudeAgent | None, warnings: list[str]):
    if claude:
        try:
            got = claude.repair(tool, args, err)
            if got and got[0] != args:
                payload, why = got
                changes = [{"field": k, "from": args.get(k), "to": v, "rule": "claude_tool_use", "explanation": why}
                           for k, v in payload.items() if args.get(k) != v]
                return payload, changes, "claude"
        except Exception as exc:
            warnings.append(f"Claude repair failed ({type(exc).__name__}), used rule-based repair.")
    got = repair_rules(tool, args, err, as_of)
    return (got[0], got[1], "rules") if got else None


def execute_step(box: Sandbox, tool: str, args: dict, sig: dict, as_of: datetime, claude: ClaudeAgent | None, warnings: list[str]) -> dict:
    """Run one tool call with the diagnose, repair or back off, retry, fallback loop."""
    attempts: list[dict] = []
    cur = dict(args)
    transient = 0
    for n in range(1, MAX_ATTEMPTS + 1):
        try:
            result = box.call(tool, cur, sig["id"])
            attempts.append({"n": n, "args": cur, "outcome": "ok", "result": result})
            repairs = sum(1 for a in attempts if a.get("repair"))
            status = "self_corrected" if repairs else ("recovered_after_retry" if n > 1 else "succeeded")
            return {"tool": tool, "status": status, "attempts": attempts, "result": result, "final_args": cur}
        except ToolError as err:
            if err.status >= 500:
                transient += 1
            diag = diagnose(err, transient)
            att = {"n": n, "args": cur, "outcome": "error", "error": err.as_dict(), "diagnosis": diag}
            attempts.append(att)
            strategy = diag["strategy"]
            if strategy == "repair_payload":
                fixed = attempt_repair(tool, cur, err, as_of, claude, warnings)
                if fixed:
                    cur = fixed[0]
                    att["repair"] = {"changes": fixed[1], "by": fixed[2]}
                    continue
                att["diagnosis"] = {**diag, "strategy": "fallback", "reason": diag["reason"] + " No safe automatic repair exists."}
                strategy = "fallback"
            if strategy == "backoff_retry":
                att["waited_s"] = err.retry_after or 2 ** n
                continue
            if strategy == "retry":
                att["waited_s"] = 2 ** n
                continue
            break
    reason = attempts[-1]["diagnosis"]["reason"] if attempts and attempts[-1].get("diagnosis") else "attempts exhausted"
    result = box.defer(tool, cur, sig["id"], reason)
    return {"tool": tool, "status": "fallback_applied", "attempts": attempts, "result": result, "final_args": cur}


def run_status(steps: list[dict]) -> str:
    if not steps:
        return "no_action"
    statuses = {s["status"] for s in steps}
    if "failed" in statuses:
        return "failed"
    if "fallback_applied" in statuses:
        return "completed_with_fallback"
    if statuses & {"self_corrected", "recovered_after_retry"}:
        return "self_corrected"
    return "succeeded"


def execute_signal(sig: dict, decision: dict, registry: dict, box: Sandbox, ctx: dict, claude, warnings) -> dict:
    skill = registry[decision["skill"]]
    calls = skill.plan(sig, ctx)
    steps = [execute_step(box, c["tool"], c["args"], sig, ctx["as_of"], claude, warnings) for c in calls]
    return {"signal_id": sig["id"], "business": sig["business"], "kind": sig["kind"], "title": sig["title"], "priority": sig["priority"],
            "decision": decision, "skill_call": {"skill": skill.name, "workflow": decision["workflow"], "planned_tool_calls": len(calls)},
            "steps": steps, "status": run_status(steps)}


# ------------------------------------------------------------------- trace

def summarize(runs: list[dict], businesses: list[str]) -> dict:
    steps = [s for r in runs for s in r["steps"]]
    attempts = [a for s in steps for a in s["attempts"]]
    failures = [a for a in attempts if a["outcome"] == "error"]
    corrected = [s for s in steps if s["status"] in ("self_corrected", "recovered_after_retry")]
    fallbacks = [s for s in steps if s["status"] == "fallback_applied"]
    failed = [s for s in steps if s["status"] == "failed"]
    by_skill = {n: {"runs": 0, "steps": 0, "self_corrected": 0, "fallbacks": 0} for n in skills.registry()}
    by_biz = {b: {"runs": 0, "steps": 0, "self_corrected": 0, "fallbacks": 0, "failed": 0} for b in businesses}
    for r in runs:
        s_ = by_skill[r["skill_call"]["skill"]]
        b_ = by_biz.setdefault(r["business"], {"runs": 0, "steps": 0, "self_corrected": 0, "fallbacks": 0, "failed": 0})
        s_["runs"] += 1
        b_["runs"] += 1
        for s in r["steps"]:
            for t in (s_, b_):
                t["steps"] += 1
            if s["status"] in ("self_corrected", "recovered_after_retry"):
                s_["self_corrected"] += 1
                b_["self_corrected"] += 1
            if s["status"] == "fallback_applied":
                s_["fallbacks"] += 1
                b_["fallbacks"] += 1
            if s["status"] == "failed":
                b_["failed"] += 1
    ok_steps = len(steps) - len(fallbacks) - len(failed)
    return {
        "operational_signals": sum(1 for r in runs if r["kind"] != "schedule_tick"), "skill_runs_total": len(runs),
        "steps": len(steps), "tool_calls": len(attempts), "failures": len(failures),
        "self_corrected_steps": len(corrected), "repairs": sum(1 for a in attempts if a.get("repair")),
        "retries": sum(1 for s in steps for a in s["attempts"] if a["n"] > 1),
        "fallbacks": len(fallbacks), "failed_steps": len(failed),
        "success_rate": round(100 * ok_steps / len(steps), 1) if steps else 100.0,
        "health": "failing" if failed else ("attention" if fallbacks else "healthy"),
        "by_skill": by_skill, "by_business": by_biz,
    }


def correction_lines(runs: list[dict]) -> list[str]:
    lines = []
    for r in runs:
        for s in r["steps"]:
            changes = [c for a in s["attempts"] if a.get("repair") for c in a["repair"]["changes"]]
            waits = [a["waited_s"] for a in s["attempts"] if a.get("waited_s")]
            if s["status"] == "self_corrected":
                fix = "; ".join(f"{c['field']} {c['from']!r} became {c['to']!r}" for c in changes)
                lines.append(f"{r['signal_id']} {s['tool']}: repaired and retried ({fix}).")
            elif s["status"] == "recovered_after_retry":
                lines.append(f"{r['signal_id']} {s['tool']}: rate limited, waited {sum(waits)}s and retried successfully.")
            elif s["status"] == "fallback_applied":
                lines.append(f"{r['signal_id']} {s['tool']}: still failing after {len(s['attempts'])} attempts, deferred to {s['result']['id']}.")
    return lines


def build_events(runs: list[dict], as_of: datetime) -> list[dict]:
    events: list[dict] = []
    t = as_of

    def add(etype: str, run: dict, **kw) -> None:
        nonlocal t
        t += timedelta(milliseconds=250)
        events.append({"seq": len(events) + 1, "at": t.isoformat(timespec="milliseconds"), "type": etype,
                       "signal_id": run["signal_id"], "business": run["business"], **kw})

    for r in runs:
        add("signal_received", r, kind=r["kind"], title=r["title"], priority=r["priority"])
        add("triage_decision", r, **{k: r["decision"][k] for k in ("skill", "workflow", "reason", "router")})
        add("skill_call", r, skill=r["skill_call"]["skill"], planned_tool_calls=r["skill_call"]["planned_tool_calls"])
        for s in r["steps"]:
            for a in s["attempts"]:
                if a["n"] > 1:
                    add("retry", r, tool=s["tool"], attempt=a["n"])
                add("tool_call", r, tool=s["tool"], attempt=a["n"], outcome=a["outcome"])
                if a["outcome"] == "error":
                    add("tool_error", r, tool=s["tool"], attempt=a["n"], code=a["error"]["code"], message=a["error"]["message"], status=a["error"]["status"])
                    add("diagnosis", r, tool=s["tool"], attempt=a["n"], **a["diagnosis"])
                    if a.get("repair"):
                        add("repair", r, tool=s["tool"], attempt=a["n"], by=a["repair"]["by"], changes=a["repair"]["changes"])
                    if a.get("waited_s"):
                        t += timedelta(seconds=a["waited_s"])
                        add("backoff", r, tool=s["tool"], attempt=a["n"], waited_s=a["waited_s"])
            if s["status"] == "fallback_applied":
                add("fallback", r, tool=s["tool"], deferred_id=s["result"]["id"])
            add("step_result", r, tool=s["tool"], status=s["status"], attempts=len(s["attempts"]))
        add("run_result", r, status=r["status"])
    return events


def run_pipeline(ctx: dict, mode: str = "demo", faults: dict | None = None, warnings: list[str] | None = None) -> dict:
    warnings = warnings if warnings is not None else []
    registry = skills.registry()
    claude = ClaudeAgent.from_env() if mode == "live" else None
    box = Sandbox(set(ctx["business_names"]), faults)
    ctx["crm_audit"] = registry["crm_hygiene"].run(ctx)
    fell_back = [0]
    runs = []
    for sig in build_signals(ctx):
        runs.append(execute_signal(sig, decide(sig, registry, claude, warnings, fell_back), registry, box, ctx, claude, warnings))
    businesses = list(ctx["business_names"])
    ctx["agent"] = {"summary": summarize(runs, businesses), "corrections": correction_lines(runs)}
    ctx["reporting"] = registry["weekly_ops_reporting"].run(ctx)
    tick = {"id": "SIG-SCHEDULE-weekly", "kind": "schedule_tick", "business": businesses[0], "priority": "medium",
            "title": "Weekly ops digest schedule tick", "data": {"as_of": ctx["as_of"].isoformat()}}
    runs.append(execute_signal(tick, decide(tick, registry, claude, warnings, fell_back), registry, box, ctx, claude, warnings))
    if fell_back[0]:
        warnings.append(f"Claude routing returned no usable tool call for {fell_back[0]} signals, used rule-based routing for them.")
    summary = summarize(runs, businesses)
    trace = {
        "meta": {"mode": mode, "as_of": ctx["as_of"].isoformat(timespec="minutes"), "router": "claude" if claude else "rules",
                 "sandbox": True, "synthetic_data": mode == "demo",
                 "note": "All writes are staged in a sandbox. Nothing is sent. A person approves every outbound action."},
        "summary": summary, "skills": skills.describe(), "runs": runs, "events": build_events(runs, ctx["as_of"]),
    }
    return {"trace": trace, "staged": box.state, "reporting": ctx["reporting"], "crm_audit": ctx["crm_audit"]}
