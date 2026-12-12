"""Part 3: accounts, roles, maker-checker approvals and the hash-chained audit log."""
import http.cookiejar, json, os, sqlite3, sys, tempfile, time, unittest, urllib.error, urllib.request
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for k in ("GROQ_API_KEY", "LLM_BASE_URL", "JIRA_URL", "JIRA_EMAIL", "JIRA_TOKEN", "JIRA_PROJECT", "APP_ACCESS_CODE",
          "TICKET_BACKEND", "GH_TOKEN", "SN_INSTANCE", "SMTP_HOST", "AUDIT_KEY", "AUTH_MODE"):
    os.environ.pop(k, None)
os.environ["RATE_PER_HOUR"] = "1000"
try:
    import uvicorn, multipart  # noqa: F401
    from webapp import app as webapp
    from webapp import store as storemod
    from test_webapp import Server
except ImportError as e:
    raise unittest.SkipTest(f"web dependencies not installed ({e})")

PW = {"ana": "research pass 12345", "olly": "officer pass 12345", "omar": "officer two 12345", "adam": "admin pass 123456"}


class FreshDB:
    """Every test gets its own database file; the env and the mode cache are put back afterwards."""

    def setUp(self):
        self._old = os.environ.get("DATABASE_PATH")
        os.environ["DATABASE_PATH"] = os.path.join(tempfile.mkdtemp(prefix="regdrift-team-"), "t.db")
        webapp._MODE["v"] = None
        self.st = storemod.get_store()

    def tearDown(self):
        if self._old is None:
            os.environ.pop("DATABASE_PATH", None)
        else:
            os.environ["DATABASE_PATH"] = self._old
        os.environ.pop("AUDIT_KEY", None)
        webapp._MODE["v"] = None


