#!/usr/bin/env python3
"""floorplan.py CONFIG [--top MODULE --inst PATH] [--std-area-mm2 X] [--util U]: automatic best-effort floorplan.

Prints Hammer `vlsi.inputs.placement_constraints` (JSON) for a design elaborated by elab.py: a die sized for the
macros plus the standard cells, and every macro placed on the site grid. Nothing is tuned; it exists so that
physically-aware synthesis and place-and-route can run at all on a design with hundreds of macros.

Layout: standard cells get a band across the bottom of the die. Macros are packed in rows ("shelves") above it,
each row as tall as its tallest macro, with a routing channel between macros and between rows. Rows nearest the
standard cells hold the macros of the core (BOOM tile, prefetchers); the cache data banks go furthest away.

With --top/--inst the floorplan is for one block: only macros under that instance path, paths rebased to the block.
"""
import argparse
import json
import math
import re
import sys

FLOW = "/nscratch/raghavgupta/sky130-flow"
ELAB = f"{FLOW}/pf-study/elab"
SRAM22 = f"{FLOW}/sram22_sky130_macros"
SITE_W, SITE_H = 0.46, 2.72          # sky130_fd_sc_hd unithd site
MARGIN = {"left": 10.12, "right": 10.12, "top": 10.88, "bottom": 10.88}


def snap_up(v, g):
    return round(math.ceil(v / g - 1e-9) * g, 3)


def lef_size(config, macro):
    p = f"{SRAM22}/{macro}/{macro}.lef" if macro.startswith("sram22_") else f"{ELAB}/{config}/macros/{macro}/{macro}.lef"
    w, h = re.search(r"SIZE\s+([\d.]+)\s+BY\s+([\d.]+)", open(p).read()).groups()
    return float(w), float(h)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config")
    ap.add_argument("--top", default="ChipTop")
    ap.add_argument("--inst", default="ChipTop", help="instance path of --top in the chip (from elab.json)")
    ap.add_argument("--std-area-mm2", type=float, required=True, help="standard-cell area to leave room for")
    ap.add_argument("--util", type=float, default=0.45, help="target standard-cell utilization of their band")
    ap.add_argument("--channel", type=float, default=30.0, help="routing channel between macros and rows, um")
    ap.add_argument("--stats", action="store_true", help="print a summary to stderr")
    ap.add_argument("--def", dest="def_out", help="also write the floorplan as DEF (die, rows, fixed macros) for Genus read_def")
    a = ap.parse_args()

    elab = json.load(open(f"{ELAB}/{a.config}/elab.json"))
    pre = a.inst.rstrip("/") + "/"
    macros = []
    for m in elab["macro_insts"]:
        if not m["path"].startswith(pre):
            continue
        w, h = lef_size(a.config, m["macro"])
        core = any(k in m["path"] for k in ("boom_tile", "/pf/"))      # near the logic: tile and prefetcher memories
        macros.append({"path": a.top + "/" + m["path"][len(pre):], "macro": m["macro"], "w": w, "h": h, "core": core})
    ch = snap_up(a.channel, SITE_H)
    macro_area = sum((m["w"] + ch) * (m["h"] + ch) for m in macros)
    std_band_area = a.std_area_mm2 * 1e6 / a.util
    width = snap_up(max(math.sqrt(macro_area + std_band_area), max([m["w"] for m in macros] or [0]) + 2 * ch + 40), SITE_W)
    usable = width - MARGIN["left"] - MARGIN["right"]
    std_h = snap_up(std_band_area / usable, SITE_H)

    out, y = [], snap_up(MARGIN["bottom"] + std_h + ch, SITE_H)
    # core macros first (closest to the standard cells); within a group, tallest first so rows are tight
    order = sorted(macros, key=lambda m: (not m["core"], -m["h"], -m["w"], m["path"]))
    x, row_h = snap_up(MARGIN["left"] + ch, SITE_W), 0.0
    for m in order:
        if x + m["w"] + ch > width - MARGIN["right"] and row_h > 0:
            y = snap_up(y + row_h + ch, SITE_H)
            x, row_h = snap_up(MARGIN["left"] + ch, SITE_W), 0.0
        out.append({"path": m["path"], "type": "hardmacro", "x": x, "y": y, "orientation": "r0", "master": m["macro"]})
        x = snap_up(x + m["w"] + ch, SITE_W)
        row_h = max(row_h, m["h"])
    height = snap_up(y + row_h + ch + MARGIN["top"], SITE_H)
    top = {"path": a.top, "type": "toplevel", "x": 0, "y": 0, "width": width, "height": height, "margins": MARGIN}
    json.dump([top] + out, sys.stdout, indent=1)
    if a.def_out:
        u = lambda v: int(round(v * 1000))      # DEF database units: 1000 per micron, as the sky130 tech LEF
        x0, x1 = snap_up(MARGIN["left"], SITE_W), width - MARGIN["right"]
        ncol = int((x1 - x0) / SITE_W)
        y, rows = snap_up(MARGIN["bottom"], SITE_H), []
        while y + SITE_H <= height - MARGIN["top"] + 1e-6:
            rows.append(f"ROW ROW_{len(rows)} unithd {u(x0)} {u(y)} {'N' if len(rows) % 2 == 0 else 'FS'} DO {ncol} BY 1 STEP {u(SITE_W)} 0 ;")
            y = round(y + SITE_H, 3)
        with open(a.def_out, "w") as f:
            f.write(f'VERSION 5.8 ;\nDIVIDERCHAR "/" ;\nBUSBITCHARS "[]" ;\nDESIGN {a.top} ;\nUNITS DISTANCE MICRONS 1000 ;\n'
                    f"DIEAREA ( 0 0 ) ( {u(width)} {u(height)} ) ;\n" + "\n".join(rows) + f"\nCOMPONENTS {len(out)} ;\n")
            for m in out:
                f.write(f" - {m['path'].split('/', 1)[1]} {m['master']} + FIXED ( {u(m['x'])} {u(m['y'])} ) N ;\n")
            f.write("END COMPONENTS\nEND DESIGN\n")
    if a.stats:
        print(f"{a.config} {a.top}: die {width:.0f} x {height:.0f} um = {width * height / 1e6:.1f} mm2; {len(macros)} macros "
              f"{sum(m['w'] * m['h'] for m in macros) / 1e6:.1f} mm2; standard-cell band {std_h:.0f} um tall for {a.std_area_mm2} mm2 "
              f"at {a.util:.0%}", file=sys.stderr)


if __name__ == "__main__":
    main()
