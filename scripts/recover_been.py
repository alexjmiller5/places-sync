#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Review place visits and rebuild maintained visit summaries from source references.

Evidence sources (all in soma streams / tables):
  - location_visits   : exact place_id match  -> strong (Google-inferred)
  - location_photos   : photo within 60 m     -> dwell-gated
  - location_uber     : dropoff/pickup address match

Idempotent: link ids are `<kind>:<ref>:<place_id>`; re-running preserves reviewed edges and updates confirmed mentions.
Run after any new places or new location data. `soma sync` afterwards.

Usage: uv run --script recover_been.py [--apply] [--confirm-place ID ...] [--discovered FILE] [--defer FILE]
  Dry-run by default. Apply stores unconfirmed observations as mentions;
  only explicit place and evidence confirmations can approve new visits. Unresolved dates block apply
  unless deferred: a deferred reference keeps its place's summary unchanged.
"""

import argparse
import datetime
import json
import math
import re
import subprocess
from collections import defaultdict
from zoneinfo import ZoneInfo

PHOTO_RADIUS_M = 60


def life_sql(sql):
    out = subprocess.run(
        ["soma", "sql", sql], capture_output=True, text=True, check=False
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr[-300:])
    rows = json.loads(out.stdout)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("soma sql did not return a JSON array of rows")
    return rows


def archive(sql):
    out = subprocess.run(
        ["soma", "archive", "query", "--raw", sql],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0:
        raise RuntimeError("Archive query failed: " + out.stderr[-300:])
    # Never recover a nested or partial array from an error/truncated response.
    # An empty successful result is distinct from an unreadable source.
    rows = json.loads(out.stdout)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("Archive query did not return a JSON array of rows")
    return rows


def dist_m(la1, lo1, la2, lo2):
    return math.hypot(
        (lo2 - lo1) * 111320.0 * math.cos(math.radians(la1)), (la2 - la1) * 111320.0
    )


def d8(tst, timezone):
    local = datetime.datetime.fromtimestamp(tst, ZoneInfo(timezone))
    return (local - datetime.timedelta(hours=4)).date().isoformat()


def refresh_dates(places, edges, resolved):
    """Rebuild visit summaries from active evidence. Missing resolution blocks that row.

    resolved maps (source kind, source ref) to a source-verified date or None
    for an explicitly unknown date. Missing keys mean unavailable, not revoked.
    Source dates are transient resolver results, never copied into provenance.
    Returns {place id: summary} for rows whose date_went, date_went_source,
    last_went or visit_count differ. visit_count counts distinct dates, at
    least 1 for a Been place (its evidence may be undated), null otherwise.
    """
    by_place = defaultdict(list)
    for edge in edges:
        if (
            not edge.get("deleted_at")
            and edge["rel"] == "evidence_of"
            and edge.get("field") == "date_went"
        ):
            by_place[edge["to_ref"]].append(edge)
    updates, missing = {}, []
    strength = {
        "manual": 0,
        "imessage": 1,
        "email": 2,
        "txn": 2,
        "timeline_visit": 2,
        "photo": 3,
        "uber_ride": 4,
    }
    for place in places:
        dates, unresolved = [], []
        manual_unknown = False
        for edge in by_place[place["id"]]:
            key = (edge["from_kind"], edge["from_ref"])
            if key not in resolved:
                unresolved.append(edge["id"])
            elif edge["from_kind"] == "manual" and resolved[key] is None:
                manual_unknown = True
            elif resolved[key] is not None:
                if edge["from_kind"] not in strength:
                    raise ValueError(
                        "Unsupported visit-date source; review the evidence edge"
                    )
                date = resolved[key]
                if datetime.date.fromisoformat(date).isoformat() != date:
                    raise ValueError("Evidence date must be YYYY-MM-DD")
                dates.append((date, edge["from_kind"]))
        missing.extend(unresolved)
        if unresolved:
            continue
        days = {date for date, _ in dates}
        if place.get("date_went_source") == "manual":
            # Preserve a manual summary; its date is still a visit day.
            value = (place["date_went"], "manual")
            days.add(place["date_went"])
        else:
            # Explicit manual evidence takes precedence over inferred dates.
            manual = [value for value in dates if value[1] == "manual"]
            value = (
                min(manual or dates, key=lambda d: (d[0], strength.get(d[1], 9), d[1]))
                if dates
                else (None, None)
            )
            if manual_unknown:
                value = (None, None)
        summary = {
            "date_went": value[0],
            "date_went_source": value[1],
            "last_went": max(days, default=None),
            "visit_count": max(len(days), 1) if place.get("status") == "Been" else None,
        }
        if any(summary[col] != place.get(col) for col in summary):
            updates[place["id"]] = summary
    return updates, missing


def sql_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, int):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def evidence_guard(pid, edges):
    """Atomic SQL guard: no summary write may race an evidence change."""
    expected = sorted(
        [edge["id"], edge["from_kind"], edge["from_ref"], edge.get("field")]
        for edge in edges
        if edge["to_ref"] == pid
        and not edge.get("deleted_at")
        and edge["rel"] == "evidence_of"
        and edge.get("field") in {None, "date_went"}
    )
    snapshot = json.dumps(expected, ensure_ascii=False, separators=(",", ":"))
    return (
        "(SELECT json_group_array(json_array(id,from_kind,from_ref,field)) FROM "
        "(SELECT id,from_kind,from_ref,field FROM provenance "
        f"WHERE to_kind='places' AND to_ref={sql_literal(pid)} AND deleted_at IS NULL "
        "AND rel='evidence_of' AND (field IS NULL OR field='date_went') ORDER BY id))"
        f"={sql_literal(snapshot)}"
    )


def norm_addr(a):
    a = a.lower().split(",")[0]
    for pat, rep in [
        (r"\b(street|st\.?)\b", "st"),
        (r"\b(avenue|ave\.?)\b", "ave"),
        (r"\b(west|w\.?)\b", "w"),
        (r"\b(east|e\.?)\b", "e"),
        (r"\b(north|n\.?)\b", "n"),
        (r"\b(south|s\.?)\b", "s"),
    ]:
        a = re.sub(pat, rep, a)
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", a).split())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--summaries-only", action="store_true",
        help="recompute existing evidence summaries from --resolved-dates, without discovering observations or confirming visits",
    )
    parser.add_argument(
        "--source-timezones", metavar="FILE",
        help="private JSON array of {from_kind,from_ref,timezone}; observed IANA zones for photo/Timeline visit days (4 a.m. boundary)",
    )
    parser.add_argument(
        "--confirm-place",
        action="append",
        default=[],
        metavar="ID",
        help="place whose proposed visit the owner explicitly confirmed; repeatable",
    )
    parser.add_argument(
        "--confirm-evidence",
        action="append",
        default=[],
        metavar="EDGE_ID",
        help="exact observation edge reviewed as proof of this visit; repeatable",
    )
    parser.add_argument(
        "--resolved-dates",
        metavar="FILE",
        help="private JSON array of source-verified {from_kind,from_ref,date}; null date means unknown",
    )
    parser.add_argument(
        "--discovered",
        metavar="FILE",
        help="`discover.py confirmed` output: reviewed edges, dates and confirmations",
    )
    parser.add_argument(
        "--defer",
        metavar="FILE",
        help="private JSON array of {from_kind,from_ref} still awaiting review; their places keep their summaries",
    )
    args = parser.parse_args()
    if args.summaries_only and (args.confirm_place or args.confirm_evidence or args.discovered):
        parser.error("--summaries-only cannot confirm visits or ingest discovered evidence")
    timezones = {}
    if args.source_timezones:
        with open(args.source_timezones) as source:
            for record in json.load(source):
                ZoneInfo(record["timezone"])
                key = (record["from_kind"], str(record["from_ref"]))
                if key in timezones and timezones[key] != record["timezone"]:
                    raise ValueError("Conflicting source timezones")
                timezones[key] = record["timezone"]
    deferred = set()
    if args.defer:
        with open(args.defer) as source:
            deferred = {(r["from_kind"], str(r["from_ref"])) for r in json.load(source)}
    discovered = {}
    if args.discovered:
        with open(args.discovered) as source:
            discovered = json.load(source)
        args.confirm_place += discovered["confirm_place"]
        args.confirm_evidence += discovered["confirm_evidence"]
    places = life_sql(
        "SELECT id,name,lat,lon,address,status,date_went,date_went_source,last_went,"
        "visit_count,place_type_ids FROM places "
        "WHERE deleted_at IS NULL"
    )
    existing = life_sql("SELECT * FROM provenance WHERE to_kind='places'")
    existing_by_id = {edge["id"]: edge for edge in existing}
    confirmed = set(args.confirm_place)
    approved_edges = set(args.confirm_evidence)
    if confirmed - {place["id"] for place in places}:
        raise ValueError("Unknown --confirm-place ID")
    visits = [] if args.summaries_only else archive("SELECT place_id, start_tst FROM stream('location_visits')")
    photos = [] if args.summaries_only else archive("SELECT uuid, lat, lon, tst FROM stream('location_photos')")
    uber = [] if args.summaries_only else archive("SELECT uuid, begin, waypoints FROM stream('location_uber')")

    links, candidates, resolved = [], set(), {}
    pending_ids = set()

    for visit in visits:
        key = ("timeline_visit", str(visit["start_tst"]))
        if key in timezones:
            resolved[key] = d8(visit["start_tst"], timezones[key])
    for photo in photos:
        key = ("photo", str(photo["uuid"]))
        if key in timezones:
            resolved[key] = d8(photo["tst"], timezones[key])
    # Rides/messages/manual statements need interpretation: their timestamps may
    # describe a pickup, a plan, or a retrospective visit, not a venue visit date.
    reviewed = discovered.get("resolved_dates", [])
    if args.resolved_dates:
        with open(args.resolved_dates) as source:
            reviewed = reviewed + json.load(source)
    for record in reviewed:
        date = record["date"]
        if date is not None and datetime.date.fromisoformat(date).isoformat() != date:
            raise ValueError("Evidence date must be YYYY-MM-DD")
        resolved[(record["from_kind"], str(record["from_ref"]))] = date

    def add(kind, ref, pid, tst=None, detail=None):
        edge_id = f"{kind}:{ref}:{pid}"
        if edge_id in pending_ids:
            return
        previous = existing_by_id.get(edge_id)
        accepted = edge_id in approved_edges
        if accepted and (kind, str(ref)) not in resolved:
            raise ValueError(
                "Approved evidence needs a reviewed date or explicit unknown date"
            )
        if previous:
            # Keep reviewed edges unchanged and never resurrect a revocation.
            if previous.get("deleted_at") or previous["rel"] != "mentions":
                return
            if not accepted:
                if tst is not None:
                    candidates.add(pid)
                return
        if tst is not None:
            candidates.add(pid)
        pending_ids.add(edge_id)
        links.append(
            {
                "id": edge_id,
                "from_kind": kind,
                "from_ref": str(ref),
                "to_kind": "places",
                "to_ref": pid,
                "rel": "evidence_of" if accepted else "mentions",
                "detail": detail,
                "field": "date_went"
                if accepted and resolved.get((kind, str(ref))) is not None
                else None,
                "asserted_by": "script:recover_been",
            }
        )

    # observations reviewed through discover.py
    for edge in discovered.get("edges", []):
        add(
            edge["from_kind"],
            edge["from_ref"],
            edge["place_id"],
            None,
            edge.get("detail"),
        )

    # timeline visits — exact place_id
    place_ids = {p["id"] for p in places}
    for v in visits:
        if v.get("place_id") in place_ids and v.get("start_tst"):
            add("timeline_visit", v["start_tst"], v["place_id"], v["start_tst"])

    # photos — spatial, dwell-gated
    CELL = 0.001
    grid = defaultdict(list)
    for ph in photos:
        grid[(round(ph["lat"] / CELL), round(ph["lon"] / CELL))].append(ph)
    for p in places:
        if p.get("lat") is None or p.get("lon") is None:
            continue
        if set(json.loads(p.get("place_type_ids") or "[]")) & {"transit", "parking", "bicimad"}:
            continue
        cy, cx = round(p["lat"] / CELL), round(p["lon"] / CELL)
        near = [
            ph
            for dy in (-1, 0, 1)
            for dx in (-1, 0, 1)
            for ph in grid[(cy + dy, cx + dx)]
        ]
        close = [
            (ph["tst"], dist_m(p["lat"], p["lon"], ph["lat"], ph["lon"]), ph["uuid"])
            for ph in near
        ]
        close = [(t, d, u) for t, d, u in close if d <= PHOTO_RADIUS_M]
        if not close:
            continue
        ts = sorted(t for t, _, _ in close)
        days = {int(t // 86400) for t in ts}
        dwell = ts[-1] - ts[0]
        strong = (len(ts) >= 2 and dwell >= 600) or len(days) >= 2 or len(ts) >= 3
        for t, d, u in close:
            add(
                "photo",
                u,
                p["id"],
                t if strong else None,
                json.dumps({"dist_m": round(d)}),
            )
        # a lone pass-by photo records the link but does NOT flip been

    # uber — address match
    by_addr = defaultdict(list)
    for p in places:
        if p["address"]:
            by_addr[norm_addr(p["address"])].append(p)
    for ride in uber:
        wp = ride["waypoints"]
        if not wp:
            continue
        for a in [wp[0], wp[-1]]:
            for p in by_addr.get(norm_addr(a), []):
                add("uber_ride", ride["uuid"], p["id"])

    effective = list({edge["id"]: edge for edge in existing + links}.values())
    active_approved = {
        edge["id"]
        for edge in effective
        if not edge.get("deleted_at") and edge["rel"] == "evidence_of"
    }
    if approved_edges - active_approved:
        raise ValueError("Unknown or revoked --confirm-evidence ID")
    supported = {
        edge["to_ref"]
        for edge in effective
        if not edge.get("deleted_at")
        and edge["rel"] == "evidence_of"
        and edge.get("field") in {None, "date_went"}
    }
    if confirmed - supported:
        raise ValueError("Confirmed place has no supported visit evidence")
    to_flip = [p for p in places if p["id"] in confirmed and p["status"] != "Been"]
    # Summaries see the statuses this run leaves behind.
    after = [{**p, "status": "Been"} if p["id"] in confirmed else p for p in places]
    date_updates, missing = refresh_dates(after, effective, resolved)
    effective_by_id = {edge["id"]: edge for edge in effective}
    postponed = [
        edge_id
        for edge_id in missing
        if (
            effective_by_id[edge_id]["from_kind"],
            str(effective_by_id[edge_id]["from_ref"]),
        )
        in deferred
    ]
    unresolved = [edge_id for edge_id in missing if edge_id not in postponed]

    print(
        f"new evidence candidates: {len(links)} | candidate visits: {len(candidates)} | "
        f"confirmed status changes: {len(to_flip)} | summary changes: {len(date_updates)} | "
        f"unresolved date references: {len(unresolved)} | deferred: {len(postponed)}"
    )
    for p in places:
        if p["id"] in candidates:
            print(f"  review {p['id']}: {p['name']}")
    for edge in links:
        print(
            f"  observation {edge['id']}: {edge['rel']} date={resolved.get((edge['from_kind'], edge['from_ref']), 'unresolved')}"
        )
    for edge_id in unresolved:
        print(f"  unresolved {edge_id}")
    for edge_id in postponed:
        print(f"  deferred {edge_id}")

    if not args.apply:
        print(
            "\nDry run. Review candidates and resolve every active date reference before applying."
        )
        return
    if unresolved:
        raise RuntimeError(
            "Unresolved evidence dates; no writes performed. Resolve sources or explicitly review revocations."
        )

    # Insert only new IDs: soma insert does not upsert an existing mention.
    new_links = [edge for edge in links if edge["id"] not in existing_by_id]
    if new_links:
        inserted = subprocess.run(
            ["soma", "insert", "provenance"],
            input=json.dumps(new_links),
            capture_output=True,
            text=True,
            check=False,
        )
        if inserted.returncode != 0:
            raise RuntimeError("Evidence insert failed: " + inserted.stderr[-300:])
    for edge in links:
        if edge["id"] not in existing_by_id:
            continue
        updated = life_sql(
            "UPDATE provenance SET rel='evidence_of', "
            f"field={sql_literal(edge['field'])}, detail={sql_literal(edge['detail'])}, "
            f"asserted_by={sql_literal(edge['asserted_by'])} "
            f"WHERE id={sql_literal(edge['id'])} AND rel='mentions' "
            "AND deleted_at IS NULL RETURNING id"
        )
        if updated != [{"id": edge["id"]}]:
            raise RuntimeError("Evidence changed during review; place updates stopped")
    # Guard each mutation against changes to its evidence and previous summary.
    for place in to_flip:
        changed = life_sql(
            f"UPDATE places SET status='Been' WHERE id={sql_literal(place['id'])} "
            f"AND deleted_at IS NULL AND status={sql_literal(place['status'])} "
            f"AND {evidence_guard(place['id'], effective)} RETURNING id"
        )
        if changed != [{"id": place["id"]}]:
            raise RuntimeError("Place or evidence changed during review; stopped")
    after_by_id = {place["id"]: place for place in after}
    for pid, summary in date_updates.items():
        old = after_by_id[pid]
        sets = ", ".join(
            f"{col}={sql_literal(value)}"
            for col, value in summary.items()
            if value != old.get(col)
        )
        priors = " AND ".join(
            f"{col} IS {sql_literal(old.get(col))}" for col in summary
        )
        changed = life_sql(
            f"UPDATE places SET {sets} WHERE id={sql_literal(pid)} "
            f"AND deleted_at IS NULL AND status={sql_literal(old['status'])} "
            f"AND {priors} AND {evidence_guard(pid, effective)} RETURNING id"
        )
        if changed != [{"id": pid}]:
            raise RuntimeError("Summary or evidence changed during review; stopped")
    print(
        f"\napplied: {len(links)} links, {len(to_flip)} flips, "
        f"{len(date_updates)} summaries. Run `soma sync`."
    )


if __name__ == "__main__":
    main()
