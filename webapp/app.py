"""RegDrift web app: a small Starlette API plus a hand-written front end (webapp/static).

    uvicorn webapp.app:app --port 8000

Two ways to run it (AUTH_MODE, or picked automatically):
  * demo  - no accounts. Anyone can run a check; creating tickets needs APP_ACCESS_CODE. This is the public demo.
  * users - for a bank team. Everyone signs in with their own account (webapp/store.py). Analysts propose a ticket or a
            dismissal, and a different person with the compliance officer role approves it before anything reaches the
            tracker (maker-checker). Every sign-in, check, proposal and decision goes into a hash-chained audit log.
            Used automatically as soon as one account exists.

Safe to host publicly by design:
  * analysis never writes to a tracker; tickets need the access code (demo) or an officer's approval (users)
  * only an uploaded PDF/TXT, pasted text, or a file from the curated samples list is read (no URL fetching)
  * per-IP (or per-user) and daily limits protect the model quota
"""
import contextlib, hmac, json, logging, os, re, sys, tempfile, threading, time, uuid
from collections import OrderedDict, defaultdict, deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import regdrift  # noqa: E402
from webapp.store import ROLES, StoreError, get_store  # noqa: E402
from webapp.store import db_path as get_db_path  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.concurrency import run_in_threadpool  # noqa: E402
from starlette.middleware import Middleware  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.responses import JSONResponse, Response  # noqa: E402
from starlette.routing import Mount, Route  # noqa: E402
from starlette.staticfiles import StaticFiles  # noqa: E402

log = logging.getLogger("regdrift.web")
ROOT = regdrift.HERE
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
MAX_UPLOAD = int(os.getenv("MAX_UPLOAD_MB", "6")) * 1024 * 1024
RATE_PER_HOUR = int(os.getenv("RATE_PER_HOUR", "10"))
MAX_PER_DAY = int(os.getenv("MAX_PER_DAY", "200"))
LOGIN_PER_15MIN = int(os.getenv("LOGIN_PER_15MIN", "20"))
MAX_JOBS = 60
COOKIE = "rd_session"
STAGES = [("ingest", regdrift.ingest), ("extract", regdrift.extract),
          ("retrieve", regdrift.retrieve), ("reason", regdrift.reason)]

JOBS: "OrderedDict[str, dict]" = OrderedDict()
LOCK = threading.Lock()
TICKET_LOCK = threading.Lock()  # one ticket run at a time, so two clicks can never file the same finding twice
SLOTS = threading.BoundedSemaphore(int(os.getenv("MAX_CONCURRENT", "2")))
HITS = defaultdict(deque)
LOGIN_HITS = defaultdict(deque)
DAY = {"day": "", "n": 0}
_MODE = {"t": 0.0, "v": None}


def err(msg, code=400, **extra):
    return JSONResponse({"error": msg, **extra}, status_code=code)


def client_ip(request):
    """The caller's address. Behind TRUST_PROXY proxies (default 1, e.g. Render or nginx) the address the nearest
    proxy appended is used: the right-most entries of X-Forwarded-For, which the caller cannot forge. Set
    TRUST_PROXY=0 when the app is reached directly."""
    direct = request.client.host if request.client else "?"
    try:
        hops = int(os.getenv("TRUST_PROXY", "1"))
    except ValueError:
        hops = 1
    fwd = [x.strip() for x in request.headers.get("x-forwarded-for", "").split(",") if x.strip()]
    if hops <= 0 or not fwd:
        return direct or "?"
    return fwd[-min(hops, len(fwd))] or "?"


def over_limit(key):
    now, today = time.time(), time.strftime("%Y-%m-%d")
    with LOCK:
        if DAY["day"] != today:
            DAY.update(day=today, n=0)
        q = HITS[key]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= RATE_PER_HOUR:
            return f"You have reached the limit of {RATE_PER_HOUR} checks per hour. Try again later."
        if DAY["n"] >= MAX_PER_DAY:
            return "This server has reached its daily limit of checks. Try again tomorrow."
        q.append(now)
        DAY["n"] += 1
    return None


def login_limited(ip, failed=False):
    """Failed sign-ins per address in 15 minutes (successful ones do not count, so a whole office behind one address can sign in)."""
    now = time.time()
    with LOCK:
        q = LOGIN_HITS[ip]
        while q and now - q[0] > 900:
            q.popleft()
        if failed:
            q.append(now)
        return len(q) >= LOGIN_PER_15MIN


