---
name: weekly-ops-reporting
description: Produce the weekly executive ops and marketing brief across several businesses, plus a Google Docs append. Use when asked for a weekly report, owner digest, or ops summary.
---

# Weekly ops reporting skill

Runnable twin: skills/weekly_ops_reporting.py (renders output/weekly_ops_brief.md and the Docs append payload).

## Inputs
- The structured findings from the other skills: stalled and stale deals (crm-hygiene), KPI anomalies and inbox reply-window risks (ops-triage), and correlated insights that join Google Workspace and Zoho CRM data.
- The agent run summary: how many signals were handled, which steps failed and were self-corrected.

## Procedure
1. Open with a three to four sentence executive summary: pipeline, stalled value, reply-window breaches, KPI flags, and actions awaiting approval.
2. List the top risks (at most six) and the priorities for today, with evidence.
3. Show a portfolio snapshot table, then one section per business: KPI anomalies, stalled deals, inbox risks, marketing ideas.
4. Add the correlated insights table (a KPI drop, an email thread and a stalled deal for the same business, joined).
5. Add the agent run summary, naming any step that failed and how it was corrected.
6. End with the human approval queue and draft text for the highest-priority items.
7. Produce a plain-text version for appending to the shared Google Doc (documents.batchUpdate with insertText at the end of the segment).

## Guardrails
- Never claim anything was sent. Every outbound action is pending human approval.
- Never invent numbers. Quote only figures present in the inputs.
- Label demo or sample data as synthetic.
- Keep it plain: short sentences, no hype.

## Output
A Markdown brief (as an Artifact) and the Docs append payload.