class StoreRules(FreshDB, unittest.TestCase):
    def test_password_rules_and_hashing(self):
        self.assertIsNotNone(storemod.password_problem("short"))
        self.assertIsNotNone(storemod.password_problem("priya-password-1", "priya"))
        self.assertIsNotNone(storemod.password_problem("aaaaaaaaaaaaaaaa"))
        h = storemod.hash_password("correct horse battery")
        self.assertTrue(h.startswith("scrypt$"))
        self.assertTrue(storemod.check_password("correct horse battery", h))
        self.assertFalse(storemod.check_password("correct horse batterz", h))
        with self.assertRaises(storemod.StoreError):
            self.st.add_user("t", "Bad Name", "analyst", PW["ana"])
        with self.assertRaises(storemod.StoreError):
            self.st.add_user("t", "ana", "superuser", PW["ana"])

    def test_lockout_after_five_failures_and_same_message(self):
        self.st.add_user("t", "ana", "analyst", PW["ana"])
        msgs = set()
        for _ in range(5):
            with self.assertRaises(storemod.StoreError) as cm:
                self.st.login("ana", "wrong password!!")
            msgs.add(str(cm.exception))
        with self.assertRaises(storemod.StoreError) as cm:
            self.st.login("ana", PW["ana"])         # right password, but locked
        msgs.add(str(cm.exception))
        with self.assertRaises(storemod.StoreError) as cm:
            self.st.login("nobody", PW["ana"])
        msgs.add(str(cm.exception))
        self.assertEqual(len(msgs), 1)              # nothing tells an attacker which part was wrong
        self.assertTrue(any(e["detail"].get("locked_minutes") for e in self.st.audit_entries()))

    def test_sessions_expire_and_die_on_disable(self):
        self.st.add_user("t", "adam", "admin", PW["adam"])
        self.st.add_user("t", "ana", "analyst", PW["ana"])
        tok, _ = self.st.login("ana", PW["ana"])
        self.assertEqual(self.st.session_user(tok)["username"], "ana")
        os.environ["SESSION_IDLE_MINUTES"] = "0"
        try:
            time.sleep(0.01)
            self.assertIsNone(self.st.session_user(tok))
        finally:
            os.environ.pop("SESSION_IDLE_MINUTES")
        tok, _ = self.st.login("ana", PW["ana"])
        self.st.set_active("adam", "ana", False)
        self.assertIsNone(self.st.session_user(tok))
        with self.assertRaises(storemod.StoreError):
            self.st.set_active("adam", "adam", False)   # not yourself
        self.assertNotIn(tok, json.dumps(self.st._q("SELECT * FROM sessions") and [dict(r) for r in self.st._q("SELECT * FROM sessions")]))

    def test_last_admin_cannot_be_disabled(self):
        self.st.add_user("t", "adam", "admin", PW["adam"])
        self.st.add_user("t", "ana", "analyst", PW["ana"])
        self.st.add_user("t", "root2", "admin", "second admin 12345")
        self.st.set_active("adam", "root2", False)
        with self.assertRaises(storemod.StoreError):
            self.st.set_active("root2", "adam", False)

    def test_audit_chain_detects_edit_gap_and_key_change(self):
        os.environ["AUDIT_KEY"] = "k" * 40
        for i in range(5):
            self.st.audit("ana", "test.event", str(i), n=i)
        v = self.st.verify_audit()
        self.assertTrue(v["ok"]); self.assertEqual(v["entries"], 5); self.assertTrue(v["keyed"])
        with self.assertRaises(sqlite3.DatabaseError):
            self.st._conn().execute("UPDATE audit SET actor='x' WHERE seq=2")
        with self.assertRaises(sqlite3.DatabaseError):
            self.st._conn().execute("DELETE FROM audit WHERE seq=2")
        os.environ["AUDIT_KEY"] = "other key " * 4
        self.assertFalse(self.st.verify_audit()["ok"])
        os.environ.pop("AUDIT_KEY")
        self.assertFalse(self.st.verify_audit()["ok"])
        os.environ["AUDIT_KEY"] = "k" * 40
        raw = sqlite3.connect(self.st.path)
        raw.execute("DROP TRIGGER audit_no_update"); raw.execute("DROP TRIGGER audit_no_delete")
        raw.execute("UPDATE audit SET detail='{\"n\":99}' WHERE seq=3"); raw.commit()
        v = self.st.verify_audit()
        self.assertFalse(v["ok"]); self.assertEqual(v["broken_at"], 3)
        raw.execute("UPDATE audit SET detail='{\"n\":2}' WHERE seq=3"); raw.execute("DELETE FROM audit WHERE seq=4"); raw.commit()
        v = self.st.verify_audit()
        self.assertFalse(v["ok"]); self.assertEqual(v["broken_at"], 4)

    def test_maker_cannot_check_and_only_one_open_proposal(self):
        for u, r in (("ana", "analyst"), ("olly", "officer"), ("omar", "officer")):
            self.st.add_user("t", u, r, PW[u])
        f = {"id": "0", "bot": "B", "clause": "C", "status": "violating"}
        p = self.st.propose("olly", "j" * 32, f, "dismiss", "the bot is being retired this week")
        with self.assertRaises(storemod.StoreError):
            self.st.start_decision("olly", p["id"])
        with self.assertRaises(storemod.StoreError):
            self.st.propose("ana", "j" * 32, f, "ticket", "")
        with self.assertRaises(storemod.StoreError):
            self.st.propose("ana", "k" * 32, f, "dismiss", "short")   # a dismissal needs a reason
        self.st.start_decision("omar", p["id"])
        with self.assertRaises(storemod.StoreError):
            self.st.start_decision("omar", p["id"])                     # already being decided
        self.assertEqual(self.st.finish_decision("omar", p["id"], False, "not retired yet")["state"], "rejected")
        self.assertEqual(self.st.propose("ana", "j" * 32, f, "ticket", "")["state"], "pending")   # free again after a rejection
        self.assertTrue(any(e["action"] == "decision.blocked" for e in self.st.audit_entries()))
        self.assertTrue(self.st.verify_audit()["ok"])


