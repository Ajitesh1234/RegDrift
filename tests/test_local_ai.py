import io, json, os, sys, tempfile, threading, unittest
os.environ.setdefault("DATABASE_PATH", os.path.join(tempfile.mkdtemp(prefix="regdrift-test-"), "t.db"))
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AI_VARS = ("GROQ_API_KEY", "GROQ_MODEL", "LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY", "LLM_IS_LOCAL", "REGDRIFT_BOT_DATA",
           "LORA_ADAPTER", "JIRA_URL", "TICKET_BACKEND", "GH_TOKEN", "SN_INSTANCE", "SMTP_HOST")
for k in AI_VARS: os.environ.pop(k, None)
import regdrift

with open(os.path.join(regdrift.HERE, "circular_sample.txt")) as fh:
    SAMPLE = fh.read()
EXTRACTED = [{"clause": "(1)", "summary": "High-risk customers must be re-verified at least every 2 years.",
              "parameter": "kyc_reverification_years_high_risk", "operator": "<=", "required_value": 2, "unit": "years"}]


def answer_for(prompt):
    if "Extract machine-checkable" in prompt:
        return "<think>reading the clauses</think>" + json.dumps(EXTRACTED)
    if "concerns_setting" in prompt:
        return '{"concerns_setting": true}'
    return '{"status": "not_applicable", "confidence": 0.9, "reason": "unrelated"}'


