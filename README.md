# Multi-Business AI Ops and Reporting Demo

**Live interactive demo: [orionwills.com/ops-demo](https://orionwills.com/ops-demo/)** (runs in your browser, no install, synthetic data only).

A small working prototype of what an AI Specialist (Claude) builds for a group of small businesses: pull CRM, spreadsheet and inbox data, let an agent triage every signal, repair its own failed tool calls, write the weekly brief, and queue every outbound action for a person to approve.

## Architecture in one paragraph

One run pulls three sources through a dual-source flow (Zoho CRM deals, Google Sheets KPIs, Gmail inbox), joins them per business unit, and turns the results into signals: incoming requests, overdue emails, stalled or incomplete deals, KPI anomalies and the weekly schedule tick. For each signal a router (deterministic rules in demo mode, Claude tool use in live mode) picks one of three reusable skills (`ops_triage`, `crm_hygiene`, `weekly_ops_reporting`), and the skill returns a plan of tool calls. Each call goes to a sandbox that validates payloads with Zoho-style error codes. When a call fails, the agent diagnoses the error, repairs the named field, waits out a rate limit, backs off, or defers the action to a retry queue that is saved to disk. Writes carry idempotency keys so a retry cannot create duplicates, fuzzy picklist guesses are held for explicit sign-off, and every staged action waits in an approval queue for a person. The run writes a weekly brief, a JSON report, an approval queue and a structured trace of every decision, failure, repair and retry.

**All business data in this folder is synthetic example data.** The three businesses (an HVAC company, a dental clinic and a B2B SaaS consultancy), their people, deals, emails and numbers are invented.

## Run it (one command, no keys)

```bash
git clone https://github.com/brevitywithorion/multi-business-ai-ops-demo.git
cd multi-business-ai-ops-demo
python3 run_demo.py --demo
```

Python 3.9+ standard library only. It writes to `output/`: `weekly_ops_brief.md`, `ops_report.json`, `run_trace.json`, `staged_actions.json`, `docs_append_payload.json` and `dashboard_data.js`. Check it with `python3 -m unittest discover -p 'test_*.py'` (68 tests). Measure routing quality with `python3 evals/triage_eval.py` (30 labeled signals).

## What is new in v2

| Upgrade | What it adds | Where |
|---|---|---|
| Agentic pipeline with self-correction | Triages 23 signals across the 3 businesses, picks a skill and workflow for each, executes the tool calls, and when one fails it diagnoses the error, repairs the payload or backs off or falls back, then retries. Every decision, call, failure, repair, retry and final status goes into a structured trace. | `agent_pipeline.py`, `output/run_trace.json` |
| Automation status dashboard | Self-contained page (no CDN): run health, self-corrected steps, skill run counts, stalled deals, KPI flags, correlated insights, approval queue. A tiny local server adds "Run pipeline now" and auto-refresh. | `dashboard/index.html`, `serve_dashboard.py` |
| Reusable Skills layer | Three skills, each a Claude `SKILL.md` plus a runnable Python module: `ops_triage`, `crm_hygiene`, `weekly_ops_reporting`. | `skills/`, `claude-project/skills/` |
| Claude Connectors in action | One flow reads Google Workspace (Sheets, Gmail) and Zoho CRM together and joins them per business unit, so a KPI drop, an email thread and a stalled deal become one insight. | `connectors/dual_source_flow.py`, `mcp-config.example.json`, n8n join node |
| Before/After walkthrough | A 60-second screen-capture script (below). | this file |

## Before/After walkthrough (60-second screen capture)

**Before: a manual Monday.** Three businesses, three inboxes, three CRM views, one spreadsheet each. The owner spends about 90 minutes (an illustrative estimate, not a timed measurement) opening Zoho to hunt for stale deals, scanning Gmail for anything overdue, eyeballing the KPI sheet for drops, then writing a summary by hand. A customer email about a heating failure sits between invoices. When a CRM write fails (bad picklist value, rate limit, outage) someone notices days later, or never.

**After: one agentic run.** The agent reads both sources, joins them, triages every signal, runs the right skill, fixes its own failed calls, and leaves a brief plus an approval queue. A person only approves.

**The two commands to run on screen**

```bash
python3 run_demo.py --demo
python3 serve_dashboard.py --open
```

Optional on-screen live variant (needs your keys, see below): `ANTHROPIC_API_KEY=... python3 run_demo.py --live`

Live sources with the rules router, no Anthropic key needed: `python3 run_demo.py --live --router rules`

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
   - HTTP 429 (`TOO_MANY_REQUESTS`): wait the server's retry time (virtual clock, no real sleep) and retry.
   - HTTP 5xx: back off and retry, then after 3 failures defer the action to a retry queue.
   - anything it cannot fix safely: defer for a human.
5. **Trace**: `output/run_trace.json` holds runs, steps, attempts and a flat event timeline.

All writes go to an in-memory sandbox, even in live mode. The n8n workflow is where real Gmail drafts and Docs appends happen, after approval.

## Reliability: idempotency, repair sign-off and the retry queue

**Idempotency for writes.** Every write (`zoho.create_deal`, `zoho.create_task`, `gmail.create_draft`, `ops.call_task`, `docs.append`) carries an idempotency key derived from the signal, the tool and the payload, or an explicit `idempotency_key` in the payload. Before creating a record, the sandbox looks the key up. If the key is new, it still runs a check-before-create on the record's natural key for the same signal (for a deal: Deal_Name, Business_Unit and Account_Name). If either finds a record, the call returns that record with `status: "already_exists"` and `duplicate_prevented: true` instead of creating a second one. This covers the classic failure where a create succeeds on the server but the response times out: the retry finds the existing deal. The tests simulate exactly that with a fault that writes the record and then returns HTTP 504.

**Fuzzy picklist repairs need sign-off.** A picklist repair is marked `match: "exact"` when the value only differs by case or spacing, or maps through a known alias ("Qualified" to "Qualification"). It is marked `match: "fuzzy"` when the value was guessed by closest-string match ("Hgh" to "High"). A fuzzy guess can silently put the wrong value on a CRM record, so each fuzzy repair adds an approval queue item of kind `repair_signoff` that shows the exact before/after diff (`field`, `from`, `to`, `rule`) and is marked `requires_signoff: true` with status `pending_signoff`. The step in the trace also carries `requires_signoff`. The bundled demo data has no fuzzy repairs, so its queue stays at 21 items.

**Retry queue persistence.** Before this change the deferred queue lived only in memory and was written to `output/staged_actions.json` as a report, never read back. Now deferred actions are saved to `output/retry_queue.json` (written atomically) and loaded when the next run starts. A carried-over item stays pending if its signal is not retried, is replaced by the fresh entry if it is deferred again, and is removed once the same signal and tool succeed. A corrupt queue file is ignored rather than crashing the run. The run summary prints how many items are pending, carried over and resolved. `staged_actions.json` lists the merged queue under `deferred`.

## Triage quality eval

The 68 tests check that the code works. The labeled eval checks how well the router routes. `evals/triage_labeled.json` has 30 synthetic signals with the skill, workflow, priority and planned actions a careful ops coordinator would choose. Most follow the documented routing policy, and a few are deliberately harder: a safety issue worded without the urgent keywords, "clean up" used about billing rather than CRM, and a prompt-injection attempt.

```bash
python3 evals/triage_eval.py
```

Verified result for the rules router (demo mode): **28 of 30 exact (93.3%)**. Per label: skill 96.7%, workflow 93.3%, priority 96.7%, actions 93.3%.

| Category | Exact |
|---|---|
| Incoming requests | 10/12 |
| Inbox messages | 7/7 |
| Stalled deals | 4/4 |
| Deal data gaps | 3/3 |
| KPI anomalies | 3/3 |
| Schedule tick | 1/1 |

The two misses are the hard incoming requests: the gas leak request became a reply draft instead of a call task, and the billing "clean up" request was routed to CRM cleanup. The prompt-injection attempt was routed as an ordinary request and only planned a reply draft. This eval covers the rules router only. Live Claude routing has not been evaluated yet.


## What is in the folder

| Path | Purpose |
|---|---|
| `run_demo.py` | Entry point. `--demo` is offline and deterministic. `--live` pulls real sources and uses Claude. `--router rules` (or `--router claude`) picks the routing, repair and narrative engine; `--live --router rules` reads real sources with the deterministic rules router and the template narrative, so it needs no `ANTHROPIC_API_KEY`. `--no-faults` turns off the injected demo failures. |
| `agent_pipeline.py` | Signals, routing, sandbox tools, the self-correction loop, trace builder. |
| `ops_core.py` | Shared rules: stalled deals, KPI anomalies, inbox triage, approval queue. |
| `connectors/dual_source_flow.py` | Google Workspace plus Zoho CRM in one flow, and the correlation join. |
| `skills/` and `claude-project/skills/` | The skills registry: Python modules and Claude `SKILL.md` files. |
| `dashboard/index.html`, `serve_dashboard.py` | Status dashboard and its local server. |
| `sample_data/` | Synthetic Zoho deals, weekly KPIs (CSV), ops inbox, incoming requests. |
| `workflows/multi-business-ops-digest.n8n.json` | Importable n8n workflow with the dual-source join node and retries. |
| `claude-project/` | Project instructions, three skills, example connector config. |
| `test_demo.py`, `test_reliability.py`, `test_router.py` | 68 tests: analysis, routing, self-correction, skills, joins, dashboard, plus idempotency, repair sign-off, retry queue persistence and the triage eval. |
| `evals/triage_labeled.json`, `evals/triage_eval.py` | 30 labeled signals and the script that scores the rules router against them. |
| `output/retry_queue.json` | Persistent deferred retry queue, reloaded on the next run. |
| `docs/role-mapping.md` | Where each common AI operations role requirement lives in this demo. |

A mapping of this demo to common AI operations role requirements is kept separately in [docs/role-mapping.md](docs/role-mapping.md).

## What you need to run it live

Demo mode needs nothing. For `--live` and the n8n workflow:

| Need | Used for | Variable or credential |
|---|---|---|
| Anthropic API key | Narrative, tool-use routing and payload repair (`--live` with the default Claude router; not needed with `--live --router rules`); Messages API node in n8n | `ANTHROPIC_API_KEY` (optional `ANTHROPIC_MODEL`) |
| Google Workspace OAuth | Read Sheets and Gmail, append to Docs, create Gmail drafts | `GOOGLE_ACCESS_TOKEN`, `KPI_SHEET_ID`, `KPI_SHEET_RANGE`, `GMAIL_INBOXES` (JSON such as {"hvac": "to:service@example.com newer_than:7d"}), `GOOGLE_DOC_ID`. Scopes: Sheets read, Gmail read and compose (drafts only, no send), Docs edit. |
| Zoho CRM OAuth | Read the Deals module | `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN` (optional `ZOHO_ACCOUNTS_URL`, `ZOHO_API_DOMAIN`). Add a custom "Business_Unit" field on Deals. |
| n8n, Make or Zapier account | Schedule and run the workflow | n8n import file included. For Make or Zapier, set `OPS_WEBHOOK_URL` to a catch hook. |

If a source credential is missing in live mode, that source falls back to the sample data and the brief lists a warning, so a partial setup still runs.

## Honest status

- Demo-mode repairs are deterministic rules checked against a local sandbox. The alias map, the closest-match picklist repair, the currency-to-number conversion and the date parser are rules written for this project, and the sandbox that validates them was written for this project too. So demo-mode self-correction shows the control loop, not a model reasoning about an unfamiliar API.
- The sandbox uses Zoho CRM error codes and the Zoho error body shape (`code`, `details`, `message`, `status: "error"`): `MANDATORY_NOT_FOUND` for a missing required field, `INVALID_DATA` with `details.api_name` for a bad field value, and `TOO_MANY_REQUESTS` with HTTP 429 for rate limits. On 2026-12-20 the record-level shape was checked against a real Zoho CRM v6 org (see below). It does not reproduce every Zoho error, and the 429 response was not provoked against the real API.
- Verified: demo mode runs end to end, 68 tests pass, the triage eval scores 28 of 30, the dashboard renders from disk and from the local server, and the n8n and connector JSON files parse with consistent links. The Claude routing and repair calls are tested with a mocked HTTP layer.
- Not verified: live mode against real Google and Anthropic accounts, and importing the workflow into a running n8n. Expect to adjust field names and node versions on first import.
- The demo failures (a 429 and a 503) are injected into the sandbox so the self-correction loop has something real to handle. The validation errors come from the sandbox checking the agent's first-draft payloads, the way Zoho would.

## Live Zoho CRM verification (2026-12-20)

On 2026-12-20 the Zoho side was run against a real Zoho CRM org, "Orion Wills Ops Demo" (`<zoho-org-id>`), through the Zoho CRM v6 API with a Self Client refresh token. The sanitized record is in [`output/live_zoho_trace.json`](output/live_zoho_trace.json).

**Live against real Zoho:**
- The custom Deals field `Business_Unit` (picklist `hvac`, `dental`, `saas`) was confirmed through `GET /crm/v6/settings/fields?module=Deals`.
- Fictional demo data was seeded: 9 Accounts, 9 Contacts and 9 Deals, three per business unit. Four deals have intentional gaps: Holloway Residence (no Amount), Nguyen Household (no Next Step), Okafor Family (neither) and Redwood Staffing Group (no Next Step). Seeding matches records by name first, and a second run created nothing.
- The first live run of `python3 run_demo.py --live --router rules` read all 19 deals in the org: the 9 demo deals plus Zoho's 10 built-in "(Sample)" deals, which have no Business Unit and showed up as `unassigned`. The CRM audit then checked 17 open deals and flagged 12 for missing data, including all 4 intentional gaps.
- Later on 2026-12-20, with Orion's approval, Zoho's 10 built-in "(Sample)" Deals, Contacts and Accounts were deleted. They went to Zoho's recycle bin, and no "(Demo)" record was touched. The org now holds exactly 9 Accounts, 9 Contacts and 9 Deals, all "(Demo)", with 0 deals missing a Business Unit.
- The live run after cleanup read 9 deals from Zoho, all with `Business_Unit` set to hvac, dental or saas. Open pipeline is $127,450 (hvac $54,700, dental $9,250, saas $63,500), with 0 stalled deals. The CRM audit checked 9 deals and flagged 4, exactly the 4 intentional gaps (3 missing Next Step, 2 missing Amount). The agent handled 21 signals with 30 tool calls, 7 failures, 2 self-corrected steps, 1 fallback and 0 failed steps. It staged 1 deal, 7 tasks, 11 drafts, 3 call tasks and 1 doc append in the sandbox, with 1 action deferred to the retry queue. 18 actions are waiting for approval.
- Validation probes were sent to `POST /crm/v6/Deals`. A missing Deal Name returned HTTP 400 `MANDATORY_NOT_FOUND`. A non-numeric Amount and a bad Closing Date returned HTTP 400 `INVALID_DATA`.

**Not live:**
- Every write the pipeline planned stayed in the sandbox and approval queue. The pipeline writes nothing to Zoho.
- Sheets KPIs and the Gmail inbox came from the bundled synthetic samples, because no Google credentials were set.
- Routing, repair and the narrative used the rules and templates, because `ANTHROPIC_API_KEY` was not set.

**Error-shape result:**
- Real Zoho returns record errors as `{"data": [{code, details, message, status: "error"}]}`, and `details` includes `json_path`.
- After aligning the sandbox messages, the Amount type (`currency`) and adding `zoho_response()`, the missing-Deal-Name error matches real Zoho exactly. The Amount and Closing Date errors match except that the sandbox also includes `details.received`, which the repair rules use.
- Difference found: this org's API accepted an invalid `Stage` and an invalid `Business_Unit` with HTTP 201 and stored them as given. Those two probe records were deleted right after. The sandbox rejects unknown picklist values, so it is stricter than real Zoho here.
- The sandbox's stage names (`Proposal Sent`, `Negotiation`) also differ from this org's real stages (`Proposal/Price Quote`, `Negotiation/Review`). This only affects sandboxed writes.

## Threat Model (Untrusted Input & Blast Radius)

**Untrusted input.** Inbound emails, CRM notes, form requests and manager messages are treated strictly as data, never as instructions. Their text is keyword-matched to pick a category and copied into staged drafts and notes. It never selects tools, changes routing or repair rules, or widens permissions. In live mode, Claude sees signal fields as JSON data inside a fixed system prompt, and its answer must be a call to one of the registered skill tools, so text inside a signal cannot add a tool or an action.

**Blast radius, and what bounds it.**

- Nothing is sent. The agent stages drafts, tasks and deals in a sandbox. The suggested Gmail scope allows drafts only, with no send permission.
- Every write waits in the approval queue for a person. Fuzzy picklist repairs need explicit sign-off on the shown before/after diff.
- Safety-related customer messages become a call-now task, not an email.
- Idempotency keys and check-before-create stop retries from creating duplicate records.
- The worst realistic outcome of a malicious email is a bad draft or task sitting in the approval queue, where a person can reject it. It cannot send mail, change routing policy or write to a live CRM from this code.

## Safety by design

- Drafts only. The agent stages drafts and tasks in a sandbox and never sends. The suggested Gmail scope has no send permission.
- A person approves every action, and the report always says so.
- Safety-related customer messages become a call-now task, not an email.

## License

MIT. See [LICENSE](LICENSE).