class Browser:
    """A signed-in browser: keeps the cookie and adds the X-RegDrift header like the page does."""

    def __init__(self, server):
        self.s = server
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def call(self, path, obj=None, method=None, header=True):
        data = json.dumps(obj).encode() if obj is not None else None
        h = {"content-type": "application/json"} if data else {}
        if header:
            h["x-regdrift"] = "1"
        req = urllib.request.Request(f"http://127.0.0.1:{self.s.port}{path}", data=data, headers=h,
                                     method=method or ("POST" if data is not None else "GET"))
        try:
            with self.op.open(req, timeout=30) as r:
                body = r.read()
                return r.status, (json.loads(body) if body and r.headers.get("content-type", "").startswith("application/json") else body)
        except urllib.error.HTTPError as e:
            body = e.read()
            try:
                return e.code, json.loads(body)
            except ValueError:
                return e.code, body

    def login(self, user, pw=None, change_to=None):
        code, body = self.call("/api/login", {"username": user, "password": pw or PW[user]})
        assert code == 200, body
        if change_to:
            assert self.call("/api/password", {"current": pw or PW[user], "new": change_to})[0] == 204
        return body

    def run(self, sample="circular_sample.txt"):
        code, body = self.call("/api/analyze", {"sample": sample})
        assert code == 200, body
        jid = body["job_id"]
        for _ in range(200):
            code, j = self.call(f"/api/jobs/{jid}")
            if j["status"] != "running":
                return jid, j
            time.sleep(0.2)
        raise AssertionError("job did not finish")


