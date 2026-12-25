#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Reconcile Maps using requests observed in its signed-in browser session.

Input state lives in PLAN_DIR: rebuild_plan.json, list-catalog.json,
places-with-coordinates.json. CDP_PORT and CDP_TARGET select the browser.
The session must hold successful create/delete/note request templates in
memory (see SKILL.md). No credentials are written to disk or command arguments.
Dry-run by default. --apply writes, then re-reads each list to verify.
"""
import argparse
import base64
import json
import os
import re
import struct
import subprocess
import time
from pathlib import Path
from listing_status import protect_plan, check_write
from urllib.parse import parse_qs, urlparse


def load_catalog(root):
    catalog = json.loads((root / 'list-catalog.json').read_text())
    state = Path(os.environ.get('XDG_STATE_HOME', Path.home() / '.local/state'))
    current = state / 'places-sync/list-catalog.json'
    if current.is_file() and current.resolve() != (root / 'list-catalog.json').resolve():
        configured = {ref['id']: ref for ref in json.loads(current.read_text()).values()}
        for ref in catalog.values():
            saved = configured.get(ref['id'], {})
            for field in ['kind', 'system', 'semantics', 'entity_type']:
                if field in saved:
                    ref[field] = saved[field]
            ref['protected_notes'] = sorted(set(ref.get('protected_notes', [])) |
                                            set(saved.get('protected_notes', [])))
    return catalog


def coordinate_key(lat, lon):
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError('Invalid pin coordinates')
    return f'pin:{lat:.7f},{lon:.7f}'


def item_key(row):
    if len(row[1]) > 6 and row[1][6]:
        return str(int(row[1][6][1]) % 2**64)
    return coordinate_key(*row[1][5][2:4])


def entity(pid, url):
    query = parse_qs(urlparse(url).query).get('q')
    if query:
        return None, coordinate_key(*map(float, query[0].split(',')))
    raw = base64.urlsafe_b64decode(pid + '=' * (-len(pid) % 4))
    if len(raw) != 20 or raw[:3] != b'\x0a\x12\x09' or raw[11] != 17:
        raise ValueError('Unrecognized place ID encoding; resolve through Maps first')
    fid, cid = str(struct.unpack('<Q', raw[3:11])[0]), str(struct.unpack('<Q', raw[12:])[0])
    match = re.search(r'[?&]cid=(\d+)', url)
    if not match or match[1] != cid:
        raise ValueError('Place ID and Maps URL disagree')
    return fid, cid


def pb_text(text):
    return text.replace('*', '*2A').replace('!', '*21')


def list_reference(lid, ref):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', lid):
        raise ValueError('Invalid list identity')
    kind = ref.get('entity_type', 1)
    if kind not in {1, 6}:
        raise ValueError('Unobserved list entity type')
    return (f'!1m8!1s{lid}!2e6!3m1!1e1!3m1!1e9!3m1!1e15'
            if kind == 6 else f'!1m4!1s{lid}!2e1!3m1!1e1')


MARKER = '---'


def render_note(note, trips, visit_count, last_went_on):
    """Pushed note: places.note, then a marker line and generated lines (none if nothing to say)."""
    note = note or ''
    if MARKER in note.split('\n'):
        raise ValueError('places.note contains the reserved footer marker line')
    lines = []
    if trips:
        lines.append('Trip: ' + ', '.join(dict.fromkeys(trips)))
    if visit_count:
        date = (', last ' if visit_count > 1 else ', ') + last_went_on if last_went_on else ''
        lines.append(f'Visits: {visit_count}{date}')
    return '\n'.join(([note] if note else []) + [MARKER] + lines) if lines else note


def strip_footer(text):
    """Google note without the generated footer: everything before the first marker line."""
    lines = (text or '').split('\n')
    return '\n'.join(lines[:lines.index(MARKER)]) if MARKER in lines else (text or '')


def differences(want, actual, known, preserve_memberships=False, protected_notes=()):
    return (want.keys() - actual.keys(),
            set() if preserve_memberships else (actual.keys() & set(known)) - want.keys(),
            {cid for cid in (want.keys() & actual.keys()) - set(protected_notes)
             if (want[cid]['note'] or '') != (actual[cid]['note'] or '')})


def queue_removals(ref, actual, known, verified, tags):
    """Only clear matching captures after fresh reads of every category."""
    if not (ref.get('kind') == 'saved_places' and ref.get('system') is True
            and ref.get('entity_type') == 6 and ref.get('semantics') == 'independent'
            and ref.get('owned') is True):
        return set()
    return {cid for cid in (actual.keys() & known.keys()) - set(ref.get('protected_notes', []))
            if tags.intersection(known[cid]['want']) and actual[cid]['title'] == known[cid]['name']
            and actual[cid]['note'] == (known[cid]['note'] or '')
            and all(cid in verified.get(name, ()) for name in known[cid]['want'])}


def text_differs(want, actual):
    """Memberships whose Google text (footer stripped) differs from places.note: review before pushing."""
    return {cid for cid in want.keys() & actual.keys()
            if strip_footer(want[cid]['note']) != strip_footer(actual[cid]['note'])}


def title_differs(want, actual):
    return {cid for cid in want.keys() & actual.keys()
            if want[cid]['name'] != actual[cid]['title']}


def browser_request(command, code, delay):
    result = subprocess.run(command, input=code, text=True, capture_output=True, timeout=60, check=False)
    time.sleep(delay)
    if result.returncode:
        raise RuntimeError('Browser request failed; inspect the selected page before restarting')
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--phase', choices=['add', 'notes', 'remove', 'verify'])
    parser.add_argument('--list-id', help='Restrict a probe to one stable list ID')
    parser.add_argument('--queue-only', action='store_true', help='Only remove verified captures from Saved places')
    parser.add_argument('--delay', type=float, default=1.0, help='Seconds after every read or write')
    args = parser.parse_args()
    if args.queue_only and (args.phase != 'remove' or args.list_id):
        parser.error('--queue-only requires --phase remove and all destination lists')
    if args.delay < 0:
        parser.error('--delay must be nonnegative')
    root = Path(os.environ['PLAN_DIR'])
    bridge = os.environ.get('CDP_EVAL', 'cdp-eval')  # chrome-control's cdp-eval.mjs path; set by the skill
    port, target = os.environ['CDP_PORT'], os.environ['CDP_TARGET']

    def browser(code):
        return browser_request(['node', bridge, port, '-', '--target', target], code, args.delay)

    def read_list(lid, ref):
        pb = list_reference(lid, ref) + '!2e2!3e3!4i1000!8i3!16b1'
        code = '''(async()=>{const r=await fetch('/maps/preview/entitylist/getlist?'+
        new URLSearchParams({authuser:'0',hl:'en',gl:'us',pb:PB}),{cache:'no-store'});
        const t=await r.text();if(!r.ok||!t.startsWith(")]}'"))return JSON.stringify({error_status:r.status,
          human_verification:new URL(r.url).pathname==='/sorry/index'});
        return JSON.stringify(JSON.parse(t.slice(4)))})()'''.replace('PB', json.dumps(pb))
        data = browser(code)
        if isinstance(data, dict) and 'error_status' in data:
            raise RuntimeError('List read failed (HTTP '+str(data['error_status'])+'); '+
                               ('human Google verification required' if data['human_verification'] else 'inspect before restarting'))
        meta = data[0]
        rows = meta[8] or []
        if (meta[0][0] != lid or meta[0][1] != ref.get('entity_type', 1)
                or len(rows) != meta[12]):
            raise RuntimeError('Incomplete list response; do not reconcile a partial list')
        actual = {}
        for row in rows:
            cid = item_key(row)
            if cid in actual:
                raise RuntimeError('Duplicate place in list; inspect before reconciling')
            actual[cid] = {'note': row[3] or '', 'title': row[2] or ''}
        return data, actual

    source = {p['id']: p for p in json.loads((root/'places-with-coordinates.json').read_text())}
    plan = json.loads((root/'rebuild_plan.json').read_text())['plan']
    if args.apply:
        plan = protect_plan(plan)
    catalog = load_catalog(root)
    known = {}
    for pid, place in plan.items():
        row = source[pid]
        fid, cid = entity(pid, place['url'])
        if row['lat'] is None or row['lon'] is None or not (-90 <= row['lat'] <= 90 and -180 <= row['lon'] <= 180):
            raise ValueError('Missing or invalid coordinates')
        if fid is None and cid != coordinate_key(row['lat'], row['lon']):
            raise ValueError('Pin URL and source coordinates disagree')
        if len(place['note'] or '') > 4000:
            raise ValueError('A note exceeds the Maps limit')
        if cid in known:
            raise ValueError('Duplicate source CID')
        known[cid] = dict(place, pid=pid, fid=fid, cid=cid, lat=row['lat'], lon=row['lon'])
    missing_lists = {name for p in known.values() for name in p['want']} - catalog.keys()
    if missing_lists:
        raise ValueError('Destination lists are missing from the catalog')

    def mutate(phase, lid, place, ref):
        payload = dict(place, list_id=lid, phase=phase, list_ref=list_reference(lid, ref))
        payload['name64'] = base64.urlsafe_b64encode(payload['name'].encode()).decode().rstrip('=')
        payload['name'] = pb_text(payload['name'])
        payload['note'] = pb_text(payload['note'] or '')
        code = '''(async()=>{const p=PAYLOAD;
        if(!location.pathname.startsWith('/maps')||/unusual traffic|not a robot/i.test(document.body.innerText))
          throw Error('Human browser verification required');
        const template=p.fid===null?(p.phase==='add'?window.__pinCreateTemplate:
          p.phase==='remove'?window.__pinDeleteTemplate:window.__pinNoteTemplate):
          p.phase==='add'?window.__observedWrites.find(x=>x.url.includes('/entitylist/createitem')&&x.status===200)?.url:
          p.phase==='remove'?window.__deleteTemplate:window.__noteTemplate;
        if(!template)throw Error('No successful observed request template');
        const u=new URL(template,location.href);
        const endpoint=p.phase==='add'?'createitem':p.phase==='remove'?'deleteitem':'updateitem';
        if(u.origin!==location.origin||u.pathname!=='/maps/preview/entitylist/'+endpoint)throw Error('Unexpected request template');
        let pb=u.searchParams.get('pb');
        if(!/!1m[0-9]+!1s[^!]+!2e[0-9]+(?:!3m1!1e[0-9]+)*/.test(pb))throw Error('Unknown list reference envelope');
        pb=pb.replace(/!1m[0-9]+!1s[^!]+!2e[0-9]+(?:!3m1!1e[0-9]+)*/,()=>p.list_ref)
          .replace(/!1y[^!]+!2y[^!]+/g,()=> '!1y'+p.fid+'!2y'+p.cid)
          .replace(/!3d[^!]+!4d[^!]+/g,()=> '!3d'+p.lat+'!4d'+p.lon);
        if(p.phase==='notes')pb=pb.replace(/!2s[^!]*/,()=> '!2s'+p.note);
        else pb=pb.replace(/!3s[^!]*/,()=> '!3s'+p.name)
          .replace(/!3z[^!]*/,()=> '!3z'+p.name64);
        u.searchParams.set('pb',pb);
        const r=await fetch(u);const t=await r.text();
        if(!r.ok||!t.startsWith(")]}'"))return JSON.stringify({ok:false,status:r.status});
        JSON.parse(t.slice(4));return JSON.stringify({ok:true,status:r.status})})()'''.replace('PAYLOAD', json.dumps(payload))
        result = browser(code)
        if not result['ok']:
            raise RuntimeError('Maps rejected the write (HTTP '+str(result['status'])+'); stop and inspect, do not retry blindly')

    tags = {name for name, ref in catalog.items() if ref.get('kind') == 'tag'}
    total_writes = 0
    for phase in ([args.phase] if args.phase else ['add', 'notes', 'remove', 'verify']):
        totals = {'missing': 0, 'extra_known': 0, 'notes': 0, 'text': 0, 'titles': 0, 'protected_notes': 0, 'unknown_preserved': 0}
        verified = {}
        for name, ref in sorted(catalog.items(), key=lambda pair: pair[1].get('entity_type') == 6):
            if not ref.get('owned', True) or ref.get('kind') not in {None, 'tag', 'trip', 'saved_places'}:
                continue
            lid = ref['id']
            if args.list_id and lid != args.list_id:
                continue
            data, actual = read_list(lid, ref)
            if data[0][4] != name:
                raise RuntimeError('List ID/name mismatch; inspect a possible rename')
            out = root/'api-snapshots'/phase
            out.mkdir(parents=True, exist_ok=True)
            (out/(lid+'-before.json')).write_text(json.dumps(data, ensure_ascii=False))
            want = {c: p for c, p in known.items() if name in p['want']}
            preserve = ref.get('entity_type') == 6
            protected = set(ref.get('protected_notes', []))
            add, remove, notes = differences(want, actual, known, preserve, protected)
            if phase in ('remove', 'verify'):
                if ref.get('kind') in ('tag', 'trip') and ref.get('owned') is True and data[0][1] == 1:
                    verified[name] = (want.keys() & actual.keys()) - notes - title_differs(want, actual) - protected
                elif preserve:
                    remove = queue_removals(ref, actual, known, verified, tags)
            todo = {'add': add, 'remove': remove, 'notes': notes, 'verify': set()}[phase]
            if args.queue_only and not preserve:
                todo = set()
            if args.apply:
                for cid in sorted(todo):
                    check_write(known[cid]['pid'], known[cid]['url'])
                    mutate(phase, lid, known[cid], ref)
                    total_writes += 1
                    with (root/'api-writes.ndjson').open('a') as log:
                        log.write(json.dumps({'time':time.time(),'phase':phase,'list_id':lid,'cid':cid})+'\n')
                if todo:
                    data, actual = read_list(lid, ref)
                    (out/(lid+'-after.json')).write_text(json.dumps(data, ensure_ascii=False))
                    add, remove, notes = differences(want, actual, known, preserve, protected)
                    if preserve and phase == 'remove':
                        remove = todo & actual.keys()
                    remaining = {'add':add, 'remove':remove, 'notes':notes}[phase]
                    if remaining:
                        raise RuntimeError(f'Verification failed for {name}: {len(remaining)} {phase} differences remain')
            text = text_differs(want, actual)
            titles = title_differs(want, actual)
            totals['missing'] += len(add)
            totals['extra_known'] += len(remove)
            totals['notes'] += len(notes)
            totals['text'] += len(text)
            totals['titles'] += len(titles)
            totals['protected_notes'] += len(protected & actual.keys())
            totals['unknown_preserved'] += len(actual.keys()-known.keys())
            print(json.dumps({'phase':phase,'list':name,'writes':len(todo) if args.apply else 0,
                              'missing':len(add),'extra_known':len(remove),'notes':len(notes),
                              'text':len(text),'titles':len(titles),
                              'protected_notes':len(protected & actual.keys())},ensure_ascii=False),flush=True)
        print(json.dumps({'phase':phase,'totals':totals,'writes':total_writes}),flush=True)
        (root/('api-'+phase+'-summary.json')).write_text(json.dumps(totals))
        if phase == 'verify' and any(totals[k] for k in ['missing','extra_known','notes','titles']):
            raise RuntimeError('Projection is incomplete; inspect the reported differences')
    print('DONE',flush=True)


if __name__ == '__main__':
    main()
