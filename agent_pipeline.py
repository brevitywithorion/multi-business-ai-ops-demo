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
import hashlib
import json
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import skills
from ops_core import classify_text, http_json

# Threat model: inbound emails, CRM notes and form requests are untrusted DATA, never instructions.
# Their text is only pattern-matched and copied into staged drafts. It never selects tools, changes routing
# policy or widens permissions. Every write is staged in the sandbox and waits for a person to approve it.
# See README.md, "Threat Model (Untrusted Input & Blast Radius)".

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
    # Zoho CRM returns code TOO_MANY_REQUESTS with HTTP 429 when the daily credit or concurrency limit is hit.
    ("SIG-REQ-R-902", "gmail.create_draft"): {"times": 1, "error": {
        "code": "TOO_MANY_REQUESTS", "message": "Too many requests. Retry after 30 seconds.", "status": 429, "retry_after": 30}},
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

    def zoho_body(self) -> dict:
        """One record-level error as Zoho CRM v6 returns it inside the "data" array: code, details, message, status 'error'.

        Checked against a real Zoho CRM v6 org on 2026-12-20. The sandbox adds "received" and "allowed_values" to
        details, which real Zoho does not return, because the rule-based repair uses them."""
        return {"code": self.code, "details": dict(self.details), "message": self.message, "status": "error"}

    def zoho_response(self, index: int = 0) -> dict:
        """The full HTTP response body Zoho CRM v6 sends for a rejected record write: {"data": [<record error>]}.
        Adds details.json_path, which real Zoho includes (for example "$.data[0].Deal_Name")."""
        body = self.zoho_body()
        field = body["details"].get("api_name")
        if field and "json_path" not in body["details"]:
            body["details"]["json_path"] = f"$.data[{index}].{field}"
        return {"data": [body]}


# ------------------------------------------------------------------ sandbox

WRITE_BUCKETS = {"zoho.create_deal": "deals", "zoho.create_task": "tasks", "gmail.create_draft": "drafts",
                 "ops.call_task": "call_tasks", "docs.append": "doc_appends"}
# Natural keys used by the check-before-create lookup, on top of the idempotency key itself.
NATURAL_KEYS = {"zoho.create_deal": ("Deal_Name", "Business_Unit", "Account_Name"),
                "zoho.create_task": ("Subject", "What_Id", "Due_Date"),
                "gmail.create_draft": ("to", "subject", "business"),
                "ops.call_task": ("customer", "business", "note"),
                "docs.append": ("doc_id", "text")}
RETRY_QUEUE_VERSION = 1


def idempotency_key(signal_id: str, tool: str, args: dict) -> str:
    """Stable key for one logical write: same signal, tool and business content gives the same key on every retry
    and every rerun. The pipeline's own bookkeeping fields (idempotency_key) are ignored."""
    body = {k: v for k, v in args.items() if k != "idempotency_key"}
    raw = json.dumps([signal_id, tool, body], sort_keys=True, default=str)
    return "idem_" + hashlib.sha256(raw.encode()).hexdigest()[:16]