class TeamFlow(FreshDB, unittest.TestCase):
    def setUp(self):
        super().setUp()
        for u, r in (("ana", "analyst"), ("olly", "officer"), ("omar", "officer"), ("adam", "admin")):
            self.st.add_user("cli", u, r, PW[u], must_change=False)
        self.env = dict(JIRA_URL="https://x.invalid", JIRA_EMAIL="a@b.c", JIRA_TOKEN="t", JIRA_PROJECT="P")
        os.environ.update(self.env)
        import regdrift
        self.rd = regdrift
        self.orig = (regdrift.jira_existing, regdrift.jira_create)
        self.made = []
        regdrift.jira_existing = lambda: set()
        regdrift.jira_create = lambda f: (self.made.append(f["bot"]), f"P-{len(self.made)}")[1]

    def tearDown(self):
        self.rd.jira_existing, self.rd.jira_create = self.orig
        for k in self.env:
            os.environ.pop(k, None)
        super().tearDown()

    def test_signin_required_and_csrf_header(self):
        with Server() as s:
            st = json.loads(s.call("/api/status")[1])
            self.assertEqual(st["auth"], "users"); self.assertTrue(st["ticketing"])
            b = Browser(s)
            self.assertEqual(b.call("/api/bots")[0], 401)
            self.assertEqual(b.call("/api/analyze", {"sample": "circular_sample.txt"})[0], 401)
            self.assertEqual(b.call("/api/login", {"username": "ana", "password": PW["ana"]}, header=False)[0], 403)
            self.assertEqual(b.call("/api/login", {"username": "ana", "password": "nope nope nope"})[0], 401)
            b.login("ana")
            cookie = next(c for c in b.jar if c.name == "rd_session")
            self.assertTrue(cookie.has_nonstandard_attr("HttpOnly") or "httponly" in str(cookie._rest).lower())
            self.assertEqual(b.call("/api/bots")[0], 200)
            self.assertEqual(b.call("/api/analyze", {"sample": "circular_sample.txt"}, header=False)[0], 403)
            self.assertEqual(b.call("/api/unlock", {})[0], 403)                      # no shared access code in team mode
            self.assertEqual(b.call("/api/users")[0], 403)                           # analysts do not manage users
            self.assertEqual(b.call("/api/audit")[0], 403)
            self.assertEqual(b.call("/api/logout", {})[0], 204)
            self.assertEqual(b.call("/api/bots")[0], 401)

    def test_temporary_password_must_be_changed_first(self):
        self.st.add_user("adam", "nina", "analyst", "temporary pass 1")
        with Server() as s:
            b = Browser(s)
            self.assertTrue(b.login("nina", "temporary pass 1")["user"]["must_change"])
            code, body = b.call("/api/bots")
            self.assertEqual(code, 403); self.assertTrue(body.get("must_change"))
            self.assertEqual(b.call("/api/password", {"current": "temporary pass 1", "new": "short"})[0], 400)
            self.assertEqual(b.call("/api/password", {"current": "temporary pass 1", "new": "a brand new pass 7"})[0], 204)
            self.assertEqual(b.call("/api/bots")[0], 200)

    def test_maker_checker_files_ticket_only_after_another_officer_approves(self):
        with Server() as s:
            ana, olly, omar = Browser(s), Browser(s), Browser(s)
            ana.login("ana"); olly.login("olly"); omar.login("omar")
            jid, j = ana.run()
            ids = [f["id"] for f in j["result"]["findings"] if f["status"] == "violating"]
            self.assertEqual(len(ids), 2)
            # the old direct route is closed in team mode
            self.assertEqual(ana.call(f"/api/jobs/{jid}/tickets", {"ids": ids})[0], 403)
            code, body = ana.call(f"/api/jobs/{jid}/proposals", {"ids": [ids[0]], "action": "ticket", "reason": "clear breach"})
            self.assertEqual(code, 200)
            pid = body["proposals"][ids[0]]["id"]
            code, body = ana.call(f"/api/jobs/{jid}/proposals", {"ids": [ids[1]], "action": "dismiss", "reason": "too short"[:3]})
            self.assertIn("error", body["proposals"][ids[1]])
            self.assertEqual(self.made, [])                                         # nothing filed yet
            self.assertEqual(ana.call(f"/api/proposals/{pid}", {"approve": True})[0], 403)     # analysts cannot approve
            self.assertEqual(olly.call(f"/api/proposals/{pid}", {"approve": False, "note": ""})[0], 400)  # a rejection needs a note
            code, p = olly.call(f"/api/proposals/{pid}", {"approve": True, "note": "agreed"})
            self.assertEqual(code, 200, p)
            self.assertEqual(p["state"], "approved"); self.assertEqual(p["ticket"]["key"], "P-1")
            self.assertEqual(len(self.made), 1)
            self.assertEqual(omar.call(f"/api/proposals/{pid}", {"approve": True})[0], 409)   # decided once only
            # an officer's own proposal needs the other officer
            code, body = olly.call(f"/api/jobs/{jid}/proposals", {"ids": [ids[1]], "action": "dismiss", "reason": "bot is retired on Friday"})
            pid2 = body["proposals"][ids[1]]["id"]
            code, body = olly.call(f"/api/proposals/{pid2}", {"approve": True})
            self.assertEqual(code, 409); self.assertIn("another compliance officer", body["error"])
            self.assertEqual(omar.call(f"/api/proposals/{pid2}", {"approve": True})[1]["state"], "approved")
            self.assertEqual(len(self.made), 1)                                     # a dismissal files nothing
            # the check shows each finding's decision
            props = ana.call(f"/api/jobs/{jid}")[1]["proposals"]
            self.assertEqual(props[ids[0]]["ticket"]["key"], "P-1"); self.assertEqual(props[ids[1]]["action"], "dismiss")
            # audit: complete, intact, readable by officers and admins only
            code, a = olly.call("/api/audit")
            self.assertEqual(code, 200); self.assertTrue(a["verify"]["ok"])
            acts = [e["action"] for e in a["entries"]]
            for want in ("login", "check.completed", "proposal.created", "proposal.approved", "ticket.created", "decision.blocked"):
                self.assertIn(want, acts)
            code, raw = olly.call("/api/audit/export")
            self.assertEqual(code, 200); self.assertIn(b'"proposal.approved"', raw)

    def test_failed_ticket_leaves_proposal_pending(self):
        def boom(f):
            raise RuntimeError("tracker is down")
        self.rd.jira_create = boom
        with Server() as s:
            ana, olly = Browser(s), Browser(s)
            ana.login("ana"); olly.login("olly")
            jid, j = ana.run()
            fid = next(f["id"] for f in j["result"]["findings"] if f["status"] == "violating")
            pid = ana.call(f"/api/jobs/{jid}/proposals", {"ids": [fid], "action": "ticket"})[1]["proposals"][fid]["id"]
            code, body = olly.call(f"/api/proposals/{pid}", {"approve": True})
            self.assertEqual(code, 409); self.assertIn("tracker is down", body["error"])
            self.assertEqual(self.st.proposal(pid)["state"], "pending")
            self.rd.jira_create = lambda f: "P-9"
            self.assertEqual(olly.call(f"/api/proposals/{pid}", {"approve": True})[1]["ticket"]["key"], "P-9")

    def test_saved_check_survives_restart(self):
        with Server() as s:
            ana = Browser(s); ana.login("ana")
            jid, _ = ana.run()
        webapp.JOBS.clear()                                                         # as after a restart
        with Server() as s:
            ana = Browser(s); ana.login("ana")
            code, j = ana.call(f"/api/jobs/{jid}")
            self.assertEqual(code, 200); self.assertEqual(j["status"], "done")
            self.assertEqual(ana.call("/api/jobs")[1][0]["id"], jid)

    def test_admin_manages_users(self):
        with Server() as s:
            adam = Browser(s); adam.login("adam")
            self.assertEqual(adam.call("/api/analyze", {"sample": "circular_sample.txt"})[0], 403)   # admins do not run checks
            code, u = adam.call("/api/users", {"username": "neha", "role": "officer", "password": "temp password 77"})
            self.assertEqual(code, 201); self.assertTrue(u["must_change"])
            self.assertEqual(adam.call("/api/users", {"username": "neha", "role": "officer", "password": "temp password 77"})[0], 400)
            self.assertEqual(adam.call("/api/users/neha", {"active": False})[1]["active"], False)
            self.assertFalse(any("pw" in x for x in adam.call("/api/users")[1]))     # hashes never leave the server
            self.assertEqual(adam.call("/api/audit")[0], 200)


