#!/usr/bin/env python3
"""Weekly scan: Steam -> data.json. No Notion needed.

What one run does:
  1. Re-reads Steam follower counts (weekly for active games, about monthly for older ones).
  2. Updates status changes (demo live, Early Access, released, date slipped).
  3. Reads the Steam lists in the methodology and collects games not in the library yet.
  4. Checks each new game against its Steam data, followers and reviews.
  5. Judges them:
       - with ANTHROPIC_API_KEY set: Claude applies the methodology and writes Type,
         Reference, Mobile PvP angle and Tags;
       - without it: the top candidates are added as Type "To review", with the Steam
         description as Reference, for a person to judge.
  6. Adds up to 10 layout/mechanic finds and 5 Theme & art finds per week.

The scan never deletes rows and never rewrites Reference, Mobile PvP angle, Tags or Starred.

Standard library only.

Environment:
  ANTHROPIC_API_KEY  optional; turns on the AI review
  CLAUDE_MODEL       model for the AI review (default claude-sonnet-5-5)
  SCAN_MAX_CHECKS    new candidates checked per run (default 60)

Usage:
  python3 scan.py             # normal run
  python3 scan.py --dry-run   # print what would change, write nothing
"""
import argparse
import datetime as dt
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data.json"
SEEN = ROOT / "scan_seen.json"   # games already judged and skipped, so they are not re-read weekly

# ---------------------------------------------------------------- methodology (edit here)

MAX_MECHANIC = 10        # layout / mechanic finds added per week
MAX_THEME = 5            # Theme & art finds added per week
THEME_MIN_FOLLOWERS = 10_000
LIST_SIZE = 25           # games read from the top of each Steam list
MAX_CHECKS = int(os.environ.get("SCAN_MAX_CHECKS", "60"))
PAUSE = 1.3              # seconds between Steam calls (keeps under Steam's rate limit)

# Battle-relevant tags: name -> Steam tag id (ids are re-checked against Steam at run time)
TAGS = {
    "Strategy": 9, "Auto Battler": 1084988, "Tower Defense": 1645,
    "Roguelike Deckbuilder": 1091588, "RTS": 1676, "Card Battler": 791774,
    "Turn-Based Tactics": 14139, "Base Building": 7332, "Party Game": 7178,
    "Action Roguelike": 42804, "Board Game": 1770,
}
INDIE_TAG = ("Indie", 492)
INDIE_LISTS = {  # Steam search filter -> label
    "popularnew": "Indie trending new releases", "topsellers": "Indie top sellers",
    "popularwishlist": "Indie most wishlisted", "comingsoon": "Indie upcoming",
}
# Publisher watchlist. Names must match the publisher name on Steam exactly. Add more here.
PUBLISHERS = ["Hooded Horse", "Raw Fury", "Devolver Digital", "Klei Entertainment", "Polden Publishing"]

TYPES = ["Visual & layout", "PvP mechanic", "Layout + mechanic", "Theme & art"]
REVIEW_TYPE = "To review"
STATUS_RANK = {"Upcoming": 0, "Demo": 1, "Early Access": 2, "Released": 3}

MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")

METHODOLOGY = """You curate a reference library of Steam games worth borrowing from for mobile PvP battle games.

Types:
- "Visual & layout": a battlefield or screen layout, camera or art direction that could frame a mobile battle game. E.g. a side-on lane with interactive terrain, a one-screen island, stacked floors, a 3x3 grid, a moving base.
- "PvP mechanic": a rule, resource or interaction that could anchor a mobile PvP game. E.g. drafting, deploy and lane systems, positioning, counters, tempo and economy, simultaneous turns, chance devices.
- "Layout + mechanic": has both, a new layout and a PvP mechanic worth borrowing.
- "Theme & art": a breakout indie that isn't PvP material itself, but has a setting, premise or art style that could wrap a mobile battle game.

Rules:
- Layout and mechanic finds must name something specifically new. Skip: genre-standard games, pure narrative, atmosphere-only horror, precision real-time input that won't simplify for touch, and sequels that inherit their core unchanged.
- Theme & art finds need at least 10,000 Steam followers, a breakout in the last ~12 months (unreleased, or released within 12 months), and an ad-safe theme.
- Novelty is judged against the whole library below, not against any single game. If the library already holds the same idea, skip.
- Only use facts given to you. Do not invent numbers or features.
- Most candidates should be skipped. When unsure, skip."""


def log(msg):
    print(msg, flush=True)


# ---------------------------------------------------------------- http

