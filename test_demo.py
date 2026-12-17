"""Checks for the ops demo (v1 analysis + v2 agent pipeline, skills, dual-source join, dashboard).

Run: python3 -m unittest test_demo.py
"""
import json
import re
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from unittest import mock

import agent_pipeline as ap
import run_demo
import skills
from connectors import dual_source_flow as dsf
from ops_core import DEMO_AS_OF, load_businesses, load_sample_deals, load_sample_messages

ROOT = Path(__file__).resolve().parent
EM, EN = "\u2014", "\u2013"


class BaseDemo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name)
        cls.report = run_demo.run("demo", cls.out)
        cls.trace = json.loads((cls.out / "run_trace.json").read_text())
        cls.runs = {r["signal_id"]: r for r in cls.trace["runs"]}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()


class AnalysisTests(BaseDemo):
    def test_outputs_exist_and_json_parses(self):
        for name in ("weekly_ops_brief.md", "ops_report.json", "run_trace.json", "staged_actions.json",
                     "docs_append_payload.json", "dashboard_data.js"):
            self.assertTrue((self.out / name).exists(), name)
        self.assertTrue((self.out / "weekly_ops_brief.md").read_text().startswith("# Weekly Ops"))
        self.assertEqual(json.loads((self.out / "ops_report.json").read_text())["totals"]["businesses"], 3)

    def test_sample_data_is_labeled_synthetic(self):
        self.assertTrue(self.report["meta"]["synthetic_data"])
        self.assertIn("SYNTHETIC EXAMPLE DATA", (self.out / "weekly_ops_brief.md").read_text())
        self.assertTrue(self.trace["meta"]["synthetic_data"])

    def test_stalled_deals_exact(self):
        ids = {d["id"] for b in self.report["businesses"].values() for d in b["stalled_deals"]}
        self.assertEqual(ids, {"D-1001", "D-1004", "D-2001", "D-2003", "D-3002", "D-3004"})
        self.assertNotIn("D-1005", ids)

    def test_kpi_directions(self):
        f = lambda k: {x["metric"]: x for x in self.report["businesses"][k]["kpi_findings"]}
        self.assertEqual(f("hvac")["leads"]["direction"], "negative")
        self.assertEqual(f("saas")["leads"]["direction"], "positive")
        self.assertEqual(f("dental")["first_response_hours"]["direction"], "negative")

    def test_inbox_triage_and_sla(self):
        msgs = {m["id"]: m for b in self.report["businesses"].values() for m in b["inbox"]}
        self.assertEqual(msgs["M-101"]["sla_status"], "breach")
        self.assertEqual(msgs["M-304"]["category"], "noise")
        self.assertEqual(msgs["M-104"]["category"], "marketing")  # "contractors" must not match "contract"
        self.assertEqual(msgs["M-202"]["sla_status"], "ok")

    def test_safety_message_is_first_and_a_phone_call(self):
        self.assertEqual(self.report["approval_queue"][0]["kind"], "phone_call_task")

    def test_everything_requires_human_approval(self):
        queue = self.report["approval_queue"]
        self.assertGreater(len(queue), 10)
        for item in queue:
            self.assertTrue(item["requires_approval"])
            self.assertEqual(item["status"], "pending_approval")

    def test_deterministic(self):
        with tempfile.TemporaryDirectory() as other:
            again = run_demo.run("demo", Path(other))
            again_trace = (Path(other) / "run_trace.json").read_text()
        self.assertEqual(json.dumps(again, sort_keys=True), json.dumps(self.report, sort_keys=True))
        self.assertEqual(again_trace, (self.out / "run_trace.json").read_text())

    def test_claude_narrative_parsing_and_fallback(self):
        reply = {"content": [{"text": 'Sure: {"summary": "s", "top_risks": ["r"], "priorities": ["p"]}'}]}
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}), mock.patch.object(run_demo, "http_json", return_value=reply):
            warnings = []
            self.assertEqual(run_demo.claude_narrative(self.report, warnings)["summary"], "s")
            self.assertEqual(warnings, [])
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}), mock.patch.object(run_demo, "http_json", side_effect=OSError("offline")):
            warnings = []
            self.assertIn("businesses", run_demo.claude_narrative(self.report, warnings)["summary"])
            self.assertEqual(len(warnings), 1)

    def test_live_without_creds_falls_back_to_samples_with_warnings(self):
        reply = {"content": [{"type": "text", "text": '{"summary": "s", "top_risks": [], "priorities": []}'}]}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": "test-key"}, clear=True), \
                mock.patch.object(run_demo, "http_json", return_value=reply), mock.patch.object(ap, "http_json", return_value=reply):
            rep = run_demo.run("live", Path(d))
        self.assertEqual(rep["meta"]["mode"], "live")
        warnings = rep["meta"]["warnings"]
        self.assertEqual(sum("using sample" in w for w in warnings), 3)
        self.assertTrue(any("Claude routing returned no usable tool call" in w for w in warnings))


