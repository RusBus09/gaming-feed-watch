#!/usr/bin/env python3
"""Gaming feed watch: polls RSS/Atom feeds and POSTs new items to a webhook.

Standard library only. Run every 5 minutes (see .github/workflows/check.yml).

Environment:
  WEBHOOK_URL     webhook endpoint (required to send)
  WEBHOOK_SECRET  HMAC key; body is signed as X-Hub-Signature-256: sha256=<hex>
  MODE            "run" (default), "dry" (fetch and print, no send, no state write),
                  "test" (send the 2 newest genuine items now, ignore state),
                  "seed" (baseline feeds not yet initialised: mark their current items as seen, no send, existing feeds untouched)
"""
import datetime as dt, email.utils, gzip, hashlib, hmac, html, json, os, re, sys
import time, urllib.request, xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(ROOT, "state.json")
FEEDS_FILE = os.path.join(ROOT, "feeds.json")
SAST = dt.timezone(dt.timedelta(hours=2))
SEND_START, SEND_END = 7, 22          # send window, SAST hours [07:00, 22:00)
MIN_GAP_MIN = 28                      # minor items: at most one POST per ~30 min (2 min slack for cron jitter)
BIG_DAILY_CAP = 8                     # safety valve: at most this many immediate (gap-bypassing) big wakes per SAST day
BIG_MAX_AGE_H = 12                    # an item older than this is never "big" (stale news does not wake anyone immediately)
SECONDARY_GAP_MIN = 118               # if only trade-press items are queued, send at most every ~2 h
MAX_ITEMS = 15                        # items per POST
MAX_AGE_H = 48                        # ignore items published longer ago than this
PENDING_MAX_AGE_H = 36                # drop queued items that never got sent
SEEN_KEEP_DAYS = 45
REBASELINE_H = 14                     # idle longer than this: re-baseline instead of flooding. Must exceed the overnight gap (22:00-07:00) so overnight stories are kept when the box and GitHub cron both skip a night
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36 gaming-feed-watch"

# Titles that are almost never worth a same-day take. Keep this list short: err toward sending.
NOISE = [
    r"\bsale\b(?! of\b)", r"\bsales event\b", r"% off", r"\bdiscount", r"(cyber monday|black friday|holiday|eshop|best|spiciest) [\w\s]*deals?\b", r"free weekend", r"midweek madness",
    r"daily deal", r"weeklong deal", r"\bmaintenance\b", r"\bdowntime\b", r"server (issue|status)", r"\bhotfix",
    r"minor update", r"bug ?fix(es)?\b", r"known issues", r"\bsmall patch\b", r"client beta", r"steamos [\d.]+ beta",
    r"\bbuyback\b", r"återköp", r"merch(andise)?\b", r"vinyl", r"\bwalkthrough\b", r"\bhow to\b", r"\bguide\b",
    r"\bwordle\b", r"\bquiz\b", r"\bwebinar\b", r"\bpodcast\b", r"\bsponsored\b", r"partner content",
    r"^(counter-strike 2|team fortress 2|dota 2) (client )?update( released)?$",
    r"^[\w\s:'-]*\bupdate\s+v?\d+(\.\d+){2,}\s*$",     # "GAME UPDATE 2.1.2.5" with nothing else
    r"^\d+\.\d+[a-z]\s+(gameplay\s+)?patch$",          # "7.42a Gameplay Patch"
    r"^minor update",
    r"\bgiveaway", r"^codex cli release:?\s*v?[\d.]+(-[\w.]+)?\s*$", r"-(alpha|beta|rc)[.\d]*\s*$", r"^rust-v",
    r"^(review|mini review|video|random|feature|poll|soapbox|talking point|reminder|deals)\s*:",
    r"^(get|see|join|register|book|watch) ",
    # investor-relations filings that are routine, not news (MFN and similar feeds)
    r"managers.{0,3} transactions", r"total number of (shares|votes)", r"notification of (major|total)", r"shareholding", r"notice (of|to) (the )?(annual|extraordinary|general)",
    r"^new article published",
]
KEEP = re.compile(r"season|expansion|dlc|launch|release date|announce|reveal|roadmap|1\.0|major", re.I)
NOISE_RE = re.compile("|".join(NOISE), re.I)


