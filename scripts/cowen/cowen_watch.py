#!/usr/bin/env python3
"""Ben Cowen new long-video watcher -> webhook notification.

Source 1 (primary): channel /videos tab (long uploads only; Shorts and streams live in other tabs).
  Only items with a real duration badge (e.g. 12:34) are kept -> skips LIVE / UPCOMING / PREMIERE.
Source 2 (fallback when the page fails): YouTube RSS (intermittently 404/500 since Dec 2025),
  Shorts filtered via /shorts/<id> (200 = Short, redirect = normal video).
Each new candidate is double-checked on its watch page (skip upcoming / live-now).

Members-only tracking (state/cowen-members.json):
  After a new video was POSTed, its access is classified. members-only (or unknown) videos are added
  to the tracking list. Every run re-checks the list; a tracked video that was confirmed members-only
  and is now public gets ONE webhook POST with "event": "now-public" and is removed after a 2xx.
  Entries tracked for more than MEMBERS_MAX_AGE_DAYS are dropped. Unknown results never change an entry.
  Access check: InnerTube /youtubei/v1/next (WEB) -> videoPrimaryInfoRenderer badges;
  BADGE_STYLE_TYPE_MEMBERS_ONLY = members, primary info without it = public. Bot walls / errors = unknown.

Env: COWEN_WEBHOOK_URL, COWEN_WEBHOOK_KEY (never printed), TEST_MODE (true/false), VIDEO_ID (optional).
State: state/cowen-seen.json (only modified in normal mode; a video is marked seen only after a 2xx POST).
"""
import json, os, re, sys
import xml.etree.ElementTree as ET
import urllib.request, urllib.error
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from common.yt import DUR_RE, HEALTH_FAIL_LIMIT, Health, fetch_initial_data, http_get, mask_secrets, now_utc, post_webhook, walk  # noqa: E402

CHANNEL_ID = "UCRvqjQPSeaWn-uEx-w0XOIg"   # @benjaminjcowen
VIDEOS_URL = "https://www.youtube.com/@benjaminjcowen/videos"
RSS_URL = f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}"
STATE = os.path.join(os.path.dirname(__file__), "..", "..", "state", "cowen-seen.json")
HEALTH = os.path.join(os.path.dirname(__file__), "..", "..", "state", "cowen-health.json")
MEMBERS = os.path.join(os.path.dirname(__file__), "..", "..", "state", "cowen-members.json")
MEMBERS_MAX_AGE_DAYS = 30
NEVER_TRACK = {"z_O4cqnNHv0"}   # already public and being processed by Social Ops; never track / never notify
INNERTUBE_NEXT = "https://www.youtube.com/youtubei/v1/next?prettyPrint=false"
INNERTUBE_WEB_VERSION = "2.20261222.00.00"
UA_NEXT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
SKIP_TITLE_PREFIXES = ("nfa live",)   # livestream replays are not new videos


def skip_title(title):
    return (title or "").strip().lower().startswith(SKIP_TITLE_PREFIXES)
SEED_EXTRA = ["H_JhpNaRPl8", "qWXGEl-ojx4", "-eKtrrN5P48", "se6UlLbDTEo",
              "aEd5onhPxUs", "FVcHFIPVI40", "s4U8s754p9w"]
MAX_POST_PER_RUN = 3


def from_videos_page():
    _, data = fetch_initial_data(VIDEOS_URL)
    items = []
    walk(data, "lockupViewModel", items)
    vids = []
    for v in items:
        vid = v.get("contentId")
        if not vid or v.get("contentType", "LOCKUP_CONTENT_TYPE_VIDEO") != "LOCKUP_CONTENT_TYPE_VIDEO":
            continue
        try:
            title = v["metadata"]["lockupMetadataViewModel"]["title"]["content"]
        except Exception:
            title = ""
        badges = []
        walk(v, "thumbnailBadgeViewModel", badges)
        texts = [b.get("text", "") for b in badges if isinstance(b, dict)]
        is_long_vod = any(DUR_RE.match(t or "") for t in texts)
        vids.append({"video_id": vid, "title": title, "eligible": is_long_vod and not skip_title(title), "badges": texts})
    if not vids:
        raise RuntimeError("no videos parsed from /videos page")
    return vids


