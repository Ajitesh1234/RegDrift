"""RegDrift team store: one SQLite file holding user accounts, sign-in sessions, saved checks,
maker-checker proposals and an append-only, hash-chained audit log.

Admin commands (run from the project folder):
    python -m webapp.store add-user priya --role analyst
    python -m webapp.store users
    python -m webapp.store disable priya | enable priya | reset-password priya
    python -m webapp.store verify-audit
    python -m webapp.store export-audit > audit.jsonl

The file is DATABASE_PATH (default data/regdrift.db). Set AUDIT_KEY to a long random secret so the audit
chain is keyed (HMAC-SHA256): then someone who can edit the database file still cannot rewrite history
without the key, because every later hash would stop matching.
"""
import argparse, getpass, hashlib, hmac, json, os, re, secrets, sqlite3, sys, threading, time
from contextlib import contextmanager
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROLES = ("analyst", "officer", "admin")
ROLE_TEXT = {"analyst": "Analyst", "officer": "Compliance officer", "admin": "Administrator"}
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,39}$")
MIN_PASSWORD, MAX_PASSWORD = 12, 256
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
MAX_FAILS, LOCK_SECS = 5, 15 * 60
GENESIS = "0" * 64
OPEN_STATES = ("pending", "processing", "approved")
SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS users(
    username TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('analyst','officer','admin')),
    pw TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, must_change INTEGER NOT NULL DEFAULT 1,
    failed INTEGER NOT NULL DEFAULT 0, locked_until REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, created_by TEXT NOT NULL, last_login REAL);
CREATE TABLE IF NOT EXISTS sessions(
    token_hash TEXT PRIMARY KEY, username TEXT NOT NULL REFERENCES users(username),
    created REAL NOT NULL, last_seen REAL NOT NULL, ip TEXT);
CREATE TABLE IF NOT EXISTS jobs(
    id TEXT PRIMARY KEY, created_at REAL NOT NULL, created_by TEXT NOT NULL, status TEXT NOT NULL,
    source TEXT, circular_ref TEXT, sha256 TEXT, error TEXT,
    result TEXT, findings TEXT, tickets TEXT NOT NULL DEFAULT '{}', loose TEXT NOT NULL DEFAULT '[]');
CREATE TABLE IF NOT EXISTS proposals(
    id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, finding_id TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('ticket','dismiss')), reason TEXT NOT NULL DEFAULT '',
    finding TEXT NOT NULL, proposed_by TEXT NOT NULL, proposed_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','processing','approved','rejected')),
    decided_by TEXT, decided_at REAL, note TEXT, ticket TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS proposals_one_open ON proposals(job_id, finding_id)
    WHERE state IN ('pending','processing','approved');
