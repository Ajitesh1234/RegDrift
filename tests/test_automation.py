"""Phase 4: the RBI feed, its approval-queue hand-off, and the UiPath Orchestrator sync."""
import json, os, shutil, sys, tempfile, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
for k in ("GROQ_API_KEY", "LLM_BASE_URL", "TICKET_BACKEND", "JIRA_URL", "JIRA_EMAIL", "JIRA_TOKEN", "JIRA_PROJECT", "GH_TOKEN",
          "SN_INSTANCE", "SMTP_HOST", "AUDIT_KEY", "AUTH_MODE"):
    os.environ.pop(k, None)
os.environ["REGDRIFT_RETRIEVER"] = "bow"
import uipath_sync  # noqa: E402
try:
    from webapp import feed, store as storemod
except ImportError as e:
    raise unittest.SkipTest(f"web dependencies not installed ({e})")

RSS = b"""<?xml version="1.0"?><rss><channel>
<item><title>Master Direction - Know Your Customer (KYC) Amendment</title><link>http://www.rbi.org.in/scripts/NotificationUser.aspx?Id=1001&amp;Mode=0</link>
<description>&lt;p&gt;1. Banks shall complete KYC re-verification of high risk customers at least every 2 years.&lt;/p&gt;</description><pubDate>Thu, 10 Dec 2026 18:00:00</pubDate></item>
<item><title>Rural Co-operative Banks - Concentration Risk</title><link>http://www.rbi.org.in/scripts/NotificationUser.aspx?Id=1002&amp;Mode=0</link>
<description>Exposure limits for rural co-operative banks.</description><pubDate>Thu, 10 Dec 2026 18:00:00</pubDate></item>
<item><title>Old notice about kyc re-verification</title><link>http://www.rbi.org.in/scripts/NotificationUser.aspx?Id=0999&amp;Mode=0</link>
<description>kyc re-verification risk customers</description><pubDate>Mon, 01 Jun 2026 18:00:00</pubDate></item>
</channel></rss>"""


class FeedParsing(unittest.TestCase):
    def test_items_and_ids(self):
        items = feed.parse_feed(RSS)
        self.assertEqual([i["id"] for i in items], ["1001", "1002", "0999"])
        self.assertIn("KYC re-verification", items[0]["text"]); self.assertNotIn("<p>", items[0]["text"])

    def test_dtd_refused(self):
        with self.assertRaises(ValueError):
            feed.parse_feed(b'<!DOCTYPE r [<!ENTITY a "aaaa">]><rss><channel/></rss>')

    def test_relevance(self):
        import regdrift
        items = feed.parse_feed(RSS)
        bots = regdrift.load_bots()
        self.assertIn("KYC-Refresh-Bot", feed.relevance(items[0], bots))
        self.assertFalse(feed.relevance(items[1], bots))

    def test_only_https(self):
        with self.assertRaises(ValueError):
            feed.fetch_feed("http://rbi.org.in/notifications_rss.xml")


class FeedRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["DATABASE_PATH"] = os.path.join(self.tmp, "f.db")
        os.environ["FEED_BACKFILL"] = "2"
        self.s = storemod.Store(os.environ["DATABASE_PATH"])
        import regdrift
        from webapp import app as web
        self.rd, self.web = regdrift, web
        self.orig = (web.analyze_into, regdrift.ticketing.active)
        self.analysed = []

        def fake(job, text, name):
            self.analysed.append(name)
            f = {"id": "0", "bot": "KYC-Refresh-Bot", "bot_id": "BOT-001", "platform": "UiPath", "clause": "Clause 1", "rule": "r",
                 "status": "violating", "severity": "High", "confidence": 0.9, "reason": "x", "parameter": "p"}
            ok = {**f, "id": "1", "status": "compliant", "severity": "OK"}
            full = lambda x: {**x, "obligation": {"parameter": "p"}, "ref": "RBI/1", "_bot_params": {}}
            job["findings"] = [full(f), full(ok)]; job["result"] = {"source": name, "circular_ref": "RBI/1", "findings": [f, ok], "obligations": []}
            job["status"] = "done"
        web.analyze_into = fake

    def tearDown(self):
        self.web.analyze_into, self.rd.ticketing.active = self.orig
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("FEED_BACKFILL", None)

    def test_first_run_backfill_relevance_and_queue(self):
        items = feed.parse_feed(RSS)
        # no tracker configured: findings are analysed and saved but nothing can be proposed
        out = feed.run_once(items=items, store=self.s)
        self.assertEqual((out["analysed"], out["not_relevant"], out["backlog"]), (1, 1, 1))
        self.assertEqual(self.analysed, ["RBI notification 1001"])
        self.assertEqual(self.s.proposals(), [])
        again = feed.run_once(items=items, store=self.s)           # nothing is analysed twice
        self.assertEqual((again["analysed"], again["skipped_seen"]), (0, 3))
        self.assertTrue(self.s.verify_audit()["ok"])

    def test_findings_are_proposed_not_filed(self):
        class T:
            name = "x"
            def existing(self): return set()
            def create(self, f): raise AssertionError("must not file anything")
        self.rd.ticketing.active = lambda: T()
        self.rd.FiledTickets, orig = self.rd.FiledTickets, self.rd.FiledTickets
        try:
            out = feed.run_once(items=feed.parse_feed(RSS), store=self.s)
        finally:
            self.rd.FiledTickets = orig
        self.assertEqual(out["proposals"], 1)                       # the compliant row is not proposed
        p = self.s.proposals("pending")[0]
        self.assertEqual((p["proposed_by"], p["action"], p["finding"]["status"]), ("system:scheduler", "ticket", "violating"))
        self.s.add_user("t", "olly", "officer", "officer pass 12345")
        self.assertEqual(self.s.start_decision("olly", p["id"])["state"], "processing")   # a real officer can decide it

    def test_failed_analysis_retries_then_gives_up(self):
        def boom(job, text, name): raise RuntimeError("model down")
        self.web.analyze_into = boom
        items = feed.parse_feed(RSS)[:1]
        for _ in range(5):
            feed.run_once(items=items, store=self.s)
        row = self.s.feed_item("1001")
        self.assertEqual((row["outcome"], row["attempts"]), ("error", 3))

    def test_dry_run_changes_nothing(self):
        out = feed.run_once(dry_run=True, items=feed.parse_feed(RSS), store=self.s)
        self.assertEqual(len(out["plan"]), 1); self.assertEqual(self.s.feed_count(), 0); self.assertEqual(self.analysed, [])


