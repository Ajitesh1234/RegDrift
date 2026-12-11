import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TRACKER_VARS = ("TICKET_BACKEND", "JIRA_URL", "JIRA_EMAIL", "JIRA_TOKEN", "JIRA_PROJECT", "JIRA_DEPLOYMENT", "GH_TOKEN",
                "GH_REPO", "GH_API_URL", "SN_INSTANCE", "SN_USER", "SN_PASSWORD", "SN_TABLE", "SMTP_HOST",
                "TICKET_EMAIL_TO", "TICKET_LEDGER", "GROQ_API_KEY", "LORA_ADAPTER")
for k in TRACKER_VARS: os.environ.pop(k, None)
import regdrift, ticketing

SAMPLE = os.path.join(regdrift.HERE, "circular_sample.txt")


class Env(unittest.TestCase):
    """Sets tracker variables for one test and removes every one of them afterwards."""
    def env(self, **kw):
        os.environ.update(kw)

    def tearDown(self):
        for k in TRACKER_VARS: os.environ.pop(k, None)
        ticketing._http = self._http

    def setUp(self):
        self._http = ticketing._http

    def run_sample(self, dry=False):
        with open(SAMPLE) as fh:
            return regdrift.run({"circular_text": fh.read(), "dry_run": dry})["tickets"]


class Selection(Env):
    def test_nothing_configured(self):
        self.assertIsNone(ticketing.active())

    def test_existing_jira_setup_still_chosen_first(self):
        self.env(JIRA_URL="https://x", JIRA_EMAIL="a@b.c", JIRA_TOKEN="t", JIRA_PROJECT="P", GH_TOKEN="g", GH_REPO="o/r")
        self.assertEqual(ticketing.active().name, "jira")

    def test_named_backend_wins(self):
        self.env(TICKET_BACKEND="github", JIRA_URL="https://x", JIRA_EMAIL="a@b.c", JIRA_TOKEN="t", JIRA_PROJECT="P",
                 GH_TOKEN="g", GH_REPO="o/r")
        self.assertEqual(ticketing.active().name, "github")

    def test_none_turns_it_off(self):
        self.env(TICKET_BACKEND="none", GH_TOKEN="g", GH_REPO="o/r")
        self.assertIsNone(ticketing.active())

    def test_named_but_incomplete_is_reported(self):
        self.env(TICKET_BACKEND="servicenow", SN_INSTANCE="dev1")
        self.assertIsNone(ticketing.active())
        self.assertTrue(ticketing.describe()["misconfigured"])

    def test_jira_server_needs_no_email(self):
        self.env(JIRA_DEPLOYMENT="server", JIRA_URL="https://jira.bank", JIRA_TOKEN="pat", JIRA_PROJECT="P")
        self.assertTrue(regdrift.jira_ready())


class GitHubIssues(Env):
    def test_creates_once_then_deduplicates(self):
        issues, calls = [], []

        def fake(url, headers, body=None, method=None):
            calls.append((url, headers.get("Authorization")))
            if body is None:                           # list issues
                return issues + [{"title": "a pull request", "pull_request": {}}]
            issues.append({"title": body["title"], "number": len(issues) + 1})
            self.assertIn("regdrift", body["labels"])
            return {"number": len(issues)}
        ticketing._http = fake
        self.env(GH_TOKEN="tok", GH_REPO="me/RegDrift")
        first = self.run_sample()
        made = [t for t in first if t["ticket_key"].startswith("#")]
        self.assertEqual(len(made), 2)                                 # the 2 violations in the sample
        self.assertTrue(all(t["ticket_backend"] == "github" for t in made))
        self.assertTrue(made[0]["ticket_url"].startswith("https://github.com/me/RegDrift/issues/"))
        second = self.run_sample()
        self.assertTrue(all(t["ticket_key"] == "SKIPPED (already in GitHub Issues)" for t in second))
        self.assertEqual(len(issues), 2)
        self.assertTrue(all(c[0].startswith("https://api.github.com/repos/me/RegDrift/issues") for c in calls))
        self.assertTrue(all(c[1] == "Bearer tok" for c in calls))

    def test_enterprise_server_urls(self):
        self.env(GH_TOKEN="t", GH_REPO="risk/bots", GH_API_URL="https://git.bank.in/api/v3")
        self.assertEqual(ticketing.GitHub().url("#7"), "https://git.bank.in/risk/bots/issues/7")


class ServiceNowTable(Env):
    def test_creates_incident_with_urgency_and_deduplicates(self):
        rows = []

        def fake(url, headers, body=None, method=None):
            self.assertTrue(url.startswith("https://dev1.service-now.com/api/now/table/incident"))
            if body is None:
                return {"result": [{"short_description": r["short_description"]} for r in rows]}
            rows.append(body)
            return {"result": {"number": f"INC00{len(rows)}"}}
        ticketing._http = fake
        self.env(SN_INSTANCE="dev1", SN_USER="u", SN_PASSWORD="p")
        first = self.run_sample()
        self.assertEqual(sorted(t["ticket_key"] for t in first if t["ticket_key"].startswith("INC")), ["INC001", "INC002"])
        self.assertTrue(all(r["urgency"] == "1" for r in rows))           # violations are urgent
        self.assertTrue(all(t["ticket_key"].startswith("SKIPPED") for t in self.run_sample()))