CREATE INDEX IF NOT EXISTS proposals_state ON proposals(state, proposed_at);
CREATE TABLE IF NOT EXISTS feed_items(
    item_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', link TEXT NOT NULL DEFAULT '', published TEXT NOT NULL DEFAULT '',
    seen_at REAL NOT NULL, outcome TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 1, job_id TEXT, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS audit(
    seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '{}', kid TEXT NOT NULL DEFAULT '',
    prev TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
    BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
    BEGIN SELECT RAISE(ABORT, 'the audit log is append-only'); END;
"""


def db_path():
    return os.getenv("DATABASE_PATH") or os.path.join(ROOT, "data", "regdrift.db")


def now():
    return time.time()


def iso(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else now(), timezone.utc).isoformat(timespec="microseconds")


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


# ---------------------------------------------------------------- passwords
def hash_password(password):
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=64 * 1024 * 1024, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def check_password(password, stored):
    try:
        alg, n, r, p, salt, want = stored.split("$")
        if alg != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p),
                            maxmem=64 * 1024 * 1024, dklen=len(want) // 2)
        return hmac.compare_digest(dk.hex(), want)
    except (ValueError, TypeError):
        return False


_DUMMY = []


def _dummy_hash():  # spend the same time on unknown usernames so they cannot be told apart by timing
    if not _DUMMY:
        _DUMMY.append(hash_password(secrets.token_hex(16)))
    return _DUMMY[0]


def password_problem(password, username=""):
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    if len(password) > MAX_PASSWORD:
        return f"Use at most {MAX_PASSWORD} characters."
    if username and username.lower() in password.lower():
        return "The password must not contain the username."
    if len(set(password)) < 5:
        return "That password is too easy to guess."
    return None


def username_problem(username):
    if not isinstance(username, str) or not USERNAME_RE.match(username):
        return "Usernames are 2 to 40 lower-case letters, digits, dots, dashes or underscores."
    return None


class StoreError(Exception):
    """A request that breaks a rule (shown to the user as is)."""


# ---------------------------------------------------------------- the store
class Store:
    def __init__(self, path=None):
        self.path = path or db_path()
        d = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(d, exist_ok=True)
        self._local = threading.local()
        c = self._conn()
        c.executescript(SCHEMA)
        c.execute("INSERT OR IGNORE INTO meta(k, v) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))

    # -- connections: one per thread, autocommit, explicit transactions
    def _conn(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=15, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA busy_timeout=15000")
            try:
                c.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            self._local.conn = c
        return c

    def close_thread(self):
        """Close this thread's connection (for short-lived worker threads)."""
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    @contextmanager
    def _tx(self):
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except StoreError:  # a refused request: keep what was written so far (the audit entry saying it was refused)
            c.execute("COMMIT")
            raise
        except BaseException:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def _q(self, sql, args=()):
        return self._conn().execute(sql, args).fetchall()

    # -- audit log
    @staticmethod
    def _key():
        k = os.getenv("AUDIT_KEY", "")
        return k.encode() if k else None

    @classmethod
    def _kid(cls):
        """Short public fingerprint of the current AUDIT_KEY ('' when unkeyed). Stored on every entry."""
        key = cls._key()
        return hmac.new(key, b"regdrift-audit-key-id", hashlib.sha256).hexdigest()[:16] if key else ""

    @classmethod
    def _chain(cls, prev, seq, ts, actor, action, target, detail, kid):
        msg = (prev + "\n" + _canon([seq, ts, actor, action, target, detail, kid])).encode()
        if kid:
            return hmac.new(cls._key(), msg, hashlib.sha256).hexdigest()
        return hashlib.sha256(msg).hexdigest()

    def _audit(self, c, actor, action, target="", /, **detail):
        row = c.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        seq, prev = (row["seq"] + 1, row["hash"]) if row else (1, GENESIS)
        ts, d, kid = iso(), _canon(detail), self._kid()
        h = self._chain(prev, seq, ts, actor, action, str(target), d, kid)
        c.execute("INSERT INTO audit(seq, ts, actor, action, target, detail, kid, prev, hash) VALUES (?,?,?,?,?,?,?,?,?)",
                  (seq, ts, actor, action, str(target), d, kid, prev, h))
        return seq

    def audit(self, actor, action, target="", /, **detail):
        with self._tx() as c:
            return self._audit(c, actor, action, target, **detail)

    def verify_audit(self):
        """Recompute every link. Returns ok, number of entries, the head hash and where the chain first breaks."""
        # Entries written before AUDIT_KEY was set are plain SHA-256 and still chain into the keyed ones, so changing them
        # breaks the first keyed entry. A keyed entry followed by an unkeyed one, or an unkeyed newest entry while a key is
        # set, means someone rewrote the end of the log without the key.
        kid_now = self._kid()
        prev, n, unkeyed, seen_keyed = GENESIS, 0, 0, False
        out = {"ok": True, "entries": 0, "head": GENESIS, "keyed": bool(kid_now), "unkeyed_entries": 0, "broken_at": None, "problem": ""}
        expect, last_kid = 1, None
        for r in self._conn().execute("SELECT * FROM audit ORDER BY seq"):
            if r["seq"] != expect:
                out.update(ok=False, broken_at=expect, problem=f"Entry {expect} is missing.")
                return out
            kid = r["kid"]
            if kid and kid != kid_now:
                out.update(ok=False, broken_at=r["seq"], problem=f"Entry {r['seq']} was written with a different AUDIT_KEY than the one set now.")
                return out
            if not kid and seen_keyed:
                out.update(ok=False, broken_at=r["seq"], problem=f"Entry {r['seq']} is not keyed although earlier entries are: the log was rewritten.")
                return out
            if r["prev"] != prev or self._chain(prev, r["seq"], r["ts"], r["actor"], r["action"], r["target"], r["detail"], kid) != r["hash"]:
                out.update(ok=False, broken_at=r["seq"], problem=f"Entry {r['seq']} was changed after it was written.")
                return out
            seen_keyed = seen_keyed or bool(kid)
            unkeyed += 0 if kid else 1
            prev, n, expect, last_kid = r["hash"], n + 1, expect + 1, kid
        if kid_now and n and not last_kid:
            out.update(ok=False, broken_at=n, problem="AUDIT_KEY is set but the newest entries are not keyed. Write one entry with the key "
                       "(for example sign in) and check again; if it still fails, the log was rewritten.")
            return out
        out.update(entries=n, head=prev, unkeyed_entries=unkeyed)
        return out

    def audit_entries(self, limit=200, before=None):
        sql, args = "SELECT * FROM audit", []
        if before:
            sql, args = sql + " WHERE seq < ?", [int(before)]
        rows = self._q(sql + " ORDER BY seq DESC LIMIT ?", (*args, max(1, min(int(limit), 1000))))
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]

    def export_audit(self):
        for r in self._conn().execute("SELECT * FROM audit ORDER BY seq"):
            yield _canon({**dict(r), "detail": json.loads(r["detail"])})

    # -- users
    def has_users(self):
        """True once this database has ever had an account (a flag that stays set), so disabling everyone or a
        half-finished set-up never turns sign-in off again."""
        return bool(self._q("SELECT 1 FROM meta WHERE k='team_mode' AND v='1'")) or bool(self._q("SELECT 1 FROM users LIMIT 1"))

    def user(self, username):
        r = self._q("SELECT * FROM users WHERE username=?", (str(username or "").lower(),))
        return dict(r[0]) if r else None

    @staticmethod
    def public_user(u):
        return {"username": u["username"], "role": u["role"], "role_text": ROLE_TEXT[u["role"]],
                "active": bool(u["active"]), "must_change": bool(u["must_change"]),
                "locked": u["locked_until"] > now(), "last_login": iso(u["last_login"]) if u.get("last_login") else None,
                "created_at": iso(u["created_at"]), "created_by": u["created_by"]}

    def list_users(self):
        return [self.public_user(dict(r)) for r in self._q("SELECT * FROM users ORDER BY username")]

    def add_user(self, actor, username, role, password, must_change=True):
        username = str(username or "").strip().lower()
        problem = username_problem(username) or (None if role in ROLES else "Pick a role: analyst, officer or admin.") \
            or password_problem(password, username)
        if problem:
            raise StoreError(problem)
        pw = hash_password(password)
        with self._tx() as c:
            if c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                raise StoreError("That username is taken.")
            c.execute("INSERT INTO users(username, role, pw, must_change, created_at, created_by) VALUES (?,?,?,?,?,?)",
                      (username, role, pw, int(bool(must_change)), now(), actor))
            c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('team_mode', '1')")
            self._audit(c, actor, "user.created", username, role=role)
        return self.public_user(self.user(username))

    def set_active(self, actor, username, active):
        u = self.user(username)
        if not u:
            raise StoreError("No such user.")
        if not active and u["username"] == actor:
            raise StoreError("You cannot disable your own account.")
        with self._tx() as c:
            if not active and u["role"] == "admin" and c.execute(
                    "SELECT COUNT(*) FROM users WHERE role='admin' AND active=1 AND username<>?", (u["username"],)).fetchone()[0] == 0:
                raise StoreError("Keep at least one active administrator.")
            c.execute("UPDATE users SET active=?, failed=0, locked_until=0 WHERE username=?", (int(bool(active)), u["username"]))
            if not active:
                c.execute("DELETE FROM sessions WHERE username=?", (u["username"],))
            self._audit(c, actor, "user.enabled" if active else "user.disabled", u["username"])

    def reset_password(self, actor, username, password):
        u = self.user(username)
        if not u:
            raise StoreError("No such user.")
        problem = password_problem(password, u["username"])
        if problem:
            raise StoreError(problem)
        pw = hash_password(password)
        with self._tx() as c:
            c.execute("UPDATE users SET pw=?, must_change=1, failed=0, locked_until=0 WHERE username=?", (pw, u["username"]))
            c.execute("DELETE FROM sessions WHERE username=?", (u["username"],))
            self._audit(c, actor, "user.password_reset", u["username"])

    def change_password(self, username, old, new, keep_token_hash=None):
        u = self.user(username)
        if not u or not check_password(old or "", u["pw"]):
            raise StoreError("The current password is not right.")
        problem = password_problem(new, u["username"])
        if problem:
            raise StoreError(problem)
        if hmac.compare_digest(old.encode(), new.encode()):
            raise StoreError("Pick a password you have not used here.")
        pw = hash_password(new)
        with self._tx() as c:
            c.execute("UPDATE users SET pw=?, must_change=0 WHERE username=?", (pw, u["username"]))
            c.execute("DELETE FROM sessions WHERE username=? AND token_hash<>?", (u["username"], keep_token_hash or ""))
            self._audit(c, u["username"], "user.password_changed", u["username"])

    # -- sessions
    @staticmethod
    def _idle():
        return int(os.getenv("SESSION_IDLE_MINUTES", "30")) * 60

    @staticmethod
    def _max_age():
        return int(os.getenv("SESSION_HOURS", "8")) * 3600

    @staticmethod
    def token_hash(token):
        return hashlib.sha256(str(token).encode()).hexdigest()

    def login(self, username, password, ip=""):
        """Returns (token, user) or raises StoreError with one message for every kind of failure."""
        username = str(username or "").strip().lower()[:40]
        bad = StoreError("That username and password do not match, or the account is locked.")
        u = self.user(username) if username else None
        ok = check_password(str(password or ""), u["pw"] if u else _dummy_hash())
        t = now()
        with self._tx() as c:
            if u:  # read again under the write lock: parallel guesses must all see the same counter and lock
                fresh = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
                ok = ok and fresh is not None and fresh["pw"] == u["pw"]
                u = dict(fresh) if fresh else None
            if not u:
                self._audit(c, "anonymous", "login.failed", username, reason="unknown user", ip=ip)
                raise bad
            if not u["active"]:
                self._audit(c, username, "login.failed", username, reason="account disabled", ip=ip)
                raise bad
            if u["locked_until"] > t:
                self._audit(c, username, "login.failed", username, reason="account locked", ip=ip)
                raise bad
            if not ok:
                c.execute("UPDATE users SET failed=failed+1 WHERE username=?", (username,))
                fails = c.execute("SELECT failed FROM users WHERE username=?", (username,)).fetchone()[0]
                lock = t + LOCK_SECS if fails >= MAX_FAILS else 0
                if lock:
                    c.execute("UPDATE users SET failed=0, locked_until=? WHERE username=?", (lock, username))
                self._audit(c, username, "login.failed", username, reason="wrong password", ip=ip,
                            **({"locked_minutes": LOCK_SECS // 60} if lock else {}))
                raise bad
            token = secrets.token_urlsafe(32)
            c.execute("UPDATE users SET failed=0, locked_until=0, last_login=? WHERE username=?", (t, username))
            c.execute("DELETE FROM sessions WHERE last_seen < ? OR created < ?", (t - self._idle(), t - self._max_age()))
            c.execute("INSERT INTO sessions(token_hash, username, created, last_seen, ip) VALUES (?,?,?,?,?)",
                      (self.token_hash(token), username, t, t, ip))
            self._audit(c, username, "login", username, ip=ip)
        return token, self.public_user(self.user(username))

    def session_user(self, token):
        if not token:
            return None
        th, t = self.token_hash(token), now()
        r = self._q("SELECT s.created, s.last_seen, u.* FROM sessions s JOIN users u ON u.username=s.username WHERE s.token_hash=?", (th,))
        if not r:
            return None
        r = dict(r[0])
        if not r["active"] or t - r["last_seen"] > self._idle() or t - r["created"] > self._max_age():
            self._conn().execute("DELETE FROM sessions WHERE token_hash=?", (th,))
            return None
        if t - r["last_seen"] > 30:  # fewer writes: refresh at most every 30 seconds
            self._conn().execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (t, th))
        return {**self.public_user(r), "token_hash": th}

    def logout(self, token, actor):
        with self._tx() as c:
            n = c.execute("DELETE FROM sessions WHERE token_hash=?", (self.token_hash(token),)).rowcount
            if n:
                self._audit(c, actor, "logout", actor)

    # -- saved checks
    def save_job(self, job, actor):
        res = job.get("result") or {}
        with self._tx() as c:
            c.execute("""INSERT INTO jobs(id, created_at, created_by, status, source, circular_ref, sha256, error, result, findings, tickets, loose)
                         VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                         ON CONFLICT(id) DO UPDATE SET status=excluded.status, error=excluded.error, result=excluded.result,
                         findings=excluded.findings, tickets=excluded.tickets, loose=excluded.loose""",
                      (job["id"], job.get("created", now()), actor, job["status"], res.get("source") or job.get("source", ""),
                       res.get("circular_ref", ""), res.get("sha256", ""), job.get("error"),
                       _canon(res) if res else None, _canon(job.get("findings") or []),
                       _canon(job.get("tickets") or {}), _canon(job.get("loose_claims") or [])))
            if job["status"] == "done":
                counts = {}
                for f in res.get("findings", []):
                    counts[f["status"]] = counts.get(f["status"], 0) + 1
                self._audit(c, actor, "check.completed", job["id"], source=res.get("source", ""), circular_ref=res.get("circular_ref", ""),
                            circular_sha256=res.get("sha256", ""), model=res.get("model", ""), extractor=res.get("extractor", ""),
                            rules=len(res.get("obligations", [])), findings=counts)
            else:
                self._audit(c, actor, "check.failed", job["id"], source=job.get("source", ""), error=(job.get("error") or "")[:200])

    def save_tickets(self, job):
        self._conn().execute("UPDATE jobs SET tickets=?, loose=? WHERE id=?",
                             (_canon(job.get("tickets") or {}), _canon(job.get("loose_claims") or []), job["id"]))

    def load_job(self, jid):
        r = self._q("SELECT * FROM jobs WHERE id=?", (str(jid),))
        if not r:
            return None
        r = r[0]
        return {"id": r["id"], "status": r["status"], "stage": "reason", "created": r["created_at"], "created_by": r["created_by"],
                "error": r["error"], "result": json.loads(r["result"]) if r["result"] else None,
                "findings": json.loads(r["findings"] or "[]"), "tickets": json.loads(r["tickets"]),
                "loose_claims": json.loads(r["loose"]), "progress": None}

    def list_jobs(self, limit=50):
        rows = self._q("SELECT id, created_at, created_by, status, source, circular_ref, result FROM jobs ORDER BY created_at DESC LIMIT ?",
                       (max(1, min(int(limit), 500)),))
        out = []
        for r in rows:
            res = json.loads(r["result"]) if r["result"] else {}
            open_ = sum(1 for f in res.get("findings", []) if f["status"] != "compliant")
            out.append({"id": r["id"], "created_at": iso(r["created_at"]), "created_by": r["created_by"], "status": r["status"],
                        "source": r["source"], "circular_ref": r["circular_ref"], "open_findings": open_})
        return out

    # -- scheduled RBI feed
    def feed_item(self, item_id):
        r = self._q("SELECT * FROM feed_items WHERE item_id=?", (item_id,))
        return dict(r[0]) if r else None

    def feed_count(self):
        return self._q("SELECT COUNT(*) FROM feed_items")[0][0]

    def feed_mark(self, item, outcome, job_id=None, detail=""):
        with self._tx() as c:
            c.execute("""INSERT INTO feed_items(item_id, title, link, published, seen_at, outcome, job_id, detail)
                         VALUES (?,?,?,?,?,?,?,?)
                         ON CONFLICT(item_id) DO UPDATE SET outcome=excluded.outcome, job_id=excluded.job_id, detail=excluded.detail,
                         seen_at=excluded.seen_at, attempts=feed_items.attempts+1""",
                      (item["id"], item["title"][:300], item["link"][:500], item["published"], now(), outcome, job_id, str(detail)[:500]))

    def recent_feed(self, limit=50):
        return [dict(r) for r in self._q("SELECT * FROM feed_items ORDER BY seen_at DESC LIMIT ?", (max(1, min(int(limit), 500)),))]

    # -- maker-checker proposals
    @staticmethod
    def _proposal(r):
        d = dict(r)
        d["finding"] = json.loads(d["finding"])
        d["ticket"] = json.loads(d["ticket"]) if d["ticket"] else None
        d["proposed_at"] = iso(d["proposed_at"])
        d["decided_at"] = iso(d["decided_at"]) if d["decided_at"] else None
        return d

    def propose(self, actor, job_id, finding, action, reason):
        if action not in ("ticket", "dismiss"):
            raise StoreError("Propose either a ticket or a dismissal.")
        reason = str(reason or "").strip()[:2000]
        if action == "dismiss" and len(reason) < 10:
            raise StoreError("Say why this finding can be dismissed (at least 10 characters).")
        with self._tx() as c:
            try:
                cur = c.execute("""INSERT INTO proposals(job_id, finding_id, action, reason, finding, proposed_by, proposed_at)
                                   VALUES (?,?,?,?,?,?,?)""", (job_id, finding["id"], action, reason, _canon(finding), actor, now()))
            except sqlite3.IntegrityError:
                raise StoreError("This finding already has an open or approved proposal.") from None
            pid = cur.lastrowid
            self._audit(c, actor, "proposal.created", f"proposal {pid}", job_id=job_id, finding_id=finding["id"], action=action, reason=reason,
                        bot=finding.get("bot"), clause=finding.get("clause"), status=finding.get("status"))
        return self.proposal(pid)

    def proposal(self, pid):
        r = self._q("SELECT * FROM proposals WHERE id=?", (int(pid),))
        return self._proposal(r[0]) if r else None

    def proposals(self, state=None, job_id=None, limit=200):
        if self._q("SELECT 1 FROM proposals WHERE state='processing' AND decided_at < ? LIMIT 1", (now() - self.LEASE_SECS,)):
            with self._tx() as c:
                self._recover(c)
        sql, args = "SELECT * FROM proposals WHERE 1=1", []
        if state:
            sql += " AND state=?"; args.append(state)
        if job_id:
            sql += " AND job_id=?"; args.append(job_id)
        rows = self._q(sql + " ORDER BY id DESC LIMIT ?", (*args, max(1, min(int(limit), 1000))))
        return [self._proposal(r) for r in rows]

    LEASE_SECS = 300

    def _recover(self, c):
        """A decision left half-done by a crash goes back to waiting after LEASE_SECS, with an audit entry."""
        for r in c.execute("SELECT id, decided_by FROM proposals WHERE state='processing' AND decided_at < ?",
                           (now() - self.LEASE_SECS,)).fetchall():
            c.execute("UPDATE proposals SET state='pending', decided_by=NULL, decided_at=NULL WHERE id=?", (r["id"],))
            self._audit(c, "system", "decision.recovered", f"proposal {r['id']}", checker=r["decided_by"])

    def start_decision(self, actor, pid):
        """Lock a pending proposal for one checker. Raises if it is gone, already handled, or the checker made it."""
        with self._tx() as c:
            self._recover(c)
            r = c.execute("SELECT * FROM proposals WHERE id=?", (int(pid),)).fetchone()
            if not r:
                raise StoreError("That proposal does not exist.")
            if r["proposed_by"] == actor:
                self._audit(c, actor, "decision.blocked", f"proposal {pid}", reason="maker cannot check own proposal")
                raise StoreError("You made this proposal, so another compliance officer has to decide it.")
            if r["state"] != "pending":
                raise StoreError("Someone has already decided this proposal.")
            c.execute("UPDATE proposals SET state='processing', decided_by=?, decided_at=? WHERE id=?", (actor, now(), int(pid)))
        return self.proposal(pid)

    def finish_decision(self, actor, pid, approve, note="", ticket=None):
        with self._tx() as c:
            state = "approved" if approve else "rejected"
            n = c.execute("""UPDATE proposals SET state=?, decided_by=?, decided_at=?, note=?, ticket=?
                             WHERE id=? AND state='processing' AND decided_by=?""",
                          (state, actor, now(), str(note or "")[:2000], _canon(ticket) if ticket else None, int(pid), actor)).rowcount
            if not n:
                raise StoreError("Someone has already decided this proposal.")
            p = c.execute("SELECT job_id, finding_id, action, proposed_by FROM proposals WHERE id=?", (int(pid),)).fetchone()
            self._audit(c, actor, "proposal.approved" if approve else "proposal.rejected", f"proposal {pid}", job_id=p["job_id"],
                        finding_id=p["finding_id"], action=p["action"], maker=p["proposed_by"], note=str(note or "")[:2000],
                        **({"ticket": ticket} if ticket else {}))
        return self.proposal(pid)

    def abandon_decision(self, actor, pid, error):
        with self._tx() as c:
            c.execute("UPDATE proposals SET state='pending', decided_by=NULL, decided_at=NULL WHERE id=? AND state='processing' AND decided_by=?", (int(pid), actor))
            self._audit(c, actor, "decision.abandoned", f"proposal {pid}", error=str(error)[:300])


_STORES = {}
_STORES_LOCK = threading.Lock()


def get_store():
    path = os.path.abspath(db_path())
    with _STORES_LOCK:
        if path not in _STORES:
            _STORES[path] = Store(path)
        return _STORES[path]


# ---------------------------------------------------------------- admin command line
def _ask_password(username):
    env = os.getenv("REGDRIFT_NEW_PASSWORD")
    if env:
        return env
    while True:
        a = getpass.getpass(f"Temporary password for {username}: ")
        if getpass.getpass("Again: ") == a:
            return a
        print("They do not match. Try again.", file=sys.stderr)


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m webapp.store", description="RegDrift users and audit log")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add-user", help="create an account (the person must change the password at first sign-in)")
    a.add_argument("username"); a.add_argument("--role", required=True, choices=ROLES)
    sub.add_parser("users", help="list accounts")
    for name in ("disable", "enable", "reset-password"):
        sub.add_parser(name).add_argument("username")
    sub.add_parser("verify-audit", help="check that no audit entry was changed or removed")
    sub.add_parser("export-audit", help="print the whole audit log as JSON lines")
    args = p.parse_args(argv)
    s, actor = get_store(), "cli:" + (os.getenv("USER") or os.getenv("USERNAME") or "admin")
    try:
        if args.cmd == "add-user":
            u = s.add_user(actor, args.username, args.role, _ask_password(args.username))
            print(f"Created {u['username']} ({u['role_text']}). They must change the password when they first sign in.")
        elif args.cmd == "users":
            for u in s.list_users():
                print(f"{u['username']:<24}{u['role_text']:<22}{'active' if u['active'] else 'disabled'}{'  locked' if u['locked'] else ''}")
        elif args.cmd in ("disable", "enable"):
            s.set_active(actor, args.username, args.cmd == "enable")
            print(f"{args.username} {args.cmd}d.")
        elif args.cmd == "reset-password":
            s.reset_password(actor, args.username, _ask_password(args.username))
            print(f"Password reset. {args.username} must change it at the next sign-in.")
        elif args.cmd == "verify-audit":
            v = s.verify_audit()
            if v["ok"]:
                print(f"Audit log intact: {v['entries']} entries. Head hash {v['head']}" + ("" if v["keyed"] else " (not keyed: set AUDIT_KEY)"))
                print("Keep a copy of the head hash somewhere else (e-mail, ticket, printout); if the log is later cut short, it will not match.")
            else:
                print("AUDIT LOG BROKEN: " + v["problem"])
                return 1
        elif args.cmd == "export-audit":
            for line in s.export_audit():
                print(line)
    except StoreError as e:
        print(e, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