class UiPath(unittest.TestCase):
    ASSETS = [{"Name": "KYC_ReverificationYears", "ValueType": "Integer", "IntValue": 2},
              {"Name": "KYC_SendReminders", "ValueType": "Bool", "BoolValue": True},
              {"Name": "KYC_Mailbox", "ValueType": "Text", "StringValue": "kyc@bank.in"},
              {"Name": "KYC_ServicePassword", "ValueType": "Credential"},
              {"Name": "Other_Setting", "ValueType": "Integer", "IntValue": 9}]

    def test_mapping_skips_credentials_and_prefix(self):
        a = uipath_sync.fetch_assets.__globals__["_get"]
        uipath_sync._get = lambda url, h: {"value": self.ASSETS}
        try:
            got = uipath_sync.fetch_assets("https://o.example/orchestrator_", "tok", "Shared/KYC")
        finally:
            uipath_sync._get = a
        self.assertNotIn("KYC_ServicePassword", [x["name"] for x in got])
        self.assertEqual(uipath_sync.to_parameters(got, "KYC_"), {"reverification_years": 2, "send_reminders": True, "mailbox": "kyc@bank.in"})

    def test_urls(self):
        self.assertEqual(uipath_sync.token_url("https://cloud.uipath.com/org/tenant/orchestrator_"), "https://cloud.uipath.com/identity_/connect/token")
        self.assertEqual(uipath_sync.token_url("https://orch.bank.in"), "https://orch.bank.in/identity/connect/token")

    def test_sync_reports_drift_and_check_does_not_write(self):
        d = tempfile.mkdtemp()
        bots = os.path.join(d, "bots.json")
        json.dump([{"id": "BOT-001", "name": "KYC-Refresh-Bot", "platform": "UiPath", "description": "keep me", "tags": ["kyc"],
                    "parameters": {"reverification_years": 3, "send_reminders": True}}], open(bots, "w"))
        os.environ["UIPATH_URL"] = "https://o.example/orchestrator_"
        try:
            rep, changed = uipath_sync.sync({"KYC-Refresh-Bot": {"folder": "F", "prefix": "KYC_"}}, bots, check=True, assets_for=lambda f: [
                {"name": x["Name"], "value": x.get("IntValue", x.get("BoolValue", x.get("StringValue")))} for x in self.ASSETS[:3]])
            self.assertTrue(changed); self.assertEqual(rep[0]["changed"], [("reverification_years", 3, 2)])
            self.assertEqual(json.load(open(bots))[0]["parameters"]["reverification_years"], 3)       # --check wrote nothing
            uipath_sync.sync({"KYC-Refresh-Bot": {"folder": "F", "prefix": "KYC_"}}, bots, assets_for=lambda f: [
                {"name": x["Name"], "value": x.get("IntValue", x.get("BoolValue", x.get("StringValue")))} for x in self.ASSETS[:3]])
            b = json.load(open(bots))[0]
            self.assertEqual((b["parameters"]["reverification_years"], b["parameters"]["mailbox"], b["description"]), (2, "kyc@bank.in", "keep me"))
        finally:
            os.environ.pop("UIPATH_URL"); shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()