class AgentRoutingTests(BaseDemo):
    def test_every_signal_gets_a_decision_and_a_known_skill(self):
        self.assertGreaterEqual(len(self.trace["runs"]), 20)
        for r in self.trace["runs"]:
            self.assertIn(r["decision"]["skill"], skills.registry())
            self.assertTrue(r["decision"]["reason"])
            self.assertEqual(r["skill_call"]["skill"], r["decision"]["skill"])

    def test_routing_decisions(self):
        route = lambda sid: (self.runs[sid]["decision"]["skill"], self.runs[sid]["decision"]["workflow"])
        self.assertEqual(route("SIG-REQ-R-901"), ("ops_triage", "lead_intake"))
        self.assertEqual(route("SIG-REQ-R-903"), ("crm_hygiene", "deal_cleanup_request"))
        self.assertEqual(route("SIG-REQ-R-904"), ("ops_triage", "urgent_escalation"))
        self.assertEqual(route("SIG-MSG-M-101"), ("ops_triage", "urgent_escalation"))
        self.assertEqual(route("SIG-MSG-M-301"), ("ops_triage", "reply_draft"))
        self.assertEqual(route("SIG-DEAL-D-3002"), ("crm_hygiene", "deal_followup"))
        self.assertEqual(route("SIG-GAP-D-1006"), ("crm_hygiene", "deal_data_fix"))
        self.assertEqual(route("SIG-KPI-hvac-leads"), ("ops_triage", "kpi_ops_review"))
        self.assertEqual(route("SIG-SCHEDULE-weekly"), ("weekly_ops_reporting", "weekly_digest"))

    def test_safety_request_is_a_call_not_an_email(self):
        tools = [s["tool"] for s in self.runs["SIG-REQ-R-904"]["steps"]]
        self.assertEqual(tools, ["ops.call_task"])

    def test_thread_aware_followup_for_fernwood_deal(self):
        draft = self.runs["SIG-DEAL-D-3002"]["steps"][0]["final_args"]
        self.assertEqual(draft["to"], "helen.park@fernwood-ins.example")
        self.assertIn("SOW redlines", draft["body"])

    def test_nothing_is_ever_sent(self):
        staged = json.loads((self.out / "staged_actions.json").read_text())
        self.assertGreater(len(staged["drafts"]), 5)
        self.assertTrue(all(d["sent"] is False for d in staged["drafts"]))

    def test_claude_routing_via_tool_use(self):
        agent = ap.ClaudeAgent("k", "m")
        sig = {"kind": "inbox_message", "business": "hvac", "title": "t", "priority": "high"}
        reply = {"content": [{"type": "tool_use", "name": "run_crm_hygiene", "input": {"workflow": "w", "reason": "because"}}]}
        with mock.patch.object(ap, "http_json", return_value=reply) as m:
            got = agent.route(sig, skills.registry())
        self.assertEqual((got["skill"], got["router"]), ("crm_hygiene", "claude"))
        payload = json.loads(m.call_args.kwargs["data"])
        self.assertEqual(payload["tool_choice"], {"type": "any"})
        self.assertEqual({t["name"] for t in payload["tools"]}, {"run_ops_triage", "run_crm_hygiene", "run_weekly_ops_reporting"})
        with mock.patch.object(ap, "http_json", return_value={"content": [{"type": "text", "text": "hi"}]}):
            self.assertIsNone(agent.route(sig, skills.registry()))


