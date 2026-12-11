import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
for k in ("GROQ_API_KEY", "LORA_ADAPTER", "JIRA_URL", "TICKET_BACKEND", "GH_TOKEN", "SN_INSTANCE", "SMTP_HOST",
          "LLM_BASE_URL"): os.environ.pop(k, None)
import regdrift

FX = os.path.join(regdrift.HERE, "circulars", "rbi_fx_derivatives_2026-10-10.pdf")
TEXT = ("RBI/2026-27/291\n"
        "(d) An Authorised Dealer shall obtain an undertaking from the user that the exposure is not hedged elsewhere, "
        "and shall cap the undertaking processing at 3 days.\n")
BOT = {"id": "hd", "name": "Hedge-Documentation-Bot", "platform": "UiPath", "description": "collects hedge undertakings",
       "tags": ["hedge", "undertaking"], "parameters": {"capture_hedge_undertaking": False, "undertaking_days": 9,
                                                         "record_retention_years": 5}}


def finding(setting, status="violating", clause="Clause (d)"):
    return {"bot": BOT["name"], "bot_id": "hd", "clause": clause, "ref": "RBI/2026-27/291", "status": status,
            "obligation": {"parameter": setting}}


class WithBot(unittest.TestCase):
    """finding_setting() only trusts settings the bot really has, so these tests use the stub bot."""
    def setUp(self):
        self._bots = regdrift.load_bots
        regdrift.load_bots = lambda: [BOT]

    def tearDown(self):
        regdrift.load_bots = self._bots


class Titles(WithBot):
    def test_title_names_the_setting_and_round_trips(self):
        f = finding("capture_hedge_undertaking")
        title = regdrift.ticket_summary(f)
        self.assertTrue(title.endswith("(RBI/2026-27/291) [setting: capture_hedge_undertaking]"))
        self.assertEqual(regdrift.key_from_summary(title), regdrift.finding_key(f))

    def test_old_titles_still_parse(self):
        self.assertEqual(regdrift.key_from_summary("[RegDrift] Hedge-Documentation-Bot violating - Clause (d) (RBI/2026-27/291)"),
                         ("hedge-documentation-bot", "Clause (d)", "RBI/2026-27/291", None, "violating"))
        self.assertEqual(regdrift.key_from_summary("[RegDrift] KYC-Bot optional_gap - Clause 5(1)(v) (RBI/2026-27/257)")[1],
                         "Clause 5(1)(v)")


class Dedupe(WithBot):
    def test_old_ticket_covers_one_finding_only(self):
        old = regdrift.key_from_summary("[RegDrift] Hedge-Documentation-Bot violating - Clause (d) (RBI/2026-27/291)")
        filed = regdrift.FiledTickets({old})
        self.assertTrue(filed.claim(finding("capture_hedge_undertaking")))
        self.assertFalse(filed.claim(finding("undertaking_days")))           # a second breach is no longer hidden

    def test_new_titles_match_exactly(self):
        f = finding("undertaking_days")
        filed = regdrift.FiledTickets({regdrift.finding_key(f)})
        self.assertTrue(filed.claim(f))
        self.assertFalse(filed.claim(finding("capture_hedge_undertaking")))

    def test_two_breaches_in_one_clause_get_two_tickets_and_reruns_add_none(self):
        made, orig_req, orig_llm, orig_bots = [], regdrift.jira_request, regdrift.llm_json, regdrift.load_bots
        made.append("[RegDrift] Hedge-Documentation-Bot violating - Clause (d) (RBI/2026-27/291)")   # filed by v1.3.0

        def fake(path, body=None):
            if "/search" in path:
                return {"issues": [{"fields": {"summary": s}} for s in made], "isLast": True}
            made.append(body["fields"]["summary"])
            return {"key": f"SCRUM-{len(made)}"}

        def stub(p):
            if "Extract machine-checkable" not in p:
                return None
            return [{"clause": "(d)", "summary": "Obtain an undertaking that the exposure is not hedged elsewhere.",
                     "parameter": "capture_hedge_undertaking", "operator": "==", "required_value": True, "unit": ""},
                    {"clause": "(d)", "summary": "Undertaking processing must not exceed 3 days.",
                     "parameter": "undertaking_days", "operator": "<=", "required_value": 3, "unit": "days"}]
        os.environ.update(JIRA_URL="https://x.atlassian.net", JIRA_EMAIL="a@b.c", JIRA_TOKEN="t", JIRA_PROJECT="SCRUM",
                          GROQ_API_KEY="test", REGDRIFT_RETRIEVER="bow")
        regdrift.jira_request, regdrift.llm_json, regdrift.load_bots = fake, stub, lambda: [BOT]
        try:
            first = regdrift.run({"circular_text": TEXT})["tickets"]
            second = regdrift.run({"circular_text": TEXT})["tickets"]
        finally:
            regdrift.jira_request, regdrift.llm_json, regdrift.load_bots = orig_req, orig_llm, orig_bots
            for k in ("JIRA_URL", "JIRA_EMAIL", "JIRA_TOKEN", "JIRA_PROJECT", "GROQ_API_KEY"):
                os.environ.pop(k, None)
        by = {t["obligation"]["parameter"]: t["ticket_key"] for t in first}
        self.assertTrue(by["capture_hedge_undertaking"].startswith("SKIPPED"))   # matched to the old ticket
        self.assertEqual(by["undertaking_days"], "SCRUM-2")                       # was hidden before, now filed
        self.assertTrue(made[1].endswith("[setting: undertaking_days]"))
        self.assertTrue(all(t["ticket_key"].startswith("SKIPPED") for t in second))
        self.assertEqual(len(made), 2)