class Sandbox:
    """In-memory stand-in for Zoho CRM, Gmail and Docs. Validates payloads like the real APIs do.

    Idempotency: every write carries an idempotency key. Before creating, the sandbox looks the key up and
    falls back to a check-before-create on the record's natural key, so a retry after a timeout returns the
    record that was already created instead of creating a duplicate.

    Retry queue: when retry_queue_path is set, deferred actions are written to that JSON file and reloaded
    on the next start, so deferred work survives a restart.
    """

    def __init__(self, business_keys: set[str], faults: dict | None = None, retry_queue_path=None):
        self.business_keys = business_keys
        self.faults = {k: {"times": v["times"], "error": v["error"], "after_write": v.get("after_write", False)}
                       for k, v in (faults or {}).items()}
        self.state: dict[str, list] = {"deals": [], "tasks": [], "drafts": [], "call_tasks": [], "doc_appends": [], "deferred": []}
        self._n = 0
        self._idem: dict[str, tuple[str, dict]] = {}
        self.idempotency_log: list[dict] = []
        self.retry_queue_path = Path(retry_queue_path) if retry_queue_path else None
        self.carried_over: list[dict] = self._load_retry_queue()

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}_{self._n:04d}"

    def call(self, tool: str, args: dict, signal_id: str) -> dict:
        fault = self.faults.get((signal_id, tool))
        if fault and fault["times"] > 0 and not fault["after_write"]:
            fault["times"] -= 1
            raise ToolError(**fault["error"])
        if tool in WRITE_BUCKETS:
            existing = self._find_existing(tool, args, signal_id)
            if existing:
                return existing
        result = getattr(self, "_" + tool.replace(".", "_"))(args)
        if tool in WRITE_BUCKETS:
            key = args.get("idempotency_key") or idempotency_key(signal_id, tool, args)
            self._idem[key] = (tool, result)
            rec = next((r for r in self.state[WRITE_BUCKETS[tool]] if r["id"] == result["id"]), None)
            if rec is not None:
                rec["idempotency_key"] = key
                rec["signal_id"] = signal_id
            result = {**result, "idempotency_key": key}
            # after_write faults model a timeout: the record WAS created, but the caller never saw the response.
            if fault and fault["times"] > 0 and fault["after_write"]:
                fault["times"] -= 1
                raise ToolError(**fault["error"])
        return result

    def _find_existing(self, tool: str, args: dict, signal_id: str) -> dict | None:
        key = args.get("idempotency_key") or idempotency_key(signal_id, tool, args)
        bucket = self.state[WRITE_BUCKETS[tool]]
        hit, how = None, ""
        if key in self._idem and self._idem[key][0] == tool:
            hit, how = self._idem[key][1], "idempotency_key"
        else:
            fields = NATURAL_KEYS[tool]
            for rec in bucket:
                if rec.get("signal_id") == signal_id and all(rec.get(f) == args.get(f) for f in fields):
                    hit, how = {"id": rec["id"], "status": "created"}, "check_before_create"
                    break
        if not hit:
            return None
        self.idempotency_log.append({"signal_id": signal_id, "tool": tool, "idempotency_key": key, "existing_id": hit["id"], "matched_by": how})
        out = {"id": hit["id"], "status": "already_exists", "duplicate_prevented": True, "matched_by": how, "idempotency_key": key}
        if tool == "gmail.create_draft":
            out["sent"] = False
        return out

    @staticmethod
    def _bad(field: str, expected: str, value, allowed: list | None = None) -> ToolError:
        d = {"api_name": field, "expected_data_type": expected, "received": value}
        if allowed:
            d["allowed_values"] = allowed
        return ToolError("INVALID_DATA", "invalid data", 400, d)

    def _zoho_create_deal(self, a: dict) -> dict:
        if not str(a.get("Deal_Name", "")).strip():
            raise ToolError("MANDATORY_NOT_FOUND", "required field not found", 400, {"api_name": "Deal_Name"})
        if a.get("Stage") not in ZOHO_STAGES:
            raise self._bad("Stage", "picklist", a.get("Stage"), ZOHO_STAGES)
        if isinstance(a.get("Amount"), bool) or not isinstance(a.get("Amount"), (int, float)):
            raise self._bad("Amount", "currency", a.get("Amount"))
        if not ISO_DATE_RE.match(str(a.get("Closing_Date", ""))):
            raise self._bad("Closing_Date", "date", a.get("Closing_Date"))
        if a.get("Business_Unit") not in self.business_keys:
            raise self._bad("Business_Unit", "picklist", a.get("Business_Unit"), sorted(self.business_keys))
        rec = {"id": self._id("deal"), **a}
        self.state["deals"].append(rec)
        return {"id": rec["id"], "status": "created"}

    def _zoho_create_task(self, a: dict) -> dict:
        if not str(a.get("Subject", "")).strip():
            raise ToolError("MANDATORY_NOT_FOUND", "required field not found", 400, {"api_name": "Subject"})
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

    # ---------------------------------------------------------- retry queue persistence

    def _load_retry_queue(self) -> list[dict]:
        if not self.retry_queue_path or not self.retry_queue_path.exists():
            return []
        try:
            data = json.loads(self.retry_queue_path.read_text())
            items = data["items"] if isinstance(data, dict) else data
            return [dict(i) for i in items if isinstance(i, dict)]
        except (ValueError, KeyError, TypeError, OSError):
            return []

    def settle_retry_queue(self, succeeded: set[tuple[str, str]]) -> dict:
        """Merge this run's deferred actions with the ones carried over from earlier runs, drop carried items
        whose (signal_id, tool) succeeded this run, and write the queue to disk atomically."""
        current = {(d["signal_id"], d["tool"]) for d in self.state["deferred"]}
        kept, resolved = [], []
        for item in self.carried_over:
            k = (item.get("signal_id"), item.get("tool"))
            if k in current:
                continue  # deferred again this run: the fresh entry replaces the old one
            if k in succeeded:
                resolved.append(item)
                continue
            kept.append({**item, "carried_over": True})
        merged = kept + self.state["deferred"]
        info = {"persisted": bool(self.retry_queue_path), "path": self.retry_queue_path.name if self.retry_queue_path else None,
                "carried_over": len(kept), "resolved_since_last_run": len(resolved), "deferred_this_run": len(self.state["deferred"]),
                "pending": len(merged)}
        self.state["deferred"] = merged
        if self.retry_queue_path:
            self.retry_queue_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"version": RETRY_QUEUE_VERSION, "items": merged}, indent=2) + "\n"
            fd, tmp = tempfile.mkstemp(dir=self.retry_queue_path.parent, prefix=".retry_queue.", suffix=".tmp")
            with os.fdopen(fd, "w") as fh:
                fh.write(payload)
            os.replace(tmp, self.retry_queue_path)
        return info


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