class SelfCorrectionTests(BaseDemo):
    def test_validation_errors_are_repaired_and_retried_until_success(self):
        step = self.runs["SIG-REQ-R-901"]["steps"][0]
        self.assertEqual((step["tool"], step["status"]), ("zoho.create_deal", "self_corrected"))
        self.assertEqual([a["outcome"] for a in step["attempts"]], ["error", "error", "error", "ok"])
        fixed = [c["field"] for a in step["attempts"] if a.get("repair") for c in a["repair"]["changes"]]
        self.assertEqual(fixed, ["Stage", "Amount", "Closing_Date"])
        args = step["final_args"]
        self.assertEqual((args["Stage"], args["Amount"], args["Closing_Date"]), ("Qualification", 18000, "2027-03-20"))
        staged = json.loads((self.out / "staged_actions.json").read_text())
        self.assertEqual(len(staged["deals"]), 1)

    def test_rate_limit_is_backed_off_then_retried(self):
        step = self.runs["SIG-REQ-R-902"]["steps"][0]
        self.assertEqual(step["status"], "recovered_after_retry")
        first = step["attempts"][0]
        self.assertEqual(first["error"]["status"], 429)
        self.assertEqual(first["diagnosis"]["strategy"], "backoff_retry")
        self.assertEqual(first["waited_s"], 30)
        self.assertEqual(step["attempts"][1]["outcome"], "ok")

    def test_persistent_outage_falls_back_to_deferred_queue(self):
        run = self.runs["SIG-REQ-R-903"]
        step = run["steps"][0]
        self.assertEqual(step["status"], "fallback_applied")
        self.assertEqual(len(step["attempts"]), ap.MAX_TRANSIENT_FAILURES)
        self.assertEqual(run["status"], "completed_with_fallback")
        staged = json.loads((self.out / "staged_actions.json").read_text())
        self.assertEqual([d["signal_id"] for d in staged["deferred"]], ["SIG-REQ-R-903"])

    def test_summary_counts_match_the_trace(self):
        s = self.trace["summary"]
        self.assertEqual((s["failures"], s["self_corrected_steps"], s["fallbacks"], s["failed_steps"]), (7, 2, 1, 0))
        self.assertEqual(s["health"], "attention")
        self.assertEqual(s["repairs"], 3)
        types = [e["type"] for e in self.trace["events"] if e["signal_id"] == "SIG-REQ-R-901"]
        for needed in ("signal_received", "triage_decision", "skill_call", "tool_call", "tool_error", "diagnosis", "repair", "retry", "step_result", "run_result"):
            self.assertIn(needed, types)
        self.assertEqual(self.report["agent_run"]["failures"], 7)

    def test_without_injected_faults_only_the_natural_errors_remain(self):
        with tempfile.TemporaryDirectory() as d:
            rep = run_demo.run("demo", Path(d), faults=False)
        self.assertEqual((rep["agent_run"]["failures"], rep["agent_run"]["fallbacks"]), (3, 0))
        self.assertEqual(rep["agent_run"]["health"], "healthy")

    def _step(self, tool, args, faults=None):
        box = ap.Sandbox({"hvac"}, faults)
        sig = {"id": "SIG-TEST"}
        return ap.execute_step(box, tool, args, sig, DEMO_AS_OF, None, []), box

    def test_picklist_case_is_repaired_by_closest_match(self):
        task = {"Subject": "x", "Due_Date": "2026-12-20", "Priority": "high"}
        step, _ = self._step("zoho.create_task", task)
        self.assertEqual((step["status"], step["final_args"]["Priority"]), ("self_corrected", "High"))

    def test_unrepairable_payload_is_deferred_not_dropped(self):
        step, box = self._step("gmail.create_draft", {"to": "", "subject": "s", "body": "b"})
        self.assertEqual(step["status"], "fallback_applied")
        self.assertEqual(len(box.state["deferred"]), 1)
        self.assertEqual(box.state["drafts"], [])

    def test_repair_helpers(self):
        self.assertEqual(ap.parse_amount("$18,000"), 18000)
        self.assertEqual(ap.parse_amount("12k"), 12000)
        self.assertIsNone(ap.parse_amount("tbd"))
        self.assertEqual(ap.parse_date("before spring", datetime(2026, 12, 14))[0], "2027-03-20")
        self.assertEqual(ap.parse_date("12/25/2026", datetime(2026, 12, 14))[0], "2026-12-25")

    def test_claude_repair_is_used_when_available_and_validated_by_retry(self):
        box = ap.Sandbox({"hvac"})
        args = {"Subject": "x", "Due_Date": "2026-12-20", "Priority": "Medium"}
        reply = {"content": [{"type": "tool_use", "name": "submit_repaired_payload",
                              "input": {"payload": {**args, "Priority": "Normal"}, "explanation": "Medium is not a valid picklist value"}}]}
        with mock.patch.object(ap, "http_json", return_value=reply):
            step = ap.execute_step(box, "zoho.create_task", args, {"id": "S"}, DEMO_AS_OF, ap.ClaudeAgent("k", "m"), [])
        self.assertEqual(step["status"], "self_corrected")
        self.assertEqual(step["attempts"][0]["repair"]["by"], "claude")

    def test_claude_repair_failure_falls_back_to_rules(self):
        box = ap.Sandbox({"hvac"})
        args = {"Subject": "x", "Due_Date": "2026-12-20", "Priority": "high"}
        warnings = []
        with mock.patch.object(ap, "http_json", side_effect=OSError("offline")):
            step = ap.execute_step(box, "zoho.create_task", args, {"id": "S"}, DEMO_AS_OF, ap.ClaudeAgent("k", "m"), warnings)
        self.assertEqual(step["attempts"][0]["repair"]["by"], "rules")
        self.assertEqual(len(warnings), 1)