class Review(WithBot):
    """Cases from the independent review of v1.4.0."""
    def test_made_up_setting_names_stay_out_of_the_key(self):
        f = finding("an_invented_name", status="at_risk")
        self.assertNotIn("[setting:", regdrift.ticket_summary(f))
        self.assertIsNone(regdrift.finding_key(f)[3])

    def test_old_ticket_is_not_claimed_by_a_finding_with_another_status(self):
        old = regdrift.key_from_summary("[RegDrift] Hedge-Documentation-Bot violating - Clause (d) (RBI/2026-27/291)")
        filed = regdrift.FiledTickets({old})
        self.assertFalse(filed.claim(finding("undertaking_days", status="at_risk")))
        self.assertEqual(filed.claim(finding("capture_hedge_undertaking")), "loose")

    def test_two_unmatched_rules_in_one_clause_get_two_tickets(self):
        filed = regdrift.FiledTickets()
        a, b = finding("made_up_a", status="at_risk"), finding("made_up_b", status="at_risk")
        self.assertFalse(filed.claim(a)); filed.add(a)
        self.assertFalse(filed.claim(b))                                   # not swallowed by a's ticket
        later = regdrift.FiledTickets([regdrift.key_from_summary(regdrift.ticket_summary(x)) for x in (a, b)])
        self.assertTrue(later.claim(a) and later.claim(b))                 # and the next run files neither again
        self.assertFalse(later.claim(finding("made_up_c", status="at_risk")))


class Results(unittest.TestCase):
    def test_compliant_line_never_shows_a_ticket(self):
        orig_llm, orig_bots = regdrift.llm_json, regdrift.load_bots

        def stub(p):
            if "Extract machine-checkable" not in p:
                return None
            return [{"clause": "(d)", "summary": "Obtain an undertaking that the exposure is not hedged elsewhere.",
                     "parameter": "capture_hedge_undertaking", "operator": "==", "required_value": True, "unit": ""},
                    {"clause": "(d)", "summary": "Keep records for at least 2 years.",
                     "parameter": "record_retention_years", "operator": ">=", "required_value": 2, "unit": "years"}]
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "c.txt")
        with open(path, "w") as fh:
            fh.write(TEXT + "3. Records shall be kept for not less than two years.\n")
        os.environ.update(GROQ_API_KEY="test", REGDRIFT_RETRIEVER="bow")
        regdrift.llm_json, regdrift.load_bots = stub, lambda: [BOT]
        try:
            with self.assertLogs("regdrift", "INFO") as logs:
                regdrift.main([path, "--dry-run", "--report-dir", tmp, "--tickets", os.path.join(tmp, "t.json")])
        finally:
            regdrift.llm_json, regdrift.load_bots = orig_llm, orig_bots
            os.environ.pop("GROQ_API_KEY", None)
        lines = [l for l in logs.output if "record_retention_years is 5" in l]
        self.assertTrue(lines and all("[no ticket needed]" in l for l in lines))
        self.assertTrue(any("capture_hedge_undertaking is False" in l and "[DRY-RUN]" in l for l in logs.output))


class ClauseLabels(unittest.TestCase):
    def setUp(self):
        self.text = regdrift.clean(regdrift.load_text(FX))

    def ob(self, clause, summary, value):
        return {"clause": clause, "summary": summary, "parameter": "p", "operator": ">=", "required_value": value, "unit": "years"}

    def test_retention_rule_moved_to_paragraph_3(self):
        o = self.ob("Clause (d)", "Authorised Dealers must retain the documents on underlying exposure for at least two years.", 2)
        self.assertEqual(regdrift.fix_clause_label(o, self.text)["clause"], "Clause 3")

    def test_correct_label_kept(self):
        o = self.ob("Clause (c)", "Threshold for positions without underlying exposure is USD 5 million.", 5)
        self.assertEqual(regdrift.fix_clause_label(o, self.text)["clause"], "Clause (c)")

    def test_too_little_evidence_kept(self):
        o = self.ob("Clause (d)", "Keep records for at least 2 years.", 2)
        self.assertEqual(regdrift.fix_clause_label(o, self.text)["clause"], "Clause (d)")

    def test_numbers_in_words(self):
        self.assertIn(2.0, regdrift.numbers_in("for a period not less than two years"))
        self.assertNotIn(2.0, regdrift.numbers_in("paragraph 2.4 (iv)"))


if __name__ == "__main__":
    unittest.main()


class SeverityChanged(WithBot):
    def test_existing_ticket_with_an_old_severity_is_flagged(self):
        title = "[RegDrift] Hedge-Documentation-Bot optional_gap - Clause (d) (RBI/2026-27/291) [setting: undertaking_days]"
        filed = regdrift.FiledTickets({regdrift.key_from_summary(title)})
        self.assertEqual(filed.claim(finding("undertaking_days", status="violating")), "exact")
        self.assertEqual(filed.filed_as, "optional_gap")
        self.assertEqual(filed.claim(finding("capture_hedge_undertaking")), False)
        self.assertIsNone(filed.filed_as)
