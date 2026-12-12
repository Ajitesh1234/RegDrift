"""Where RegDrift files its tickets. One small interface, several trackers:

  jira        Jira Cloud (JIRA_URL, JIRA_EMAIL, JIRA_TOKEN, JIRA_PROJECT) or a bank's own Jira Server / Data Center
              (add JIRA_DEPLOYMENT=server; JIRA_TOKEN is then a personal access token and JIRA_EMAIL is not needed)
  github      GitHub Issues (GH_TOKEN, GH_REPO="owner/repo"; GH_API_URL for GitHub Enterprise Server)
  servicenow  ServiceNow table API (SN_INSTANCE, SN_USER, SN_PASSWORD; SN_TABLE, default "incident")
  email       one e-mail per finding (SMTP_HOST, TICKET_EMAIL_TO, optional SMTP_PORT/SMTP_USER/SMTP_PASSWORD/TICKET_EMAIL_FROM)

TICKET_BACKEND picks one by name ("none" turns ticketing off). Left unset, the first tracker whose settings are all
present is used, in the order above, so an existing Jira setup keeps working with no change.

Every tracker does the same two things: list the RegDrift tickets it already holds (so re-runs never duplicate) and
create one. Duplicates are recognised from the ticket title, "[RegDrift] <bot> <status> - <clause> (<circular>)",
which is why every tracker uses that exact title.
"""
import base64, hashlib, json, logging, os, smtplib, ssl, tempfile, threading, urllib.parse, urllib.request
from email.message import EmailMessage

ORDER = ("jira", "github", "servicenow", "email")
log = logging.getLogger("regdrift")


def _rd():
    import regdrift  # imported late: regdrift imports this module
    return regdrift


def _http(url, headers, body=None, method=None):
    rd = _rd()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {"Accept": "application/json", "Content-Type": "application/json",
                                             "User-Agent": f"regdrift/{rd.__version__}", **headers}, method=method)
    raw = rd._retry(lambda: urllib.request.urlopen(req, timeout=30)).read()
    return json.loads(raw) if raw else {}


def ticket_text(f) -> str:
    """Plain-text ticket body, the same for every tracker."""
    text = (f"{f['clause']}: {f['rule']}\n\nStatus: {f['status']} (confidence {f['confidence']})\n"
            f"Reason: {f['reason']}\nBot: {f['bot']} [{f['platform']}]\nCircular: {f.get('ref') or 'n/a'}")
    if f.get("review"):
        text += "\nNeeds review: " + " ".join(f["review"])
    if f.get("timing") == "upcoming" and f.get("effective_from"):
        text += f"\nTiming: not in force yet; takes effect {f['effective_from']}. Update the bot before then."
    return text


def _keys(titles):
    rd = _rd()
    return {k for t in titles if (k := rd.key_from_summary(t or ""))}


# ---------------------------------------------------------------------------------------------------- Jira
class Jira:
    """Delegates to the Jira functions in regdrift.py, looked up at call time (tests replace them)."""
    name, label = "jira", "Jira"

    def ready(self):
        return _rd().jira_ready()

    def existing(self):
        return _rd().jira_existing()

    def create(self, f):
        return _rd().jira_create(f)

    def url(self, key):
        base = (os.getenv("JIRA_URL") or "").rstrip("/")
        return f"{base}/browse/{urllib.parse.quote(str(key))}" if base and key else ""