class SkillTests(BaseDemo):
    def setUp(self):
        self.ctx = {"as_of": DEMO_AS_OF, "deals": load_sample_deals(), "messages": load_sample_messages(), "report": self.report,
                    "business_names": {b["key"]: b["name"] for b in load_businesses()}, "correlations": self.report["correlated_insights"],
                    "agent": {"summary": self.trace["summary"], "corrections": ["x"]}}

    def test_registry_has_three_skills_each_with_markdown_and_python(self):
        reg = skills.registry()
        self.assertEqual(set(reg), {"ops_triage", "crm_hygiene", "weekly_ops_reporting"})
        for s in reg.values():
            self.assertTrue(s.md_path.exists(), s.md_path)
            text = s.md_path.read_text()
            self.assertTrue(text.startswith("---\nname: "))
            self.assertTrue((ROOT / "skills" / f"{s.name}.py").exists())
        self.assertTrue(all(d["skill_md_exists"] for d in skills.describe()))

    def test_crm_hygiene_flags_stale_and_incomplete_deals(self):
        result = skills.registry()["crm_hygiene"].run(self.ctx)
        by_id = {e["deal_id"]: {i["code"] for i in e["issues"]} for e in result["audit"]}
        self.assertEqual({k for k, v in by_id.items() if "stale" in v}, {"D-1001", "D-1004", "D-2001", "D-2003", "D-3002", "D-3004"})
        self.assertEqual({k for k, v in by_id.items() if "missing_next_step" in v}, {"D-1006", "D-2005"})
        self.assertEqual({k for k, v in by_id.items() if "missing_amount" in v}, {"D-3005"})
        self.assertNotIn("D-1005", by_id)  # closed deal
        self.assertEqual(result["summary"]["deals_flagged"], 9)
        kinds = {a["action"] for a in result["actions"]}
        self.assertEqual(kinds, {"follow_up", "set_next_step", "set_amount"})
        for a in result["actions"]:
            self.assertTrue(a["owner"] and a["due"] and a["reason"])

    def test_crm_hygiene_plan_for_a_cleanup_request(self):
        sig = {"kind": "incoming_request", "business": "saas", "data": load_requests()["R-903"]}
        calls = skills.registry()["crm_hygiene"].plan(sig, self.ctx)
        self.assertEqual(calls[0]["tool"], "zoho.create_task")
        self.assertEqual(calls[0]["args"]["What_Id"], "D-3003")

    def test_weekly_ops_reporting_produces_brief_and_docs_payload(self):
        result = skills.registry()["weekly_ops_reporting"].run(self.ctx)
        md = result["markdown"]
        for heading in ("## Executive summary", "## Portfolio snapshot", "## Correlated insights", "## Agent run summary", "## Human approval queue"):
            self.assertIn(heading, md)
        req = result["docs_append_payload"]["requests"][0]["insertText"]
        self.assertIn("endOfSegmentLocation", req)
        self.assertIn("Correlated insights:", req["text"])

    def test_ops_triage_batch_and_plans(self):
        triage = skills.registry()["ops_triage"]
        result = triage.run(self.ctx)
        self.assertEqual(result["by_category"]["urgent"], 2)
        self.assertEqual(result["triaged"], 12)
        sig = {"kind": "inbox_message", "business": "dental", "data": {"id": "M-201", "from": "Pat <pat.nguyen@mail.example>", "subject": "Terrible wait", "category": "complaint", "hours_elapsed": 40.0, "sla_hours": 24}}
        call = triage.plan(sig, self.ctx)[0]
        self.assertEqual(call["args"]["to"], "pat.nguyen@mail.example")
        self.assertIn("sorry", call["args"]["body"])


