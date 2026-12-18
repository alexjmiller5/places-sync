#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Fill tag-list memberships from D1 into Google Maps. Read-only unless --apply.

Only writes by toggling rows in the save picker - the one automatable write
(see places-sync SKILL.md). Lists must already exist; missing ones are reported.
Idempotent: computes want - current per place, so re-runs never double-toggle.
usage: rebuild.py <tab-id | CDP targetId> [--apply] [START] [END]   (CDP mode: TAB = targetId from cdp-eval --new-window)
"""
import json, os, subprocess, sys, time
from pathlib import Path
from listing_status import protect_plan, check_write
S = os.environ.get("PLAN_DIR") or os.path.dirname(os.path.abspath(__file__))
args = [a for a in sys.argv[1:] if not a.startswith("--")]
TAB = args[0]
APPLY = "--apply" in sys.argv
START = int(args[1]) if len(args) > 1 else 0
END = int(args[2]) if len(args) > 2 else 10**9
plan = json.load(open(f"{S}/rebuild_plan.json"))["plan"]

import os
CDP = os.environ.get("CDP_PORT")            # set -> drive a Tier 3/4 Chrome via cdp-eval.mjs instead of chrome-cli
EVAL = os.environ.get("CDP_EVAL", "cdp-eval")  # chrome-control's cdp-eval.mjs path; set by the skill
def js(c):
    if CDP:
        r = subprocess.run(["node", EVAL, CDP, c, "--target", TAB, "--url", "google.com/maps"], capture_output=True, text=True, timeout=60)
        if r.returncode:
            raise RuntimeError("Browser bridge failed: " + r.stderr.strip())
        return r.stdout.strip()
    return subprocess.run(["chrome-cli","execute",c,"-t",TAB],capture_output=True,text=True).stdout.strip()
ROWS = 'var rows=[...document.querySelectorAll("[role=menuitemradio]")].filter(function(e){return /· \\d+ place/.test(e.innerText||"")});'
NAME = 'function nm(r){return r.innerText.split("\\n").map(function(s){return s.trim()}).filter(function(s){return s&&/[A-Za-z0-9]/.test(s)&&!/· \\d+ place/.test(s)})[0]}'
BTN  = 'var b=[...document.querySelectorAll(\'button[aria-label^="Save"]\')].find(e=>e.closest(\'[role="main"]\')&&e.getBoundingClientRect().width);'

CAPTCHA = 'var t=(document.body&&document.body.innerText)||""; (/google\\.com\\/sorry/.test(location.href)||/unusual traffic|not a robot|I\'m not a robot/i.test(t))?"captcha":"ok"'
def wait_if_captcha():
    """Google's unusual-traffic wall: never automate past it - park until a human clears it."""
    parked = False
    while js(CAPTCHA) == "captcha":
        if not parked: print("!! CAPTCHA wall - waiting for a human to clear it", flush=True); parked = True
        time.sleep(60)
    if parked: print("!! captcha cleared, resuming", flush=True)

def fresh(u):
    wait_if_captcha()
    js('window.location.href="https://www.google.com/maps"; "away"'); time.sleep(3.5)
    wait_if_captcha()
    js('window.location.href='+json.dumps(u)+'; "n"')
    for _ in range(9):
        time.sleep(2)
        if js(BTN+'b?"ok":"no"') == "ok": time.sleep(1.5); return True
        if js(CAPTCHA) == "captcha": wait_if_captcha(); return fresh(u)
    return False

def picker():
    n = js(ROWS+'""+rows.length')
    if n.isdigit() and int(n) > 50: return True
    for _ in range(3):
        if js(BTN+'b?(b.click(),"ok"):"nb"') == "ok":
            time.sleep(6)
            n = js(ROWS+'""+rows.length')
            if n.isdigit() and int(n) > 50: return True
        time.sleep(3)
    return False

def close(): js('document.body.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape"})); "x"')

def membership():
    out = js(ROWS+NAME+'JSON.stringify(rows.filter(function(r){return r.getAttribute("aria-checked")==="true"}).map(nm))')
    try: return set(json.loads(out))
    except Exception: return None

def all_lists():
    out = js(ROWS+NAME+'JSON.stringify(rows.map(nm))')
    try: return set(json.loads(out))
    except Exception: return set()