def fetch(url, headers=None, data=None, retries=3):
    """GET (or POST when data is given) and return the body as text. Raises on failure."""
    hdrs = {"User-Agent": "Mozilla/5.0 (scout-feed weekly scan)", **(headers or {})}
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and attempt < retries - 1:
                time.sleep(8 * (attempt + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < retries - 1:
                time.sleep(4)
                continue
            raise


def fetch_json(url, **kw):
    return json.loads(fetch(url, **kw))


# ---------------------------------------------------------------- Steam

def steam_tag_ids():
    """Tag name -> id, checked against Steam's own tag list; falls back to the ids above."""
    wanted = {**TAGS, INDIE_TAG[0]: INDIE_TAG[1]}
    try:
        live = {t["name"].lower(): int(t["tagid"])
                for t in fetch_json("https://store.steampowered.com/tagdata/populartags/english")}
        for name in wanted:
            if name.lower() in live:
                wanted[name] = live[name.lower()]
    except Exception as e:  # noqa: BLE001
        log(f"  tag list not readable ({e}); using built-in tag ids")
    return wanted


def steam_search(**params):
    """Top of a Steam store list -> [(app_id, name)], in list order."""
    q = {"query": "", "start": 0, "count": LIST_SIZE, "category1": 998, "infinite": 1,
         "cc": "us", "l": "english", **params}
    res = fetch_json("https://store.steampowered.com/search/results/?" + urllib.parse.urlencode(q))
    out, seen = [], set()
    body = res.get("results_html") or ""
    for m in re.finditer(r'<a\b[^>]*\bdata-ds-appid="(\d+)"[^>]*>([\s\S]*?)</a>', body):
        t = re.search(r'<span class="title">([\s\S]*?)</span>', m.group(2))
        app_id = int(m.group(1))
        if app_id not in seen:
            seen.add(app_id)
            out.append((app_id, html.unescape(t.group(1)).strip() if t else ""))
    for it in res.get("items") or []:  # older response shape
        m = re.search(r"/apps/(\d+)/", it.get("logo") or "")
        if m and int(m.group(1)) not in seen:
            seen.add(int(m.group(1)))
            out.append((int(m.group(1)), it.get("name") or ""))
    return out


def steam_details(app_id):
    """Store data for one app, or None when Steam has none. Raises on network errors."""
    url = f"https://store.steampowered.com/api/appdetails?appids={app_id}&l=english&cc=us"
    entry = (fetch_json(url) or {}).get(str(app_id)) or {}
    return entry.get("data") if entry.get("success") else None


def steam_followers(app_id):
    """Follower count = members of the game's Steam community hub. None if unreadable."""
    try:
        xml = fetch(f"https://steamcommunity.com/games/{app_id}/memberslistxml/?xml=1")
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"<memberCount>(\d+)</memberCount>", xml)
    return int(m.group(1)) if m else None


def steam_reviews(app_id):
    """(total reviews, % positive) or None."""
    try:
        s = fetch_json(f"https://store.steampowered.com/appreviews/{app_id}"
                       "?json=1&language=all&purchase_type=all&num_per_page=0").get("query_summary") or {}
    except Exception:  # noqa: BLE001
        return None
    total = s.get("total_reviews") or 0
    return (total, round(100 * (s.get("total_positive") or 0) / total)) if total else None


def parse_release(d):
    """Steam release date -> ISO date when it is a full date, else 'TBA' or Steam's own text."""
    text = ((d.get("release_date") or {}).get("date") or "").strip()
    for f in ("%b %d, %Y", "%d %b, %Y", "%B %d, %Y", "%d %B, %Y", "%b %d %Y", "%d %b %Y"):
        try:
            return dt.datetime.strptime(text, f).date().isoformat()
        except ValueError:
            pass
    if not text or re.search(r"announced|coming soon|tba", text, re.I):
        return "TBA"
    return text  # e.g. "Q1 2027", "2027"


def status_of(d):
    if (d.get("release_date") or {}).get("coming_soon"):
        return "Demo" if d.get("demos") else "Upcoming"
    if any(str(g.get("id")) == "70" or g.get("description") == "Early Access" for g in d.get("genres") or []):
        return "Early Access"
    return "Released"


def is_iso(s):
    return bool(s) and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(s)[:10]))


def days_since(iso, today):
    return (today - dt.date.fromisoformat(str(iso)[:10])).days


def nice_date(d):
    return f"{d.day} {d.strftime('%b %Y')}"


# ---------------------------------------------------------------- 1 + 2: refresh the library

def is_active(row, today):
    if row.get("status") in ("Upcoming", "Demo", "Early Access") or row.get("type") == "Theme & art":
        return True
    return is_iso(row.get("release")) and days_since(row["release"], today) <= 183


