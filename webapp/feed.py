"""Daily RBI feed: fetch new notifications, skip the ones that touch none of your bots, analyse the rest and put the
findings in the approval queue as proposals from "system:scheduler". Nothing is filed until a compliance officer approves.

    python -m webapp.feed                 # one run (use cron, a scheduled task, or the compose service)
    python -m webapp.feed --loop 24       # keep running, once every 24 hours
    python -m webapp.feed --dry-run       # show what would be analysed, change nothing

FEED_URL           default https://rbi.org.in/notifications_rss.xml (the RBI's published feed)
FEED_MIN_HITS      bot keywords an item must mention to be analysed (default 2)
FEED_BACKFILL      on the very first run analyse only the newest N items (default 5), so old notices do not use up your AI quota
FEED_MAX_PER_RUN   most items analysed in one run (default 20)
"""
import argparse, html, json, logging, os, re, sys, time, urllib.request, uuid
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
log = logging.getLogger("regdrift.feed")
ACTOR = "system:scheduler"  # not a valid username, so no real account can ever be this
DEFAULT_URL = "https://rbi.org.in/notifications_rss.xml"
MAX_FEED_BYTES = 8 * 1024 * 1024
MAX_ATTEMPTS = 3
STOP = set("""about above after again against being below between both bots bot could does doing during each from further have having here
into more most other over same should some such than that their them then there these they this those through under until very were what when where
which while will with would your the and for are but not you all can had her was one our out has him his how its may who""".split())


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []

    def handle_data(self, d):
        self.out.append(d)

    def handle_starttag(self, tag, attrs):
        if tag in ("p", "br", "div", "tr", "li", "h1", "h2", "h3", "h4", "table"):
            self.out.append("\n")


def to_text(markup):
    p = _Text()
    p.feed(markup or "")
    t = "".join(p.out).replace("\xa0", " ")
    return re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", t)).strip()