def from_rss():
    st, xml = http_get(RSS_URL, tries=4)
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}
    root = ET.fromstring(xml)
    vids = []
    for e in root.findall("a:entry", ns):
        vid = e.findtext("yt:videoId", namespaces=ns)
        title = e.findtext("a:title", namespaces=ns) or ""
        pub = e.findtext("a:published", namespaces=ns) or ""
        code, _ = http_get(f"https://www.youtube.com/shorts/{vid}", tries=2, no_redirect=True)
        vids.append({"video_id": vid, "title": title, "published": pub, "eligible": code != 200 and not skip_title(title),
                     "badges": [f"shorts-check:{code}"]})
    return vids


def watch_info(vid):
    """Returns dict(published, upcoming, live_now, title) from the watch page (best effort)."""
    info = {"published": "", "upcoming": False, "live_now": False, "title": ""}
    try:
        _, html = http_get(f"https://www.youtube.com/watch?v={vid}", tries=2)
    except Exception as e:
        print(f"  watch page failed for {vid}: {e}")
        return info
    m = re.search(r'"(?:publishDate|uploadDate)":"([^"]+)"', html)
    if m:
        info["published"] = m.group(1)
    info["upcoming"] = '"isUpcoming":true' in html
    info["live_now"] = bool(re.search(r'"isLiveNow":true', html))
    m = re.search(r'<meta name="title" content="([^"]*)"', html)
    if m:
        import html as h
        info["title"] = h.unescape(m.group(1))
    return info


def rss_published(vid):
    """Fallback for 'published' when the watch page is bot-walled (RSS itself is flaky)."""
    try:
        _, xml = http_get(RSS_URL, tries=2)
        m = re.search(r"<yt:videoId>" + re.escape(vid) + r"</yt:videoId>.*?<published>([^<]+)</published>", xml, re.S)
        return m.group(1) if m else ""
    except Exception:
        return ""


def oembed_title(vid):
    try:
        _, txt = http_get(f"https://www.youtube.com/oembed?format=json&url=https://www.youtube.com/watch?v={vid}", tries=2)
        return json.loads(txt).get("title", "")
    except Exception:
        return ""


# ---------------------------------------------------------------- members-only tracking