def refresh(rows, today):
    readings = status_changes = fails = 0
    followers_on = True
    for row in rows:
        if not row.get("app_id"):
            continue
        app_id = int(row["app_id"])

        last = row.get("followers_checked")
        due = not is_iso(last) or days_since(last, today) >= (6 if is_active(row, today) else 27)
        if followers_on and due:
            new = steam_followers(app_id)
            time.sleep(PAUSE)
            if new is None:
                fails += 1
                if fails >= 8:  # Steam is refusing us; stop asking this run
                    followers_on = False
                    log("  follower readings stopped: Steam did not answer 8 times in a row")
            else:
                fails = 0
                old = row.get("followers")
                if old and new < old * 0.8:
                    log(f"  bad follower read skipped: {row['game']} {old} -> {new}")
                else:
                    if old is not None and is_iso(last):
                        row["prev_followers"], row["prev_checked"] = old, last
                    row["followers"], row["followers_checked"] = new, today.isoformat()
                    readings += 1

        if row.get("status") != "Released":
            try:
                d = steam_details(app_id)
            except Exception:  # noqa: BLE001
                d = None
            time.sleep(PAUSE)
            if d:
                new_status, new_release = status_of(d), parse_release(d)
                if STATUS_RANK.get(new_status, -1) > STATUS_RANK.get(row.get("status"), -1):
                    log(f"  status: {row['game']} {row.get('status')} -> {new_status}")
                    row["status"] = new_status
                    status_changes += 1
                if is_iso(new_release) and new_release != row.get("release"):
                    log(f"  release date: {row['game']} {row.get('release')} -> {new_release}")
                    row["release"] = new_release
                    status_changes += 1
    log(f"refresh: {readings} follower readings, {status_changes} status/date changes")
    return readings + status_changes


# ---------------------------------------------------------------- 3: collect candidates

def norm(name):
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def collect(rows, seen):
    """Games on the methodology's Steam lists that are not in the library or already skipped."""
    ids = steam_tag_ids()
    lists = []  # (pool, label, search params)
    for tag in TAGS:
        lists.append(("battle", f"Most wishlisted: {tag}", {"tags": ids[tag], "filter": "popularwishlist"}))
    for pub in PUBLISHERS:
        lists.append(("battle", f"Publisher watchlist: {pub}", {"publisher": pub, "sort_by": "Released_DESC"}))
    for flt, label in INDIE_LISTS.items():
        lists.append(("indie", label, {"tags": ids[INDIE_TAG[0]], "filter": flt}))

    known_ids = {int(r["app_id"]) for r in rows if r.get("app_id")} | {int(k) for k in seen}
    known_names = {norm(r.get("game")) for r in rows}
    found = {}
    for pool, label, params in lists:
        try:
            hits = steam_search(**params)
        except Exception as e:  # noqa: BLE001
            log(f"  list failed: {label}: {e}")
            hits = []
        time.sleep(PAUSE)
        fresh = 0
        for rank, (app_id, name) in enumerate(hits):
            if app_id in known_ids or norm(name) in known_names:
                continue
            c = found.setdefault(app_id, {"app_id": app_id, "name": name, "pool": pool, "rank": rank, "sources": []})
            c["sources"].append(label)
            c["rank"] = min(c["rank"], rank)
            if pool == "battle":
                c["pool"] = "battle"
            fresh += 1
        log(f"  {label}: {len(hits)} games, {fresh} not in the library")
    return sorted(found.values(), key=lambda c: (c["rank"], -len(c["sources"])))


# ---------------------------------------------------------------- 4: check candidates

def strip_html(s):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def check(c, today, seen):
    """Fill a candidate with Steam data. Returns False when it should not go further."""
    app_id = c["app_id"]
    try:
        d = steam_details(app_id)
    except Exception as e:  # noqa: BLE001 - network trouble: try again next week
        log(f"  could not read {c['name']} ({app_id}): {e}")
        return False
    time.sleep(PAUSE)
    if not d or d.get("type") != "game":
        seen[str(app_id)] = {"name": c["name"], "date": today.isoformat(), "reason": "not a game on Steam"}
        return False
    if {3, 4} & set((d.get("content_descriptors") or {}).get("ids") or []):
        seen[str(app_id)] = {"name": c["name"], "date": today.isoformat(), "reason": "adult content (not ad-safe)"}
        return False
    c.update(
        name=d.get("name") or c["name"], status=status_of(d), release=parse_release(d),
        publisher=d.get("publishers") or [], developer=", ".join(d.get("developers") or []),
        short=strip_html(d.get("short_description")), about=strip_html(d.get("about_the_game"))[:1500],
        genres=[g.get("description") for g in d.get("genres") or []],
        categories=[x.get("description") for x in d.get("categories") or []],
    )
    c["followers"] = steam_followers(app_id)
    time.sleep(PAUSE)
    c["reviews"] = steam_reviews(app_id) if c["status"] in ("Released", "Early Access") else None
    time.sleep(PAUSE)
    return True