# ---- Priority: "big" items bypass the minor gap and POST immediately; everything else is "minor" and is batched.
# Words that always mean minor, even from a high-signal source.
MINOR_RE = re.compile(r"\bsales?\b(?! of\b)|\bdeals?\b|patch notes|\bhotfix|maintenance|giveaway|\bmerch|\brecap\b|\bwebinar", re.I)
# Full keyword list, used for high-tier official sources (feed "tier": "high").
BIG_RE = re.compile(
    r"\blaunch(es|ed|ing)?\b|release date|out now|\bannounc(es|ed|ing)\b|\bacquisition|\bacquir(es|ed|ing)\b|"
    r"\blayoffs?\b|\blays? off\b|\bshuts? down\b|\bshutting down\b|\bcancel+ed\b|\bdelay(s|ed)?\b|\bearnings\b|"
    r"financial results|\bnew model\b|\bGPT\b|\bGemini\b|\bGrok\b|\bCodex\b|switch 2|\bGTA (VI|6)\b|steam policy|"
    r"price (increase|hike)|\bmainnet\b|\bFiredancer\b|\bAlpenglow\b|\brecord\b|\bbillion\b", re.I)
# Narrower list for every other official feed and for trade press: generic words like launch, announces, out now,
# record and the model names are left out, so ordinary game updates and routine coverage stay minor.
STRONG_RE = re.compile(
    r"release date|\bacquisition|\bacquir(es|ed|ing)\b|\blayoffs?\b|\blays? off\b|\bshuts? down\b|\bshutting down\b|"
    r"\bcancel+ed\b|\bdelay(s|ed)\b|\bearnings\b|financial results|\bnew model\b|switch 2|\bGTA (VI|6)\b|steam policy|"
    r"price (increase|hike)|\bmainnet\b|\bFiredancer\b|\bAlpenglow\b|\bbillion\b", re.I)


def classify(item, feed, t):
    """Return "big" or "minor". Conservative on purpose."""
    title = item["title"]
    if feed.get("minor_only") or MINOR_RE.search(title):
        return "minor"
    if item["published"] and t - item["published"] > dt.timedelta(hours=BIG_MAX_AGE_H):
        return "minor"
    if feed.get("tier") == "high" and feed["kind"] == "official":
        return "big" if BIG_RE.search(title) else "minor"
    return "big" if STRONG_RE.search(title) else "minor"


def now():
    return dt.datetime.now(dt.timezone.utc)


def text(el):
    return (el.text or "").strip() if el is not None else ""


def clean(s, n=280):
    s = html.unescape(re.sub(r"<[^>]+>", " ", html.unescape(s or "")))
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[: n - 1].rsplit(" ", 1)[0] + "…"


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    d = None
    try:
        d = email.utils.parsedate_to_datetime(s)
    except Exception:
        pass
    if d is None:
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            pass
    if d is None:
        # GeForce and a few official feeds use "December 01, 2026" (date only, no timezone)
        for fmt in ("%B %d, %Y", "%b %d, %Y", "%B %d, %Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d %b %Y"):
            try:
                d = dt.datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def strip_ns(root):
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def fetch(feed):
    req = urllib.request.Request(feed["url"], headers={"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5"})
    for attempt in (1, 2):                            # one retry: a few feeds answer with an error page now and then
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                data = r.read()
            if data[:2] == b"\x1f\x8b":                  # some servers gzip even when not asked to
                data = gzip.decompress(data)
            raw = data.decode("utf-8", "replace").lstrip("\ufeff")
            if raw.lstrip()[:1] != "<":
                raise ValueError("not XML")
            break
        except Exception:
            if attempt == 2:
                raise
            time.sleep(2)
    # tolerate common feed defects: trailing junk after the root, HTML entities like &nbsp;
    m = list(re.finditer(r"</(rss|feed|rdf:RDF)>", raw))
    if m:
        raw = raw[: m[-1].end()]
    raw = re.sub(r"&(?!(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)", "&amp;", raw)
    raw = re.sub(r"^\s*<\?xml[^>]*\?>", "", raw)
    root = strip_ns(ET.fromstring(raw))
    items = []
    for it in root.iter("item"):                      # RSS 2.0
        link = text(it.find("link"))
        guid = text(it.find("guid")) or link
        items.append(dict(id=guid, title=text(it.find("title")), link=link,
                          published=parse_date(text(it.find("pubDate")) or text(it.find("date"))),
                          summary=text(it.find("description")) or text(it.find("encoded"))))
    for it in root.iter("entry"):                     # Atom
        link = ""
        for l in it.findall("link"):
            if l.get("rel", "alternate") == "alternate":
                link = l.get("href", ""); break
        items.append(dict(id=text(it.find("id")) or link, title=text(it.find("title")), link=link,
                          published=parse_date(text(it.find("published")) or text(it.find("updated"))),
                          summary=text(it.find("summary")) or text(it.find("content"))))
    for i in items:
        i["title"] = clean(i["title"], 200)
        i["summary"] = clean(i["summary"])
        i["source"] = feed["name"]
        i["kind"] = feed["kind"]
        i["key"] = hashlib.sha1((feed["url"] + "|" + (i["id"] or i["link"] or i["title"])).encode()).hexdigest()[:16]
        # same article seen through two different feeds is handled once
        i["lkey"] = "L" + hashlib.sha1(re.sub(r"[?&]utm_[^&#]*|#.*$", "", i["link"]).rstrip("/").lower().encode()).hexdigest()[:15] if i["link"] else None
        i["feed"] = feed
    return items