def _parse_ts(s):
    if not s:
        return None
    s = str(s).strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def check_access(vid):
    """Classify a video as 'members', 'public' or 'unknown' via InnerTube next (WEB client).

    Works from datacenter IPs where the watch page / player endpoint / yt-dlp hit bot walls.
    'public' is returned only when the response has the video's primary info block for this id and
    that block has no members-only badge. Anything else (HTTP error, bot wall, missing primary info,
    id mismatch, unavailable video) is 'unknown' and must be retried later.
    Returns (status, title, detail).
    """
    body = json.dumps({"context": {"client": {"clientName": "WEB", "clientVersion": INNERTUBE_WEB_VERSION,
                                              "hl": "en", "gl": "US"}}, "videoId": vid}).encode()
    req = urllib.request.Request(INNERTUBE_NEXT, data=body, method="POST", headers={
        "Content-Type": "application/json", "User-Agent": UA_NEXT, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return "unknown", "", f"HTTP {e.code}"
    except Exception as e:  # noqa
        return "unknown", "", type(e).__name__
    try:
        data = json.loads(raw)
    except Exception:
        return "unknown", "", "non-JSON response"
    low = raw.lower()
    if "not a bot" in low:
        return "unknown", "", "bot wall"
    prim = []
    walk(data, "videoPrimaryInfoRenderer", prim)
    if not prim:
        return "unknown", "", "no videoPrimaryInfoRenderer (unavailable or unexpected response)"
    if vid not in json.dumps(data.get("currentVideoEndpoint", {})):
        return "unknown", "", "currentVideoEndpoint mismatch"
    info = prim[0]
    badges = []
    walk(info, "metadataBadgeRenderer", badges)
    t = info.get("title", {})
    title = t.get("simpleText") or "".join(r.get("text", "") for r in t.get("runs", []))
    if any(b.get("style") == "BADGE_STYLE_TYPE_MEMBERS_ONLY" for b in badges if isinstance(b, dict)):
        return "members", title, "members-only badge"
    return "public", title, "primary info without members-only badge"


def load_members():
    if not os.path.exists(MEMBERS):
        return {"tracking": []}
    with open(MEMBERS) as f:
        d = json.load(f)
    d.setdefault("tracking", [])
    return d


def save_members(d):
    d["tracking"] = sorted(d["tracking"], key=lambda e: e.get("video_id", ""))
    d["updated"] = now_utc()
    with open(MEMBERS, "w") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
        f.write("\n")


def track_new_video(members, vid, title, published):
    """After a new video was POSTed: add it to the tracking list if it is members-only or unknown."""
    if vid in NEVER_TRACK or any(e.get("video_id") == vid for e in members["tracking"]):
        return False
    status, t, detail = check_access(vid)
    print(f"  access {vid}: {status} ({detail})")
    if status == "public":
        return False
    members["tracking"].append({
        "video_id": vid, "title": title or t, "url": f"https://www.youtube.com/watch?v={vid}",
        "published": published or "", "tracked_since": now_utc(),
        "confirmed_members": status == "members", "last_status": status, "source": "cowen-watch"})
    print(f"  tracking {vid} for members->public ({status})")
    return True


def check_members(dry):
    """Re-check tracked members-only videos; POST event=now-public once when one turns public."""
    members = load_members()
    before = json.dumps(members["tracking"], sort_keys=True)
    keep, rc = [], 0
    now = datetime.now(timezone.utc)
    print(f"members tracking: {len(members['tracking'])} video(s)")
    for e in members["tracking"]:
        vid = e.get("video_id")
        if not vid or vid in NEVER_TRACK:
            print(f"  members: drop {vid} (excluded)")
            continue
        since = _parse_ts(e.get("tracked_since")) or _parse_ts(e.get("published"))
        if since and now - since > timedelta(days=MEMBERS_MAX_AGE_DAYS):
            print(f"  members: drop {vid} (tracked since {e.get('tracked_since')}, > {MEMBERS_MAX_AGE_DAYS} days)")
            continue
        status, t, detail = check_access(vid)
        print(f"  members: {vid} -> {status} ({detail}) | {e.get('title', '')[:60]}")
        if status == "members":
            e["confirmed_members"] = True
            e["last_status"] = "members"
            keep.append(e)
            continue
        if status != "public":
            keep.append(e)   # unknown: retry next run
            continue
        if not e.get("confirmed_members"):
            # Never seen as members-only (unknown when first detected, now public): the original
            # new-video webhook already covered it, so do not send now-public.
            print(f"  members: {vid} public but never confirmed members-only; removed without webhook")
            continue
        pub = rss_published(vid)
        payload = {"event": "now-public", "video_id": vid,
                   "title": t or e.get("title", ""),
                   "url": f"https://www.youtube.com/watch?v={vid}",
                   "published": e.get("published", ""),
                   "public_at": pub, "public_at_source": "rss" if pub else "unknown",
                   "detected_at": now_utc(), "test": False}
        if dry:
            print("  DRY RUN now-public payload: " + json.dumps(payload, ensure_ascii=False))
            keep.append(e)
            continue
        code = post_webhook(payload, "cowen-watch-gha")
        print(f"  webhook POST event=now-public video_id={vid} -> HTTP {code}")
        if 200 <= code < 300:
            continue   # removed from the list only after a 2xx
        keep.append(e)
        rc = 1
    members["tracking"] = keep
    if dry:
        print("  DRY RUN: members state not written")
    elif json.dumps(keep, sort_keys=True) != before:
        save_members(members)
    return rc, members


def post(payload):
    code = post_webhook(payload, "cowen-watch-gha")
    print(f"  webhook POST video_id={payload['video_id']} test={payload['test']} -> HTTP {code}")
    return code


def load_state():
    if not os.path.exists(STATE):
        return None
    with open(STATE) as f:
        return json.load(f)


def save_state(s):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    s["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    s["seen"] = sorted(set(s["seen"]))
    with open(STATE, "w") as f:
        json.dump(s, f, indent=2, ensure_ascii=False)
        f.write("\n")


def get_candidates():
    try:
        vids = from_videos_page()
        print(f"source=/videos page, {len(vids)} items")
        return vids
    except Exception as e:
        print(f"/videos page failed ({e}); falling back to RSS")
    try:
        vids = from_rss()
    except Exception as e:
        print(f"RSS fallback failed ({e}); retrying in 5s")
        import time; time.sleep(5)
        vids = from_rss()
    print(f"source=RSS, {len(vids)} items")
    return vids


def main():
    mask_secrets()
    test = os.environ.get("TEST_MODE", "false").lower() == "true"
    dry = os.environ.get("DRY_RUN", "false").lower() == "true"
    want = (os.environ.get("VIDEO_ID") or "").strip()

    if dry and not test:
        # Dry run: only re-check the members list and print any now-public payload; no POST, no state writes.
        print("DRY RUN: members tracking check only")
        rc, _ = check_members(dry=True)
        return rc

    if test:
        vid = want
        title = ""
        if not vid:
            vids = [v for v in get_candidates() if v["eligible"]]
            vid, title = vids[0]["video_id"], vids[0]["title"]
        info = watch_info(vid)
        payload = {"video_id": vid, "title": title or info["title"] or oembed_title(vid),
                   "url": f"https://www.youtube.com/watch?v={vid}",
                   "published": info["published"] or rss_published(vid), "detected_at": now_utc(), "test": True}
        print(f"TEST MODE: {payload['video_id']} | {payload['title']} (state untouched)")
        code = post(payload)
        return 0 if 200 <= code < 300 else 1

    health = Health(HEALTH)
    listing_rc = 0
    vids = None
    try:
        vids = get_candidates()
    except Exception as e:
        n = health.fail("cowen", e)
        health.save()
        if n >= HEALTH_FAIL_LIMIT:
            print(f"::error::cowen: both /videos and RSS failed {n} runs in a row")
            listing_rc = 1
    if vids is not None:
        health.ok("cowen")
        health.save()
        listing_rc = check_new(vids)
    # Members-only tracking runs every time, even if the channel listing failed.
    members_rc, _ = check_members(dry=False)
    return listing_rc or members_rc


def check_new(vids):
    for v in vids[:10]:
        print(f"  {v['video_id']} eligible={v['eligible']} badges={v['badges']} | {v['title'][:70]}")
    state = load_state()
    if state is None:
        seen = set(SEED_EXTRA) | {v["video_id"] for v in vids}
        save_state({"seen": list(seen)})
        print(f"FIRST RUN: seeded state with {len(seen)} ids, nothing posted")
        return 0

    seen = set(state.get("seen", []))
    new = [v for v in vids if v["eligible"] and v["video_id"] not in seen]
    # Non-eligible items (Shorts/live/upcoming) are not marked seen: an upcoming premiere that
    # later becomes a normal VOD will still trigger once.
    if not new:
        print("no new long videos")
        return 0
    new.reverse()  # oldest first
    changed = False
    rc = 0
    members = load_members()
    members_changed = False
    for v in new[:MAX_POST_PER_RUN]:
        info = watch_info(v["video_id"])
        if skip_title(info["title"]):
            print(f"  skip {v['video_id']} (livestream replay: {info['title'][:40]})")
            continue
        if info["upcoming"] or info["live_now"]:
            print(f"  skip {v['video_id']} (upcoming/live now), will retry later")
            continue
        payload = {"video_id": v["video_id"], "title": v["title"] or info["title"] or oembed_title(v["video_id"]),
                   "url": f"https://www.youtube.com/watch?v={v['video_id']}",
                   "published": v.get("published") or info["published"] or rss_published(v["video_id"]),
                   "detected_at": now_utc(), "test": False}
        print(f"NEW: {payload['video_id']} | {payload['title']}")
        code = post(payload)
        if 200 <= code < 300:
            seen.add(v["video_id"])
            changed = True
            try:
                if track_new_video(members, v["video_id"], payload["title"], payload["published"]):
                    members_changed = True
            except Exception as e:  # noqa
                print(f"::warning::members tracking failed for {v['video_id']}: {type(e).__name__}")
        else:
            rc = 1
    if changed:
        state["seen"] = list(seen)
        save_state(state)
    if members_changed:
        save_members(members)
    return rc


if __name__ == "__main__":
    sys.exit(main())