class FakeOllama(BaseHTTPRequestHandler):
    prompts, auth = [], []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeOllama.prompts.append(body["messages"][0]["content"])
        FakeOllama.auth.append(self.headers.get("Authorization"))
        assert self.path == "/v1/chat/completions" and body["model"] == "qwen2.5:7b-instruct"
        out = json.dumps({"choices": [{"message": {"content": answer_for(body["messages"][0]["content"])}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


class Env(unittest.TestCase):
    def setUp(self):
        os.environ["REGDRIFT_RETRIEVER"] = "bow"
        regdrift._groq.clear()
        regdrift._said.clear()

    def tearDown(self):
        for k in AI_VARS: os.environ.pop(k, None)
        regdrift._groq.clear()


class Choosing(Env):
    def test_no_model(self):
        self.assertEqual(regdrift.llm_provider(), "")
        self.assertEqual(regdrift.llm_audit()["provider"], "none")

    def test_local_server_wins_over_groq(self):
        os.environ.update(GROQ_API_KEY="g", LLM_BASE_URL="http://localhost:11434/v1", LLM_MODEL="m")
        self.assertEqual(regdrift.llm_provider(), "local-api")
        self.assertTrue(regdrift.llm_is_local())

    def test_which_hosts_count_as_the_bank_network(self):
        inside = ["http://localhost:11434/v1", "http://127.0.0.1:8000/v1", "http://10.2.3.4/v1", "http://192.168.1.9/v1",
                  "http://ollama:11434/v1", "http://llm.risk.internal/v1", "http://[fd00::1]:8000/v1", "http://[::1]/v1"]
        outside = ["https://api.openai.com/v1", "https://8.8.8.8/v1", "https://llm.example.com/v1",
                   "http://[2001:4860:4860::8888]/v1",   # public IPv6 (no dot, but not internal)
                   "http://134744072/v1", "http://0x8080808/v1",   # 8.8.8.8 written as one number
                   "https://llm.example.com./v1", "https://internal.example.com/v1"]
        for url in inside + outside:
            os.environ.update(LLM_BASE_URL=url, LLM_MODEL="m")
            self.assertEqual(regdrift.llm_is_local(), url in inside, url)

    def test_internal_name_can_be_vouched_for(self):
        os.environ.update(LLM_BASE_URL="https://llm.bank.co.in/v1", LLM_MODEL="m")
        self.assertFalse(regdrift.llm_is_local())
        os.environ["LLM_IS_LOCAL"] = "1"
        self.assertTrue(regdrift.llm_is_local())

    def test_public_status_hides_the_internal_host(self):
        from starlette.testclient import TestClient
        from webapp.app import app
        os.environ.update(LLM_BASE_URL="http://llm-gpu-07.risk.internal/v1", LLM_MODEL="m")
        st = TestClient(app).get("/api/status").json()
        self.assertNotIn("llm-gpu-07", json.dumps(st))

    def test_url_password_never_logged(self):
        os.environ.update(GROQ_API_KEY="", LLM_BASE_URL="https://user:s3cret@gw.example.com/v1", LLM_MODEL="m",
                          REGDRIFT_BOT_DATA="local-only")
        with self.assertLogs("regdrift", "WARNING") as logs:
            regdrift.prompt_params()
        self.assertNotIn("s3cret", " ".join(logs.output))

    def test_groq_is_never_local(self):
        os.environ["GROQ_API_KEY"] = "g"
        self.assertFalse(regdrift.llm_is_local())

    def test_missing_model_name_falls_back(self):
        os.environ["LLM_BASE_URL"] = "http://localhost:1/v1"
        self.assertIsNone(regdrift.llm_json("x"))

    def test_reasoning_text_is_ignored(self):
        self.assertEqual(regdrift._parse_json('<think>[not this]</think> {"a": 1}'), {"a": 1})


class LocalModel(Env):
    def test_pipeline_runs_against_a_local_openai_compatible_server(self):
        FakeOllama.prompts.clear(); FakeOllama.auth.clear()
        srv = HTTPServer(("127.0.0.1", 0), FakeOllama)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        os.environ.update(LLM_BASE_URL=f"http://127.0.0.1:{srv.server_port}/v1", LLM_MODEL="qwen2.5:7b-instruct",
                          REGDRIFT_BOT_DATA="local-only")
        try:
            st = regdrift.run({"circular_text": SAMPLE, "dry_run": True})
            report = regdrift.build_report(st, "sample")
        finally:
            srv.shutdown()
        self.assertEqual(st["extractor"], "llm")
        self.assertTrue(FakeOllama.prompts)
        self.assertTrue(all(a is None for a in FakeOllama.auth))          # no key needed for a local server
        self.assertEqual([(f["bot"], f["status"]) for f in st["findings"]], [("KYC-Refresh-Bot", "violating")])
        self.assertTrue(any("kyc_reverification_years_high_risk" in p for p in FakeOllama.prompts))  # local: shared
        ai = report["llm"]
        self.assertEqual((ai["provider"], ai["model"], ai["host"]), ("local-api", "qwen2.5:7b-instruct", "127.0.0.1"))
        self.assertTrue(ai["on_bank_network"] and ai["bot_data_sent_to_model"])


class OutsideModelLocalOnly(Env):
    def test_no_bot_detail_reaches_an_outside_model(self):
        sent = []

        class Resp(io.BytesIO):
            pass

        def fake_open(req, timeout=None):
            body = json.loads(req.data)
            sent.append((req.full_url, body["messages"][0]["content"]))
            return Resp(json.dumps({"choices": [{"message": {"content": answer_for(body["messages"][0]["content"])}}]}).encode())
        orig = regdrift.urllib.request.urlopen
        regdrift.urllib.request.urlopen = fake_open
        os.environ.update(GROQ_API_KEY="g", GROQ_MODEL="openai/gpt-oss-120b", REGDRIFT_BOT_DATA="local-only")
        try:
            st = regdrift.run({"circular_text": SAMPLE, "dry_run": True})
            report = regdrift.build_report(st, "sample")
        finally:
            regdrift.urllib.request.urlopen = orig
        self.assertTrue(sent and all(u.startswith("https://api.groq.com/") for u, _ in sent))
        secrets = set()
        for b in regdrift.load_bots():
            secrets |= {b["name"], b["description"]} | set(b["parameters"])
        leaks = [s for s in secrets for _, p in sent if s in p]
        self.assertEqual(leaks, [])
        self.assertTrue(all("not shared: bot settings stay inside the bank" in p for _, p in sent))
        self.assertFalse(report["llm"]["bot_data_sent_to_model"])
        self.assertEqual(report["llm"]["bot_data_policy"], "local-only")
        # the rule still reaches the bot through the offline matching, and is still judged by plain arithmetic
        self.assertIn(("KYC-Refresh-Bot", "violating"), [(f["bot"], f["status"]) for f in st["findings"]])

    def test_default_policy_still_shares_with_groq(self):
        os.environ["GROQ_API_KEY"] = "g"
        self.assertNotIn("not shared", str(regdrift.prompt_params()))
        self.assertTrue(regdrift.llm_audit()["bot_data_sent_to_model"])


class WebStatus(Env):
    def test_status_says_where_the_model_runs(self):
        from starlette.testclient import TestClient
        sys.path.insert(0, os.path.join(regdrift.HERE, "webapp"))
        from webapp.app import app
        os.environ.update(LLM_BASE_URL="http://ollama:11434/v1", LLM_MODEL="llama3.1:8b")
        st = TestClient(app).get("/api/status").json()
        self.assertTrue(st["llm"])
        self.assertEqual(st["ai"]["provider"], "local-api")
        self.assertTrue(st["ai"]["on_bank_network"])


if __name__ == "__main__":
    unittest.main()
