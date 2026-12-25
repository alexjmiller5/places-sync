#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Build maps_api.py inputs from soma for every live place.

PLAN_DIR must already hold the observed list-catalog.json (list name ->
stable ID). Writes rebuild_plan.json and places-with-coordinates.json there.
want(place) = the lists of closure(tags) (the status half unless
split_status=0), the verified system Saved places list when untagged,
plus each places.trip_ids trip's list.
note(place) = render_note(places.note, trip names, visits when Been).
usage: PLAN_DIR=<private dir> uv run --script plan.py
"""
import json
import os
import subprocess
from pathlib import Path

from listing_status import eligible
from maps_api import MARKER, entity, load_catalog, render_note


def saved_list(catalog):
    matches = [name for name, ref in catalog.items()
               if ref.get('kind') == 'saved_places' and ref.get('system') is True
               and ref.get('id') and ref.get('semantics') == 'independent']
    if len(matches) != 1:
        raise ValueError('Exactly one verified system Saved places list is required')
    return matches[0]


def build(places, types, trips, catalog):
    types = {t['id']: t for t in types}
    trip_names = {t['id']: t['name'] for t in trips}
    by_lower = {name.lower(): name for name in catalog}  # list names are display-cased tags
    plan, coords, missing = {}, [], set()
    for p in places:
        if not eligible(p):
            continue
        tags, todo = set(), json.loads(p['place_type_ids'] or '[]')
        while todo:
            tag = todo.pop()
            if tag not in tags:
                tags.add(tag)
                todo += [types[tag]['parent_id']] if types[tag]['parent_id'] else []
        half = ' ✅' if p['status'] == 'Been' else ' ❓'
        lists = {t + ('' if types[t]['split_status'] == 0 else half) for t in tags} or {saved_list(catalog)}
        names = []
        for trip in json.loads(p['trip_ids'] or '[]'):
            if trip not in trip_names:
                raise ValueError(f'Unknown trip id on place {p["id"]}')
            names.append(trip_names[trip])
        want = sorted({by_lower.get(name.lower(), name) for name in lists} | set(names))
        missing |= set(want) - catalog.keys()
        entity(p['id'], p['gmaps_url'])
        visits = p['visit_count'] if p['status'] == 'Been' else None
        plan[p['id']] = {'url': p['gmaps_url'], 'name': p['name'],
                         'note': render_note(p['note'], names, visits, p['last_went_on']), 'want': want}
        coords.append({'id': p['id'], 'lat': p['lat'], 'lon': p['lon']})
    if missing:
        raise ValueError('Destination list missing from the catalog: ' + ', '.join(sorted(missing)))
    return plan, coords


def sql(query):
    out = subprocess.run(['soma', 'sql', query], capture_output=True, text=True, check=True).stdout
    return json.loads(out or '[]')


def main():
    root = Path(os.environ['PLAN_DIR'])
    catalog = load_catalog(root)
    plan, coords = build(
        sql('SELECT id, name, status, place_type_ids, trip_ids, note, gmaps_url, lat, lon, visit_count, last_went_on, listing_status '
            'FROM places WHERE deleted_at IS NULL'),
        sql('SELECT id, parent_id, split_status FROM place_types WHERE deleted_at IS NULL'),
        sql('SELECT id, name FROM trips WHERE deleted_at IS NULL'), catalog)
    (root / 'rebuild_plan.json').write_text(json.dumps({'plan': plan}, ensure_ascii=False, indent=1))
    (root / 'places-with-coordinates.json').write_text(json.dumps(coords))
    print(json.dumps({'places': len(plan), 'memberships': sum(len(p['want']) for p in plan.values()),
                      'with_footer': sum(MARKER in p['note'].split('\n') for p in plan.values())}))


if __name__ == '__main__':
    main()
