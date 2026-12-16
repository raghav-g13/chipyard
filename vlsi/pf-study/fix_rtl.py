#!/usr/bin/env python3
"""Apply hoist_index.py to every RTL file of an elaboration (pf-study/elab/<NAME>).

Writes <elab>/rtlfix/<file>.sv for each file that changed and <elab>/rtlfix.json
({"files": {original: rewritten}, "hoisted": [...]}). Runs with "rtl": "hoist" in
their spec read the file list through this map; the original files are never
modified. Refuses to run twice for the same elaboration.

usage: fix_rtl.py NAME [--min-cost 50000]
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)          # the study runs python with -I
import hoist_index  # noqa: E402

ELAB = os.path.abspath(f"{HERE}/../../../pf-study/elab")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("--min-cost", type=int, default=50000)
    a = ap.parse_args()
    out = f"{ELAB}/{a.name}"
    if os.path.exists(f"{out}/rtlfix.json"):
        sys.exit(f"{out}/rtlfix.json exists")
    elab = json.load(open(f"{out}/elab.json"))
    os.makedirs(f"{out}/rtlfix", exist_ok=True)
    files, hoisted = {}, []
    for f in elab["rtl_files"]:
        if not f.endswith(".sv") or os.path.getsize(f) < 20000:
            continue
        orig = open(f).read()
        text, rep = hoist_index.hoist(orig, a.min_cost)
        rep = [dict(r, file=os.path.basename(f)) for r in rep if "wire" in r]
        if rep:
            bad = hoist_index.verify(orig, text, rep)
            if bad:
                sys.exit(f"{f}: rewrite failed verification: {'; '.join(bad)}")
            dst = f"{out}/rtlfix/{os.path.basename(f)}"
            with open(dst, "w") as o:
                o.write(text)
            files[f] = dst
            hoisted.extend(rep)
    tmp = f"{out}/rtlfix.json.tmp"
    with open(tmp, "w") as o:
        json.dump({"min_cost": a.min_cost, "verified": True, "files": files, "hoisted": hoisted}, o, indent=1)
    os.replace(tmp, f"{out}/rtlfix.json")
    print(f"{a.name}: rewrote {', '.join(os.path.basename(f)[:-3] for f in files) or 'nothing'} ({len(hoisted)} shared reads)")


if __name__ == "__main__":
    main()
