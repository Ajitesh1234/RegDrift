"""Findings that need a person are flagged, and automated runs do not file them."""
import json, os, tempfile, unittest
from unittest import mock

import collect_holdout
import eval_extract
import regdrift
import ticketing

BOT = {"id": "b1", "name": "Test-Bot", "platform": "UiPath", "description": "files reports", "tags": [], "parameters": {"filing_days": 12}}
TEXT = "1. Reports shall be filed within 7 days. The limit is USD 5 million for two years."


def imp(**ob):
    base = {"parameter": "filing_days", "operator": "<=", "required_value": 7, "unit": "days",
            "summary": "Reports shall be filed within 7 days"}
    return {"obligation": {**base, **ob}, "bot": BOT}


class ReviewReasons(unittest.TestCase):
    def why(self, i, conf=0.95, extractor="llm"):
        return " ".join(regdrift.review_reasons(i, {"confidence": conf}, extractor, TEXT))

    def test_rule_read_from_text_and_compared_with_setting_is_not_flagged(self):
        self.assertEqual(self.why(imp()), "")

    def test_scaled_and_worded_numbers_are_found(self):
        self.assertEqual(self.why(imp(required_value=5000000)), "")
        self.assertEqual(self.why(imp(required_value=24, unit="months")), "")

    def test_scale_needs_its_word(self):
        self.assertIn("7000 was not found", self.why(imp(required_value=7000)))
        self.assertIn("1000 was not found", self.why(imp(required_value=1000)))

    def test_spelled_numbers_dates_and_items(self):
        ok = regdrift._number_in_source
        self.assertTrue(ok(14, "days", "within fourteen days"))
        self.assertTrue(ok(45, "days", "within forty-five days"))
        self.assertTrue(ok(2.5, "percent", "plus 250 basis points"))
        self.assertIn("date", self.why(imp(unit="date", required_value="2027-03-31")))
        self.assertIn("'Martians'", self.why(imp(operator="contains", required_value="Martians")))

    def test_number_not_in_circular(self):
        self.assertIn("number 9 was not found", self.why(imp(required_value=9)))

    def test_no_setting_and_similar_name(self):
        self.assertIn("No bot setting", self.why(imp(parameter="other_thing")))
        self.assertIn("similar name", self.why({**imp(), "by_similar_name": True}))

    def test_invented_wording(self):
        self.assertIn("wording", self.why(imp(summary="Customers must submit biometric passports quarterly")))

    def test_keyword_fallback_when_ai_is_on(self):
        with mock.patch.object(regdrift, "llm_enabled", return_value=True):
            self.assertIn("keyword rules", self.why(imp(), extractor="rules"))


class Tracker:
    name, label = "fake", "Fake"

    def __init__(self, existing=()):
        self.made, self.have = [], set(existing)

    def existing(self):
        return self.have

    def create(self, f):
        self.made.append(f["bot"])
        return "T-1"

    def url(self, key):
        return "https://x/" + key


def finding(review):
    return {"bot_id": "b1", "bot": "Test-Bot", "platform": "UiPath", "clause": "Clause 1", "rule": "r", "status": "violating",
            "confidence": 0.95, "reason": "x", "ref": "", "obligation": {"parameter": "filing_days"}, "review": review}


class Holding(unittest.TestCase):
    def act(self, f, tracker, **env):
        with mock.patch.object(ticketing, "active", return_value=tracker), mock.patch.dict(os.environ, env):
            return regdrift.act({"findings": [f], "dry_run": False})["tickets"][0]

    def test_flagged_finding_is_held(self):
        t = Tracker()
        out = self.act(finding(["why"]), t, REGDRIFT_HOLD_UNSURE="")
        self.assertEqual((out["ticket_key"], out["ticket_url"], t.made), ("HELD FOR REVIEW", "", []))

    def test_clean_finding_is_filed(self):
        t = Tracker()
        self.assertEqual(self.act(finding([]), t, REGDRIFT_HOLD_UNSURE="")["ticket_key"], "T-1")

    def test_holding_can_be_switched_off_and_ticket_says_why(self):
        t = Tracker()
        self.assertEqual(self.act(finding(["why"]), t, REGDRIFT_HOLD_UNSURE="0")["ticket_key"], "T-1")
        self.assertIn("Needs review: why", ticketing.ticket_text(finding(["why"])))


class Precision(unittest.TestCase):
    def test_precision_only_for_complete_cases(self):
        case = {"id": "c", "complete": True, "rules": [{"id": "r", "required": True, "all": [["repo"]]}]}
        obs = [{"summary": "repo rate"}, {"summary": "something invented"}]
        score = eval_extract.score_circular(case, obs)
        self.assertEqual(eval_extract.summarise([{"c": score}])["precision"], 0.5)
        score = eval_extract.score_circular({**case, "complete": False}, obs)
        self.assertIsNone(eval_extract.summarise([{"c": score}])["precision"])


class Collect(unittest.TestCase):
    def test_saves_unlabelled_keeps_labels_and_ignores_unsafe_ids(self):
        item = {"id": "../../12", "title": "T", "published": "p", "link": "l", "text": "x" * 300}
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(collect_holdout.collect([item], d), 1)
            self.assertTrue(os.path.exists(os.path.join(d, "texts", "12.txt")))
            path = os.path.join(d, "gold.json")
            gold = json.load(open(path))
            gold["circulars"][0]["labelled"] = True
            json.dump(gold, open(path, "w"))
            self.assertEqual(collect_holdout.collect([item], d), 0)
            self.assertTrue(json.load(open(path))["circulars"][0]["labelled"])


if __name__ == "__main__":
    unittest.main()
