"""Read a bot's live settings from UiPath Orchestrator (Assets) into bots.json, and show what drifted.

    python uipath_sync.py --map uipath_bots.json            # update bots.json, print every change
    python uipath_sync.py --map uipath_bots.json --check    # only report; exit 3 if anything differs

uipath_bots.json says which Orchestrator folder and asset-name prefix belong to which bot:
    {"KYC-Refresh-Bot": {"folder": "Shared/KYC", "prefix": "KYC_"},
     "STR-Filer-Bot":   {"folder": "Shared/AML"}}
Asset names become snake_case settings (KYC_ReverificationYears with prefix KYC_ -> reverification_years). Text, Integer and
Boolean assets are read; Credential and secret assets are never read. A bot's description and tags are left alone.

Environment (use a UiPath "external application" with a read-only role on those folders; the secret stays in your environment):
    UIPATH_URL            Orchestrator address up to the tenant, e.g. https://cloud.uipath.com/ORG/TENANT/orchestrator_
                          (on-premises: https://orchestrator.bank.in)
    UIPATH_TOKEN_URL      default: https://cloud.uipath.com/identity_/connect/token for cloud URLs, else UIPATH_URL's host + /identity/connect/token
    UIPATH_CLIENT_ID, UIPATH_CLIENT_SECRET
    UIPATH_SCOPE          default "OR.Assets.Read" (check the scope name for your Orchestrator version in the API reference)
"""
import argparse, json, os, sys, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import import_bot  # noqa: E402

PAGE = 100
MAX_PAGES = 200


def _rd():
    import regdrift
    return regdrift


def _post_form(url, fields):
    req = urllib.request.Request(url, urllib.parse.urlencode(fields).encode(),
                                 {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    return json.loads(_rd()._retry(lambda: urllib.request.urlopen(req, timeout=30)).read())


def _get(url, headers):
    req = urllib.request.Request(url, headers={"Accept": "application/json", **headers})
    return json.loads(_rd()._retry(lambda: urllib.request.urlopen(req, timeout=30)).read())


def token_url(base):
    explicit = os.getenv("UIPATH_TOKEN_URL")
    if explicit:
        return explicit
    u = urllib.parse.urlparse(base)
    if u.hostname and u.hostname.endswith("uipath.com"):
        return f"{u.scheme}://{u.hostname}/identity_/connect/token"
    return f"{u.scheme}://{u.netloc}/identity/connect/token"


def get_token(base):
    cid, secret = os.getenv("UIPATH_CLIENT_ID", ""), os.getenv("UIPATH_CLIENT_SECRET", "")
    if not (cid and secret):
        raise RuntimeError("Set UIPATH_CLIENT_ID and UIPATH_CLIENT_SECRET.")
    r = _post_form(token_url(base), {"grant_type": "client_credentials", "client_id": cid, "client_secret": secret,
                                     "scope": os.getenv("UIPATH_SCOPE", "OR.Assets.Read")})
    if not r.get("access_token"):
        raise RuntimeError("UiPath returned no access token.")
    return r["access_token"]


def fetch_assets(base, token, folder):
    """Assets of one folder as [{name, value}]. Credential assets are skipped without reading them."""
    out, skip = [], 0
    for _ in range(MAX_PAGES):
        q = urllib.parse.urlencode({"$top": PAGE, "$skip": skip})
        page = _get(f"{base.rstrip('/')}/odata/Assets?{q}", {"Authorization": f"Bearer {token}", "X-UIPATH-FolderPath": folder})
        rows = page.get("value", [])
        for a in rows:
            vt = str(a.get("ValueType", "")).lower()
            if vt in ("credential", "secret", "windowscredential") or a.get("HasDefaultValue") is False and vt == "":
                continue
            val = {"text": a.get("StringValue"), "integer": a.get("IntValue"), "bool": a.get("BoolValue"), "boolean": a.get("BoolValue")}.get(vt)
            if val is None:
                val = a.get("StringValue") if a.get("StringValue") is not None else a.get("IntValue", a.get("BoolValue"))
            if val is not None and a.get("Name"):
                out.append({"name": a["Name"], "value": val})
        if len(rows) < PAGE:
            return out
        skip += PAGE
    raise RuntimeError("Orchestrator returned more than 20,000 assets; narrow the folder.")


def to_parameters(assets, prefix=""):
    params = {}
    for a in assets:
        name = a["name"]
        if prefix:
            if not name.lower().startswith(prefix.lower()):
                continue
            name = name[len(prefix):]
        key = import_bot.snake(name)
        v = import_bot.parse_value(a["value"]) if isinstance(a["value"], str) else a["value"]
        if key and v is not None:
            params[key] = v
    return params


def diff(old, new):
    ch = [(k, old.get(k), new[k]) for k in new if k in old and old[k] != new[k]]
    add = [(k, None, new[k]) for k in new if k not in old]
    return ch, add


def sync(mapping, bots_path, check=False, assets_for=None):
    base = os.getenv("UIPATH_URL", "").strip()
    if not base.startswith("https://"):
        raise RuntimeError("Set UIPATH_URL to your Orchestrator address (https).")
    bots = json.load(open(bots_path, encoding="utf-8"))
    token = None if assets_for else get_token(base)
    report, changed = [], False
    for name, cfg in mapping.items():
        folder = cfg.get("folder", "")
        assets = assets_for(folder) if assets_for else fetch_assets(base, token, folder)
        params = to_parameters(assets, cfg.get("prefix", ""))
        if not params:
            report.append({"bot": name, "error": f"no usable assets found in folder {folder!r}"})
            continue
        bot = next((b for b in bots if b["name"].lower() == name.lower()), None)
        old = (bot or {}).get("parameters", {})
        ch, add = diff(old, params)
        report.append({"bot": name, "changed": ch, "added": add, "new_bot": bot is None})
        if ch or add or bot is None:
            changed = True
            entry = {"name": name, "platform": "UiPath", "parameters": {**old, **params}}
            if bot is None:
                entry["description"] = cfg.get("description", "")
            bots, _, _ = import_bot.upsert(bots, entry)
    if changed and not check:
        tmp = bots_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(bots, fh, indent=2)
        os.replace(tmp, bots_path)
    return report, changed


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--map", required=True)
    ap.add_argument("--bots", default=os.path.join(HERE, "bots.json"))
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    try:
        with open(a.map, encoding="utf-8") as fh:
            mapping = json.load(fh)
        report, changed = sync(mapping, a.bots, a.check)
    except (OSError, ValueError, RuntimeError) as e:
        print("ERROR:", e)
        return 1
    for r in report:
        if r.get("error"):
            print(f"{r['bot']}: {r['error']}")
            continue
        for k, o, n in r["changed"] + r["added"]:
            print(f"{r['bot']}: {k}: {o!r} -> {n!r}" if o is not None else f"{r['bot']}: {k}: new setting {n!r}")
        if not (r["changed"] or r["added"]):
            print(f"{r['bot']}: no change")
    if changed:
        print("Differences found" + (" (not written: --check)." if a.check else "; bots.json updated."))
    return 3 if (changed and a.check) else 0


if __name__ == "__main__":
    sys.exit(main())
