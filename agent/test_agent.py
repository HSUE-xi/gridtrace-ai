import json
import unittest
from copy import deepcopy

from agent.main import EXAMPLES, draft, mock_case, mock_trials, trial_request


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.ctx, self.events = mock_case()
        self.result = mock_trials(trial_request(self.ctx, self.events))
        self.plan = self.result["plans"][0]

    def run_trial(self, section="S2"):
        return draft(section, self.ctx, self.events, lambda req: self.result)

    def test_s2(self):
        original = deepcopy(self.ctx)
        body = self.run_trial()
        self.assertEqual(body["recommended_id"], "P1")
        self.assertEqual(self.ctx, original)
        self.assertEqual(body, draft("S2", *mock_case()))
        self.assertTrue(all(p["reason"] for p in body["plans"]))

    def test_threshold_and_flood(self):
        for level in (0.799, 0.8, 0.82):
            with self.subTest(level=level):
                self.ctx["water_m"] = self.events[1]["measurements"]["water_m"] = level
                body = draft("S2", self.ctx, self.events)
                self.assertEqual(body["recommended_id"], "P1" if level < 0.8 else None)
                if level >= 0.8:
                    self.assertTrue(all(not p["steps"] and p["check"] is None for p in body["plans"]))
                    with self.assertRaises(ValueError):
                        self.run_trial()  # stale successful response cannot override exclusion

    def test_s3(self):
        with self.assertRaises(ValueError):
            self.run_trial("S3")

    def test_sequence(self):
        self.plan["steps"].reverse()
        with self.assertRaises(ValueError):
            self.run_trial()

    def test_second_boundary(self):
        for state in ("CLOSED", "UNKNOWN"):
            self.ctx["switches"]["SW-04"] = state
            with self.assertRaises(ValueError):
                self.run_trial()

    def test_overload(self):
        self.plan["peak_load_pct"] = 100.1
        with self.assertRaises(ValueError):
            self.run_trial()

    def test_mismatched_trial(self):
        for key in ("run_id", "incident_id", "state_version", "request_id"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.result = dict(self.result, **{key: "wrong"})
                try:
                    self.run_trial()
                finally:
                    self.result = mock_trials(trial_request(self.ctx, self.events))

    def test_missing_evidence(self):
        for events in (self.events[:1], self.events[1:]):
            with self.assertRaises(ValueError):
                draft("S2", self.ctx, events)

    def test_different_incident(self):
        self.events[0]["incident_id"] = "other"
        with self.assertRaises(ValueError):
            self.run_trial()

    def test_failed_plan_with_steps(self):
        self.plan["passed"] = False
        with self.assertRaises(ValueError):
            self.run_trial()

    def test_ranking(self):
        second = dict(self.plan, trial_id="T3", plan_id="P3", critical_sites=2, restored_users=20)
        self.result["plans"].append(second)
        self.assertEqual(self.run_trial()["recommended_id"], "P3")

    def test_openapi_keys(self):
        schemas = json.loads((EXAMPLES.parents[1] / "openapi.json").read_text())["components"]["schemas"]
        for flood in (False, True):
            body = draft("S2", *mock_case(flood))
            groups = {"Submission": [body], "Evidence": body["evidence"], "Plan": body["plans"],
                      "Step": [s for p in body["plans"] for s in p["steps"]],
                      "Check": [p["check"] for p in body["plans"] if p["check"]]}
            for name, items in groups.items():
                for item in items:
                    self.assertTrue(set(schemas[name]["required"]) <= item.keys())
                    self.assertTrue(item.keys() <= schemas[name]["properties"].keys())

    def test_incomplete_restoration(self):
        self.plan["steps"].pop()
        for state in ("OPEN", "CLOSED"):
            with self.subTest(boundary=state), self.assertRaises(ValueError):
                self.ctx["switches"]["SW-04"] = state
                self.run_trial()

    def test_duplicate_evidence_rejected_before_trial(self):
        for voltage in (165.2, 170):
            duplicate = deepcopy(self.events[0])
            duplicate["measurements"]["voltage_v"] = voltage
            with self.subTest(voltage=voltage), self.assertRaises(ValueError):
                draft("S2", self.ctx, self.events + [duplicate],
                      lambda req: self.fail("重複證據不可送試算"))

    def test_event_identity_includes_source(self):
        self.events[1].update(source_id="sim-02", event_id=self.events[0]["event_id"])
        self.assertEqual(draft("S2", self.ctx, self.events)["recommended_id"], "P1")

    def test_blocked_switch_reason(self):
        ctx, events = mock_case(True)
        reasons = []
        for state in ("OPEN", "CLOSED", "UNKNOWN"):
            ctx["switches"]["SW-03"] = state
            body = draft("S2", ctx, events)
            self.assertIsNone(body["recommended_id"])
            reason = body["plans"][0]["reason"]
            if state != "CLOSED":
                self.assertNotIn("尚未斷開", reason)
            reasons.append(reason)
        self.assertEqual(len(set(reasons)), 3)

    def test_retry_and_recalculation_ids(self):
        def ids():
            req = trial_request(self.ctx, self.events)
            body = draft("S2", self.ctx, self.events)
            return (req["request_id"], body["submission_id"],
                    *(p["trial_id"] for p in body["plans"]))

        self.ctx["run_id"] = "R" * 80
        for event in self.events:
            event["run_id"] = self.ctx["run_id"]
        original = ids()
        self.assertEqual(original, ids())
        self.ctx["state_version"] += 1
        updated = ids()
        self.events[0]["measurements"]["voltage_v"] = 160
        corrected = ids()
        self.assertTrue(set(original).isdisjoint(updated))
        self.assertTrue(set(updated).isdisjoint(corrected))
        for value in original + updated + corrected:
            self.assertRegex(value, r"^[A-Za-z0-9_.-]{1,80}$")

    def test_changed_submission_gets_new_key(self):
        old = self.run_trial()
        self.plan.update(reason="修訂試算", trial_id="fresh-trial")
        self.assertNotEqual(self.run_trial()["submission_id"], old["submission_id"])

    def test_latest_trial_still_checks_both_boundaries(self):
        for state in ("CLOSED", "UNKNOWN"):
            self.ctx["switches"]["SW-04"] = state
            with self.subTest(state=state), self.assertRaises(ValueError):
                draft("S2", self.ctx, self.events)

    def test_draft_identity_across_incidents(self):
        before = self.run_trial()
        self.ctx["incident_id"] = "INC-SECOND"
        for event in self.events:
            event["incident_id"] = self.ctx["incident_id"]
        after = draft("S2", self.ctx, self.events)
        self.assertNotEqual(before["submission_id"], after["submission_id"])
        self.assertNotEqual(before["plans"][0]["trial_id"], after["plans"][0]["trial_id"])


class SourceIntegration(unittest.TestCase):
    def setUp(self):
        from agent.main import demo_inputs
        self.data = demo_inputs()
        self.base = "/api/v1/runs/" + self.data["run_id"]
        self.pages = {self.base + "/devices": "devices",
                      self.base + "/incidents/INC-S2-DRY/events": "incident",
                      self.base + "/device-status": "statuses",
                      self.base + "/connectivity-summary": "connectivity",
                      "/api/v1/events": "history"}
        self.calls = []

    def backend(self, path, **query):
        self.calls.append((path, query))
        page = self.data[self.pages[path]]
        if not query:
            return page
        start = query["offset"]
        return dict(total=page["total"], items=page["items"][start:start+1])

    def simulator(self, path):
        self.assertEqual(path, self.base + "/context")
        return deepcopy(self.data["context"])

    def collect(self, trial=mock_trials):
        from agent.main import investigate_sources
        keys = ("run_id", "incident_id", "section", "trial_section", "required_kw", "now")
        return investigate_sources(self.backend, self.simulator, trial,
                                   **{k: self.data[k] for k in keys})

    def test_query_pages(self):
        result = self.collect()
        self.assertEqual(result["outcome"], "REVIEW")
        history = [q for path, q in self.calls if path == "/api/v1/events"]
        self.assertEqual([q["offset"] for q in history], [0, 1])
        self.assertEqual(history[0]["device_id"], "MT-01")
        self.assertEqual(result["environment"]["history_count"], 1)
        self.assertEqual(len(result["draft"]["evidence"]), 2)

    def test_lost_page(self):
        self.data["incident"]["total"] += 1
        self.assertEqual(self.collect()["outcome"], "MANUAL")

    def test_snapshot_drift(self):
        def changed(request):
            self.data["context"]["state_version"] += 1
            return mock_trials(request)
        result = self.collect(changed)
        self.assertEqual(result["outcome"], "MANUAL")
        self.assertIsNone(result["draft"])

    def test_no_error_details(self):
        def failed(request):
            raise ValueError("private-test-marker")
        result = self.collect(failed)
        self.assertNotIn("private-test-marker", json.dumps(result))
        self.assertEqual(result["outcome"], "MANUAL")


class TrialContract(unittest.TestCase):
    def test_invalid_counts(self):
        self.assert_manual(lambda p: p.update(restored_users=-10))
        self.assert_manual(lambda p: p.update(critical_sites=True))

    def test_extra_fields(self):
        self.assert_manual(lambda p: p["steps"][0].update(foo="x"))
        self.assert_manual(lambda p: p["check"].update(foo="x"))
        self.assert_manual(lambda p: p.update(foo="x"))

    def assert_manual(self, change):
        from agent.main import demo_inputs, investigate

        def malformed(req):
            response = mock_trials(req)
            change(response["plans"][0])
            return response

        report = investigate(demo_inputs(), malformed)
        self.assertEqual(report["outcome"], "MANUAL")
        self.assertIsNone(report["draft"])
