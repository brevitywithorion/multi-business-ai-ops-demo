# Multi-Business AI Ops and Reporting Demo

**Live interactive demo: [orionwills.com/ops-demo](https://orionwills.com/ops-demo/)** (runs in your browser, no install, synthetic data only).

A small working prototype of what an AI Specialist (Claude) builds for a group of small businesses: pull CRM, spreadsheet and inbox data, let an agent triage every signal, repair its own failed tool calls, write the weekly brief, and queue every outbound action for a person to approve.

**All business data in this folder is synthetic example data.** The three businesses (an HVAC company, a dental clinic and a B2B SaaS consultancy), their people, deals, emails and numbers are invented.

## Run it (one command, no keys)

```bash
git clone https://github.com/brevitywithorion/multi-business-ai-ops-demo.git
cd multi-business-ai-ops-demo
python3 run_demo.py --demo
```

Python 3.9+ standard library only. It writes to `output/`: `weekly_ops_brief.md`, `ops_report.json`, `run_trace.json`, `staged_actions.json`, `docs_append_payload.json` and `dashboard_data.js`. Check it with `python3 -m unittest test_demo.py` (43 tests).

## What is new in v2

| Upgrade | What it adds | Where |
|---|---|---|
| Agentic pipeline with self-correction | Triages 23 signals across the 3 businesses, picks a skill and workflow for each, executes the tool calls, and when one fails it diagnoses the error, repairs the payload or backs off or falls back, then retries. Every decision, call, failure, repair, retry and final status goes into a structured trace. | `agent_pipeline.py`, `output/run_trace.json` |
| Automation status dashboard | Self-contained page (no CDN): run health, self-corrected steps, skill run counts, stalled deals, KPI flags, correlated insights, approval queue. A tiny local server adds "Run pipeline now" and auto-refresh. | `dashboard/index.html`, `serve_dashboard.py` |
| Reusable Skills layer | Three skills, each a Claude `SKILL.md` plus a runnable Python module: `ops_triage`, `crm_hygiene`, `weekly_ops_reporting`. | `skills/`, `claude-project/skills/` |
| Claude Connectors in action | One flow reads Google Workspace (Sheets, Gmail) and Zoho CRM together and joins them per business unit, so a KPI drop, an email thread and a stalled deal become one insight. | `connectors/dual_source_flow.py`, `mcp-config.example.json`, n8n join node |
| Before/After walkthrough | A 60-second screen-capture script (below). | this file |

## Before/After walkthrough (60-second screen capture)

**Before: a manual Monday.** Three businesses, three inboxes, three CRM views, one spreadsheet each. The owner spends about 90 minutes opening Zoho to hunt for stale deals, scanning Gmail for anything overdue, eyeballing the KPI sheet for drops, then writing a summary by hand. A customer email about a heating failure sits between invoices. When a CRM write fails (bad picklist value, rate limit, outage) someone notices days later, or never.

**After: one agentic run.** The agent reads both sources, joins them, triages every signal, runs the right skill, fixes its own failed calls, and leaves a brief plus an approval queue. A person only approves.

**The two commands to run on screen**

```bash
python3 run_demo.py --demo
python3 serve_dashboard.py --open
```

Optional on-screen live variant (needs your keys, see below): `ANTHROPIC_API_KEY=... python3 run_demo.py --live`

**What to point at (about 60 seconds)**

| Time | Show | Point at |
|---|---|---|
| 0:00 | Terminal after command 1 | The summary line: 23 signals, 7 failures, 2 self-corrected, 1 fallback, health "attention". The failures were handled, not ignored. |
| 0:12 | Dashboard top tiles | Pipeline run health, Self-corrected steps, Fallbacks deferred, Stalled Zoho deals ($178,800). |
| 0:22 | Run trace, row `SIG-REQ-R-901` | Three rejected attempts (Stage, Amount, Closing_Date), each with its diagnosis and a repair diff, then success on attempt 4. |
| 0:35 | Run trace, row `SIG-REQ-R-902` and `SIG-REQ-R-903` | A 429 waited out and retried, and an outage that was deferred to a retry queue instead of lost. |
| 0:45 | Dual-source join table | C-005: the unanswered Fernwood email thread is the likely reason the $40,000 deal has been idle 21 days. One insight from Gmail plus Zoho. |
| 0:52 | Click "Run pipeline now" | The page refreshes from a fresh run. Then the approval queue: every action is pending, nothing was sent. |

## How the agent loop works

1. **Signals**: incoming requests, overdue or at-risk emails, stalled or incomplete deals, KPI anomalies, and the weekly schedule tick.
2. **Triage**: rules in demo mode, Claude Messages API tool use in live mode (one tool per skill). Each decision records the skill, workflow and reason.
3. **Skill plan**: the chosen skill returns tool calls (`gmail.create_draft`, `zoho.create_deal`, `zoho.create_task`, `ops.call_task`, `docs.append`).
4. **Execute with self-correction**: a sandbox validates payloads like the real APIs. On an error the agent diagnoses it:
   - validation error: repair only the named field (picklist alias or closest match, currency string to number, free-text date to ISO) and retry. In live mode Claude proposes the repair through tool use, and the sandbox still validates it.
   - HTTP 429: wait the server's retry time (virtual clock, no real sleep) and retry.
   - HTTP 5xx: back off and retry, then after 3 failures defer the action to a retry queue.
   - anything it cannot fix safely: defer for a human.
5. **Trace**: `output/run_trace.json` holds runs, steps, attempts and a flat event timeline.

All writes go to an in-memory sandbox, even in live mode. The n8n workflow is where real Gmail drafts and Docs appends happen, after approval.

## What is in the folder

| Path | Purpose |
|---|---|
| `run_demo.py` | Entry point. `--demo` is offline and deterministic. `--live` pulls real sources and uses Claude. `--no-faults` turns off the injected demo failures. |
| `agent_pipeline.py` | Signals, routing, sandbox tools, the self-correction loop, trace builder. |
| `ops_core.py` | Shared rules: stalled deals, KPI anomalies, inbox triage, approval queue. |
| `connectors/dual_source_flow.py` | Google Workspace plus Zoho CRM in one flow, and the correlation join. |
| `skills/` and `claude-project/skills/` | The skills registry: Python modules and Claude `SKILL.md` files. |
| `dashboard/index.html`, `serve_dashboard.py` | Status dashboard and its local server. |
| `sample_data/` | Synthetic Zoho deals, weekly KPIs (CSV), ops inbox, incoming requests. |
| `workflows/multi-business-ops-digest.n8n.json` | Importable n8n workflow with the dual-source join node and retries. |
| `claude-project/` | Project instructions, three skills, example connector config. |
| `test_demo.py` | 43 tests. |

## How it maps to the posting

| Posting requirement | Where it lives in this demo |
|---|---|
| Build workflows with Claude Projects | `claude-project/PROJECT_INSTRUCTIONS.md`: paste-ready system prompt with thresholds, join rules, repair rules and guardrails |
| Claude Artifacts | The brief is requested as a Markdown Artifact; `output/weekly_ops_brief.md` is that artifact |
| Claude Skills | Three skills with `SKILL.md` files and runnable twins: ops-triage, crm-hygiene, weekly-ops-reporting |
| Claude Connectors | `mcp-config.example.json` (Google Workspace and Zoho CRM, placeholders only) and the dual-source flow that uses both |
| Zoho CRM integration | Deal audit, deal creation and task creation with Zoho field names and picklist validation; Zoho REST calls in live mode; Zoho node in n8n |
| Google Workspace (Gmail, Sheets, Docs) | Gmail triage and drafts, Sheets KPI input, Docs append payload |
| Zapier, Make or n8n | The n8n workflow, plus `OPS_WEBHOOK_URL` to post the report to a Make or Zapier catch hook |
| Automate operations, reporting and admin across multiple businesses | One run covers 3 businesses with per-business status and a combined brief |
| AI for marketing, content and productivity | Data-driven content ideas and draft text per business |
| Train teams on AI tools | "Team training mode" in the Project instructions, this walkthrough, and the tests as a guided tour |

## What you need to run it live

Demo mode needs nothing. For `--live` and the n8n workflow:

| Need | Used for | Variable or credential |
|---|---|---|
| Anthropic API key | Narrative, tool-use routing and payload repair (live mode); Messages API node in n8n | `ANTHROPIC_API_KEY` (optional `ANTHROPIC_MODEL`) |
| Google Workspace OAuth | Read Sheets and Gmail, append to Docs, create Gmail drafts | `GOOGLE_ACCESS_TOKEN`, `KPI_SHEET_ID`, `KPI_SHEET_RANGE`, `GMAIL_INBOXES` (JSON such as {"hvac": "to:service@example.com newer_than:7d"}), `GOOGLE_DOC_ID`. Scopes: Sheets read, Gmail read and compose (drafts only, no send), Docs edit. |
| Zoho CRM OAuth | Read the Deals module | `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN` (optional `ZOHO_ACCOUNTS_URL`, `ZOHO_API_DOMAIN`). Add a custom "Business_Unit" field on Deals. |
| n8n, Make or Zapier account | Schedule and run the workflow | n8n import file included. For Make or Zapier, set `OPS_WEBHOOK_URL` to a catch hook. |

If a source credential is missing in live mode, that source falls back to the sample data and the brief lists a warning, so a partial setup still runs.

## Honest status

- Verified: demo mode runs end to end, 43 tests pass, the dashboard renders from disk and from the local server, and the n8n and connector JSON files parse with consistent links. The Claude routing and repair calls are tested with a mocked HTTP layer.
- Not verified: live mode against real Zoho, Google and Anthropic accounts, and importing the workflow into a running n8n. Expect to adjust field names and node versions on first import.
- The demo failures (a 429 and a 503) are injected into the sandbox so the self-correction loop has something real to handle. The validation errors come from the sandbox checking the agent's first-draft payloads, the way Zoho would.

## Safety by design

- Drafts only. The agent stages drafts and tasks in a sandbox and never sends. The suggested Gmail scope has no send permission.
- A person approves every action, and the report always says so.
- Safety-related customer messages become a call-now task, not an email.

## License

MIT. See [LICENSE](LICENSE).
