#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Create Google Maps saved lists from the Saved panel (the only flow whose Create works).
Recipe (verified 2026-09-04): navigate to the Saved panel URL, synthetic-click "New list"
(creates 'Untitled list' immediately via entitylist/create), set the name input with the
native setter + input/change/blur (entitylist/update renames it), verify h1.
usage: mklists.py <tab> <names.json>"""
import json, subprocess, sys, time
TAB, NAMES = sys.argv[1], json.load(open(sys.argv[2]))
PANEL = "https://www.google.com/maps/@0,0,3z/data=!4m2!10m1!1e1"
def js(c): return subprocess.run(["chrome-cli","execute",c,"-t",TAB],capture_output=True,text=True,timeout=40).stdout.strip()
def panel():
    js(f'window.location.href="{PANEL}"; "n"')
    for _ in range(8):
        time.sleep(2)
        if js('var b=[...document.querySelectorAll("button")].find(function(e){return /new list/i.test(e.innerText||"")}); (b&&b.offsetParent)?"ok":"no"')=="ok": time.sleep(1); return True
    return False
def existing():
    t=js('JSON.stringify(document.body.innerText.slice(0,20000))')
    try: return json.loads(t)
    except Exception: return ""
ok=err=skip=0
for name in NAMES:
    try:
        if not panel(): print(f"{name:<24} ERR panel",flush=True); err+=1; continue
        if name in [l.strip() for l in existing().split('\n')]: print(f"{name:<24} SKIP exists",flush=True); skip+=1; continue
        js('var b=[...document.querySelectorAll("button")].find(function(e){return /new list/i.test(e.innerText||"")}); b.click(); "c"')
        for _ in range(6):
            time.sleep(1.5)
            if js('[...document.querySelectorAll("input[type=text]")].some(function(e){return e.offsetParent!==null&&e.value==="Untitled list"})?"y":"n"')=="y": break
        n=json.dumps(name)
        r=js('var i=[...document.querySelectorAll("input[type=text]")].filter(function(e){return e.offsetParent!==null&&e.value==="Untitled list"})[0]; if(!i){"no name input"} else { i.focus(); var s=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,"value").set; s.call(i,'+n+'); i.dispatchEvent(new InputEvent("input",{bubbles:true,data:'+n+',inputType:"insertText"})); i.dispatchEvent(new Event("change",{bubbles:true})); i.blur(); i.dispatchEvent(new Event("blur",{bubbles:true})); "set" }')
        time.sleep(4)
        h1=js('(document.querySelector("h1")||{}).innerText||""')
        good = r=="set" and h1==name
        print(f"{name:<24} {'OK ' if good else 'ERR'} {r} h1={h1!r}",flush=True); ok+=good; err+=(not good)
    except Exception as e:
        print(f"{name:<24} ERR {e}",flush=True); err+=1
print(f"\nDONE ok={ok} skip={skip} err={err}")