def load_requests():
    from ops_core import load_sample_requests
    return {r["id"]: r for r in load_sample_requests()}


class DualSourceTests(BaseDemo):
    def setUp(self):
        self.corr = self.report["correlated_insights"]
        self.deal_biz = {d["id"]: d["business"] for d in load_sample_deals()}
        self.msg_biz = {m["id"]: m["business"] for m in load_sample_messages()}

    def _pair(self, gmail, deal):
        return [c for c in self.corr if c["kind"] == "thread_to_deal" and c["sources"]["gmail"] == [gmail] and c["sources"]["zoho_crm"] == [deal]]

    def test_thread_to_deal_joins_use_the_right_match_type(self):
        self.assertEqual(self._pair("M-301", "D-3002")[0]["join"]["match"], "exact_sender")
        self.assertEqual(self._pair("M-103", "D-1002")[0]["join"]["match"], "same_domain")
        self.assertEqual(self._pair("M-203", "D-2003")[0]["join"]["match"], "account_name")
        self.assertEqual(self._pair("M-303", "D-3001")[0]["severity"], "high")

    def test_unmatched_and_generic_domain_messages_do_not_join(self):
        gmail_ids = {g for c in self.corr for g in c["sources"]["gmail"] if c["kind"] == "thread_to_deal"}
        self.assertNotIn("M-101", gmail_ids)  # generic mail domain must not match the Delgado deal
        self.assertNotIn("M-102", gmail_ids)  # no deal exists yet
        self.assertNotIn("M-201", gmail_ids)

    def test_joins_never_cross_business_units(self):
        for c in self.corr:
            for g in c["sources"]["gmail"]:
                self.assertEqual(self.msg_biz[g], c["business"])
            for d in c["sources"]["zoho_crm"]:
                self.assertEqual(self.deal_biz[d], c["business"])

    def test_kpi_mail_deal_triangulation_uses_three_sources(self):
        tri = {c["business"]: c for c in self.corr if c["kind"] == "kpi_mail_deal"}
        self.assertEqual(set(tri), {"hvac", "dental", "saas"})
        for c in tri.values():
            self.assertTrue(c["sources"]["google_sheets"] and c["sources"]["gmail"] and c["sources"]["zoho_crm"])
        self.assertIn("Response time", tri["dental"]["insight"])
        self.assertIn("Capacity to convert", tri["saas"]["insight"])
        self.assertEqual(tri["hvac"]["sources"]["zoho_crm"], ["D-1001", "D-1004"])

    def test_report_contains_correlations_and_source_counts(self):
        data = json.loads((self.out / "ops_report.json").read_text())
        self.assertEqual(len(data["correlated_insights"]), 8)
        self.assertEqual(data["sources"]["zoho_crm"]["deals"], len(load_sample_deals()))
        self.assertEqual(data["sources"]["google_workspace"]["gmail_messages"], len(load_sample_messages()))
        ids = [c["id"] for c in data["correlated_insights"]]
        self.assertEqual(ids, sorted(ids))

    def test_gather_falls_back_per_source_in_live_mode(self):
        warnings = []
        with mock.patch.dict("os.environ", {}, clear=True):
            data = dsf.gather("live", warnings)
        self.assertEqual(len(warnings), 3)
        self.assertEqual(data["sources"]["zoho_crm"]["origin"], "sample")