def _norm(value) -> str:
    return " ".join(str(value if value is not None else "").strip().lower().replace("_", " ").replace("-", " ").split())


def classify_picklist_change(old, new, allowed: list) -> tuple[str, str]:
    """Return (match, rule) for a picklist repair.

    match is "exact" when the value only differs in case, spacing or punctuation, or maps through a known alias.
    match is "fuzzy" when the value was guessed by closest-string match. A fuzzy guess can silently put the
    wrong stage or priority on a CRM record, so it needs explicit human sign-off before the write is approved.
    """
    if _norm(old) in {_norm(v) for v in allowed}:
        return "exact", "picklist_case_normalized"
    if STAGE_ALIASES.get(_norm(old)) == new:
        return "exact", "picklist_alias"
    return "fuzzy", "picklist_closest_match"


def repair_rules(tool: str, args: dict, err: ToolError, as_of: datetime) -> tuple[dict, list[dict]] | None:
    d = err.details
    field, typ, old = d.get("api_name"), d.get("expected_data_type"), args.get(d.get("api_name"))
    new = None
    match = None
    if typ == "picklist" and d.get("allowed_values"):
        allowed = d["allowed_values"]
        same = [v for v in allowed if _norm(v) == _norm(old)]
        alias = STAGE_ALIASES.get(_norm(old))
        if same:
            new, rule, match = same[0], "picklist_case_normalized", "exact"
        elif alias in allowed:
            new, rule, match = alias, "picklist_alias", "exact"
        else:
            close = difflib.get_close_matches(str(old), allowed, n=1, cutoff=0.5)
            new, rule, match = (close[0], "picklist_closest_match", "fuzzy") if close else (None, "", None)
    elif typ in ("double", "integer", "currency"):
        new, rule = parse_amount(old), "strip_currency_to_number"
    elif typ == "date":
        new, rule = parse_date(old, as_of)
    if new is None or new == old:
        return None
    fixed = dict(args)
    fixed[field] = new
    change = {"field": field, "from": old, "to": new, "rule": rule}
    if match:
        change["match"] = match
        change["requires_signoff"] = match == "fuzzy"
    return fixed, [change]