class DemoModeUnchanged(FreshDB, unittest.TestCase):
    def test_no_accounts_means_demo(self):
        with Server() as s:
            st = json.loads(s.call("/api/status")[1])
            self.assertEqual(st["auth"], "demo")
            self.assertEqual(s.call("/api/bots")[0], 200)
            self.assertEqual(s.post_json("/api/login", {"username": "a", "password": "b"})[0], 404)
            self.assertEqual(s.call("/api/proposals")[0], 401)
            self.assertEqual(s.call("/api/audit")[0], 401)
            self.assertEqual(s.call("/api/jobs")[0], 404)

    def test_bootstrap_admin_from_env(self):
        os.environ.update(REGDRIFT_ADMIN_USER="root", REGDRIFT_ADMIN_PASSWORD="first admin pass 1")
        try:
            with Server() as s:
                self.assertEqual(json.loads(s.call("/api/status")[1])["auth"], "users")
                self.assertTrue(Browser(s).login("root", "first admin pass 1")["user"]["must_change"])
        finally:
            os.environ.pop("REGDRIFT_ADMIN_USER"); os.environ.pop("REGDRIFT_ADMIN_PASSWORD")


class Cli(FreshDB, unittest.TestCase):
    def test_add_user_and_verify(self):
        import contextlib, io
        os.environ["REGDRIFT_NEW_PASSWORD"] = "cli made pass 123"
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(storemod.main(["add-user", "priya", "--role", "analyst"]), 0)
                self.assertEqual(storemod.main(["verify-audit"]), 0)
                self.assertEqual(storemod.main(["users"]), 0)
            self.assertIn("priya", out.getvalue()); self.assertIn("intact", out.getvalue())
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(storemod.main(["add-user", "priya", "--role", "analyst"]), 2)
        finally:
            os.environ.pop("REGDRIFT_NEW_PASSWORD")