class DashboardAndPackagingTests(BaseDemo):
    def test_dashboard_is_self_contained(self):
        html = (ROOT / "dashboard" / "index.html").read_text()
        self.assertNotRegex(html, r"(src|href)=[\"']https?://")
        self.assertNotIn("cdn", html.lower())
        self.assertIn("dashboard_data.js", html)
        script = re.findall(r"<script>(.*?)<\/script>", html, re.S)[0]
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as fh:
            fh.write(script)
        try:
            proc = subprocess.run(["node", "--check", fh.name], capture_output=True)
        except FileNotFoundError:
            self.skipTest("node not installed")
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())

    def test_dashboard_data_js_matches_the_json_outputs(self):
        js = (self.out / "dashboard_data.js").read_text()
        data = json.loads(js[len("window.OPS_DATA = "):].rstrip().rstrip(";"))
        self.assertEqual(data["trace"]["summary"]["failures"], 7)
        self.assertEqual(data["report"]["totals"]["businesses"], 3)

    def test_dashboard_server_api(self):
        import serve_dashboard
        server = serve_dashboard.DashboardServer(0, self.out)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            get = lambda p: urllib.request.urlopen(url + p).read()
            self.assertIn(b"Automation Status", get("/"))
            data = json.loads(get("/api/data"))
            self.assertEqual(set(data), {"report", "trace"})
            req = urllib.request.Request(url + "/api/run", method="POST")
            again = json.loads(urllib.request.urlopen(req).read())
            self.assertEqual(again["trace"]["summary"]["tool_calls"], data["trace"]["summary"]["tool_calls"])
            self.assertEqual(json.loads(get("/api/status"))["runs"], 1)
            for bad in ("/output/../run_demo.py", "/output/%2e%2e/run_demo.py", "/run_demo.py"):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    get(bad)
                self.assertEqual(cm.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_n8n_workflow_is_valid_and_has_the_dual_source_join(self):
        wf = json.loads((ROOT / "workflows" / "multi-business-ops-digest.n8n.json").read_text())
        names = {n["name"] for n in wf["nodes"]}
        self.assertIn("Dual-source join: Zoho x Google", names)
        for src, c in wf["connections"].items():
            self.assertIn(src, names)
            for branch in c["main"]:
                for t in branch:
                    self.assertIn(t["node"], names)
        flat = json.dumps(wf)
        self.assertIn("Gmail: create draft (never send)", flat)
        self.assertNotIn("users.messages.send", flat)
        self.assertNotIn("\"operation\": \"send\"", flat)

    def test_mcp_config_has_both_sources_and_no_real_secrets(self):
        cfg = json.loads((ROOT / "claude-project" / "connectors" / "mcp-config.example.json").read_text())
        self.assertEqual(set(cfg["mcpServers"]), {"google-workspace", "zoho-crm"})
        self.assertEqual(cfg["_flows"]["dual_source_weekly"]["sources"], ["google-workspace", "zoho-crm"])
        for server in cfg["mcpServers"].values():
            for key, v in server["env"].items():
                if key.endswith(("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")):
                    self.assertTrue(v.startswith("<") and v.endswith(">"), key)

    def test_no_em_or_en_dashes_anywhere(self):
        bad = []
        for p in ROOT.rglob("*"):
            if p.is_file() and p.suffix in {".py", ".md", ".json", ".csv", ".html", ".js"} and "__pycache__" not in p.parts:
                text = p.read_text()
                if EM in text or EN in text:
                    bad.append(str(p.relative_to(ROOT)))
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