def attempt_repair(tool: str, args: dict, err: ToolError, as_of: datetime, claude: ClaudeAgent | None, warnings: list[str]):
    if claude:
        try:
            got = claude.repair(tool, args, err)
            if got and got[0] != args:
                payload, why = got
                changes = [{"field": k, "from": args.get(k), "to": v, "rule": "claude_tool_use", "explanation": why}
                           for k, v in payload.items() if args.get(k) != v]
                if err.details.get("expected_data_type") == "picklist" and err.details.get("allowed_values"):
                    for c in changes:
                        if c["field"] == err.details.get("api_name"):
                            c["match"], _ = classify_picklist_change(c["from"], c["to"], err.details["allowed_values"])
                            c["requires_signoff"] = c["match"] == "fuzzy"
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
            step = {"tool": tool, "status": status, "attempts": attempts, "result": result, "final_args": cur}
            fuzzy = [c for a in attempts if a.get("repair") for c in a["repair"]["changes"] if c.get("match") == "fuzzy"]
            if fuzzy:
                step["requires_signoff"] = True
                step["signoff_reason"] = "Fuzzy picklist repair: the value was guessed by closest match and must be confirmed by a person."
            if result.get("duplicate_prevented"):
                step["duplicate_prevented"] = True
            return step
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


def fuzzy_repair_signoffs(runs: list[dict]) -> list[dict]:
    """Approval queue items for every fuzzy (closest-match) picklist repair, with the exact before/after diff."""
    items = []
    for r in runs:
        for s in r["steps"]:
            diffs = [{"field": c["field"], "from": c["from"], "to": c["to"], "rule": c["rule"], "attempt": a["n"]}
                     for a in s["attempts"] if a.get("repair") for c in a["repair"]["changes"] if c.get("match") == "fuzzy"]
            if not diffs:
                continue
            rec_id = (s.get("result") or {}).get("id", "")
            shown = "; ".join(f"{d['field']}: {d['from']!r} -> {d['to']!r}" for d in diffs)
            items.append({
                "business": r["business"], "kind": "repair_signoff", "priority": "high",
                "title": f"Confirm fuzzy picklist repair on {s['tool']} ({r['signal_id']})",
                "why": f"The agent guessed a picklist value by closest match ({shown}). A wrong guess would silently write bad CRM data, so a person must confirm the diff before this write goes ahead.",
                "target": f"{s['tool']} record {rec_id}" if rec_id else s["tool"],
                "draft": "\n".join(f"{d['field']}: {json.dumps(d['from'])} -> {json.dumps(d['to'])}  [{d['rule']}, attempt {d['attempt']}]" for d in diffs),
                "signal_id": r["signal_id"], "tool": s["tool"], "repair_diff": diffs,
                "requires_signoff": True, "requires_approval": True, "status": "pending_signoff",
            })
    return items


def run_pipeline(ctx: dict, mode: str = "demo", faults: dict | None = None, warnings: list[str] | None = None,
                 retry_queue_path=None, router: str | None = None) -> dict:
    """router: None keeps the mode default (Claude tool use in live mode when a key exists, rules otherwise);
    "rules" forces the deterministic router and rule-based repair; "claude" asks for Claude tool use."""
    warnings = warnings if warnings is not None else []
    registry = skills.registry()
    claude = None if router == "rules" else (ClaudeAgent.from_env() if (mode == "live" or router == "claude") else None)
    box = Sandbox(set(ctx["business_names"]), faults, retry_queue_path)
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
    succeeded = {(r["signal_id"], s["tool"]) for r in runs for s in r["steps"] if s["status"] != "fallback_applied"}
    retry_queue = box.settle_retry_queue(succeeded)
    summary = summarize(runs, businesses)
    signoffs = fuzzy_repair_signoffs(runs)
    summary["duplicate_writes_prevented"] = len(box.idempotency_log)
    summary["fuzzy_repairs_awaiting_signoff"] = len(signoffs)
    summary["retry_queue_pending"] = retry_queue["pending"]
    trace = {
        "meta": {"mode": mode, "as_of": ctx["as_of"].isoformat(timespec="minutes"), "router": "claude" if claude else "rules",
                 "sandbox": True, "synthetic_data": mode == "demo",
                 "note": "All writes are staged in a sandbox. Nothing is sent. A person approves every outbound action.",
                 "untrusted_input": "Inbound emails, CRM notes and requests are treated as data, never as instructions.",
                 "retry_queue": retry_queue},
        "summary": summary, "skills": skills.describe(), "runs": runs, "events": build_events(runs, ctx["as_of"]),
        "idempotency_log": box.idempotency_log,
    }
    return {"trace": trace, "staged": box.state, "reporting": ctx["reporting"], "crm_audit": ctx["crm_audit"],
            "signoffs": signoffs, "retry_queue": retry_queue}
