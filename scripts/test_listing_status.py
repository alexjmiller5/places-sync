#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Run with uv run --script test_listing_status.py. No network or user data."""
from unittest.mock import patch
from listing_status import classify, coordinate_url, eligible, inspect_place, protect_plan
from maps_api import differences

row = dict(id='key', listing_status='Active', lat=0, lon=-1, gmaps_url='https://maps.google.com/?cid=123')
assert coordinate_url(row).endswith('query=0%2C-1')
assert coordinate_url(dict(row, lat=None)) is None
assert classify('key', {'status':'OK','result':{'place_id':'key'}}) == 'Active'
assert classify('key', {'status':'OK','result':{'place_id':'other'}}) == 'Changed'
assert classify('key', {'status':'NOT_FOUND'}) == 'Unavailable'
for status in ['ZERO_RESULTS','REQUEST_DENIED','UNKNOWN_ERROR','OVER_QUERY_LIMIT','EXC','INVALID_REQUEST','OK',None]:
    assert classify('key', {'status':status}) is None
for status in ['Unavailable','Changed',None,'Unchecked','unexpected']:
    assert not eligible(dict(row, listing_status=status))
assert eligible(row)
pin = dict(row, id='pin-id', listing_status='Pin', gmaps_url='https://maps.google.com/?q=0,-1')
assert eligible(pin) and not eligible(dict(row, listing_status='Pin'))
assert inspect_place(dict(pin, listing_status='Changed'))['status'] == 'Review'
assert not eligible(dict(row, gmaps_url='https://maps.google.com/?cid=123&q=0,-1'))
assert not eligible(dict(row, gmaps_url='https://maps.google.com/?cid=bad'))
with patch('listing_status.api') as request:
    assert inspect_place(pin)['status']=='Pin'
    request.assert_not_called()
    request.return_value={'status':'OK','result':{'place_id':'key'}}
    assert inspect_place(dict(row,listing_status='Unavailable'))['status']=='Review'
    assert inspect_place(dict(row,listing_status='Changed'))['status']=='Review'
    assert inspect_place(row)['status']=='Active'
    request.assert_called_with('details',place_id='key',fields='place_id')
old={'key':{'url':row['gmaps_url']}}
with patch('listing_status.live_rows',return_value=[dict(row,listing_status='Unavailable')]):
    assert not protect_plan(old)
with patch('listing_status.live_rows',return_value=[]):
    assert not protect_plan(old)
assert differences({}, {'123':{'note':'preserve'}}, {}) == (set(),set(),set())


from listing_status import check_write
for reply in [{'status':'NOT_FOUND'}, {'status':'OK','result':{'place_id':'other'}}, {'status':'OVER_QUERY_LIMIT'}]:
    with patch('listing_status.sql',return_value=[row]), patch('listing_status.api',return_value=reply), patch('listing_status.persist') as save:
        try:
            check_write('key',row['gmaps_url'])
        except RuntimeError:
            pass
        else:
            raise AssertionError('An unverified write was allowed')
        assert save.called == (reply['status'] != 'OVER_QUERY_LIMIT')
with patch('listing_status.sql',return_value=[dict(row, listing_status='Unavailable')]),patch('listing_status.api') as request:
    try:
        check_write('key',row['gmaps_url'])
    except RuntimeError:
        pass
    else:
        raise AssertionError('Stale plan bypassed hold')
    request.assert_not_called()

from unittest.mock import Mock
from discover import new_target
from resolve_place import enrich

resolver = Mock()
resolver.enrich.return_value = {'_error': 'NOT_FOUND'}
resolver.search_near.return_value = []
assert new_target(lat=1, lon=2, cid='123', rp=resolver)['id'] is None
resolver.search_near.assert_not_called()
with patch('resolve_place.details',return_value={'status':'OK','result':{'place_id':'new','url':'https://maps.google.com/?cid=456'}}):
    assert enrich('123', {})['_error'] == 'IDENTITY_CHANGED'

import sqlite3
from listing_status import persist

db = sqlite3.connect(':memory:')
db.row_factory = sqlite3.Row
db.execute('CREATE TABLE places(id TEXT, updated_at TEXT, deleted_at TEXT, listing_status TEXT, listing_checked_at TEXT, note TEXT)')
db.execute("INSERT INTO places VALUES ('key','v1',NULL,'Unchecked',NULL,'keep')")
with patch('listing_status.sql', side_effect=lambda query: db.execute(query).fetchall()):
    persist([(dict(row, updated_at='v1'), 'Changed')], 't1')
    try:
        persist([(dict(row, updated_at='stale'), 'Active')], 't2')
    except RuntimeError:
        pass
    else:
        raise AssertionError('Concurrent edit was overwritten')
    assert tuple(db.execute('SELECT * FROM places').fetchone()) == ('key','v1',None,'Changed','t1','keep')
db.close()
print('Listing checks, holds, recovery, pins and guarded updates passed')
