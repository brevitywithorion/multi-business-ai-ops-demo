# How this demo maps to AI operations role requirements

This table is kept out of the main README so the project reads as a general portfolio piece. It maps common requirements from AI operations and automation roles to where each one lives in the demo.

| Role requirement | Where it lives in this demo |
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