def theme_ok(c, today):
    """The numbers a Theme & art find needs. (Units sold and peak players can't be read here.)"""
    recent = not is_iso(c.get("release")) or days_since(c["release"], today) <= 365
    return (c.get("followers") or 0) >= THEME_MIN_FOLLOWERS and recent


def signal_text(c, today):
    parts = []
    if c.get("followers") is not None:
        parts.append(f"{c['followers']:,} followers ({nice_date(today)})")
    if c.get("reviews") and c["reviews"][0] >= 10:
        parts.append(f"{c['reviews'][1]}% of {c['reviews'][0]:,} reviews positive")
    if c.get("status") == "Demo":
        parts.append("public demo")
    return "; ".join(parts)


def make_row(c, today, type_, reference, angle, tags):
    return {
        "game": c["name"], "type": type_, "status": c["status"], "release": c["release"],
        "publisher": c["publisher"], "developer": c["developer"],
        "reference": reference, "angle": angle, "tags": tags, "signal": signal_text(c, today),
        "steam": f"https://store.steampowered.com/app/{c['app_id']}/", "app_id": c["app_id"],
        "found_via": "Weekly scan", "followers": c.get("followers"),
        "followers_checked": today.isoformat() if c.get("followers") is not None else None,
        "prev_followers": None, "prev_checked": None, "starred": False,
        "added": today.isoformat(), "notion": None,
        "scan_pool": c["pool"], "scan_lists": c["sources"],
    }


# ---------------------------------------------------------------- 5: judge

def claude_judge(batch, rows, tag_vocab):
    """Ask Claude to apply the methodology. Returns {app_id: verdict dict}."""
    library = "\n".join(f"- {r.get('game')} [{r.get('type')}]: {(r.get('reference') or '')[:160]}" for r in rows)
    cands = [{
        "app_id": c["app_id"], "name": c["name"], "status": c["status"], "release": c["release"],
        "publisher": c["publisher"], "developer": c["developer"], "followers": c.get("followers"),
        "reviews": f"{c['reviews'][1]}% of {c['reviews'][0]} positive" if c.get("reviews") else None,
        "genres": c["genres"], "categories": c["categories"], "found_on": c["sources"],
        "steam_description": c["short"], "steam_about": c["about"],
    } for c in batch]
    user = (
        f"LIBRARY ({len(rows)} games already kept):\n{library}\n\n"
        f"TAGS you may use (1 to 3 per game, only from this list): {', '.join(tag_vocab)}\n\n"
        f"CANDIDATES:\n{json.dumps(cands, ensure_ascii=False, indent=1)}\n\n"
        "Judge every candidate. Reply with ONLY a JSON array, one object per candidate:\n"
        '{"app_id": 123, "verdict": "add" or "skip", "type": one of the four types (only for add), '
        '"reference": "1-2 sentences: what exactly is worth borrowing, concrete" (only for add), '
        '"angle": "1 sentence: how it becomes a mobile PvP battle game" (only for add; for Theme & art, how the theme could wrap one), '
        '"tags": [..] (only for add), "reason": "short reason for the verdict"}'
    )
    body = json.dumps({"model": MODEL, "max_tokens": 4000, "system": METHODOLOGY,
                       "messages": [{"role": "user", "content": user}]}).encode()
    res = fetch_json("https://api.anthropic.com/v1/messages", data=body, headers={
        "x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01",
        "content-type": "application/json"})
    text = "".join(b.get("text", "") for b in res.get("content") or [] if b.get("type") == "text")
    m = re.search(r"\[[\s\S]*\]", text)
    verdicts = json.loads(m.group(0)) if m else []
    return {int(v["app_id"]): v for v in verdicts if isinstance(v, dict) and str(v.get("app_id", "")).isdigit()}


def used_this_week(rows, today):
    """Finds the scan already added in the last 6 days, so a second run does not add more."""
    mech = theme = 0
    for r in rows:
        if r.get("found_via") == "Weekly scan" and is_iso(r.get("added")) and days_since(r["added"], today) < 6:
            if r.get("type") == "Theme & art" or (r.get("type") == REVIEW_TYPE and r.get("scan_pool") == "indie"):
                theme += 1
            else:
                mech += 1
    return mech, theme


