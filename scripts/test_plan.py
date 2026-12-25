#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Run with uv run --script test_plan.py; no soma, browser or personal data."""
import base64
import struct

from plan import build

pid = base64.urlsafe_b64encode(b'\x0a\x12\x09' + struct.pack('<Q', 1) + b'\x11' + struct.pack('<Q', 2)).decode().rstrip('=')
types = [{'id': 'restaurant', 'parent_id': None, 'split_status': 1},
         {'id': 'ubereats maxx', 'parent_id': 'restaurant', 'split_status': 1},
         {'id': 'home', 'parent_id': None, 'split_status': 0}]
trips = [{'id': 't1', 'name': 'Austin Oct 2026'}, {'id': 't2', 'name': 'Zermatt'}]
catalog = {n: {'id': 'L' + str(i)} for i, n in enumerate(
    ['Restaurant ✅', 'Restaurant ❓', 'UberEats Maxx ✅', 'UberEats Maxx ❓', 'Home',
     'Austin Oct 2026', 'Zermatt'])}
catalog['Saved places'] = {'id': 'observed-default-id', 'kind': 'saved_places', 'system': True, 'semantics': 'independent'}


def place(**kw):
    return {'listing_status': 'Active', 'id': pid, 'name': 'P', 'status': 'Want', 'place_type_ids': '[]', 'trip_ids': None, 'note': None,
            'gmaps_url': 'https://maps.google.com/?cid=2', 'lat': 1.0, 'lon': 2.0, 'visit_count': None,
            'last_went_on': None} | kw


plan, coords = build([place(status='Been', place_type_ids='["ubereats maxx", "home"]', trip_ids='["t1", "t2"]',
                            note='x', visit_count=2, last_went_on='2025-01-02')], types, trips, catalog)
assert sorted(plan[pid]['want']) == ['Austin Oct 2026', 'Home', 'Restaurant ✅', 'UberEats Maxx ✅', 'Zermatt']
assert plan[pid]['note'] == 'x\n---\nTrip: Austin Oct 2026, Zermatt\nVisits: 2, last 2025-01-02'
assert plan[pid]['url'] == 'https://maps.google.com/?cid=2' and plan[pid]['name'] == 'P'
assert coords == [{'id': pid, 'lat': 1.0, 'lon': 2.0}]

# Untagged = the verified system default; no custom capture list is required.
plan, _ = build([place(trip_ids='[]', visit_count=3, last_went_on='2025-01-02')], types, trips, catalog)
assert plan[pid] == {'url': 'https://maps.google.com/?cid=2', 'name': 'P', 'note': '', 'want': ['Saved places']}

# Display names do not establish system-list identity.
renamed = {k: v for k, v in catalog.items() if k != 'Saved places'}
renamed['Default saves'] = catalog['Saved places']
plan, _ = build([place()], types, trips, renamed)
assert plan[pid]['want'] == ['Default saves']
for bad_catalog in [
    {k: v for k, v in catalog.items() if k != 'Saved places'},
    catalog | {'Saved places': {'id': 'custom-list-id'}},
    catalog | {'Second default': {'id': 'another-id', 'kind': 'saved_places', 'system': True, 'semantics': 'independent'}},
    catalog | {'Saved places': {'kind': 'saved_places', 'system': True}},
    catalog | {'Saved places': {'id': 'aggregate-id', 'kind': 'saved_places', 'system': True, 'semantics': 'aggregate'}},
]:
    try:
        build([place()], types, trips, bad_catalog)
    except ValueError as error:
        assert 'system Saved places' in str(error), error
    else:
        raise AssertionError('A missing, custom or ambiguous default list must stop routing')
plan, _ = build([place(place_type_ids='["ubereats maxx"]', note='n')], types, trips, catalog)
assert sorted(plan[pid]['want']) == ['Restaurant ❓', 'UberEats Maxx ❓'] and plan[pid]['note'] == 'n'

for bad, message in [(place(trip_ids='["missing"]'), 'trip'),
                     (place(place_type_ids='["home"]', trip_ids='["t1"]'), 'list'),
                     (place(gmaps_url='https://maps.google.com/?cid=3'), 'disagree')]:
    small = {k: v for k, v in catalog.items() if k != 'Austin Oct 2026'} if message == 'list' else catalog
    try:
        build([bad], types, trips, small)
    except (KeyError, ValueError) as error:
        assert message in str(error).lower(), error
    else:
        raise AssertionError('An unresolvable trip, list or identity must stop the plan')
print('Plan membership and note rendering checks passed')

# Held identities must be absent from both desired and known membership sets.
for state in ['Changed', 'Unavailable', 'Unchecked', None]:
    assert build([place(listing_status=state, place_type_ids='["missing"]')], types, trips, catalog) == ({}, [])