def toggle(lst):
    find = '(function(){'+ROWS+NAME+'return rows.find(function(e){return nm(e)==='+json.dumps(lst)+'})})()'
    if CDP:   # Chrome 152+ ignores synthetic clicks on picker rows: trusted click via the bridge
        result = subprocess.run(["node", EVAL, CDP, "--click", find, "--target", TAB, "--url", "google.com/maps"], capture_output=True, text=True, timeout=60)
        if result.returncode: raise RuntimeError("Browser click failed: " + result.stderr.strip())
        r = result.stdout.strip()
        r = "clicked" if r.startswith("clicked") else "notfound"
    else:
        r = js('var r='+find+'; r?(r.click(),"clicked"):"notfound"')
    time.sleep(4)
    toast = js('var t=document.body.innerText||""; var m=t.match(/(Saved to|Removed from)[^\\n]{0,60}/); m?m[0]:"none"')
    if lst not in toast: toast = "no toast"
    close()
    return r, toast

def read_membership(u):
    """fresh load + picker + aria-checked rows (the only trustworthy read)"""
    if not fresh(u) or not picker(): return None
    m = membership(); close(); return m

def pending_lists(wanted, current, existing):
    # Missing destination lists are still outstanding; never mask them with an intersection.
    return set(wanted) - set(current)

if APPLY:
    plan = protect_plan(plan)
items = sorted(plan.items(), key=lambda kv: kv[1]["name"])[START:END]
if os.environ.get("ONLY_IDS"):
    ids = set(json.load(open(os.environ["ONLY_IDS"])))
    items = [(pid, info) for pid, info in items if pid in ids]
RESULTS = os.environ.get("RESULTS_FILE")
completed = {}
if RESULTS and os.path.exists(RESULTS):
    for line in open(RESULTS):
        try:
            row = json.loads(line)
            if row['status'] == 'OK': completed[row['id']] = row['want']
        except (ValueError, KeyError): pass

def record(pid, info, status):
    if RESULTS:
        with open(RESULTS, 'a') as out:
            out.write(json.dumps({'id':pid,'status':status,'want':sorted(info['want']),'time':time.time()})+'\n')

ok = err = skip = wrote = 0
failures = 0
existing = None
for i, (pid, info) in enumerate(items, START+1):
    if completed.get(pid) == sorted(info['want']): continue
    if not fresh(info["url"]) or not picker():
        record(pid, info, 'ERR')
        print(f"[{i}] {info['name'][:32]:34s} ERR load", flush=True); err += 1; failures += 1
        if failures >= 3: raise RuntimeError('Three consecutive browser failures; stopping for inspection')
        continue
    failures = 0
    if existing is None:
        existing = all_lists()
        missing = sorted({l for p in plan.values() for l in p["want"]} - existing)
        print(f"-- picker has {len(existing)} lists; {len(missing)} plan lists MISSING", flush=True)
        if missing: print("-- missing: " + ", ".join(missing[:8]) + (" ..." if len(missing) > 8 else ""), flush=True)
    cur = membership()
    if cur is None:
        close(); print(f"[{i}] {info['name'][:32]:34s} ERR read", flush=True); err += 1; continue
    todo = sorted(pending_lists(info["want"], cur, existing))
    unavailable = set(todo) - existing
    if unavailable: raise RuntimeError('Destination lists missing: ' + ', '.join(sorted(unavailable)))
    if not todo:
        close(); record(pid, info, 'OK'); print(f"[{i}] {info['name'][:32]:34s} OK  nothing to add", flush=True); skip += 1; continue
    if not APPLY:
        close(); print(f"[{i}] {info['name'][:32]:34s} DRY would add: {', '.join(todo)}", flush=True); ok += 1; continue
    log = []
    for lst in todo:
        if not picker(): log.append(f"{lst}=ERR"); continue
        check_write(pid, info["url"])
        r, toast = toggle(lst)
        log.append(f"{lst}={'✓' if toast != 'no toast' else '?'}")
        wrote += 1
        time.sleep(2)
    time.sleep(6)
    final = read_membership(info["url"])
    missing = sorted(set(info['want']) - final) if final is not None else None
    if missing:                       # retry ONLY what the fresh read says is still missing
        for lst in missing:
            check_write(pid, info["url"])
            if picker(): toggle(lst); wrote += 1; time.sleep(2)
        time.sleep(6)
        final = read_membership(info["url"])
        missing = sorted(set(info['want']) - final) if final is not None else None
    status = "OK " if missing == [] else "ERR"
    record(pid, info, status.strip())
    print(f"[{i}] {info['name'][:32]:34s} {status} {' '.join(log)}" + (f"  still missing: {missing}" if missing else "") + ("  (verify read failed)" if final is None else ""), flush=True)
    ok += (status == "OK "); err += (status != "OK ")
print(f"\nDONE ok={ok} skipped={skip} err={err} toggles={wrote}")