def wanted(item, feed):
    """Optional per-feed "include" regex on title and summary (used to keep broad blogs on topic)."""
    pat = feed.get("include")
    return not pat or bool(re.search(pat, item["title"] + " " + item["summary"], re.I))


def is_noise(item):
    t = item["title"]
    return bool(NOISE_RE.search(t)) and not KEEP.search(t)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"seen": {}, "initialized": [], "pending": [], "last_sent": None}


def save_state(s):
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=1, sort_keys=True)
        f.write("\n")


def post(items, note="", wake="batch"):
    url, secret = os.environ.get("WEBHOOK_URL"), os.environ.get("WEBHOOK_SECRET", "")
    if not url:
        raise SystemExit("WEBHOOK_URL not set")
    out = [dict({k: i[k] for k in ("title", "link", "source", "kind", "published_sast", "summary")},
                priority=i.get("priority", "minor")) for i in items]
    body = json.dumps({
        "type": "gaming_news_leads",
        "note": note,
        "sent_at_sast": now().astimezone(SAST).strftime("%Y-%m-%d %H:%M SAST"),
        "wake": wake,                                   # "immediate" (at least one big item) or "batch"
        "big_count": sum(1 for o in out if o["priority"] == "big"),
        "count": len(out),
        "items": out,
    }, ensure_ascii=False).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": "gaming-feed-watch", "X-Hub-Signature-256": sig})
    with urllib.request.urlopen(req, timeout=30) as r:
        print(f"POST {len(items)} items ({wake}, {sum(1 for o in out if o['priority'] == 'big')} big) -> HTTP {r.status}")
        return r.status


def gather(feeds):
    def one(f):
        try:
            return f, fetch(f), None
        except Exception as e:
            return f, [], f"{type(e).__name__}: {e}"
    with ThreadPoolExecutor(8) as ex:
        return list(ex.map(one, feeds))


def fmt(i):
    d = i["published"]
    i["published_sast"] = d.astimezone(SAST).strftime("%Y-%m-%d %H:%M SAST") if d else None
    i["published_ts"] = d.timestamp() if d else now().timestamp()
    return i