def find_new(rows, seen, today):
    mech_used, theme_used = used_this_week(rows, today)
    mech_left, theme_left = max(0, MAX_MECHANIC - mech_used), max(0, MAX_THEME - theme_used)
    if not mech_left and not theme_left:
        log("new finds: this week's quota is already used")
        return []

    cands = collect(rows, seen)
    log(f"{len(cands)} new candidates on the lists; checking up to {MAX_CHECKS}")
    checked = [c for c in cands[:MAX_CHECKS] if check(c, today, seen)]
    checked.sort(key=lambda c: -(c.get("followers") or 0))
    log(f"{len(checked)} candidates passed the Steam checks")

    added = []
    use_ai = bool(os.environ.get("ANTHROPIC_API_KEY"))
    tag_vocab = sorted({t for r in rows for t in r.get("tags") or []})

    if use_ai:
        log(f"AI review on ({MODEL})")
        for i in range(0, len(checked), 8):
            if not mech_left and not theme_left:
                break
            batch = checked[i:i + 8]
            try:
                verdicts = claude_judge(batch, rows + added, tag_vocab)
            except Exception as e:  # noqa: BLE001
                log(f"  AI review failed ({e}); the rest is added as '{REVIEW_TYPE}'")
                use_ai, checked = False, checked[i:]
                break
            for c in batch:
                v = verdicts.get(c["app_id"])
                if not v:
                    continue  # no verdict: try again next week
                reason = (v.get("reason") or "")[:200]
                if v.get("verdict") != "add" or v.get("type") not in TYPES:
                    seen[str(c["app_id"])] = {"name": c["name"], "date": today.isoformat(), "reason": reason or "skipped"}
                    log(f"  skip  {c['name']}: {reason}")
                    continue
                is_theme = v["type"] == "Theme & art"
                if is_theme and not theme_ok(c, today):
                    seen[str(c["app_id"])] = {"name": c["name"], "date": today.isoformat(),
                                              "reason": "Theme & art without the required numbers"}
                    log(f"  skip  {c['name']}: Theme & art without the required numbers")
                    continue
                if (theme_left if is_theme else mech_left) <= 0:
                    continue  # good find, quota full: stays for next week
                tags = [t for t in v.get("tags") or [] if t in tag_vocab][:3]
                added.append(make_row(c, today, v["type"], (v.get("reference") or c["short"]).strip(),
                                      (v.get("angle") or "").strip(), tags))
                if is_theme:
                    theme_left -= 1
                else:
                    mech_left -= 1
                log(f"  ADD   {c['name']} [{v['type']}]")

    if not use_ai:
        log(f"AI review off: top candidates are added as '{REVIEW_TYPE}'")
        done = {r["app_id"] for r in added}
        for c in checked:
            if c["app_id"] in done:
                continue
            if c["pool"] == "indie":
                if theme_left <= 0 or not theme_ok(c, today):
                    continue
                theme_left -= 1
            else:
                if mech_left <= 0:
                    continue
                mech_left -= 1
            added.append(make_row(c, today, REVIEW_TYPE, c["short"], "", []))
            log(f"  ADD   {c['name']} [{REVIEW_TYPE}, {c['pool']}]")
    return added


# ---------------------------------------------------------------- main

def save_json(path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    json.loads(tmp.read_text(encoding="utf-8"))  # make sure it reads back before replacing
    tmp.replace(path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="write nothing")
    args = ap.parse_args()

    today = dt.datetime.now(dt.timezone.utc).date()
    rows = json.loads(DATA.read_text(encoding="utf-8"))
    before = len(rows)
    try:
        seen = json.loads(SEEN.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        seen = {}
    log(f"scan {today}: {before} games in the library, {len(seen)} skipped before")

    try:
        refresh(rows, today)
    except Exception as e:  # noqa: BLE001 - one phase failing must not lose the other
        log(f"refresh stopped early: {e}")

    added = []
    try:
        added = find_new(rows, seen, today)
    except Exception as e:  # noqa: BLE001
        log(f"new-finds step stopped early: {e}")
    rows += added
    log(f"scan done: {len(added)} new finds, library now {len(rows)}")

    if args.dry_run:
        log("dry run: nothing written")
        return
    if len(rows) < before:  # safety net: the scan must never shrink the library
        log("refusing to write: library would shrink")
        return
    save_json(DATA, rows)
    save_json(SEEN, seen)


if __name__ == "__main__":
    main()
