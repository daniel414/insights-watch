#!/usr/bin/env python3
"""Probe (no webhook, no state writes): how to tell members-only vs public from a GitHub runner."""
import json, re, sys, urllib.request, urllib.error
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
IDS = sys.argv[1:] or ["z_O4cqnNHv0", "czT7so4Eo7s", "P3JB0CdCMdI", "ZE0YOy6-xq4", "2PoKzD_fWJQ"]

def get(url, data=None, headers=None):
    h = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9", "Cookie": "CONSENT=YES+1; SOCS=CAI"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, r.geturl(), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, url, e.read().decode("utf-8", "replace")[:300]
    except Exception as e:
        return 0, url, f"{type(e).__name__}: {e}"

def walk(o, key, out):
    if isinstance(o, dict):
        if key in o: out.append(o[key])
        for x in o.values(): walk(x, key, out)
    elif isinstance(o, list):
        for x in o: walk(x, key, out)

def innertube(ep, vid, client="WEB", ver="2.20261222.00.00"):
    body = json.dumps({"context": {"client": {"clientName": client, "clientVersion": ver, "hl": "en"}}, "videoId": vid}).encode()
    return get(f"https://www.youtube.com/youtubei/v1/{ep}?prettyPrint=false", body, {"Content-Type": "application/json"})

# channel /videos page badges
st, _, html = get("https://www.youtube.com/@benjaminjcowen/videos")
badges = {}
try:
    d = json.loads(re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S).group(1))
    items = []; walk(d, "lockupViewModel", items)
    for v in items:
        b = []; walk(v, "badgeViewModel", b)
        badges[v.get("contentId")] = [x.get("badgeText") for x in b]
    print(f"/videos page: HTTP {st}, {len(items)} items, members-badged: {[k for k, b in badges.items() if 'Members only' in b]}")
except Exception as e:
    print(f"/videos page: HTTP {st}, parse failed: {e}; sorry={'sorry' in html[:600]}")

st, _, rss = get("https://www.youtube.com/feeds/videos.xml?channel_id=UCRvqjQPSeaWn-uEx-w0XOIg")
rss_ids = dict(re.findall(r"<yt:videoId>([^<]+)</yt:videoId>.*?<published>([^<]+)</published>", rss, re.S)) if st == 200 else {}
print(f"RSS: HTTP {st}, {len(rss_ids)} entries")

for vid in IDS:
    print(f"== {vid}")
    st, final, w = get(f"https://www.youtube.com/watch?v={vid}&hl=en")
    m = re.search(r"ytInitialPlayerResponse\s*=\s*(\{.+?\});(?:var |</script>)", w, re.S)
    ps = {}
    if m:
        try: ps = json.loads(m.group(1)).get("playabilityStatus", {})
        except Exception: pass
    print(f"  watch page: HTTP {st} len={len(w)} sorry={'sorry/index' in w[:800] or 'sorry' in final} player={'yes' if m else 'no'} status={ps.get('status')} reason={ps.get('reason')}")
    st, _, o = get(f"https://www.youtube.com/oembed?format=json&url=https://www.youtube.com/watch?v={vid}")
    print(f"  oembed: HTTP {st}")
    for client, ver in (("WEB", "2.20261222.00.00"), ("TVHTML5", "7.20251201.00.00"), ("MWEB", "2.20261222.00.00")):
        st, _, p = innertube("player", vid, client, ver)
        try:
            pj = json.loads(p); ps = pj.get("playabilityStatus", {})
            print(f"  player[{client}]: HTTP {st} status={ps.get('status')} reason={ps.get('reason')}")
        except Exception:
            print(f"  player[{client}]: HTTP {st} body={p[:120]!r}")
    st, _, p = innertube("next", vid)
    try:
        pj = json.loads(p)
        vp = []; walk(pj, "videoPrimaryInfoRenderer", vp)
        pb = []
        if vp: walk(vp[0], "metadataBadgeRenderer", pb)
        styles = [b.get("style") for b in pb]
        cur = json.dumps(pj.get("currentVideoEndpoint", {}))
        print(f"  next[WEB]: HTTP {st} primary={len(vp)} primary_badges={styles} members_badge={'BADGE_STYLE_TYPE_MEMBERS_ONLY' in styles} id_match={vid in cur} bot={'not a bot' in p} microformat={'microformat' in pj}")
    except Exception:
        print(f"  next[WEB]: HTTP {st} body={p[:120]!r}")
    print(f"  listing badge: {badges.get(vid, 'not on first page')} | in RSS: {vid in rss_ids} {rss_ids.get(vid, '')}")
