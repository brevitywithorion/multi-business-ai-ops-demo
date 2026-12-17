---
name: crm-hygiene
description: Audit Zoho CRM deals across several businesses. Use when asked to clean up the pipeline, find stale deals, check deal data quality, or produce follow-up actions for deals.
---

# CRM hygiene skill

Runnable twin: skills/crm_hygiene.py (same rules, used by the agent pipeline).

## Inputs
- Zoho Deals: id, business unit, name, account, contact, stage, amount, owner, last activity date, next step.
- Optional: open Gmail threads already matched to a deal (from the dual-source flow).

## Procedure
1. Ignore Closed Won and Closed Lost deals.
2. Flag each open deal for any of these issues:
   - stale: no activity for 10 or more days
   - missing_next_step: next step is empty
   - missing_amount: amount is zero or empty
3. Severity: high if stale and (idle 14+ days or amount 40,000 or more), medium if stale, low if only a data gap.
4. For each issue produce one structured action: deal_id, business, action (follow_up, set_next_step, set_amount), owner, due date (2 days for follow-ups, 5 for data fixes), priority, reason.
5. For stale deals with an open email thread, draft a reply that acknowledges the thread. Do not send a generic cold follow-up on top of an unanswered customer email.

## Guardrails
- Propose and draft only. Never edit, merge or delete CRM records.
- Never invent amounts, dates or contacts. If data is missing, create a task asking the owner to fill it in.
- Keep businesses separate: never mention another business's deals in a draft.
- Use Zoho field names exactly (Stage must be a valid picklist value, Amount a number, Closing_Date an ISO date). If a write is rejected, read the error, fix only the field named, and retry once per error.

## Output
JSON with audit (list of flagged deals), actions (list), and summary counts. Then a short Markdown summary for the owner.
