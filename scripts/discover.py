#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Incremental place discovery: evidence since the last successful scan becomes review candidates.

Each source keeps its own last-success cursor; a scan reads [cursor - overlap, now)
(never before the first run's --since floor), dedupes on stable source IDs, and in
ONE transaction stores new candidates and advances every cursor. Any source error
aborts the whole scan before a write. Read-only toward soma.

Sources: imessage (imsg; Maps links + saved-place names), photos (osxphotos, by
library add time), owntracks (location stream stays), location_visits, location_uber.
Been places are skipped: a revisit changes neither status nor the earliest date.

State: $PLACES_SYNC_STATE, else $XDG_STATE_HOME/places-sync (discovery.db, config.json).
config.json (optional): {"timezone": "<IANA>", "photo_devices": ["<camera model>", ...]}.
GOOGLE_PLACES_API_KEY (optional) resolves unsaved venues; without it they stay unresolved.

Usage:
  discover.py scan [--since ISO] [--overlap-hours 48] [--dry-run]
  discover.py scan --window START END [--dry-run]   # one-off backfill; cursors untouched
  discover.py pending [--json]
  discover.py answer ID [ID ...] --visit yes|no|unsure [--venue yes|no] [--branch yes|no]
                     [--date YYYY-MM-DD|unknown] [--note TEXT] [--replace]
  discover.py confirmed      # JSON for `recover_been.py --discovered FILE`
"""

import argparse
import datetime
import itertools
import json
import os
import re
import sqlite3
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from recover_been import dist_m, norm_addr
from resolve_place import cid_from_url

SOURCES = ("imessage", "photos", "owntracks", "location_visits", "location_uber")
LIMIT = 1_000_000  # imsg row limit; a full page means possibly capped -> fail
RADIUS_M = 60
STAY_MIN_S = 20 * 60
# ponytail: stays over 4 h are treated as sleep/home and never become new-venue
# guesses; add configurable ignore zones if that heuristic misfires.
STAY_NEW_VENUE_MAX_S = 4 * 3600
SKIP_TAGS = {"transit", "parking", "bicimad"}
GENERIC_NAMES = {"dropped pin"}
GOOGLE = re.compile(
    r"maps\.app\.goo\.gl|goo\.gl/maps|google\.[a-z.]+/maps|maps\.google\."
)
APPLE = re.compile(r"maps\.apple")
URL = re.compile(r"https?://[^\s<>\"']+")
SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors(source TEXT PRIMARY KEY, floor TEXT NOT NULL,
  scanned_through TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, started_at TEXT NOT NULL,
  windows TEXT NOT NULL, found INTEGER NOT NULL, new INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS candidates(id TEXT PRIMARY KEY, source TEXT NOT NULL,
  ref TEXT NOT NULL, place_id TEXT, target TEXT NOT NULL, observed_at TEXT,
  proposed_date TEXT, confidence TEXT NOT NULL, cue TEXT, first_run INTEGER NOT NULL,
  last_run INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS dispositions(candidate_id TEXT PRIMARY KEY REFERENCES candidates(id),
  visit TEXT NOT NULL, venue TEXT, branch TEXT, date TEXT, note TEXT, decided_at TEXT NOT NULL);
"""


def iso(dt):
    dt = dt.astimezone(datetime.UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse(ts):
    """ISO-8601 or DuckDB 'YYYY-MM-DD HH:MM:SS'; a naive time is UTC."""
    dt = datetime.datetime.fromisoformat(str(ts))
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.UTC)


def state_dir():
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(os.environ.get("PLACES_SYNC_STATE") or Path(base) / "places-sync")


def open_db():
    state_dir().mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(state_dir() / "discovery.db")
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def config():
    path = state_dir() / "config.json"
    return json.loads(path.read_text()) if path.exists() else {}


def run(cmd):
    out = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if out.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed: {out.stderr[-300:]}")
    return out.stdout


def rows(text, what):
    """A JSON array of objects, or fail: malformed output is never an empty source."""
    data = json.loads(text)
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise RuntimeError(f"{what} did not return a JSON array of objects")
    return data


def ndjson(text, what):
    return rows(
        "[" + ",".join(line for line in text.splitlines() if line.strip()) + "]", what
    )


def archive(sql):
    return rows(run(["soma", "archive", "query", "--raw", sql]), "archive query")


def norm(text):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def dictionary():
    try:
        return {w.strip().lower() for w in open("/usr/share/dict/words")}
    except OSError:
        return None  # no dictionary: single-word names are too ambiguous to match


# --- targets -----------------------------------------------------------------


def target_of(place):
    return {
        "id": place["id"],
        "name": place["name"],
        "address": place.get("address"),
        "status": place["status"],
        "lat": place.get("lat"),
        "lon": place.get("lon"),
        "new": False,
    }


def nearby_places(places, lat, lon, radius):
    hits = [
        (dist_m(lat, lon, p["lat"], p["lon"]), p)
        for p in places
        if p.get("lat") is not None
        and not set(json.loads(p.get("place_type_ids") or "[]")) & SKIP_TAGS
    ]
    return sorted((h for h in hits if h[0] <= radius), key=lambda h: h[0])


def resolver():
    if not os.environ.get("GOOGLE_PLACES_API_KEY"):
        return None
    import resolve_place

    return resolve_place


def new_target(name=None, address=None, lat=None, lon=None, cid=None, rp=None):
    """An unsaved venue. With a Places key, resolve it (CID first, else a
    coordinate-biased search verified by distance); otherwise keep it unresolved."""
    target = {
        "id": None,
        "name": name,
        "address": address,
        "lat": lat,
        "lon": lon,
        "cid": cid,
        "new": True,
    }
    if rp is None:
        return target
    found = rp.enrich(cid, {}) if cid else None
    if found and found.get("_error") not in (
        None,
        "NOT_FOUND",
        "ZERO_RESULTS",
        "INVALID_REQUEST",
        "IDENTITY_CHANGED",
    ):
        raise RuntimeError(f"Place resolution failed: {found['_error']}")
    if found and "_error" not in found:
        return dict(
            target,
            id=found["id"],
            name=found["name"],
            address=found["address"],
            lat=found["lat"],
            lon=found["lon"],
        )
    if cid:
        return dict(target, lookup_error=(found or {}).get("_error", "UNRESOLVED"))
    if lat is not None:
        options = rp.search_near(lat, lon, name)
        if options:
            best = options[0]
            return dict(
                target,
                id=best["id"],
                name=best["name"],
                address=best["address"],
                lat=best["lat"],
                lon=best["lon"],
                alternatives=options[1:3],
            )
    return target


def urls(text):
    """Links in a message, without the sentence punctuation that follows them."""
    return [u.rstrip(".,;:!?)]}") for u in URL.findall(text)]


def expand(url):
    """The redirect target, or None for a dead link (HTTP 4xx other than 429):
    a permanent 4xx would otherwise block every later scan of that message."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.url
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500 and e.code != 429:
            print(f"skipping dead link (HTTP {e.code}): {url}", file=sys.stderr)
            return None
        raise


def map_target(url, places, by_cid, rp):
    if GOOGLE.search(url):
        final = url if cid_from_url(url) else expand(url)
        cid = final and cid_from_url(final)
        if not cid:
            return None
        if cid in by_cid:
            return target_of(by_cid[cid])
        q = urllib.parse.parse_qs(urllib.parse.urlparse(final).query).get("q", [""])[0]
        name, _, address = q.partition(",")
        return new_target(name.strip() or None, address.strip() or None, cid=cid, rp=rp)
    if APPLE.search(url):
        final = expand(url)
        if not final:
            return None
        q = urllib.parse.parse_qs(urllib.parse.urlparse(final).query)
        coord = q.get("coordinate", q.get("ll", [""]))[0].split(",")
        name, address = q.get("name", [None])[0], q.get("address", [None])[0]
        if len(coord) != 2:
            return new_target(name, address, rp=rp)
        lat, lon = float(coord[0]), float(coord[1])
        near = nearby_places(places, lat, lon, RADIUS_M)
        return (
            target_of(near[0][1])
            if near
            else new_target(name, address, lat, lon, rp=rp)
        )
    return None


# --- sources -----------------------------------------------------------------


def candidate(source, ref, target, observed_at, proposed_date, confidence, cue):
    key = target["id"] or (
        f"cid:{target['cid']}"
        if target.get("cid")
        else f"near:{target['lat']:.5f},{target['lon']:.5f}"
    )
    return {
        "id": f"{source}:{ref}:{key}",
        "source": source,
        "ref": str(ref),
        "place_id": target["id"],
        "target": target,
        "observed_at": observed_at,
        "proposed_date": proposed_date,
        "confidence": confidence,
        "cue": cue,
    }


def seen_unresolved(c, known):
    """The same observation was stored earlier as an unresolved unsaved venue
    (no Places key then); resolving it now must not ask about it twice."""
    target, prefix = c["target"], f"{c['source']}:{c['ref']}:"
    if not target["new"] or not target["id"]:
        return False
    if target.get("cid"):
        return f"{prefix}cid:{target['cid']}" in known
    return any(k.startswith(prefix + "near:") for k in known)


def scan_messages(window, places, rp):
    chats = ndjson(
        run(["imsg", "chats", "--limit", str(LIMIT), "--json"]), "imsg chats"
    )
    messages = []
    for chat in chats:
        if (chat.get("last_message_at") or "") < window["start"]:
            continue
        page = ndjson(
            run(
                [
                    "imsg",
                    "history",
                    "--chat-id",
                    str(chat["id"]),
                    "--start",
                    window["start"],
                    "--end",
                    window["end"],
                    "--limit",
                    str(LIMIT),
                    "--json",
                ]
            ),
            "imsg history",
        )
        if len(page) >= LIMIT or len(chats) >= LIMIT:
            raise RuntimeError("imsg output may be capped")
        messages += page
    live = [p for p in places if p["status"] != "Been"]
    by_cid = {
        m.group(1): p
        for p in places
        if (m := re.search(r"cid=(\d+)", p.get("gmaps_url") or ""))
    }
    words, index = dictionary(), defaultdict(list)
    for p in live:
        tokens = norm(p["name"]).split()
        single_ok = (
            words is not None
            and len(tokens) == 1
            and len(tokens[0]) >= 4
            and tokens[0] not in words
        )
        if (
            tokens
            and " ".join(tokens) not in GENERIC_NAMES
            and (len(tokens) > 1 or single_ok)
        ):
            index[tokens[0]].append((tokens, p))
    found = []
    for m in messages:
        text = m.get("text") or ""
        mine = bool(m.get("is_from_me"))
        cue = ("me: " if mine else "them: ") + text[:280]
        for url in urls(text):
            target = map_target(url, places, by_cid, rp)
            if target and target.get("status") != "Been":
                found.append(
                    candidate(
                        "imessage",
                        m["guid"],
                        target,
                        m["created_at"],
                        None,
                        "medium" if mine else "low",
                        cue,
                    )
                )
        tokens = norm(text).split()
        for i, token in enumerate(tokens):
            for name, p in index.get(token, ()):
                if tokens[i : i + len(name)] == name:
                    found.append(
                        candidate(
                            "imessage",
                            m["guid"],
                            target_of(p),
                            m["created_at"],
                            None,
                            "low",
                            cue,
                        )
                    )
    return found


def scan_photos(window, places, rp, devices):
    def stamp(ts):
        return parse(ts).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    photos = rows(
        run(
            [
                "uvx",
                "osxphotos",
                "query",
                "--added-after",
                stamp(window["start"]),
                "--added-before",
                stamp(window["end"]),
                "--json",
            ]
        ),
        "osxphotos query",
    )
    own = [
        ph
        for ph in photos
        if ph.get("latitude") is not None
        and not ph.get("shared")
        and not ph.get("syndicated")
        and (not devices or (ph.get("exif_info") or {}).get("camera_model") in devices)
        and parse(ph["date_added"]) - parse(ph["date"]) <= datetime.timedelta(days=3)
    ]
    found, per_place, clusters = [], defaultdict(set), []
    for ph in sorted(own, key=lambda ph: parse(ph["date"])):
        near = nearby_places(places, ph["latitude"], ph["longitude"], RADIUS_M)
        live = [(d, p) for d, p in near if p["status"] != "Been"]
        for d, p in live[:2]:
            per_place[(p["id"], ph["date"][:10])].add(ph["uuid"])
            found.append(
                candidate(
                    "photos",
                    ph["uuid"],
                    target_of(p),
                    iso(parse(ph["date"])),
                    ph["date"][:10],
                    None,
                    f"photo {round(d)} m away",
                )
            )
        if not near:  # one unsaved-venue candidate per 100 m cluster per day
            home = next(
                (
                    g
                    for g in clusters
                    if g[0]["date"][:10] == ph["date"][:10]
                    and dist_m(
                        g[0]["latitude"],
                        g[0]["longitude"],
                        ph["latitude"],
                        ph["longitude"],
                    )
                    <= 100
                ),
                None,
            )
            if home:
                home.append(ph)
            else:
                clusters.append([ph])
    for c in found:
        c["confidence"] = (
            "medium"
            if len(per_place[(c["place_id"], c["proposed_date"])]) > 1
            else "low"
        )
    for group in clusters:
        first, day = group[0], group[0]["date"][:10]
        target = new_target(lat=first["latitude"], lon=first["longitude"], rp=rp)
        found.append(
            candidate(
                "photos",
                first["uuid"],
                target,
                iso(parse(first["date"])),
                day,
                "low",
                f"{len(group)} photo(s) with no saved place within {RADIUS_M} m",
            )
        )
    return found


def scan_owntracks(window, places, rp, tz):
    start, end = (
        int(parse(window["start"]).timestamp()),
        int(parse(window["end"]).timestamp()),
    )
    floor = int(parse(window["floor"]).timestamp())
    # A stay is a fix followed by a >= 20 min gap; look back a day for the fix
    # that opened a stay ending inside this window.
    fixes = archive(
        "SELECT lat, lon, tst, acc FROM stream('location') "
        f"WHERE _type = 'location' AND tst >= {start - 86400} AND tst < {end} ORDER BY tst"
    )
    fixes = sorted(
        {f["tst"]: f for f in fixes if start - 86400 <= f["tst"] < end}.values(),
        key=lambda f: f["tst"],
    )
    found = []
    for fix, nxt in itertools.pairwise(fixes):
        dwell = nxt["tst"] - fix["tst"]
        if (
            dwell < STAY_MIN_S
            or nxt["tst"] < start
            or fix["tst"] < floor
            or (fix.get("acc") or 0) > 100
        ):
            continue
        observed = datetime.datetime.fromtimestamp(fix["tst"], datetime.UTC)
        day, cue = (
            observed.astimezone(tz).date().isoformat(),
            f"stayed ~{dwell // 60} min",
        )
        near = nearby_places(
            places, fix["lat"], fix["lon"], max(RADIUS_M, fix.get("acc") or 0)
        )
        for d, p in [(d, p) for d, p in near if p["status"] != "Been"][:2]:
            found.append(
                candidate(
                    "owntracks",
                    fix["tst"],
                    target_of(p),
                    iso(observed),
                    day,
                    "medium" if d <= 40 else "low",
                    f"{cue}, {round(d)} m away",
                )
            )
        if not near and dwell <= STAY_NEW_VENUE_MAX_S:
            target = new_target(lat=fix["lat"], lon=fix["lon"], rp=rp)
            found.append(
                candidate(
                    "owntracks",
                    fix["tst"],
                    target,
                    iso(observed),
                    day,
                    "low",
                    f"{cue}, no saved place within {RADIUS_M} m",
                )
            )
    return found


def scan_visits(window, places, tz):
    start, end = (
        int(parse(window["start"]).timestamp()),
        int(parse(window["end"]).timestamp()),
    )
    visits = archive(
        "SELECT place_id, start_tst, end_tst FROM stream('location_visits') "
        f"WHERE start_tst >= {start} AND start_tst < {end}"
    )
    by_id = {p["id"]: p for p in places if p["status"] != "Been"}
    found = []
    for v in visits:
        if start <= v["start_tst"] < end and v.get("place_id") in by_id:
            observed = datetime.datetime.fromtimestamp(v["start_tst"], datetime.UTC)
            found.append(
                candidate(
                    "location_visits",
                    v["start_tst"],
                    target_of(by_id[v["place_id"]]),
                    iso(observed),
                    observed.astimezone(tz).date().isoformat(),
                    "medium",
                    "Google Timeline visit",
                )
            )
    return found


def scan_rides(window, places, tz):
    rides = archive(
        "SELECT uuid, begin, \"end\", waypoints FROM stream('location_uber')"
    )
    by_addr = defaultdict(list)
    for p in places:
        if p.get("address") and p["status"] != "Been":
            by_addr[norm_addr(p["address"])].append(p)
    found = []
    for ride in rides:
        end = parse(ride["end"])
        if not window["start"] <= iso(end) < window["end"] or not ride.get("waypoints"):
            continue
        for p in by_addr.get(norm_addr(ride["waypoints"][-1]), []):
            found.append(
                candidate(
                    "location_uber",
                    ride["uuid"],
                    target_of(p),
                    iso(end),
                    end.astimezone(tz).date().isoformat(),
                    "low",
                    "Uber dropoff address",
                )
            )
    return found


# --- commands ----------------------------------------------------------------


def scan(args):
    db = open_db()
    now = iso(datetime.datetime.now(datetime.UTC))
    cursors = {r["source"]: r for r in db.execute("SELECT * FROM cursors")}
    if args.window:  # an explicit backfill reads only its own range, never the cursors
        start, end = (iso(parse(t)) for t in args.window)
    elif set(SOURCES) - set(cursors) and not args.since:
        raise SystemExit(
            f"First scan of {sorted(set(SOURCES) - set(cursors))} needs --since <ISO watermark>"
        )
    windows = {}
    for source in SOURCES:
        if args.window:
            windows[source] = {"floor": start, "start": start, "end": end}
        elif source in cursors:
            floor = cursors[source]["floor"]
            back = parse(cursors[source]["scanned_through"]) - datetime.timedelta(
                hours=args.overlap_hours
            )
            windows[source] = {
                "floor": floor,
                "start": max(floor, iso(back)),
                "end": now,
            }
        else:
            since = iso(parse(args.since))
            windows[source] = {"floor": since, "start": since, "end": now}
    cfg = config()
    tz = (
        zoneinfo.ZoneInfo(cfg["timezone"])
        if cfg.get("timezone")
        else datetime.datetime.now().astimezone().tzinfo
    )
    rp = resolver()
    places_sql = "SELECT id, name, status, address, lat, lon, place_type_ids, gmaps_url FROM places WHERE deleted_at IS NULL"
    places = rows(run(["soma", "sql", places_sql]), "soma sql")
    found = (
        scan_messages(windows["imessage"], places, rp)
        + scan_photos(
            windows["photos"], places, rp, set(cfg.get("photo_devices") or [])
        )
        + scan_owntracks(windows["owntracks"], places, rp, tz)
        + scan_visits(windows["location_visits"], places, tz)
        + scan_rides(windows["location_uber"], places, tz)
    )
    found = list({c["id"]: c for c in found}.values())
    known = {r[0] for r in db.execute("SELECT id FROM candidates")}
    found = [c for c in found if not seen_unresolved(c, known)]
    fresh = [c for c in found if c["id"] not in known]
    print(
        f"windows: {json.dumps({s: w['start'] for s, w in windows.items()})} -> "
        + windows["imessage"]["end"]
    )
    print(
        f"observed candidates: {len(found)} | new: {len(fresh)}"
        + ("" if rp else " | unsaved venues left unresolved (no GOOGLE_PLACES_API_KEY)")
    )
    for c in fresh:
        print(
            f"  {c['id']}  {c['target'].get('name')}  date={c['proposed_date']}  {c['confidence']}"
        )
    if args.dry_run:
        return
    with db:  # candidates and every cursor commit together, or not at all
        run_id = db.execute(
            "INSERT INTO runs(started_at, windows, found, new) VALUES(?,?,?,?)",
            (now, json.dumps(windows), len(found), len(fresh)),
        ).lastrowid
        for c in found:
            db.execute(
                "INSERT INTO candidates VALUES(:id,:source,:ref,:place_id,:target,:observed_at,"
                ":proposed_date,:confidence,:cue,:run,:run) ON CONFLICT(id) DO UPDATE SET last_run=:run",
                dict(c, target=json.dumps(c["target"], ensure_ascii=False), run=run_id),
            )
        if args.window:
            return
        for source, w in windows.items():
            db.execute(
                "INSERT INTO cursors VALUES(?,?,?,?) ON CONFLICT(source) DO UPDATE SET "
                "scanned_through=excluded.scanned_through, updated_at=excluded.updated_at",
                (source, w["floor"], now, now),
            )


def pending(args):
    db = open_db()
    groups = defaultdict(list)
    for r in db.execute(
        "SELECT * FROM candidates WHERE id NOT IN (SELECT candidate_id FROM dispositions) "
        "ORDER BY observed_at"
    ):
        target = json.loads(r["target"])
        key = target["id"] or (f"cid:{target['cid']}" if target.get("cid") else r["id"])
        groups[key].append(dict(r, target=target))
    out = [{"target": c[0]["target"], "candidates": c} for c in groups.values()]
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    for n, g in enumerate(out, 1):
        t = g["target"]
        print(
            f"{n}. {t.get('name') or 'Unknown venue'} | {t.get('address') or t.get('lat')} | "
            f"{'new' if t['new'] else t['status']}"
        )
        for c in g["candidates"]:
            print(
                f"   - {c['id']} {c['source']} {c['observed_at']} date={c['proposed_date']} "
                f"{c['confidence']}: {c['cue']}"
            )


def answer(args):
    if args.visit == "yes" and (
        args.venue != "yes" or args.branch != "yes" or args.date is None
    ):
        raise SystemExit(
            "--visit yes needs --venue yes, --branch yes and --date YYYY-MM-DD|unknown"
        )
    if args.date not in (None, "unknown"):
        try:
            datetime.date.fromisoformat(args.date)
        except ValueError:
            raise SystemExit("--date must be YYYY-MM-DD or unknown") from None
    db = open_db()
    with db:
        for cid in args.ids:
            if not db.execute("SELECT 1 FROM candidates WHERE id=?", (cid,)).fetchone():
                raise SystemExit(f"Unknown candidate {cid}")
            if (
                not args.replace
                and db.execute(
                    "SELECT 1 FROM dispositions WHERE candidate_id=?", (cid,)
                ).fetchone()
            ):
                raise SystemExit(
                    f"{cid} is already answered; pass --replace to change it"
                )
            db.execute(
                "INSERT OR REPLACE INTO dispositions VALUES(?,?,?,?,?,?,?)",
                (
                    cid,
                    args.visit,
                    args.venue,
                    args.branch,
                    args.date,
                    args.note,
                    iso(datetime.datetime.now(datetime.UTC)),
                ),
            )


EDGE_KIND = {
    "imessage": "imessage",
    "photos": "photo",
    "location_visits": "timeline_visit",
    "location_uber": "uber_ride",
}


def confirmed(_args):
    """Confirmed visits as recover_been inputs. A stay has no catalog observation
    kind, so the owner's confirmation of it is a manual edge naming the candidate."""
    out = {
        "edges": [],
        "resolved_dates": [],
        "confirm_place": [],
        "confirm_evidence": [],
        "new_places": [],
        "notes": [],
    }
    for r in open_db().execute(
        "SELECT c.*, d.date, d.note FROM candidates c JOIN dispositions d ON d.candidate_id=c.id "
        "WHERE d.visit='yes' ORDER BY c.id"
    ):
        target = json.loads(r["target"])
        if target["new"]:
            out["new_places"].append(target)
        if not r["place_id"]:
            continue
        kind = EDGE_KIND.get(r["source"], "manual")
        ref = r["ref"] if kind != "manual" else f"places-discovery:{r['id']}"
        date = None if r["date"] == "unknown" else r["date"]
        out["edges"].append(
            {
                "from_kind": kind,
                "from_ref": ref,
                "place_id": r["place_id"],
                "detail": json.dumps({"cue": r["cue"], "confidence": r["confidence"]}),
            }
        )
        out["resolved_dates"].append({"from_kind": kind, "from_ref": ref, "date": date})
        out["confirm_evidence"].append(f"{kind}:{ref}:{r['place_id']}")
        if r["place_id"] not in out["confirm_place"]:
            out["confirm_place"].append(r["place_id"])
        if r["note"]:
            out["notes"].append({"place_id": r["place_id"], "note": r["note"]})
    print(json.dumps(out, ensure_ascii=False, indent=1))


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan")
    when = s.add_mutually_exclusive_group()
    when.add_argument(
        "--since", help="first-run watermark (ISO-8601); later runs resume from cursors"
    )
    when.add_argument(
        "--window",
        nargs=2,
        metavar=("START", "END"),
        help="one-off backfill of [START, END) for every source; cursors untouched",
    )
    s.add_argument("--overlap-hours", type=float, default=48)
    s.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("pending")
    p.add_argument("--json", action="store_true")
    a = sub.add_parser("answer")
    a.add_argument("ids", nargs="+")
    a.add_argument("--visit", choices=["yes", "no", "unsure"], required=True)
    a.add_argument("--venue", choices=["yes", "no"])
    a.add_argument("--branch", choices=["yes", "no"])
    a.add_argument(
        "--date", help="YYYY-MM-DD, or unknown; never inferred from a message timestamp"
    )
    a.add_argument("--note")
    a.add_argument("--replace", action="store_true")
    sub.add_parser("confirmed")
    args = parser.parse_args()
    {"scan": scan, "pending": pending, "answer": answer, "confirmed": confirmed}[
        args.cmd
    ](args)


if __name__ == "__main__":
    main()