def parse_feed(xml_bytes):
    """-> [{id, title, link, published, text}] newest first as listed. Refuses DTDs/entities (entity-expansion attacks)."""
    head = xml_bytes[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in xml_bytes[:65536].lower():
        raise ValueError("The feed contains a DTD, which is refused.")
    root = ET.fromstring(xml_bytes)
    items = []
    for it in root.iter("item"):
        g = lambda tag: (it.findtext(tag) or "").strip()
        link = g("link")
        m = re.search(r"[?&]Id=(\d+)", link, re.I)
        title, pub = html.unescape(g("title")), g("pubDate")
        iid = m.group(1) if m else re.sub(r"\W+", "-", (title + pub).lower())[:80]
        items.append({"id": iid, "title": title, "link": link, "published": pub, "text": to_text(html.unescape(g("description")) if "<" not in g("description") else g("description"))})
    return items


def fetch_feed(url=None):
    url = url or os.getenv("FEED_URL") or DEFAULT_URL
    if not url.startswith("https://"):
        raise ValueError("FEED_URL must be an https address.")
    import regdrift
    req = urllib.request.Request(url, headers={"User-Agent": f"regdrift/{regdrift.__version__}", "Accept": "application/rss+xml, application/xml"})
    data = regdrift._retry(lambda: urllib.request.urlopen(req, timeout=60)).read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise ValueError("The feed is larger than 8 MB.")
    return parse_feed(data)


def _words(text, min_len):
    return {w for w in re.findall(r"[a-z][a-z0-9-]+", text.lower()) if len(w) >= min_len and w not in STOP}


def relevance(item, bots):
    """Which bots does this notice mention? A bot counts only if one of its tags appears in full ('position limit' needs
    both words), so generic words such as 'risk' or 'exposure' alone never pull in an unrelated notice. Word stems are
    compared, so 'screening' finds 'screened'. Returns {bot name: [matched tags and description words]}."""
    stem = lambda w: w[:5]
    text = _words(item["title"] + " " + item["text"], 2)
    tstems = {stem(w) for w in text}
    hits = {}
    for b in bots:
        tags = [t for t in b.get("tags", []) if _words(t, 2) and all(stem(w) in tstems for w in _words(t, 2))]
        if not tags:
            continue
        extra = sorted(w for w in _words(b.get("description", ""), 6) - {"customer", "customers", "system", "process", "processes"}
                       if stem(w) in tstems)
        hits[b["name"]] = tags + extra
    return hits


def run_once(dry_run=False, items=None, store=None):
    import regdrift
    from webapp import app as web
    from webapp.store import get_store
    s = store or get_store()
    min_hits = int(os.getenv("FEED_MIN_HITS", "2"))
    backfill = int(os.getenv("FEED_BACKFILL", "5"))
    cap = int(os.getenv("FEED_MAX_PER_RUN", "20"))
    items = fetch_feed() if items is None else items
    bots = regdrift.load_bots()
    first_run = s.feed_count() == 0
    out = {"fetched": len(items), "analysed": 0, "not_relevant": 0, "backlog": 0, "failed": 0, "proposals": 0, "skipped_seen": 0, "plan": []}
    for rank, item in enumerate(items):
        prev = s.feed_item(item["id"])
        if prev and (prev["outcome"] != "error" or prev["attempts"] >= MAX_ATTEMPTS):
            out["skipped_seen"] += 1
            continue
        if first_run and rank >= backfill:
            out["backlog"] += 1
            if not dry_run:
                s.feed_mark(item, "backlog")
            continue
        hits = relevance(item, bots)
        if sum(len(v) for v in hits.values()) < min_hits:
            out["not_relevant"] += 1
            if not dry_run:
                s.feed_mark(item, "not_relevant", detail="no bot keywords")
            continue
        if out["analysed"] >= cap:
            break
        out["plan"].append({"id": item["id"], "title": item["title"], "bots": sorted(hits)})
        if dry_run:
            continue
        try:
            job_id, n = _analyse(web, s, item)
            out["analysed"] += 1
            out["proposals"] += n
            s.feed_mark(item, "analysed", job_id, f"{n} proposed; bots: {', '.join(sorted(hits))}")
        except Exception as e:
            out["failed"] += 1
            log.error("could not analyse notification %s: %s", item["id"], e)
            s.feed_mark(item, "error", detail=str(e)[:300])
    if not dry_run:
        s.audit(ACTOR, "feed.run", "", **{k: v for k, v in out.items() if k != "plan"})
    return out


def _analyse(web, s, item):
    import regdrift
    text = f"{item['title']}\nRBI notification Id {item['id']}, published {item['published']}\n{item['link']}\n\n{item['text']}"
    job = {"id": uuid.uuid4().hex, "status": "running", "stage": "ingest", "created": time.time(), "tickets": {},
           "created_by": ACTOR, "source": f"RBI notification {item['id']}"}
    web.analyze_into(job, text, job["source"])
    s.save_job(job, ACTOR)
    res, n = job["result"], 0
    tracker = regdrift.ticketing.active()
    if tracker is not None:
        try:
            filed = regdrift.FiledTickets(tracker.existing())
        except Exception as e:  # tracker unreachable: propose anyway, the approver's run will check again
            log.warning("could not read existing tickets (%s)", e)
            filed = regdrift.FiledTickets(set())
        by_id = {str(i): f for i, f in enumerate(job["findings"])}
        for f in res["findings"]:
            if f["status"] not in regdrift.SEVERITY or f["status"] == "compliant":
                continue
            if filed.claim(by_id[f["id"]]):
                continue  # already in the tracker
            try:
                s.propose(ACTOR, job["id"], {**f, "circular_ref": res.get("circular_ref") or res["source"]}, "ticket",
                          f"Proposed automatically after the RBI notification '{item['title'][:120]}' was published.")
                n += 1
            except Exception as e:
                log.info("not proposed: %s", e)
    return job["id"], n


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m webapp.feed", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--loop", type=float, metavar="HOURS", help="run again every HOURS hours")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    while True:
        try:
            r = run_once(a.dry_run)
            print(json.dumps({k: v for k, v in r.items() if k != "plan"}), flush=True)
            for p in r["plan"]:
                print(f"  {'would analyse' if a.dry_run else 'analysed'}: {p['title'][:90]}  [bots: {', '.join(p['bots'])}]")
        except Exception as e:
            print("feed run failed:", e, file=sys.stderr, flush=True)
            if not a.loop:
                return 1
        if not a.loop:
            return 0
        time.sleep(max(0.1, a.loop) * 3600)


if __name__ == "__main__":
    sys.exit(main())