# ---------------------------------------------------------------------------------------------------- GitHub Issues
class GitHub:
    name, label = "github", "GitHub Issues"

    @staticmethod
    def _repo():
        return os.getenv("GH_REPO") or ""

    @staticmethod
    def _api():
        return (os.getenv("GH_API_URL") or "https://api.github.com").rstrip("/")

    def _call(self, path, body=None):
        return _http(self._api() + path, {"Authorization": f"Bearer {os.getenv('GH_TOKEN')}",
                                          "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}, body)

    def ready(self):
        return bool(os.getenv("GH_TOKEN") and "/" in self._repo())

    def existing(self):
        # all issues, open and closed, filtered by title: labels can be dropped when the token may not set them
        titles, page = [], 0
        while True:  # to the last page: stopping early would file old issues again
            page += 1
            r = self._call(f"/repos/{self._repo()}/issues?state=all&per_page=100&page={page}")
            titles += [i.get("title", "") for i in r if "pull_request" not in i]
            if len(r) < 100:
                return _keys(titles)
            if page >= 2000:
                raise RuntimeError("more than 200,000 issues; use a dedicated repository for RegDrift tickets")

    def create(self, f):
        rd = _rd()
        sev = rd.SEVERITY.get(f["status"], "").lower()
        r = self._call(f"/repos/{self._repo()}/issues", {
            "title": rd.ticket_summary(f), "body": "```\n" + ticket_text(f) + "\n```",
            "labels": ["regdrift"] + ([f"severity:{sev}"] if sev else [])})
        return f"#{r['number']}"

    def url(self, key):
        n = str(key).lstrip("#")
        web = "https://github.com" if self._api() == "https://api.github.com" else self._api().rsplit("/api", 1)[0]
        return f"{web}/{self._repo()}/issues/{n}" if n.isdigit() else ""


# ---------------------------------------------------------------------------------------------------- ServiceNow
class ServiceNow:
    name, label = "servicenow", "ServiceNow"
    URGENCY = {"violating": "1", "at_risk": "2", "optional_gap": "3"}

    @staticmethod
    def _base():
        inst = (os.getenv("SN_INSTANCE") or "").rstrip("/")
        return inst if inst.startswith("http") else (f"https://{inst}.service-now.com" if inst else "")

    @staticmethod
    def _table():
        return os.getenv("SN_TABLE") or "incident"

    def _call(self, path, body=None):
        auth = base64.b64encode(f"{os.getenv('SN_USER')}:{os.getenv('SN_PASSWORD')}".encode()).decode()
        return _http(self._base() + path, {"Authorization": "Basic " + auth}, body)

    def ready(self):
        return all(os.getenv(k) for k in ("SN_INSTANCE", "SN_USER", "SN_PASSWORD"))

    def existing(self):
        titles, offset = [], 0
        q = urllib.parse.quote("short_descriptionSTARTSWITH[RegDrift]")
        while True:  # to the last page: stopping early would file old tickets again
            r = self._call(f"/api/now/table/{self._table()}?sysparm_query={q}&sysparm_fields=short_description"
                           f"&sysparm_limit=100&sysparm_offset={offset}").get("result", [])
            titles += [i.get("short_description", "") for i in r]
            if len(r) < 100:
                return _keys(titles)
            offset += 100

    def create(self, f):
        u = self.URGENCY.get(f["status"], "3")
        r = self._call(f"/api/now/table/{self._table()}", {
            "short_description": _rd().ticket_summary(f), "description": ticket_text(f),
            "urgency": u, "impact": u, "category": "inquiry"}).get("result", {})
        return r.get("number") or r.get("sys_id", "")

    def url(self, key):
        q = urllib.parse.quote(f"number={key}")
        return f"{self._base()}/{self._table()}_list.do?sysparm_query={q}" if self._base() and key else ""


# ---------------------------------------------------------------------------------------------------- e-mail
class Email:
    """E-mail has no inbox we can search, so what was sent is remembered in a small ledger file (TICKET_LEDGER). The
    ledger must survive between runs (a mounted volume, or a cache in CI), or every finding is mailed again."""
    name, label = "email", "e-mail"
    _lock = threading.Lock()

    @staticmethod
    def _ledger():
        return os.getenv("TICKET_LEDGER") or os.path.join(_rd().HERE, "reports", "sent_tickets.json")

    def _read(self):
        try:
            with open(self._ledger(), encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:  # never treat a damaged ledger as empty: that would mail everything again
            raise RuntimeError(f"ticket ledger {self._ledger()} cannot be read ({e}); repair or move it") from e
        if not isinstance(data, dict):
            raise RuntimeError(f"ticket ledger {self._ledger()} is not a JSON object; repair or move it")
        return data

    def _write(self, data):
        path = self._ledger()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".ledger-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=1)
            os.replace(tmp, path)  # all or nothing: a crash never leaves half a ledger
        except BaseException:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise

    def ready(self):
        return bool(os.getenv("SMTP_HOST") and os.getenv("TICKET_EMAIL_TO"))

    def existing(self):
        return _keys(self._read().values())

    def send(self, msg):  # replaced in tests
        port = int(os.getenv("SMTP_PORT") or 587)
        ctx = ssl.create_default_context()
        server = (smtplib.SMTP_SSL(os.getenv("SMTP_HOST"), port, timeout=30, context=ctx) if port == 465
                  else smtplib.SMTP(os.getenv("SMTP_HOST"), port, timeout=30))
        with server as s:
            tls = port == 465
            if port != 465 and os.getenv("SMTP_STARTTLS", "1") != "0":
                s.starttls(context=ctx)
                tls = True
            if os.getenv("SMTP_USER"):
                if not tls and os.getenv("SMTP_ALLOW_PLAINTEXT") != "1":
                    raise RuntimeError("refusing to send the SMTP password without TLS (set SMTP_ALLOW_PLAINTEXT=1 to allow)")
                s.login(os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD") or "")
            s.send_message(msg)

    def create(self, f):
        title = _rd().ticket_summary(f)
        with self._lock:  # the web app can file from two requests at once
            sent = self._read()
            base = "MAIL-" + hashlib.sha256(title.encode()).hexdigest()[:8].upper()
            key, n = base, 1
            while key in sent:  # two rules with the same title (no setting to tell them apart) get two entries
                n += 1
                key = f"{base}-{n}"
            msg = EmailMessage()
            msg["Subject"] = title
            msg["From"] = os.getenv("TICKET_EMAIL_FROM") or os.getenv("SMTP_USER") or "regdrift@localhost"
            msg["To"] = os.getenv("TICKET_EMAIL_TO")
            msg.set_content(ticket_text(f) + f"\n\nReference: {key}")
            self.send(msg)
            sent[key] = title
            self._write(sent)
        return key

    def url(self, key):
        return ""


BACKENDS = {"jira": Jira(), "github": GitHub(), "servicenow": ServiceNow(), "email": Email()}


def active():
    """The tracker to use, or None when ticketing is off or not configured."""
    choice = (os.getenv("TICKET_BACKEND") or "").strip().lower()
    if choice in ("none", "off"):
        return None
    if choice:
        b = BACKENDS.get(choice)
        return b if b and b.ready() else None
    return next((BACKENDS[n] for n in ORDER if BACKENDS[n].ready()), None)


def describe():
    """For the report and the web page: which tracker is chosen and, when one was named, whether it is configured."""
    choice = (os.getenv("TICKET_BACKEND") or "").strip().lower()
    b = active()
    return {"backend": b.name if b else None, "label": b.label if b else "",
            "misconfigured": bool(choice and choice not in ("none", "off") and b is None)}