class ReviewFixes(FreshDB, unittest.TestCase):
    def test_parallel_wrong_guesses_still_lock(self):
        import threading
        self.st.add_user("t", "ana", "analyst", PW["ana"])
        def guess():
            try:
                self.st.login("ana", "wrong guess 12345")
            except storemod.StoreError:
                pass
        ts = [threading.Thread(target=guess) for _ in range(12)]
        [t.start() for t in ts]; [t.join() for t in ts]
        with self.assertRaises(storemod.StoreError):
            self.st.login("ana", PW["ana"])
        fails = sum(1 for e in self.st.audit_entries(500) if e["action"] == "login.failed")
        self.assertEqual(fails, 13)                                   # every attempt is recorded
        self.assertTrue(self.st.verify_audit()["ok"])

    def test_adding_audit_key_later_keeps_log_valid_and_detects_downgrade(self):
        for i in range(3):
            self.st.audit("x", "plain", str(i))
        os.environ["AUDIT_KEY"] = "z" * 40
        self.st.audit("x", "keyed", "3")
        v = self.st.verify_audit()
        self.assertTrue(v["ok"], v); self.assertEqual(v["unkeyed_entries"], 3)
        os.environ.pop("AUDIT_KEY")
        self.st.audit("x", "plain again", "4")                      # someone restarted without the key
        self.assertFalse(self.st.verify_audit()["ok"])
        os.environ["AUDIT_KEY"] = "z" * 40
        v = self.st.verify_audit()
        self.assertFalse(v["ok"]); self.assertEqual(v["broken_at"], 5)
        # rewriting an early unkeyed entry breaks the keyed entry after it
        raw = sqlite3.connect(self.st.path)
        raw.execute("DROP TRIGGER audit_no_update"); raw.execute("UPDATE audit SET target='changed' WHERE seq=2"); raw.commit()
        self.assertEqual(self.st.verify_audit()["broken_at"], 2)

    def test_crashed_decision_is_recovered(self):
        for u, r in (("ana", "analyst"), ("olly", "officer")):
            self.st.add_user("t", u, r, PW[u])
        p = self.st.propose("ana", "a" * 32, {"id": "0", "status": "violating"}, "ticket", "")
        self.st.start_decision("olly", p["id"])                      # ... and the server dies here
        self.st._conn().execute("UPDATE proposals SET decided_at=? WHERE id=?", (time.time() - 3600, p["id"]))
        self.assertEqual(self.st.proposals("pending")[0]["id"], p["id"])
        self.assertTrue(any(e["action"] == "decision.recovered" for e in self.st.audit_entries()))

    def test_sign_in_stays_on(self):
        self.st.add_user("t", "ana", "analyst", PW["ana"])
        self.st._conn().execute("UPDATE users SET active=0")         # everyone disabled
        webapp._MODE["v"] = None
        self.assertEqual(webapp.auth_mode(), "users")
        os.environ["DATABASE_PATH"] = tempfile.mkdtemp()             # a directory: cannot be opened as a database
        webapp._MODE["v"] = None
        self.assertEqual(webapp.auth_mode(), "users")

    def test_forwarded_for_cannot_be_forged(self):
        class R:
            def __init__(self, xff):
                self.headers = {"x-forwarded-for": xff}
                self.client = type("C", (), {"host": "10.0.0.1"})()
        self.assertEqual(webapp.client_ip(R("6.6.6.6, 203.0.113.7")), "203.0.113.7")
        os.environ["TRUST_PROXY"] = "0"
        try:
            self.assertEqual(webapp.client_ip(R("6.6.6.6")), "10.0.0.1")
        finally:
            os.environ.pop("TRUST_PROXY")

    def test_demo_keeps_nothing(self):
        with Server() as s:
            code, body, _ = s.post_json("/api/analyze", {"sample": "circular_sample.txt"})
            self.assertEqual(s.wait_job(json.loads(body)["job_id"])["status"], "done")
        self.assertEqual(self.st._q("SELECT COUNT(*) FROM jobs")[0][0], 0)
        self.assertEqual(self.st._q("SELECT COUNT(*) FROM audit")[0][0], 0)


class RejectAfterFiling(TeamFlow):
    def test_cannot_reject_a_ticket_that_was_filed(self):
        with Server() as s:
            ana, olly = Browser(s), Browser(s)
            ana.login("ana"); olly.login("olly")
            jid, j = ana.run()
            fid = next(f["id"] for f in j["result"]["findings"] if f["status"] == "violating")
            pid = ana.call(f"/api/jobs/{jid}/proposals", {"ids": [fid], "action": "ticket"})[1]["proposals"][fid]["id"]
            webapp.get_job(jid)["tickets"][fid] = {"state": "created", "key": "P-7"}   # filed, then the server crashed
            code, body = olly.call(f"/api/proposals/{pid}", {"approve": False, "note": "not needed"})
            self.assertEqual(code, 409); self.assertIn("P-7", body["error"])
            self.assertEqual(olly.call(f"/api/proposals/{pid}", {"approve": True})[1]["ticket"]["key"], "P-7")
            self.assertEqual(self.made, [])                                         # recorded, not filed twice


if __name__ == "__main__":
    unittest.main()
