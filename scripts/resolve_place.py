#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Resolve a Google Maps URL (or CID) to an enriched place row.

Reads NDJSON of {"url": ...} (or {"cid": ...}) on stdin, writes NDJSON of
enriched place rows on stdout, ready for `soma insert places`.

Row id = Google place_id (idempotent on re-import). `place_type_ids` is left EMPTY -
The owner curates it; `_suggest` carries what Google's types hint at.

Env: GOOGLE_PLACES_API_KEY (op://.../GOOGLE_PLACES_API_KEY).

The ONLY correct way to key Place Details is the CID/hex-ftid parsed from
the URL — never a text search (that was the old Synapse failure mode that
returned wrong places).
"""
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

FIELDS = "place_id,name,geometry,formatted_address,address_component,types,url"

# Vocabulary lives in the soma `place_types` table (id = tag name,
# `google_types` = Google Places types that SUGGEST it, `parent_id` = the
# general tag a specific one implies). Tags are curated by the owner - this
# script only proposes; `_suggest` is not a column and must be reviewed
# and dropped before `soma insert places`.
def _load_types():
    import subprocess
    rows = json.loads(subprocess.check_output(
        ["soma", "sql", "SELECT id, parent_id, google_types FROM place_types WHERE deleted_at IS NULL"]))
    t2tag = {t: r["id"] for r in rows for t in json.loads(r["google_types"] or "[]")}
    parent = {r["id"]: r["parent_id"] for r in rows if r["parent_id"]}
    return t2tag, parent

_TYPES = None
# Types that describe an address, not a venue -> `miscellaneous`.
NONVENUE = {"street_address", "route", "premise", "subpremise", "floor",
            "postal_code", "intersection", "political", "neighborhood",
            "locality", "sublocality", "plus_code"}


def cid_from_url(url):
    m = re.search(r"0x[0-9a-f]+:(0x[0-9a-f]+)", url)
    if m:
        return str(int(m.group(1), 16))
    m = re.search(r"[?&]cid=(\d+)", url)
    return m.group(1) if m else None


def resolve_short(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return r.url
    except (OSError, ValueError):
        return None


def api(endpoint, **params):
    q = urllib.parse.urlencode(dict(params, key=os.environ["GOOGLE_PLACES_API_KEY"]))
    try:
        return json.load(urllib.request.urlopen(
            f"https://maps.googleapis.com/maps/api/place/{endpoint}/json?{q}", timeout=15))
    except (OSError, ValueError) as e:
        return {"status": "EXC", "error": str(e)}


def details(cid):
    return api("details", cid=cid, fields=FIELDS)


def within(results, lat, lon, radius):
    """Search hits verified by distance, nearest first - a biased search can
    still return a same-named venue across town."""
    out = []
    for r in results:
        loc = r["geometry"]["location"]
        d = math.hypot((loc["lng"] - lon) * 111320.0 * math.cos(math.radians(lat)),
                       (loc["lat"] - lat) * 111320.0)
        if d <= radius:
            out.append({"id": r["place_id"], "name": r.get("name"), "lat": loc["lat"], "lon": loc["lng"],
                        "address": r.get("formatted_address") or r.get("vicinity"), "dist_m": round(d)})
    return sorted(out, key=lambda r: r["dist_m"])


def search_near(lat, lon, name=None, radius=150):
    """Venues at a coordinate: a name searched with a location bias, else the
    nearby establishments. Raises on API failure (callers fail closed)."""
    if name:
        resp = api("findplacefromtext", input=name, inputtype="textquery",
                   locationbias=f"circle:{radius}@{lat},{lon}",
                   fields="place_id,name,geometry,formatted_address")
        hits = resp.get("candidates", [])
    else:
        radius = 60
        resp = api("nearbysearch", location=f"{lat},{lon}", radius=radius)
        hits = resp.get("results", [])
    if resp.get("status") not in ("OK", "ZERO_RESULTS"):
        raise RuntimeError(f"Places search failed: {resp.get('status')}")
    return within(hits, lat, lon, radius)


def suggest(types):
    """Tags Google's types hint at, parents included. [] means no signal
    (establishment/point_of_interest only) - a human call either way."""
    global _TYPES
    _TYPES = _TYPES or _load_types()
    t2tag, parent = _TYPES
    out = {t2tag[t] for t in types if t in t2tag}
    out |= {parent[c] for c in out if c in parent}
    if not out and types and not (set(types) - NONVENUE):
        out = {"miscellaneous"}
    return sorted(out)


def enrich(cid, extra):
    resp = details(cid)
    if resp.get("status") != "OK":
        return {"_error": resp.get("status"), "cid": cid, **extra}
    d = resp["result"]
    if cid_from_url(d.get("url") or "") != str(cid):
        return {**extra, "_error": "IDENTITY_CHANGED", "cid": cid, "candidate": d.get("place_id")}
    city = country = None
    for comp in d.get("address_components", []):
        ts = comp.get("types", [])
        if "locality" in ts or "postal_town" in ts and not city:
            city = comp["long_name"]
        if "country" in ts:
            country = comp["long_name"]
    return {
        "id": d["place_id"], "name": d.get("name"),
        "lat": d["geometry"]["location"]["lat"],
        "lon": d["geometry"]["location"]["lng"],
        "address": d.get("formatted_address"), "city": city, "country": country,
        "place_type_ids": [], "_suggest": suggest(d.get("types", [])), "cid": cid,
        "gmaps_url": d.get("url"), "google_types": d.get("types", []),
        **extra,
    }


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        cid = rec.get("cid")
        if not cid and rec.get("url"):
            url = rec["url"]
            cid = cid_from_url(url)
            if not cid and ("goo.gl" in url or "maps.app" in url):
                final = resolve_short(url)
                if final:
                    cid = cid_from_url(final)
        extra = {k: v for k, v in rec.items() if k not in ("url", "cid")}
        if not cid:
            print(json.dumps({"_error": "no_cid", **rec}))
            continue
        print(json.dumps(enrich(cid, extra)))
        sys.stdout.flush()
        time.sleep(0.12)  # ~8 req/s, well under Places API limits


if __name__ == "__main__":
    main()
