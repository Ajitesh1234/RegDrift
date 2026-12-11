import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for k in ("GROQ_API_KEY", "LORA_ADAPTER", "JIRA_URL", "TICKET_BACKEND", "GH_TOKEN", "SN_INSTANCE", "SMTP_HOST"): os.environ.pop(k, None)
import regdrift

FX_C = ("RBI/2026-27/291\n"
        "(c) Authorised Dealers are permitted to allow users to take positions upto USD 100 million equivalent of notional "
        "value without the requirement to establish the existence of underlying exposure. The threshold for each of the "
        "above facilities shall, henceforth, be USD 5 million equivalent of notional value.\n")


def ob(summary, value=5, op="==", clause="Clause (c)", unit="million USD"):
    return {"clause": clause, "summary": summary, "parameter": "max_position_without_underlying_usd_million",
            "operator": op, "required_value": value, "unit": unit, "modality": "mandatory"}


class LimitOperator(unittest.TestCase):
    def test_threshold_read_as_maximum(self):
        out = regdrift.fix_limit_operator(ob("Threshold for positions without underlying is USD 5 million."), FX_C)
        self.assertEqual(out["operator"], "<=")

    def test_limit_found_in_clause_text_when_summary_is_plain(self):
        out = regdrift.fix_limit_operator(ob("Positions without underlying: USD 5 million."), FX_C)
        self.assertEqual(out["operator"], "<=")

    def test_minimum_wording(self):
        out = regdrift.fix_limit_operator(ob("Keep records for not less than 2 years.", 2, clause="Clause 9"), "")
        self.assertEqual(out["operator"], ">=")

    def test_policy_rate_stays_exact(self):
        out = regdrift.fix_limit_operator(ob("The policy repo rate is raised to 5.5 per cent; the limit on MSF applies.",
                                             5.5, unit="percent", clause="Clause 2"), "")
        self.assertEqual(out["operator"], "==")

    def test_mixed_wording_left_alone(self):
        out = regdrift.fix_limit_operator(ob("At least 2 and the limit is 5.", clause="Clause 9"), "")
        self.assertEqual(out["operator"], "==")

    def test_yes_no_and_dates_untouched(self):
        self.assertEqual(regdrift.fix_limit_operator(ob("Rebooking up to now is not permitted.", False), FX_C)["operator"], "==")
        self.assertEqual(regdrift.fix_limit_operator(ob("File up to 2027-03-31.", "2027-03-31"), FX_C)["operator"], "==")

    def test_no_limit_wording_unchanged(self):
        out = regdrift.fix_limit_operator(ob("Set the counter to 5.", clause="Clause 9"), "")
        self.assertEqual(out["operator"], "==")

    def test_end_to_end_bot_under_the_limit_is_compliant(self):
        """The false alarm this fixes: a bot set to 3 when the circular's threshold is 5 obeys the rule."""
        orig_llm, orig_bots = regdrift.llm_json, regdrift.load_bots

        def stub(p):
            if "Extract machine-checkable" not in p:
                return None
            return [ob("Threshold for positions without underlying shall be USD 5 million.")]
        bot = {"id": "b1", "name": "Hedge-Limit-Checker-Bot", "platform": "UiPath", "description": "checks hedge limits",
               "tags": ["fx", "hedge"], "parameters": {"max_position_without_underlying_usd_million": 3}}
        regdrift.llm_json, regdrift.load_bots = stub, lambda: [bot]
        os.environ["GROQ_API_KEY"] = "test"
        try:
            st = regdrift.run({"circular_text": FX_C, "dry_run": True})
        finally:
            regdrift.llm_json, regdrift.load_bots = orig_llm, orig_bots
            os.environ.pop("GROQ_API_KEY", None)
        self.assertEqual([f["status"] for f in st["findings"]], ["compliant"])
        self.assertEqual(st["obligations"][0]["operator"], "<=")


if __name__ == "__main__":
    unittest.main()


class ReviewCases(unittest.TestCase):
    """Cases from the independent review of v1.4.0."""
    LCR = "4. Banks shall maintain LCR of 100 per cent. Single-counterparty exposure shall not exceed 25 per cent.\n"

    def test_a_maximum_elsewhere_in_the_clause_does_not_turn_a_minimum_into_a_maximum(self):
        o = ob("Maintain LCR of 100 per cent.", 100, clause="Clause 4", unit="percent")
        self.assertEqual(regdrift.fix_limit_operator(o, self.LCR)["operator"], "==")

    def test_the_sentence_with_the_number_decides(self):
        o = ob("Single-counterparty exposure: 25 per cent.", 25, clause="Clause 4", unit="percent")
        self.assertEqual(regdrift.fix_limit_operator(o, self.LCR)["operator"], "<=")

    def test_minutes_are_not_a_minimum(self):
        o = ob("Respond to fraud alerts within 30 min.", 30, clause="Clause 9", unit="minutes")
        self.assertEqual(regdrift.fix_limit_operator(o, "")["operator"], "==")
