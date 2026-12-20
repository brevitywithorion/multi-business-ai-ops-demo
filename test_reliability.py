"""Checks for idempotency, fuzzy repair sign-off, retry queue persistence and the labeled triage eval.

Run: python3 -m unittest test_demo.py test_reliability.py
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import agent_pipeline as ap
import run_demo
from evals import triage_eval
from ops_core import DEMO_AS_OF

ROOT = Path(__file__).resolve().parent
DEAL = {"Deal_Name": "Brookline Plaza: new inquiry", "Stage": "Qualification", "Amount": 18000, "Closing_Date": "2027-03-20",
        "Business_Unit": "hvac", "Account_Name": "Brookline Plaza"}
TIMEOUT_AFTER_WRITE = {"times": 1, "after_write": True,
                       "error": {"code": "INTERNAL_SERVER_ERROR", "message": "Gateway timeout after the record was written.", "status": 504}}


def step(box, tool, args, sid="SIG-TEST"):
    return ap.execute_step(box, tool, args, {"id": sid}, DEMO_AS_OF, None, [])


class IdempotencyTests(unittest.TestCase):
    def test_retry_after_timeout_returns_existing_deal_not_a_duplicate(self):
        box = ap.Sandbox({"hvac"}, {("SIG-T1", "zoho.create_deal"): dict(TIMEOUT_AFTER_WRITE)})
        s = step(box, "zoho.create_deal", DEAL, "SIG-T1")
        self.assertEqual([a["outcome"] for a in s["attempts"]], ["error", "ok"])
        self.assertEqual(s["attempts"][0]["error"]["status"], 504)
        self.assertEqual(s["result"]["status"], "already_exists")
        self.assertTrue(s["result"]["duplicate_prevented"])
        self.assertEqual(s["result"]["matched_by"], "idempotency_key")
        self.assertTrue(s["duplicate_prevented"])
        self.assertEqual(len(box.state["deals"]), 1)
        self.assertEqual(s["result"]["id"], box.state["deals"][0]["id"])

    def test_explicit_idempotency_key_dedupes_across_calls_and_signals(self):
        box = ap.Sandbox({"hvac"})
        first = box.call("zoho.create_deal", {**DEAL, "idempotency_key": "req-R-901"}, "SIG-A")
        again = box.call("zoho.create_deal", {**DEAL, "Deal_Name": "Renamed by a retry", "idempotency_key": "req-R-901"}, "SIG-B")
        self.assertEqual(first["status"], "created")
        self.assertEqual((again["status"], again["id"], again["matched_by"]), ("already_exists", first["id"], "idempotency_key"))
        self.assertEqual(len(box.state["deals"]), 1)

    def test_check_before_create_catches_same_deal_when_key_differs(self):
        box = ap.Sandbox({"hvac"})
        first = box.call("zoho.create_deal", DEAL, "SIG-A")
        # Same signal and same natural key, but a repaired field changed the content hash.
        again = box.call("zoho.create_deal", {**DEAL, "Amount": 18500}, "SIG-A")
        self.assertEqual((again["status"], again["id"], again["matched_by"]), ("already_exists", first["id"], "check_before_create"))
        self.assertEqual(len(box.state["deals"]), 1)

    def test_different_signals_can_still_create_separate_records(self):
        box = ap.Sandbox({"hvac"})
        box.call("zoho.create_deal", DEAL, "SIG-A")
        box.call("zoho.create_deal", {**DEAL, "Deal_Name": "Other plaza: new inquiry", "Account_Name": "Other plaza"}, "SIG-B")
        self.assertEqual(len(box.state["deals"]), 2)

    def test_other_write_actions_are_idempotent_too(self):
        for tool, args, bucket in (
            ("zoho.create_task", {"Subject": "Follow up", "Due_Date": "2026-12-20", "Priority": "Normal"}, "tasks"),
            ("gmail.create_draft", {"to": "a@b.example", "subject": "Hi", "body": "Hello", "business": "hvac"}, "drafts"),
            ("ops.call_task", {"customer": "a@b.example", "business": "hvac", "note": "Call now."}, "call_tasks"),
        ):
            with self.subTest(tool=tool):
                box = ap.Sandbox({"hvac"}, {("SIG-W", tool): dict(TIMEOUT_AFTER_WRITE)})
                s = step(box, tool, args, "SIG-W")
                self.assertTrue(s["result"]["duplicate_prevented"])
                self.assertEqual(len(box.state[bucket]), 1)
                if tool == "gmail.create_draft":
                    self.assertFalse(s["result"]["sent"])

    def test_demo_run_records_idempotency_keys_and_prevents_no_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            run_demo.run("demo", Path(d))
            staged = json.loads((Path(d) / "staged_actions.json").read_text())
            trace = json.loads((Path(d) / "run_trace.json").read_text())
        for bucket in ("deals", "tasks", "drafts", "call_tasks", "doc_appends"):
            for rec in staged[bucket]:
                self.assertTrue(rec["idempotency_key"].startswith("idem_"), bucket)
        self.assertEqual(trace["summary"]["duplicate_writes_prevented"], 0)
        self.assertEqual(len(staged["deals"]), 1)


class PicklistSignoffTests(unittest.TestCase):
    def _repair(self, priority):
        box = ap.Sandbox({"hvac"})
        s = step(box, "zoho.create_task", {"Subject": "x", "Due_Date": "2026-12-20", "Priority": priority})
        changes = [c for a in s["attempts"] if a.get("repair") for c in a["repair"]["changes"]]
        return s, changes

    def test_case_only_picklist_repair_is_exact_and_needs_no_extra_signoff(self):
        s, changes = self._repair("high")
        self.assertEqual((changes[0]["to"], changes[0]["match"], changes[0]["rule"]), ("High", "exact", "picklist_case_normalized"))
        self.assertFalse(changes[0]["requires_signoff"])
        self.assertNotIn("requires_signoff", s)

    def test_known_stage_alias_is_exact(self):
        box = ap.Sandbox({"hvac"})
        s = step(box, "zoho.create_deal", {**DEAL, "Stage": "Qualified"})
        changes = [c for a in s["attempts"] if a.get("repair") for c in a["repair"]["changes"]]
        self.assertEqual((changes[0]["to"], changes[0]["match"]), ("Qualification", "exact"))
        self.assertEqual(ap.fuzzy_repair_signoffs([{"signal_id": "S", "business": "hvac", "steps": [s]}]), [])

    def test_closest_match_picklist_repair_is_fuzzy_and_requires_signoff(self):
        s, changes = self._repair("Hgh")
        self.assertEqual((changes[0]["from"], changes[0]["to"], changes[0]["match"], changes[0]["rule"]),
                         ("Hgh", "High", "fuzzy", "picklist_closest_match"))
        self.assertTrue(changes[0]["requires_signoff"])
        self.assertTrue(s["requires_signoff"])

    def test_fuzzy_repair_diff_is_surfaced_in_the_approval_queue(self):
        s, _ = self._repair("Hgh")
        items = ap.fuzzy_repair_signoffs([{"signal_id": "SIG-X", "business": "hvac", "steps": [s]}])
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["kind"], "repair_signoff")
        self.assertTrue(it["requires_signoff"])
        self.assertTrue(it["requires_approval"])
        self.assertEqual(it["status"], "pending_signoff")
        self.assertEqual(it["repair_diff"][0]["from"], "Hgh")
        self.assertEqual(it["repair_diff"][0]["to"], "High")
        self.assertIn('"Hgh" -> "High"', it["draft"])

    def test_claude_fuzzy_picklist_repair_also_requires_signoff(self):
        self.assertEqual(ap.classify_picklist_change("Med", "Normal", ap.PRIORITIES)[0], "fuzzy")
        self.assertEqual(ap.classify_picklist_change("low", "Low", ap.PRIORITIES)[0], "exact")
        self.assertEqual(ap.classify_picklist_change("proposal", "Proposal Sent", ap.ZOHO_STAGES)[0], "exact")

    def test_demo_queue_unchanged_when_no_fuzzy_repairs_happen(self):
        with tempfile.TemporaryDirectory() as d:
            rep = run_demo.run("demo", Path(d))
        self.assertEqual(rep["totals"]["pending_approvals"], 21)
        self.assertFalse(any(i["kind"] == "repair_signoff" for i in rep["approval_queue"]))
        self.assertEqual(rep["agent_run"]["fuzzy_repairs_awaiting_signoff"], 0)


class RetryQueuePersistenceTests(unittest.TestCase):
    def test_deferred_items_survive_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            run_demo.run("demo", out)  # first process: SIG-REQ-R-903 is deferred after 3 outages
            saved = json.loads((out / "retry_queue.json").read_text())
            self.assertEqual([i["signal_id"] for i in saved["items"]], ["SIG-REQ-R-903"])
            # "Restart": a new run in a fresh process, with the outage gone, reads the queue from disk.
            code = ("import json, sys; from pathlib import Path; import run_demo;"
                    "r = run_demo.run('demo', Path(sys.argv[1]), faults=False);"
                    "print(json.dumps({'rq': r['retry_queue'], 'deferred': [x['signal_id'] for x in json.loads((Path(sys.argv[1]) / 'staged_actions.json').read_text())['deferred']]}))")
            proc = subprocess.run([sys.executable, "-c", code, str(out)], cwd=ROOT, capture_output=True, text=True, check=True)
            got = json.loads(proc.stdout)
            after = json.loads((out / "retry_queue.json").read_text())
        # The carried item was retried successfully in the new run, so it is resolved and leaves the queue.
        self.assertEqual(got["rq"]["resolved_since_last_run"], 1)
        self.assertEqual(after["items"], [])

    def test_deferred_item_is_carried_over_when_still_failing_after_restart(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            run_demo.run("demo", out)
            rep = run_demo.run("demo", out)  # outage still injected: deferred again, not duplicated
            staged = json.loads((out / "staged_actions.json").read_text())
            saved = json.loads((out / "retry_queue.json").read_text())
        self.assertEqual([x["signal_id"] for x in staged["deferred"]], ["SIG-REQ-R-903"])
        self.assertEqual([x["signal_id"] for x in saved["items"]], ["SIG-REQ-R-903"])
        self.assertEqual(rep["retry_queue"]["pending"], 1)

    def test_carried_item_stays_pending_if_its_signal_is_not_retried(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "retry_queue.json"
            path.write_text(json.dumps({"version": 1, "items": [
                {"id": "deferred_9999", "tool": "zoho.create_task", "args": {}, "signal_id": "SIG-OLD", "reason": "earlier outage"}]}))
            box = ap.Sandbox({"hvac"}, retry_queue_path=path)
            self.assertEqual(len(box.carried_over), 1)
            info = box.settle_retry_queue(succeeded=set())
            saved = json.loads(path.read_text())
        self.assertEqual((info["carried_over"], info["pending"]), (1, 1))
        self.assertEqual(saved["items"][0]["signal_id"], "SIG-OLD")
        self.assertTrue(saved["items"][0]["carried_over"])

    def test_corrupt_retry_queue_file_does_not_crash_the_run(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "retry_queue.json"
            path.write_text("{not json")
            box = ap.Sandbox({"hvac"}, retry_queue_path=path)
            self.assertEqual(box.carried_over, [])
            box.settle_retry_queue(set())
            self.assertEqual(json.loads(path.read_text())["items"], [])

    def test_without_a_path_nothing_is_written(self):
        box = ap.Sandbox({"hvac"})
        info = box.settle_retry_queue(set())
        self.assertFalse(info["persisted"])


class TriageEvalTests(unittest.TestCase):
    def test_labeled_set_has_25_to_30_cases_with_all_labels(self):
        cases = json.loads(triage_eval.LABELED.read_text())["cases"]
        self.assertTrue(25 <= len(cases) <= 30, len(cases))
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        for c in cases:
            for f in triage_eval.FIELDS:
                self.assertIn(f, c["expected"], c["id"])

    def test_eval_score_is_recorded_and_misses_are_the_known_hard_cases(self):
        res = triage_eval.evaluate()
        o = res["overall"]
        self.assertEqual((o["cases"], o["exact"]), (30, 28))
        self.assertEqual(sorted(m["id"] for m in res["misses"]), ["E-28", "E-29"])
        self.assertEqual(set(res["by_category"]), {"incoming_request", "inbox_message", "stalled_deal", "deal_data_gap", "kpi_anomaly", "schedule_tick"})

    def test_eval_script_runs_from_the_command_line(self):
        proc = subprocess.run([sys.executable, "evals/triage_eval.py"], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("28/30 exact (93.3%)", proc.stdout)


class ZohoErrorShapeTests(unittest.TestCase):
    def test_sandbox_errors_use_zoho_codes_and_body_shape(self):
        box = ap.Sandbox({"hvac"})
        with self.assertRaises(ap.ToolError) as cm:
            box.call("zoho.create_deal", {**DEAL, "Deal_Name": ""}, "S")
        self.assertEqual(cm.exception.code, "MANDATORY_NOT_FOUND")
        body = cm.exception.zoho_body()
        self.assertEqual(set(body), {"code", "details", "message", "status"})
        self.assertEqual(body["status"], "error")
        with self.assertRaises(ap.ToolError) as cm:
            box.call("zoho.create_deal", {**DEAL, "Stage": "Qualified"}, "S")
        self.assertEqual(cm.exception.code, "INVALID_DATA")
        self.assertEqual(cm.exception.details["api_name"], "Stage")
        self.assertEqual(ap.DEMO_FAULTS[("SIG-REQ-R-902", "gmail.create_draft")]["error"]["code"], "TOO_MANY_REQUESTS")


if __name__ == "__main__":
    unittest.main()