# ---------------------------------------------------------------- accounts mode
def store():
    return get_store()


def auth_mode():
    forced = os.getenv("AUTH_MODE", "").strip().lower()
    if forced in ("demo", "users"):
        return forced
    t = time.time()
    if _MODE["v"] is None or t - _MODE["t"] > 10:
        try:
            v = "users" if store().has_users() else "demo"
        except Exception as e:
            # fail closed: a team database that cannot be read keeps sign-in on (requests then get 503);
            # only a server that never had a database (the public demo on a read-only disk) stays open
            v = "users" if os.path.exists(get_db_path()) else "demo"
            log.error("database unavailable (%s); %s", e, "sign-in stays required" if v == "users" else "running the demo without accounts")
        if v != _MODE["v"]:
            log.warning("RegDrift web app mode: %s", "team (sign-in required)" if v == "users" else "demo (no accounts)")
        _MODE.update(t=t, v=v)
    return _MODE["v"]


def actor(request):
    u = getattr(request.state, "user", None)
    return u["username"] if u else "anonymous"


def role_error(request, *roles):
    u = getattr(request.state, "user", None)
    if u is None:
        return err("Sign in to continue.", 401, signin=True)
    if u["role"] not in roles:
        return err("Your role cannot do this.", 403)
    return None


def _bootstrap_admin():
    """First start on a host with no shell (e.g. Render): create the first administrator from two secrets."""
    name, pw = os.getenv("REGDRIFT_ADMIN_USER", "").strip(), os.getenv("REGDRIFT_ADMIN_PASSWORD", "")
    if not (name and pw):
        return
    try:
        s = store()
        if not s._q("SELECT 1 FROM users LIMIT 1"):
            s.add_user("bootstrap", name, "admin", pw, must_change=True)
            _MODE["v"] = None
            log.warning("created the first administrator %r from REGDRIFT_ADMIN_USER; remove REGDRIFT_ADMIN_PASSWORD now", name)
    except StoreError as e:
        log.error("could not create the first administrator: %s", e)