def main():
    mode = os.environ.get("MODE", "run")
    feeds = json.load(open(FEEDS_FILE))
    results = gather(feeds)
    t = now()
    for f, items, err in results:
        if err:
            print(f"WARN {f['name']}: {err}")

    if mode == "test":
        fresh = [fmt(i) for _, items, _ in results for i in items
                 if i["kind"] == "official" and i["published"] and not is_noise(i) and wanted(i, i["feed"])]
        fresh.sort(key=lambda i: i["published_ts"], reverse=True)
        return post(fresh[:2], note="Test delivery from gaming-feed-watch (2 real current items).")

    state = load_state()
    state.setdefault("big_wakes", {})
    last_run = state.get("last_run")
    rebaseline = bool(last_run) and mode != "seed" and t.timestamp() - last_run > REBASELINE_H * 3600
    if rebaseline:
        print(f"poller idle for over {REBASELINE_H} h: marking current items as seen without sending")
    new = []
    for f, items, err in results:
        if err or (mode == "seed" and f["url"] in state["initialized"]):
            continue                                   # seed mode only touches feeds that have not been baselined yet
        first_time = rebaseline or f["url"] not in state["initialized"]
        for i in items:
            if i["published"] and t - i["published"] > dt.timedelta(hours=MAX_AGE_H):
                continue                               # too old to ever send; not worth a state entry
            if i["key"] in state["seen"] or (i["lkey"] and i["lkey"] in state["seen"]):
                continue
            state["seen"][i["key"]] = int(t.timestamp())
            if i["lkey"]:
                state["seen"][i["lkey"]] = int(t.timestamp())
            if first_time:
                continue                               # baseline: existing items are never sent
            if not wanted(i, f):
                continue
            if is_noise(i):
                print(f"skip noise: {i['source']}: {i['title']}")
                continue
            i["priority"] = classify(i, f, t)
            new.append(fmt(i))
        if first_time and f["url"] not in state["initialized"]:
            state["initialized"].append(f["url"])
            print(f"baseline {f['name']}: {len(items)} items marked seen")

    if mode == "seed":
        state["last_run"] = int(t.timestamp())
        save_state(state)
        print(f"seeded: {len(state['seen'])} hashes, {len(state['initialized'])} feeds initialised")
        return
    if mode == "dry":
        for f, items, err in results:
            if not err:
                newest = max((i["published"] for i in items if i["published"]), default=None)
                print(f"OK {f['name']}: {len(items)} items, newest {newest.strftime('%Y-%m-%d') if newest else 'n/a'}")
        for i in new:
            print(f"NEW [{i['priority']}] {i['source']}: {i['title']}")
        return

    pending = state["pending"] + [{k: v for k, v in i.items() if k not in ("published", "feed", "lkey")} for i in new]
    cutoff = t.timestamp() - PENDING_MAX_AGE_H * 3600
    pending = [p for p in pending if p["published_ts"] >= cutoff]
    for p in pending:                                   # stale news no longer wakes anyone immediately
        if p.get("priority") == "big" and t.timestamp() - p["published_ts"] > BIG_MAX_AGE_H * 3600:
            p["priority"] = "minor"
    # big first, then official, then newest first
    pending.sort(key=lambda p: (p.get("priority") != "big", p["kind"] != "official", -p["published_ts"]))

    local = t.astimezone(SAST)
    today = local.strftime("%Y-%m-%d")
    state["big_wakes"] = {d: n for d, n in state["big_wakes"].items() if d >= (local - dt.timedelta(days=7)).strftime("%Y-%m-%d")}
    big_today = state["big_wakes"].get(today, 0)
    in_window = SEND_START <= local.hour < SEND_END
    last = state.get("last_sent")
    has_official = any(p["kind"] == "official" for p in pending)
    gap = MIN_GAP_MIN if has_official else SECONDARY_GAP_MIN
    gap_ok = not last or (t.timestamp() - last) >= gap * 60
    has_big = any(p.get("priority") == "big" for p in pending)
    big_ok = has_big and big_today < BIG_DAILY_CAP
    if pending and in_window and (gap_ok or big_ok):
        batch, rest = pending[:MAX_ITEMS], pending[MAX_ITEMS:]      # big items sort first; minors ride along
        immediate = big_ok and any(p.get("priority") == "big" for p in batch)
        if post(batch, wake="immediate" if immediate else "batch") < 300:
            pending = rest
            state["last_sent"] = int(t.timestamp())
            if immediate:
                state["big_wakes"][today] = big_today + 1
    else:
        print(f"no send: pending={len(pending)} big={has_big} in_window={in_window} gap_ok={gap_ok} big_today={big_today}/{BIG_DAILY_CAP}")
    state["pending"] = pending
    state["last_run"] = int(t.timestamp())

    keep_after = t.timestamp() - SEEN_KEEP_DAYS * 86400
    state["seen"] = {k: v for k, v in state["seen"].items() if v >= keep_after}
    save_state(state)


if __name__ == "__main__":
    sys.exit(0 if (main() or 0) < 400 else 1)
