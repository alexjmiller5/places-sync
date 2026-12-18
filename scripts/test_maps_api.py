#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Run with uv run --script test_maps_api.py; no browser or personal data."""
import base64
import contextlib
import io
import json
import struct
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from maps_api import (
    browser_request,
    coordinate_key,
    differences,
    entity,
    item_key,
    main,
    list_reference,
    load_catalog,
    pb_text,
    queue_removals,
    render_note,
    strip_footer,
    text_differs,
    title_differs,
)

# Every bridge call is paced, including reads on empty/already-correct lists.
with patch('maps_api.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='[]')) as run, patch('maps_api.time.sleep') as sleep:
    for operation in ['read', 'write']:
        assert browser_request(['bridge'], operation, 1.5) == []
        assert sleep.call_count == run.call_count
        sleep.assert_called_with(1.5)

pid = base64.urlsafe_b64encode(b'\x0a\x12\x09' + struct.pack('<Q', 123) + b'\x11' + struct.pack('<Q', 456)).decode().rstrip('=')
assert entity(pid, 'https://maps.google.com/?cid=456') == ('123', '456')
assert entity('own-pin', 'https://maps.google.com/?q=12.25,-45.5') == (None, 'pin:12.2500000,-45.5000000')
assert coordinate_key(12.25, -45.49999999999999) == 'pin:12.2500000,-45.5000000'
assert item_key([None, [None, None, '', None, '', [None, None, 12.25, -45.5]]]) == 'pin:12.2500000,-45.5000000'
try:
    coordinate_key(91, 0)
except ValueError:
    pass
else:
    raise AssertionError('Invalid pin coordinates must fail')
try:
    entity(pid, 'https://maps.google.com/?cid=789')
except ValueError:
    pass
else:
    raise AssertionError('A mismatched URL must not address another place')
assert pb_text('Hi! *21\n100%') == 'Hi*21 *2A21\n100%'
assert list_reference('custom-id', {}) == '!1m4!1scustom-id!2e1!3m1!1e1'
assert list_reference('native-id', {'entity_type': 6}) == '!1m8!1snative-id!2e6!3m1!1e1!3m1!1e9!3m1!1e15'
assert differences({'a': {'note': 'new'}, 'b': {'note': ''}},
                   {'a': {'note': 'old'}, 'c': {'note': ''}, 'unknown': {'note': ''}},
                   {'a', 'b', 'c'}) == ({'b'}, {'c'}, {'a'})
assert title_differs({'a': {'name': 'Right Venue'}, 'b': {'name': 'Other Venue'}},
                     {'a': {'title': 'Stale Venue'}, 'b': {'title': 'Other Venue'},
                      'unknown': {'title': 'Preserve Me'}}) == {'a'}
assert differences({}, {'a': {'note': 'keep'}}, {'a'}, preserve_memberships=True) == (set(), set(), set())
assert differences({'a': {'note': 'canonical'}}, {'a': {'note': 'native'}}, {'a'},
                   protected_notes={'a'}) == (set(), set(), set())

# A complete list with correct identities and notes still fails verification
# when its hidden title is stale. The bridge is mocked; no browser is used.
with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    current = root / 'places-sync'
    current.mkdir()
    (current / 'list-catalog.json').write_text(json.dumps({'Configured Label': {
        'id': 'observed-id', 'kind': 'saved_places', 'system': True,
        'entity_type': 6, 'semantics': 'independent', 'protected_notes': ['protected-cid'],
    }}))
    (root / 'list-catalog.json').write_text(json.dumps({'Fresh Label': {'id': 'observed-id'}}))
    with patch.dict('maps_api.os.environ', XDG_STATE_HOME=directory):
        configured = load_catalog(root)['Fresh Label']
        assert configured['entity_type'] == 6 and configured['kind'] == 'saved_places'
        assert configured['protected_notes'] == ['protected-cid']
    # The rest of this fixture stays isolated from the user's current catalog.
    place = {'name': 'Right Venue', 'url': 'https://maps.google.com/?cid=456', 'note': '', 'want': ['Test List']}
    (root / 'rebuild_plan.json').write_text(json.dumps({'plan': {pid: place}}))
    (root / 'places-with-coordinates.json').write_text(json.dumps([{'id': pid, 'lat': 1, 'lon': 2}]))
    (root / 'list-catalog.json').write_text(json.dumps({
        'Test List': {'id': 'test-list'},
        'Unmanaged List': {'id': 'unmanaged-list', 'kind': 'other'},
        'Followed': {'id': 'followed-list', 'kind': 'tag', 'owned': False},
    }))
    metadata = [None] * 18
    metadata[0], metadata[4], metadata[12] = ['test-list', 1], 'Test List', 1
    metadata[8] = [[None, [None, None, None, None, None, None, [123, 456]], 'Stale Venue', '']]
    with patch('listing_status.live_rows', return_value=[dict(id=pid, listing_status='Active', gmaps_url=place['url'])]), patch.dict('maps_api.os.environ', PLAN_DIR=directory, XDG_STATE_HOME=directory, CDP_PORT='0', CDP_TARGET='test-target'), patch('sys.argv', ['maps_api.py', '--phase', 'verify']), patch('maps_api.browser_request', return_value=[metadata]), contextlib.redirect_stdout(io.StringIO()):
        try:
            main()
        except RuntimeError as error:
            assert 'Projection is incomplete' in str(error)
        else:
            raise AssertionError('Hidden title corruption must fail the verification phase')
        metadata[8][0][2] = 'Right Venue'
        main()
    place['want'] = []
    (root / 'rebuild_plan.json').write_text(json.dumps({'plan': {pid: place}}))
    # A pre-protection plan would remove this custom-list member.
    with (
        patch('listing_status.live_rows', return_value=[dict(id=pid, listing_status='Changed', gmaps_url=place['url'])]),
        patch.dict('maps_api.os.environ', PLAN_DIR=directory, XDG_STATE_HOME=directory, CDP_PORT='0', CDP_TARGET='test-target'),
        patch('sys.argv', ['maps_api.py', '--phase', 'remove', '--apply']),
        patch('maps_api.browser_request', return_value=[metadata]) as bridge,
        patch('maps_api.check_write') as guard,
        contextlib.redirect_stdout(io.StringIO()),
    ):
        main()
        guard.assert_not_called()
        assert bridge.call_count == 1
    (root / 'list-catalog.json').write_text(json.dumps({'Native Default': {
        'id': 'native-list', 'entity_type': 6,
    }}))
    metadata[0], metadata[4] = ['native-list', 6], 'Native Default'
    with patch('listing_status.live_rows', return_value=[dict(id=pid, listing_status='Active', gmaps_url=place['url'])]), patch.dict('maps_api.os.environ', PLAN_DIR=directory, XDG_STATE_HOME=directory, CDP_PORT='0', CDP_TARGET='test-target'), patch('sys.argv', ['maps_api.py', '--phase', 'remove', '--apply']), patch('maps_api.browser_request', return_value=[metadata]) as bridge, contextlib.redirect_stdout(io.StringIO()):
        main()
        assert bridge.call_count == 1, 'Never remove a capture without verified categories'
        assert '!1m8!1snative-list!2e6' in bridge.call_args.args[1]
    # Catalog order cannot let the inbox run ahead of its replacement.
    place['want'] = ['Cafe']
    (root / 'rebuild_plan.json').write_text(json.dumps({'plan': {pid: place}}))
    (root / 'list-catalog.json').write_text(json.dumps({
        'Native Default': dict(id='native-list', entity_type=6, system=True,
                               semantics='independent', owned=True, kind='saved_places'),
        'Cafe': dict(id='cafe', kind='tag', owned=True),
    }))
    category = metadata.copy()
    category[0], category[1], category[4] = ['cafe', 1], 1, 'Cafe'
    empty = metadata.copy()
    empty[8], empty[12] = [], 0
    with (
        patch('listing_status.live_rows', return_value=[dict(id=pid, listing_status='Active', gmaps_url=place['url'])]),
        patch.dict('maps_api.os.environ', PLAN_DIR=directory, XDG_STATE_HOME=directory, CDP_PORT='0', CDP_TARGET='test-target'),
        patch('sys.argv', ['maps_api.py', '--phase', 'remove', '--queue-only', '--apply']),
        patch('maps_api.browser_request', side_effect=[[category], [metadata], {'ok': True}, [empty]]) as bridge,
        patch('maps_api.check_write') as guard,
        contextlib.redirect_stdout(io.StringIO()),
    ):
        main()
        guard.assert_called_once_with(pid, place['url'])
        assert 'native-list' in bridge.call_args_list[2].args[1]
        assert bridge.call_count == 4
    place['want'], place['note'] = ['Native Default'], 'Canonical note'
    (root / 'rebuild_plan.json').write_text(json.dumps({'plan': {pid: place}}))
    (root / 'list-catalog.json').write_text(json.dumps({'Native Default': {
        'id': 'native-list', 'entity_type': 6, 'protected_notes': ['456'],
    }}))
    metadata[8][0][3] = 'Different native note'
    with patch('listing_status.live_rows', return_value=[dict(id=pid, listing_status='Active', gmaps_url=place['url'])]), patch.dict('maps_api.os.environ', PLAN_DIR=directory, XDG_STATE_HOME=directory, CDP_PORT='0', CDP_TARGET='test-target'), patch('sys.argv', ['maps_api.py', '--phase', 'notes', '--apply']), patch('maps_api.browser_request', return_value=[metadata]) as bridge, contextlib.redirect_stdout(io.StringIO()):
        main()
        assert bridge.call_count == 1, 'Protected per-membership notes must not be overwritten'

# Pushed note = the owner's text, a marker line, then generated Key: value lines.
cases = [
    (('Great tacos', ['Austin Oct 2026'], 3, '2025-06-02'),
     'Great tacos\n---\nTrip: Austin Oct 2026\nVisits: 3, last 2025-06-02'),
    (('', ['A', 'B', 'A'], None, None), '---\nTrip: A, B'),
    ((None, [], 1, '2024-05-01'), '---\nVisits: 1, 2024-05-01'),
    (('Two\nlines', [], 2, None), 'Two\nlines\n---\nVisits: 2'),
    (('Only text', [], 0, None), 'Only text'),
    (('', [], None, None), ''),
    ((None, None, None, None), ''),
]
for (note, trips, visits, last), pushed in cases:
    assert render_note(note, trips, visits, last) == pushed, (note, render_note(note, trips, visits, last))
    assert strip_footer(pushed) == (note or ''), pushed
for reserved in ['---', 'a\n---', '---\nb']:
    try:
        render_note(reserved, ['A'], None, None)
    except ValueError:
        pass
    else:
        raise AssertionError('A note containing the marker line must not be pushed')
assert strip_footer(None) == '' and strip_footer('plain') == 'plain'
assert strip_footer('a --- b\n----') == 'a --- b\n----'
assert strip_footer('Owner\n---\nTrip: A\ntyped below') == 'Owner'
assert strip_footer('Owner\n---\nTrip: A\n---\nmore') == 'Owner'
# Footer-only changes are not Google-side text edits; text above the marker is.
assert text_differs({'a': {'note': 'x\n---\nTrip: A'}, 'b': {'note': 'y'}, 'c': {'note': ''}},
                    {'a': {'note': 'x'}, 'b': {'note': 'y edited\n---\nTrip: Old'}, 'c': {'note': ''}}) == {'b'}
print('Entity identity, text escaping, note footer, and reconciliation checks passed')

# Only a verified category can replace the capture membership.
capture = dict(kind='saved_places', system=True, entity_type=6, semantics='independent', owned=True)
entry = dict(title='Venue', note='keep')
planned = dict(name='Venue', note='keep', want=['Cafe', 'Food'])
def ready(row=entry, ref=capture, destinations=None, place=planned):
    verified = {'Cafe': {'x'}, 'Food': {'x'}} if destinations is None else destinations
    return queue_removals(ref, {'x': row, 'unknown': entry}, {'x': place}, verified, {'Cafe'})
assert ready() == {'x'}
assert not ready(destinations={'Cafe': {'x'}})
assert not ready(destinations={'Cafe': {'x'}, 'Food': {'other'}})
assert not ready(ref=dict(capture, protected_notes=['x']))
assert not ready(ref=dict(capture, semantics='aggregate'))
assert not ready(row=dict(entry, note='changed'))
assert not ready(row=dict(entry, title='different'))
assert not ready(place=dict(planned, want=[]))
assert not ready(place=dict(planned, want=['Saved places']))
assert not ready(place=dict(planned, want=['Food']))  # trip alone
