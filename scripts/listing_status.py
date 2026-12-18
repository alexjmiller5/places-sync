#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Check Google identities without changing place data. Dry run unless --apply."""
import argparse
from datetime import datetime, timezone, timedelta
import json
import os
import subprocess
import time
from urllib.parse import parse_qs, urlparse

from resolve_place import api


def coordinate_url(row):
    lat, lon = row.get('lat'), row.get('lon')
    if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return f'https://www.google.com/maps/search/?api=1&query={lat}%2C{lon}'


def is_pin(row):
    query = parse_qs(urlparse(row.get('gmaps_url') or '').query)
    if 'q' not in query or 'cid' in query or row['id'].startswith('ChI'):
        return False
    try:
        lat, lon = map(float, query['q'][0].split(','))
        return bool(coordinate_url(row) and abs(lat-row['lat']) < 1e-7 and abs(lon-row['lon']) < 1e-7)
    except ValueError:
        return False


def has_cid(row):
    query = parse_qs(urlparse(row.get('gmaps_url') or '').query)
    ids = query.get('cid', [])
    return 'q' not in query and len(ids) == 1 and ids[0].isdigit()


def eligible(row):
    if row.get('listing_status') == 'Pin':
        return is_pin(row)
    return row.get('listing_status') == 'Active' and has_cid(row)


def classify(pid, response):
    if response.get('status') == 'NOT_FOUND':
        return 'Unavailable'
    result = response.get('result')
    if response.get('status') != 'OK' or not isinstance(result, dict):
        return None
    returned = result.get('place_id')
    if not isinstance(returned, str) or not returned.strip():
        return None
    return 'Active' if returned == pid else 'Changed'


def inspect_place(row, response=None):
    pid = row['id']
    result = dict(id=pid, previous=row.get('listing_status'), coordinate_url=coordinate_url(row))
    if is_pin(row):
        return dict(result, status='Review' if result['previous'] in ('Unavailable', 'Changed') else 'Pin')
    if not has_cid(row):
        return dict(result, status=None, error='Invalid identity')
    if response is None:
        response = api('details', place_id=pid, fields='place_id')
    status = classify(pid, response)
    if status == 'Active' and result['previous'] in ('Unavailable', 'Changed'):
        status = 'Review'
    if status == 'Changed':
        result['candidate'] = response['result']['place_id']
    if not status:
        result['error'] = response.get('status') or 'Malformed reply'
    return dict(result, status=status)


def sql(query):
    return json.loads(subprocess.check_output(['soma', 'sql', query]))


def live_rows():
    return sql('SELECT id, gmaps_url, lat, lon, listing_status, listing_checked_at, updated_at '
               'FROM places WHERE deleted_at IS NULL')


def protect_plan(plan):
    """Re-read authority even for a plan created before protection was enabled."""
    return {r['id']: plan[r['id']] for r in live_rows()
            if r['id'] in plan and eligible(r) and plan[r['id']]['url'] == r['gmaps_url']}


def quote(value):
    return "'" + value.replace("'", "''") + "'"


def persist(checks, checked_at):
    for start in range(0, len(checks), 3200):
        batch = checks[start:start+3200]
        values = ','.join('(' + ','.join(map(quote, (r['id'], r['updated_at']))) + ')'
                          for r, _ in batch)
        cases = ' '.join(f"WHEN {quote(r['id'])} THEN {quote(state)}" for r, state in batch)
        updated = sql(f"""UPDATE places SET listing_status=CASE id {cases} END,
            listing_checked_at={quote(checked_at)}
            WHERE deleted_at IS NULL AND (id, updated_at) IN (VALUES {values}) RETURNING id""")
        if {x['id'] for x in updated} != {r['id'] for r, _ in batch}:
            raise RuntimeError('Concurrent edit detected. Recheck before continuing.')


def check_write(pid, url):
    """No browser mutation unless the current row and Google still match."""
    rows = sql('SELECT id,gmaps_url,lat,lon,listing_status,updated_at FROM places '
               f'WHERE deleted_at IS NULL AND id={quote(pid)}')
    if len(rows) != 1 or not eligible(rows[0]) or rows[0]['gmaps_url'] != url:
        raise RuntimeError(f'Listing changed or protected: {pid}. Rebuild the plan.')
    if is_pin(rows[0]):
        return
    check = inspect_place(rows[0])
    if check['status'] in ('Unavailable', 'Changed'):
        persist([(rows[0], check['status'])], datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z'))
    if check['status'] != 'Active':
        raise RuntimeError(f'Listing {pid} could not be verified. Stop and replan.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--id', action='append', help='Force a check for this exact stored ID')
    parser.add_argument('--all', action='store_true', help='Include fresh checks')
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    changes = []
    rows = live_rows()
    if args.id and set(args.id) - {r['id'] for r in rows}:
        parser.error('Unknown or deleted place ID')
    for row in rows:
        if args.id and row['id'] not in args.id:
            continue
        if not args.id and not args.all and row['listing_checked_at']:
            age = now - datetime.fromisoformat(row['listing_checked_at'].replace('Z', '+00:00'))
            if row['listing_status'] == 'Pin' and is_pin(row):
                continue
            if age < timedelta(days=30 if eligible(row) else 7):
                continue
        if not is_pin(row) and not os.environ.get('GOOGLE_PLACES_API_KEY'):
            parser.error('Google Places credential is required')
        check = inspect_place(row)
        print(json.dumps(check), flush=True)
        if not check['status']:
            raise SystemExit('Inconclusive listing lookup. No changes applied. Stop Maps writes.')
        if check['status'] != 'Review':
            changes.append((row, check['status']))
        if not is_pin(row):
            time.sleep(.12)
    if args.apply:
        persist(changes, now.isoformat(timespec='milliseconds').replace('+00:00','Z'))


if __name__ == '__main__':
    main()