class EmailTickets(Env):
    def test_sends_and_remembers(self):
        sent = []
        ledger = os.path.join(tempfile.mkdtemp(), "sent.json")
        self.env(SMTP_HOST="smtp.bank", TICKET_EMAIL_TO="compliance@bank.in", TICKET_LEDGER=ledger)
        mail = ticketing.BACKENDS["email"]
        orig = mail.send
        mail.send = lambda msg: sent.append(msg)
        try:
            first = self.run_sample()
            second = self.run_sample()
        finally:
            mail.send = orig
        self.assertEqual(len(sent), 2)
        self.assertTrue(sent[0]["Subject"].startswith("[RegDrift]"))
        self.assertTrue(all(t["ticket_key"].startswith("MAIL-") for t in first if t["status"] == "violating"))
        self.assertTrue(all(t["ticket_key"].startswith("SKIPPED") for t in second))
        with open(ledger) as fh:
            self.assertEqual(len(json.load(fh)), 2)


class EmailSafety(Env):
    def test_damaged_ledger_sends_nothing(self):
        ledger = os.path.join(tempfile.mkdtemp(), "sent.json")
        with open(ledger, "w") as fh:
            fh.write("{ half a file")
        self.env(SMTP_HOST="smtp.bank", TICKET_EMAIL_TO="c@bank.in", TICKET_LEDGER=ledger)
        mail, sent = ticketing.BACKENDS["email"], []
        orig, mail.send = mail.send, lambda msg: sent.append(msg)
        try:
            tickets = self.run_sample()
        finally:
            mail.send = orig
        self.assertEqual(sent, [])
        self.assertTrue(all(t["ticket_key"].startswith("FAILED: ticket ledger") for t in tickets))

    def test_password_never_sent_without_tls(self):
        class FakeSMTP:
            def __init__(self, *a, **k): self.logged_in = False
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def login(self, *a): raise AssertionError("logged in without TLS")
            def send_message(self, m): pass
        orig = ticketing.smtplib.SMTP
        ticketing.smtplib.SMTP = FakeSMTP
        self.env(SMTP_HOST="smtp.bank", SMTP_STARTTLS="0", SMTP_USER="u", SMTP_PASSWORD="p")
        try:
            with self.assertRaisesRegex(RuntimeError, "without TLS"):
                ticketing.BACKENDS["email"].send(None)
        finally:
            ticketing.smtplib.SMTP = orig
            for k in ("SMTP_STARTTLS", "SMTP_USER", "SMTP_PASSWORD"): os.environ.pop(k, None)


class JiraServer(Env):
    def test_uses_api_v2_and_bearer_token(self):
        paths, made = [], []
        orig = regdrift.jira_request

        def fake(path, body=None):
            paths.append(path)
            if path.startswith("/rest/api/2/search"):
                return {"issues": [{"fields": {"summary": s}} for s in made], "total": len(made)}
            self.assertIsInstance(body["fields"]["description"], str)      # v2 takes plain text
            made.append(body["fields"]["summary"])
            return {"key": f"RISK-{len(made)}"}
        self.env(JIRA_DEPLOYMENT="server", JIRA_URL="https://jira.bank", JIRA_TOKEN="pat", JIRA_PROJECT="RISK")
        regdrift.jira_request = fake
        try:
            first = self.run_sample()
            second = self.run_sample()
        finally:
            regdrift.jira_request = orig
        self.assertEqual(len(made), 2)
        self.assertTrue(all(p.startswith("/rest/api/2/") for p in paths))
        self.assertEqual(first[0]["ticket_url"][:31], "https://jira.bank/browse/RISK-1"[:31])
        self.assertTrue(all(t["ticket_key"].startswith("SKIPPED") for t in second))


class Safety(Env):
    def test_dry_run_never_contacts_any_tracker(self):
        ticketing._http = lambda *a, **k: self.fail("a tracker was contacted during a dry run")
        self.env(GH_TOKEN="t", GH_REPO="o/r")
        tickets = self.run_sample(dry=True)
        self.assertTrue(all(t["ticket_key"] == "DRY-RUN" for t in tickets))

    def test_failure_is_recorded_not_raised(self):
        def boom(url, headers, body=None, method=None):
            if body is None:
                return []
            raise RuntimeError("HTTP 401")
        ticketing._http = boom
        self.env(GH_TOKEN="t", GH_REPO="o/r")
        self.assertTrue(any(t["ticket_key"] == "FAILED: HTTP 401" for t in self.run_sample()))

    def test_report_names_the_tracker(self):
        self.env(GH_TOKEN="t", GH_REPO="o/r")
        rep = regdrift.build_report({"dry_run": True}, "x")
        self.assertEqual(rep["ticketing"]["backend"], "github")
        self.assertFalse(rep["ticketing"]["enabled"])
        self.assertFalse(rep["jira_enabled"])


if __name__ == "__main__":
    unittest.main()
