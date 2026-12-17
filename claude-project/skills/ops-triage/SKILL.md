---
name: ops-triage
description: Triage weekly operations for several small businesses. Use when asked for a weekly ops brief, CRM pipeline check, KPI anomaly review, inbox triage, or marketing draft ideas based on that data.
---

# Ops triage skill

Runnable twin: skills/ops_triage.py (same rules, used by the agent pipeline).

Reusable procedure for turning raw CRM, KPI and inbox data into a prioritized action list with guardrails.

## Inputs
- Deals (Zoho CRM): name, stage, amount, owner, last activity date.
- KPIs (Google Sheets): one row per business per week.
- Messages (Gmail): sender, subject, snippet, received time.

## Procedure
1. **Stalled deals.** List open deals with no activity for 10 or more days. Priority is high if idle 14+ days or amount is 40,000 or more, otherwise medium. Draft a short follow-up that names the agreed next step.
2. **KPI anomalies.** Compare the latest week to the average of the previous three. Flag changes beyond the thresholds in the Project instructions. Say whether the change is good or bad for that metric (for example, lower response time is good). Severity is high when the change is at least twice the threshold.
3. **Inbox triage.** Classify each message: noise, urgent, complaint, client, billing, lead, marketing, general. Use whole words, not fragments (the word "contractors" is not a contract). Compute hours since received and compare with the reply window. Status: ok, at risk (75% of window), breach.
4. **Marketing ideas.** For each business give up to three ideas tied to a specific signal (for example, leads up 46%, so amplify with a case study). If the review score dropped, pause review requests until the cause is fixed.
5. **Requests and anomalies.** Treat incoming web-form or manager requests like messages: urgent ones become a call task, leads become a CRM deal (use valid Zoho picklist values, numeric amounts and ISO dates) plus a reply draft, and each negative KPI anomaly becomes an ops-review task for the business owner.
6. **Action queue.** Merge everything into one list sorted by priority. Safety items first.

## Guardrails
- Draft only. Never send or modify anything.
- Every action carries the evidence that triggered it.
- Customer-facing drafts: no promises on price, timing or refunds. Offer a call instead.
- If two sources disagree, report both and ask which to trust.
- If a step cannot be done with the data available, say what is missing.

## Output
Return the JSON block described in the Project instructions, then the Markdown brief.
