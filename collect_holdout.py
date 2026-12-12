"""Download recent RBI notifications to measure accuracy on circulars the bots were never written for.

    python collect_holdout.py              # newest 15 from the RBI's feed, saved and zipped
    python collect_holdout.py --limit 30

It only downloads public text: no AI key is used and no tickets are touched. The circulars are saved unlabelled
(eval/holdout/gold.json). After the rules in each are written in by hand, score them with
    python eval_extract.py --gold eval/holdout/gold.json
Running it again adds new circulars and keeps the labels already written.
"""
import argparse, json, os, re, sys, zipfile

HERE = os.path.dirname(os.path.abspath(__file__))


def collect(items, folder, limit=15):
    """Save up to `limit` not-yet-collected items. Returns how many were added."""
    os.makedirs(os.path.join(folder, "texts"), exist_ok=True)
    path = os.path.join(folder, "gold.json")
    gold = {"about": "Held-out circulars. Set labelled to true once the rules are written in.", "circulars": []}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            gold = json.load(fh)
    have = {c["id"] for c in gold["circulars"]}
    added = 0
    for it in items:
        iid = re.sub(r"[^A-Za-z0-9-]+", "-", str(it["id"])).strip("-")[:80]
        if added >= limit or not iid or iid in have or len(it.get("text", "")) < 200:
            continue
        with open(os.path.join(folder, "texts", iid + ".txt"), "w", encoding="utf-8") as fh:
            fh.write(f"{it['title']}\n{it['published']}\n{it['link']}\n\n{it['text']}\n")
        gold["circulars"].append({"id": iid, "text": f"texts/{iid}.txt", "title": it["title"][:160],
                                  "labelled": False, "complete": False, "rules": [], "must_not": []})
        have.add(iid)
        added += 1
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(gold, fh, indent=1, ensure_ascii=False)
    return added


def main(argv=None) -> int:
    from webapp.feed import fetch_feed
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--out", default=os.path.join(HERE, "eval", "holdout"))
    a = ap.parse_args(argv)
    try:
        items = fetch_feed()
    except Exception as e:
        print("Could not read the RBI feed:", e, file=sys.stderr)
        return 1
    added = collect(items, a.out, a.limit)
    bundle = os.path.join(HERE, "holdout.zip")
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(a.out):
            for f in files:
                if f == "gold.json" or f.endswith(".txt"):
                    full = os.path.join(root, f)
                    z.write(full, os.path.relpath(full, a.out))
    print(f"Added {added} circular(s). Send this file back for labelling: {bundle}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