# ---------------------------------------------------------------- samples
def samples():
    path = os.path.join(ROOT, "circulars", "samples.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return [s for s in json.load(fh) if os.path.isfile(os.path.join(ROOT, s["file"]))]
    d = os.path.join(ROOT, "circulars")
    names = sorted(f for f in os.listdir(d) if f.lower().endswith((".pdf", ".txt")) and f != "placeholder.txt")
    return [{"file": f"circulars/{n}", "label": os.path.splitext(n)[0].replace("_", " ")} for n in names]


# ---------------------------------------------------------------- pipeline job
def _public_finding(i, f):
    ob = f["obligation"]
    param = ob.get("parameter")
    has = param in f.get("_bot_params", {})
    return {"id": str(i), "bot": f["bot"], "bot_id": f["bot_id"], "platform": f["platform"], "clause": f["clause"],
            "rule": f["rule"], "status": f["status"], "severity": regdrift.SEVERITY.get(f["status"], "OK"),
            "confidence": f["confidence"], "reason": f["reason"], "modality": ob.get("modality"),
            "parameter": param, "operator": ob.get("operator"), "required": ob.get("required_value"),
            "unit": ob.get("unit", ""), "basis": "setting" if has else "description",
            "current": f["_bot_params"].get(param) if has else None, "review": f.get("review") or []}


def _save(fn):
    """Team mode keeps every check, ticket and decision (and a missing record is an error). The public demo keeps nothing."""
    if auth_mode() != "users":
        return
    try:
        fn()
    except Exception as e:
        log.error("could not save to the database: %s", e)
        raise


def analyze_into(job, text, name):
    """Run the pipeline and fill job["findings"] / job["result"]. Used by the web app and by the scheduled feed."""
    state = {"circular_text": text, "source": name, "dry_run": True,
             "on_progress": lambda done, of: job.update(progress={"done": done, "of": of})}
    for stage, fn in STAGES:
        job["stage"], job["progress"] = stage, None
        state = {**state, **fn(state)}
    bots = {b["id"]: b for b in regdrift.load_bots()}
    rows = []
    for f in state["findings"]:
        rows.append({**f, "_bot_params": bots[f["bot_id"]]["parameters"], "ref": state.get("circular_ref", "")})
    order = {"violating": 0, "at_risk": 1, "optional_gap": 2, "compliant": 3}
    rows.sort(key=lambda r: (order.get(r["status"], 9), r["bot"], r["clause"]))
    report = regdrift.build_report(state, name)
    job["findings"] = rows
    job["result"] = {
        "source": name, "circular_ref": state.get("circular_ref", ""), "chars": len(state["circular_text"]),
        "sha256": report["circular_sha256"], "extractor": state.get("extractor", ""),
        "model": report["llm_model"], "run_at": report["run_at_utc"],
        "obligations": state.get("obligations", []),
        "context": state.get("context") or {}, "coverage": state.get("coverage") or {}, "unchecked": state.get("unchecked", 0),
        "skipped_not_applicable": len(state.get("skipped", [])),
        "findings": [_public_finding(i, r) for i, r in enumerate(rows)],
    }
    job["status"] = "done"


def _run_job(job, text, name):
    try:
        analyze_into(job, text, name)
    except Exception as e:  # shown to the user, so keep it readable
        job["status"], job["error"] = "error", str(e)[:300]
    finally:
        try:
            _save(lambda: store().save_job(job, job.get("created_by", "anonymous")))
        except Exception:
            job["status"], job["error"] = "error", "The result could not be saved to the database, so it is not shown. Tell your administrator."
        finally:
            if auth_mode() == "users":
                with contextlib.suppress(Exception):
                    store().close_thread()
            SLOTS.release()


async def analyze(request):
    if auth_mode() == "users" and (e := role_error(request, "analyst", "officer")):
        return e
    ip = client_ip(request)
    ctype = request.headers.get("content-type", "")
    name, text = "", ""
    who = actor(request)
    if ctype.startswith("multipart/form-data"):
        form = await request.form()
        try:
            return await _from_form(form, ip, who)
        finally:
            await form.close()
    else:
        try:
            body = await request.json() if "json" in ctype else {}
        except ValueError:
            body = {}
        if body.get("sample"):
            return await _sample(str(body["sample"]), ip, who)
        if body.get("text"):
            name, text = "pasted text", str(body["text"])[:200_000]
    if not text.strip():
        return err("Add a circular first: upload a file, pick a sample, or paste text.")
    return _start(text, name, ip, who)


async def _from_form(form, ip, who):
    name, text = "", ""
    up = form.get("file")
    if up is not None and hasattr(up, "read"):
        data = await up.read(MAX_UPLOAD + 1)
        if len(data) > MAX_UPLOAD:
            return err(f"That file is larger than {MAX_UPLOAD // (1024 * 1024)} MB. Upload a smaller circular.", 413)
        name = os.path.basename(up.filename or "upload")[:120]
        if data[:5] == b"%PDF-":
            fd, tmp = tempfile.mkstemp(suffix=".pdf")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                text = await run_in_threadpool(regdrift.load_text, tmp)
            except Exception:
                return err("Could not read that PDF. Check that it is not password protected.", 422)
            finally:
                os.unlink(tmp)
        else:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                return err("Upload a PDF or a UTF-8 text file.", 415)
    elif form.get("sample"):
        return await _sample(str(form["sample"]), ip, who)
    elif form.get("text"):
        name, text = "pasted text", str(form["text"])[:200_000]
    if not text.strip():
        return err("Add a circular first: upload a file, pick a sample, or paste text.")
    return _start(text, name, ip, who)


async def _sample(file, ip, who):
    match = next((s for s in samples() if s["file"] == file), None)
    if not match:
        return err("That sample is not available.", 404)
    text = await run_in_threadpool(regdrift.load_text, os.path.join(ROOT, match["file"]))
    return _start(text, os.path.basename(match["file"]), ip, who)


def _remember(job):
    with LOCK:
        job = JOBS.setdefault(job["id"], job)
        JOBS.move_to_end(job["id"])
        while len(JOBS) > MAX_JOBS:
            old = next(iter(JOBS))
            if JOBS[old]["status"] == "running":  # never drop a check that is still running
                JOBS.move_to_end(old)
                if all(j["status"] == "running" for j in JOBS.values()):
                    break
                continue
            JOBS.popitem(last=False)
    return job


def _start(text, name, ip, who="anonymous"):
    if not SLOTS.acquire(blocking=False):
        return err("The checker is busy with other requests. Try again in a minute.", 429)
    limit = over_limit(who if who != "anonymous" else ip)
    if limit:
        SLOTS.release()
        return err(limit, 429)
    jid = uuid.uuid4().hex
    job = _remember({"id": jid, "status": "running", "stage": "ingest", "created": time.time(), "tickets": {},
                     "created_by": who, "source": name})
    threading.Thread(target=_run_job, args=(job, text, name), daemon=True).start()
    return JSONResponse({"job_id": jid})


JOB_ID = re.compile(r"^[0-9a-f]{16,32}$")


def get_job(jid):
    if not JOB_ID.match(str(jid)):
        return None
    with LOCK:
        job = JOBS.get(jid)
    if job or auth_mode() != "users":
        return job
    try:
        job = store().load_job(jid)
    except Exception as e:
        log.error("could not read check %s: %s", jid, e)
        return None
    return _remember(job) if job else None


def _proposal_view(p):
    return {"id": p["id"], "action": p["action"], "state": p["state"], "reason": p["reason"], "proposed_by": p["proposed_by"],
            "proposed_at": p["proposed_at"], "decided_by": p["decided_by"] if p["state"] in ("approved", "rejected") else None,
            "decided_at": p["decided_at"], "note": p["note"], "ticket": p["ticket"], "job_id": p["job_id"],
            "finding_id": p["finding_id"], "finding": p["finding"]}


async def job_status(request):
    job = await run_in_threadpool(get_job, request.path_params["jid"])
    if not job:
        return err("That check has expired. Run it again.", 404)
    out = {"status": job["status"], "stage": job["stage"], "tickets": job["tickets"], "progress": job.get("progress"),
           "created_by": job.get("created_by")}
    if job["status"] == "done":
        out["result"] = job["result"]
    if job["status"] == "error":
        out["error"] = job["error"]
    if auth_mode() == "users":
        latest = {}
        for p in await run_in_threadpool(store().proposals, None, job["id"], 1000):
            latest.setdefault(p["finding_id"], _proposal_view(p))  # newest first, so the first one wins
        out["proposals"] = latest
    return JSONResponse(out)


async def list_jobs(request):
    if auth_mode() != "users":
        return err("Saved checks are only listed when people sign in.", 404)
    return JSONResponse(await run_in_threadpool(store().list_jobs, 50))


# ---------------------------------------------------------------- tickets
def _code_ok(request):
    expected = os.getenv("APP_ACCESS_CODE", "")
    given = request.headers.get("x-access-code", "")
    return bool(expected) and hmac.compare_digest(expected.encode(), given.encode())


def tracker_ready():
    return regdrift.ticketing.active() is not None


def ticketing_enabled():
    if auth_mode() == "users":
        return tracker_ready()
    return bool(os.getenv("APP_ACCESS_CODE")) and tracker_ready()


async def unlock(request):
    if auth_mode() == "users":
        return err("Tickets are filed after a compliance officer approves them. There is no access code.", 403)
    if not ticketing_enabled():
        return err("Ticketing is turned off on this deployment.", 403)
    return Response(status_code=204) if _code_ok(request) else err("That access code is not right.", 403)


def _create_tickets(job, ids, who="access-code"):
    with TICKET_LOCK:
        tracker = regdrift.ticketing.active()
        filed = regdrift.FiledTickets(tracker.existing())
        out = {}
        by_id = {str(i): f for i, f in enumerate(job["findings"])}
        # findings matched to an older ticket in an earlier request keep that ticket, so it is not handed out twice
        for fid in job.setdefault("loose_claims", []):
            if fid in by_id:
                filed.claim(by_id[fid])
        # most severe first, so an old ticket without a setting in its title is matched to the most severe finding
        for fid in sorted({str(i) for i in ids}, key=lambda i: int(i) if i.isdigit() else 10 ** 9):
            f = by_id.get(fid)
            if not f or f["status"] not in regdrift.SEVERITY:
                continue
            if fid in job["tickets"] and job["tickets"][fid].get("state") != "failed":
                out[fid] = job["tickets"][fid]
                continue
            how = filed.claim(f)
            if how:
                if how == "loose":
                    job["loose_claims"].append(fid)
                out[fid] = {"state": "duplicate", **({"filed_as": filed.filed_as} if filed.filed_as and filed.filed_as != f["status"] else {})}
            else:
                try:
                    key = tracker.create(f)
                    filed.add(f)
                    out[fid] = {"state": "created", "key": key, "url": tracker.url(key)}
                except Exception as e:
                    out[fid] = {"state": "failed", "error": str(e)[:160]}
            job["tickets"][fid] = out[fid]
            if auth_mode() != "users":
                continue
            try:
                store().audit(who, "ticket." + out[fid]["state"], out[fid].get("key", ""), job_id=job["id"], finding_id=fid,
                              tracker=tracker.name, bot=f["bot"], clause=f["clause"], status=f["status"],
                              **({"error": out[fid]["error"]} if out[fid]["state"] == "failed" else {}))
            except Exception as e:
                log.error("could not write the audit entry for a ticket: %s", e)
        _save(lambda: store().save_tickets(job))
        return out


async def create_tickets(request):
    if auth_mode() == "users":
        return err("Tickets are filed after a compliance officer approves them. Send the findings for approval instead.", 403)
    if not ticketing_enabled():
        return err("Ticketing is turned off on this deployment.", 403)
    if not _code_ok(request):
        return err("That access code is not right.", 403)
    job = await run_in_threadpool(get_job, request.path_params["jid"])
    if not job or job["status"] != "done":
        return err("That check has expired. Run it again.", 404)
    try:
        ids = [str(i) for i in (await request.json()).get("ids", [])][:100]
    except (ValueError, AttributeError):
        return err("Send the findings as {\"ids\": [...]}.")
    return JSONResponse({"tickets": await run_in_threadpool(_create_tickets, job, ids)})


# ---------------------------------------------------------------- sign-in
def _cookie_secure(request):
    return (os.getenv("COOKIE_SECURE", "").lower() in ("1", "true", "yes") or request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto", "").lower() == "https")


async def _body(request):
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except ValueError:
        return {}


async def login(request):
    if auth_mode() != "users":
        return err("Sign-in is not set up on this deployment.", 404)
    ip = client_ip(request)
    if login_limited(ip):
        return err("Too many sign-in attempts from here. Wait 15 minutes.", 429)
    b = await _body(request)
    try:
        token, user = await run_in_threadpool(store().login, b.get("username", ""), b.get("password", ""), ip)
    except StoreError as e:
        login_limited(ip, failed=True)
        return err(str(e), 401)
    r = JSONResponse({"user": user})
    r.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=_cookie_secure(request), path="/")
    return r


async def logout(request):
    tok = request.cookies.get(COOKIE)
    if tok and auth_mode() == "users":
        await run_in_threadpool(store().logout, tok, actor(request))
    r = Response(status_code=204)
    r.delete_cookie(COOKIE, path="/")
    return r


async def me(request):
    if auth_mode() != "users":
        return err("Sign-in is not set up on this deployment.", 404)
    u = request.state.user
    return JSONResponse({"user": {k: v for k, v in u.items() if k != "token_hash"}})


async def change_password(request):
    if auth_mode() != "users":
        return err("Sign-in is not set up on this deployment.", 404)
    b, u = await _body(request), request.state.user
    try:
        await run_in_threadpool(store().change_password, u["username"], str(b.get("current", "")), str(b.get("new", "")), u["token_hash"])
    except StoreError as e:
        return err(str(e))
    return Response(status_code=204)


# ---------------------------------------------------------------- maker-checker
async def propose(request):
    if e := role_error(request, "analyst", "officer"):
        return e
    job = await run_in_threadpool(get_job, request.path_params["jid"])
    if not job or job["status"] != "done":
        return err("That check is not available. Run it again.", 404)
    b = await _body(request)
    action, reason = b.get("action"), str(b.get("reason") or "")
    if action not in ("ticket", "dismiss"):
        return err("Propose either a ticket or a dismissal.")
    if action == "ticket" and not tracker_ready():
        return err("No ticket tracker is set up on this server, so a ticket cannot be proposed. Download the CSV instead.", 409)
    public = {f["id"]: f for f in job["result"]["findings"]}
    out = {}
    for fid in [str(i) for i in (b.get("ids") or [])][:100]:
        f = public.get(fid)
        if not f or f["status"] == "compliant":
            out[fid] = {"error": "That finding has nothing to fix."}
            continue
        snap = {**f, "circular_ref": job["result"].get("circular_ref") or job["result"].get("source", "")}
        try:
            out[fid] = _proposal_view(await run_in_threadpool(store().propose, actor(request), job["id"], snap, action, reason))
        except StoreError as ex:
            out[fid] = {"error": str(ex)}
    return JSONResponse({"proposals": out})


async def list_proposals(request):
    if e := role_error(request, *ROLES):
        return e
    state = request.query_params.get("state") or None
    if state not in (None, "pending", "processing", "approved", "rejected"):
        return err("Unknown state.")
    rows = await run_in_threadpool(store().proposals, state, None, 300)
    return JSONResponse([_proposal_view(p) for p in rows])


def _decide(who, pid, approve, note):
    s = store()
    p = s.start_decision(who, pid)
    if not approve and p["action"] == "ticket":
        job = get_job(p["job_id"])
        t = (job or {}).get("tickets", {}).get(p["finding_id"])
        if t and t.get("state") in ("created", "duplicate"):  # e.g. filed just before a crash: record it, do not hide it
            s.abandon_decision(who, pid, "rejection refused: a ticket was already filed")
            raise StoreError(f"A ticket ({t.get('key') or 'already in the tracker'}) was already filed for this finding. Approve to record it.")
    try:
        ticket = None
        if approve and p["action"] == "ticket":
            job = get_job(p["job_id"])
            if not job or job["status"] != "done":
                raise StoreError("The check this finding came from is no longer stored, so the ticket cannot be filed.")
            if not tracker_ready():
                raise StoreError("No ticket tracker is set up on this server.")
            t = _create_tickets(job, [p["finding_id"]], who).get(p["finding_id"])
            if not t or t["state"] == "failed":
                raise StoreError("The ticket could not be filed: " + ((t or {}).get("error") or "the finding has nothing to fix").rstrip(". ") + ". Try again.")
            ticket = t
        return s.finish_decision(who, pid, approve, note, ticket)
    except BaseException as e:
        s.abandon_decision(who, pid, str(e))
        raise


async def decide(request):
    if e := role_error(request, "officer"):
        return e
    b = await _body(request)
    approve, note = b.get("approve"), str(b.get("note") or "").strip()
    if not isinstance(approve, bool):
        return err("Say whether you approve or reject.")
    if not approve and len(note) < 5:
        return err("Say why you are rejecting it, so the analyst knows what to change.")
    try:
        pid = int(request.path_params["pid"])
    except ValueError:
        return err("That proposal does not exist.", 404)
    try:
        p = await run_in_threadpool(_decide, actor(request), pid, approve, note)
    except StoreError as ex:
        return err(str(ex), 409)
    return JSONResponse(_proposal_view(p))


# ---------------------------------------------------------------- audit and users (officers and admins)
async def audit_log(request):
    if e := role_error(request, "officer", "admin"):
        return e
    try:
        limit = int(request.query_params.get("limit", "200"))
        before = request.query_params.get("before")
        before = int(before) if before else None
    except ValueError:
        return err("limit and before are numbers.")
    s = store()
    verify, entries = await run_in_threadpool(s.verify_audit), await run_in_threadpool(s.audit_entries, limit, before)
    return JSONResponse({"verify": verify, "entries": entries})


async def audit_export(request):
    if e := role_error(request, "officer", "admin"):
        return e
    s = store()
    await run_in_threadpool(s.audit, actor(request), "audit.exported", "")
    body = "\n".join(await run_in_threadpool(lambda: list(s.export_audit()))) + "\n"
    return Response(body, media_type="application/x-ndjson",
                    headers={"Content-Disposition": f'attachment; filename="regdrift-audit-{time.strftime("%Y%m%d")}.jsonl"'})


async def users(request):
    if e := role_error(request, "admin"):
        return e
    s = store()
    if request.method == "GET":
        return JSONResponse(await run_in_threadpool(s.list_users))
    b = await _body(request)
    try:
        u = await run_in_threadpool(s.add_user, actor(request), b.get("username", ""), b.get("role", ""), b.get("password", ""))
    except StoreError as ex:
        return err(str(ex))
    _MODE["v"] = None
    return JSONResponse(u, status_code=201)


async def user_update(request):
    if e := role_error(request, "admin"):
        return e
    s, b, name = store(), await _body(request), request.path_params["name"]
    try:
        if "active" in b:
            if not isinstance(b["active"], bool):
                return err("active is true or false.")
            await run_in_threadpool(s.set_active, actor(request), name, b["active"])
        if "password" in b:
            await run_in_threadpool(s.reset_password, actor(request), name, str(b["password"]))
    except StoreError as ex:
        return err(str(ex))
    u = await run_in_threadpool(s.user, name)
    return JSONResponse(s.public_user(u)) if u else err("No such user.", 404)


# ---------------------------------------------------------------- read-only info
def _reader_versions():
    out = {}
    for mod in ("pypdf", "pdfplumber"):
        try:
            out[mod] = __import__(mod).__version__
        except Exception:
            out[mod] = None
    return out


async def status(request):
    mode = auth_mode()
    return JSONResponse({"version": regdrift.__version__, "model": regdrift.active_model(), "auth": mode,
                         "llm": regdrift.llm_enabled(), "ai": {k: v for k, v in regdrift.llm_audit().items() if k != "host"},  # no internal hostnames on a public page
                         "ticketing": ticketing_enabled(),
                         "tracker": regdrift.ticketing.describe()["label"] if ticketing_enabled() else "",
                         "rate_per_hour": RATE_PER_HOUR, "pdf_readers": _reader_versions()})


async def list_samples(request):
    return JSONResponse(samples())


async def list_bots(request):
    return JSONResponse(regdrift.load_bots())


async def health(request):
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------- middleware
PUBLIC_API = {"/api/status", "/api/login", "/api/logout"}
WHILE_MUST_CHANGE = {"/api/me", "/api/password", "/api/logout"}


class Auth(BaseHTTPMiddleware):
    """In users mode every /api/ call except status and sign-in needs a valid session. Changes also need the
    X-RegDrift header, which a page on another site cannot add without the browser asking this server first (CSRF)."""

    async def dispatch(self, request, call_next):
        request.state.user = None
        path = request.url.path
        if path.startswith("/api/") and auth_mode() == "users":
            if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-regdrift") != "1":
                return err("This request was blocked because it did not come from the RegDrift page. Reload and try again.", 403)
            tok = request.cookies.get(COOKIE)
            try:
                user = await run_in_threadpool(lambda: store().session_user(tok)) if tok else None
            except Exception as e:
                log.error("database unavailable: %s", e)
                return err("The RegDrift database is not available. Tell your administrator.", 503)
            if user is None and path not in PUBLIC_API:
                return err("Sign in to continue.", 401, signin=True)
            if user and user["must_change"] and path not in WHILE_MUST_CHANGE | PUBLIC_API:
                return err("Change your temporary password first.", 403, must_change=True)
            request.state.user = user
        return await call_next(request)


class Headers(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        r = await call_next(request)
        r.headers.update({
            "Content-Security-Policy": "default-src 'self'; style-src 'self' https://fonts.googleapis.com; "
                                       "font-src https://fonts.gstatic.com; img-src 'self' data:; "
                                       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
            "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"})
        if request.url.path.startswith("/api/"):
            r.headers["Cache-Control"] = "no-store"
        return r


@contextlib.asynccontextmanager
async def lifespan(app):
    await run_in_threadpool(_bootstrap_admin)
    yield


app = Starlette(
    routes=[Route("/api/status", status), Route("/api/samples", list_samples), Route("/api/bots", list_bots),
            Route("/api/analyze", analyze, methods=["POST"]), Route("/api/jobs", list_jobs),
            Route("/api/jobs/{jid}", job_status),
            Route("/api/jobs/{jid}/tickets", create_tickets, methods=["POST"]),
            Route("/api/jobs/{jid}/proposals", propose, methods=["POST"]),
            Route("/api/proposals", list_proposals), Route("/api/proposals/{pid}", decide, methods=["POST"]),
            Route("/api/login", login, methods=["POST"]), Route("/api/logout", logout, methods=["POST"]),
            Route("/api/me", me), Route("/api/password", change_password, methods=["POST"]),
            Route("/api/audit", audit_log), Route("/api/audit/export", audit_export),
            Route("/api/users", users, methods=["GET", "POST"]), Route("/api/users/{name}", user_update, methods=["POST"]),
            Route("/api/unlock", unlock, methods=["POST"]), Route("/healthz", health),
            Mount("/", StaticFiles(directory=STATIC, html=True))],
    middleware=[Middleware(Headers), Middleware(Auth)],
    lifespan=lifespan)
