"""Formal offline cases. Run from the repo root: python3 -B -m unittest agent.test_scenarios -v"""
import json
import unittest
from copy import deepcopy

from agent.main import demo_inputs, explanation_prompt, investigate, mock_trials


class Scenarios(unittest.TestCase):
    def setUp(self):
        self.data = demo_inputs()
        self.ctx = self.data["context"]
        self.events = self.data["incident"]["items"]
        self.points = self.data["statuses"]["items"]

    def expect(self, outcome, choice=None, trial=mock_trials):
        before = deepcopy(self.data)
        report = investigate(self.data, trial)
        self.assertEqual(before, self.data)
        self.assertEqual(report["outcome"], outcome, report["summary"])
        body = report["draft"]
        if outcome == "MANUAL":
            self.assertIsNone(body)
        else:
            self.assertEqual(body["recommended_id"], choice)
            self.assertNotIn("environment", body)
            self.assertEqual(len(body["evidence"]), len(self.data["incident"]["items"]))
        if not choice:
            self.assertIn("值班人員", report["summary"])
        prompt = explanation_prompt(report)
        rules, payload = prompt.split("\n", 1)
        for rule in ("禁止改選、核准或操作", "缺資料不得推測", "不代表已復電"):
            self.assertIn(rule, rules)
        facts = json.loads(payload)
        self.assertEqual(facts["outcome"], outcome)
        self.assertEqual(facts["recommended_id"], choice)
        self.assertEqual(facts["summary"], report["summary"])
        self.assertEqual(facts["environment"], report["environment"])
        self.assertEqual(facts["evidence"], body["evidence"] if body else [])
        self.assertEqual(facts["reasons"], [[p["plan_id"], p["reason"]] for p in body["plans"]] if body else [])
        return report

    def test_01(self):
        """S2 一般事故，能否引用雨量、水位、餘裕及歷史，推薦 P1？"""
        env = self.expect("REVIEW", "P1")["environment"]
        self.assertEqual((env["rain_mm_h"], env["water_m"], env["spare_capacity_kw"],
                          env["required_kw"], env["history_count"]), (55, .45, 90, 60, 1))
        self.assertEqual(env["history_items"][0]["event_id"], "HIST-01")

    def test_02(self):
        """水位剛好達 0.80 m 且 SW-03 未斷開，能否拒絕推薦？"""
        self.data = demo_inputs(True)
        self.data["context"]["water_m"] = .8
        self.data["incident"]["items"][1]["measurements"]["water_m"] = .8
        self.data["statuses"]["items"][1]["last_measurement"]["water_m"] = .8
        self.data["context"]["blocked_devices"] = []
        body = self.expect("NO_FEASIBLE_PLAN")["draft"]
        self.assertTrue(all(not p["steps"] for p in body["plans"]))

    def test_03(self):
        """水位已退但同事故曾有高水位警報，會否保留禁用？"""
        earlier = dict(self.events[1], event_id="PREV", event_type="HIGH_WATER",
                       occurred_at="2027-01-04T02:29:58Z", measurements={"water_m": .9})
        self.events.append(earlier)
        self.data["incident"]["total"] += 1
        self.expect("NO_FEASIBLE_PLAN")

    def test_04(self):
        """SW-03 已斷開但禁用，能否如實描述並轉人工？"""
        self.data = demo_inputs(True)
        self.data["context"]["switches"]["SW-03"] = "OPEN"
        body = self.expect("NO_FEASIBLE_PLAN")["draft"]
        self.assertIn("已斷開", body["plans"][0]["reason"])

    def test_05(self):
        """S3 故障是否阻止套用 S2 轉供草稿？"""
        self.data.update(section="S3", trial_section="S3")
        self.expect("MANUAL", trial=lambda _: self.fail("不應試算"))

    def test_06(self):
        """定位 S2、試算預設 S1，會否在試算前攔截？"""
        self.data["trial_section"] = "S1"
        self.expect("MANUAL", trial=lambda _: self.fail("區段不一致"))

    def test_07(self):
        """沿用五台註冊清單，缺 SW-04 能否發現？"""
        self.data["devices"]["items"].pop()
        self.data["devices"]["total"] -= 1
        self.expect("MANUAL")

    def test_08(self):
        """水位計在線但量測值與快照矛盾，是否停止？"""
        self.points[1]["last_measurement"]["water_m"] = .95
        self.expect("MANUAL")

    def test_09(self):
        """MT-01 離線時能否阻止採用上次電壓？"""
        self.points[0]["status"] = "OFFLINE"
        self.expect("MANUAL")

    def test_10(self):
        """來源整批中斷但設備快照仍在線，是否拒絕？"""
        self.data["connectivity"]["source_down"] = True
        self.expect("MANUAL")

    def test_11(self):
        """快照過期是否拒絕？"""
        self.ctx["observed_at"] = "2027-01-04T02:29:48Z"
        self.expect("MANUAL")

    def test_12(self):
        """未來時間的心跳是否拒絕？"""
        self.points[1]["last_seen_at"] = "2027-01-04T02:30:05Z"
        self.expect("MANUAL")

    def test_13(self):
        """雨量缺失時是否避免推測？"""
        del self.ctx["rain_mm_h"]
        self.expect("MANUAL")

    def test_14(self):
        """需求剛好等於餘裕時，是否允許通過假試算的方案送審？"""
        self.data["required_kw"] = 90
        self.expect("REVIEW", "P1")

    def test_15(self):
        """需求超過鄰近供電餘裕時，能否停止推薦？"""
        self.data["required_kw"] = 90.01
        self.expect("MANUAL", trial=lambda _: self.fail("容量不足"))

    def test_16(self):
        """完整查詢但無舊紀錄，能否明示歷史為零？"""
        self.data["history"] = dict(items=[], total=0)
        self.assertEqual(self.expect("REVIEW", "P1")["environment"]["history_count"], 0)

    def test_17(self):
        """查詢只取得部分歷史，能否避免當成完整資料？"""
        self.data["history"]["total"] += 1
        self.expect("MANUAL")

    def test_18(self):
        """未驗證的事故設備會否被排除？"""
        self.events[0]["device_verified"] = False
        self.expect("MANUAL")

    def test_19(self):
        """試算傳回舊版本，會否拒絕提交？"""
        self.expect("MANUAL", trial=lambda req: dict(mock_trials(req), state_version=10))

    def test_20(self):
        """試算逾時是否轉人工，且不洩漏錯誤細節？"""
        def timeout(_):
            raise TimeoutError("private-test-marker")
        self.assertNotIn("private-test-marker", self.expect("MANUAL", trial=timeout)["summary"])
