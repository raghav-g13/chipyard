#!/usr/bin/env python3
"""floorplan.py CONFIG [--top MODULE --inst PATH] [--std-area-mm2 X] [--util U]: automatic best-effort floorplan.

Prints Hammer `vlsi.inputs.placement_constraints` (JSON) for a design elaborated by elab.py: a die sized for the
macros plus the standard cells, and every macro placed on the site grid. Nothing is tuned; it exists so that
physically-aware synthesis and place-and-route can run at all on a design with hundreds of macros.

Layout: standard cells get a band across the bottom of the die. Macros are packed in rows ("shelves") above it,
each row as tall as its tallest macro, with a routing channel between macros and between rows. Rows nearest the
standard cells hold the macros of the core (BOOM tile, prefetchers); the cache data banks go furthest away.

Style "cluster" (needs --area-rpt, the Genus hierarchical area report of the synthesized design) keeps each module's
macros together instead of sorting all macros by height: the hierarchy is cut into groups no larger than
--cluster-frac of the design, the groups are packed row by row in hierarchy order (or --order), and the gap under each
row is sized for the standard cells of the groups in that row. A group named <module>/(rest) is that module's own
logic plus its macro-free children; having no macros, its cells go with the next macro in the order. Macro pins are
on the bottom edge: groups matching --flip are placed mirrored (pins up) and their cells go above their row, so
rows on both sides of a band of logic can face it.

With --top/--inst the floorplan is for one block: only macros under that instance path, paths rebased to the block.
"""
import argparse
import fnmatch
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


def clusters(rpt, top, macros, frac):
    """Cut the hierarchy of a Genus area report into groups. Returns [(name, std_area_um2, [macros])] in hierarchy order."""
    nodes, stack = {}, []
    for ind, name, area in re.findall(r"^( *)(\S+) +\S+ +\d+ +([\d.]+) +[\d.]+ +[\d.]+ *$", rpt.split("Instance", 1)[1], re.M):
        d = len(ind) // 2
        stack = stack[:d] + [name if d else top]
        p = "/".join(stack)
        nodes[p] = {"path": p, "area": float(area), "kids": [], "direct": [], "under": []}
        if d:
            nodes["/".join(stack[:-1])]["kids"].append(nodes[p])
    for m in macros:                                   # each macro belongs to its deepest reported ancestor
        parts = m["path"].split("/")
        own = next(p for p in ("/".join(parts[:i]) for i in range(len(parts) - 1, 0, -1)) if p in nodes)
        nodes[own]["direct"].append(m)
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in nodes:
                nodes["/".join(parts[:i])]["under"].append(m)
    for n in nodes.values():
        n["std"] = max(n["area"] - sum(m["w"] * m["h"] for m in n["under"]), 0.0)
    limit, out = frac * nodes[top]["area"], []

    def cut(n):
        if n["area"] <= limit or not n["kids"]:
            return out.append((n["path"], n["std"], n["under"]))
        bearing = [k for k in n["kids"] if k["under"]]         # the node's own logic and its macro-free children: one group
        out.append((n["path"] + "/(rest)", max(n["std"] - sum(k["std"] for k in bearing), 0.0), n["direct"]))
        for k in bearing:
            cut(k)
    cut(nodes[top])
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config")
    ap.add_argument("--top", default="ChipTop")
    ap.add_argument("--inst", default="ChipTop", help="instance path of --top in the chip (from elab.json)")
    ap.add_argument("--std-area-mm2", type=float, required=True, help="standard-cell area to leave room for")
    ap.add_argument("--util", type=float, default=0.45, help="target standard-cell utilization of their band")
    ap.add_argument("--channel", type=float, default=30.0, help="routing channel between macros and rows, um")
    ap.add_argument("--style", choices=["band", "interleave", "cluster"], default="band",
                    help="band: one standard-cell band under the macro rows; interleave: that area spread between the rows; "
                         "cluster: macros grouped by owning module, each row's gap sized for its modules (needs --area-rpt)")
    ap.add_argument("--area-rpt", help="Genus hierarchical area report (final_area.rpt) of the synthesized design, for cluster")
    ap.add_argument("--cluster-frac", type=float, default=0.12, help="cluster: split modules larger than this share of the design")
    ap.add_argument("--order", default="", help="cluster: comma-separated fnmatch patterns on group names; groups are "
                    "packed bottom to top by first matching pattern, unmatched groups last in hierarchy order")
    ap.add_argument("--flip", default="", help="cluster: comma-separated fnmatch patterns of groups placed mirrored (pins up)")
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

    # core macros first (closest to the standard cells); within a group, tallest first so rows are tight
    order = sorted(macros, key=lambda m: (not m["core"], -m["h"], -m["w"], m["path"]))
    groups = []
    if a.style == "cluster":      # hierarchy order; a macro carries its share of its group's standard cells into its row
        if not a.area_rpt:
            sys.exit("--style cluster needs --area-rpt")
        groups = clusters(open(a.area_rpt).read(), a.top, macros, a.cluster_frac)
        pats, flips = [p for p in a.order.split(",") if p], [p for p in a.flip.split(",") if p]
        rank = lambda g: next((i for i, p in enumerate(pats) if fnmatch.fnmatchcase(g[0], p)), len(pats))
        groups = sorted(groups, key=rank)               # stable: hierarchy order within a rank
        scale = a.std_area_mm2 * 1e6 / (sum(g[1] for g in groups) or 1.0)      # the groups share exactly --std-area-mm2
        order, carry = [], 0.0
        for name, std, ms in groups:
            if not ms:                                  # a module without macros: its cells go under the next row
                carry += std * scale
                continue
            tot = sum(m["w"] * m["h"] for m in ms)
            for m in sorted(ms, key=lambda m: (-m["h"], -m["w"], m["path"])):
                m["std"], m["group"], carry = carry + std * scale * m["w"] * m["h"] / tot, name, 0.0
                m["flip"] = any(fnmatch.fnmatchcase(name, p) for p in flips)
                order.append(m)
        if order:
            order[-1]["std"] += carry
    x0 = snap_up(MARGIN["left"] + ch, SITE_W)
    rows, cur, x = [], [], x0
    for m in order:
        if x + m["w"] + ch > width - MARGIN["right"] and cur:
            rows.append(cur)
            cur, x = [], x0
        cur.append((m, x))
        x = snap_up(x + m["w"] + ch, SITE_W)
    if cur:
        rows.append(cur)
    # band: one standard-cell band under all macro rows. interleave: the same area split evenly below, between and
    # above the rows, so each row's logic can sit next to it and its nets need not cross the other rows over macros
    # (macros block met1 and met2, which leaves met3 and met4 for every net that crosses a row).
    band = a.style == "band"
    gap = ch if band else snap_up(ch + std_h / (len(rows) + 1), SITE_H)
    out, y = [], snap_up(MARGIN["bottom"] + (std_h + ch if band else gap), SITE_H)
    gaps = [gap] * len(rows)
    if a.style == "cluster":      # gaps[i] is under row i, gaps[-1] above the last row; a macro's cells go on its pin side
        std = [0.0] * (len(rows) + 1)
        for i, row in enumerate(rows):
            for m, _ in row:
                std[i + 1 if m["flip"] else i] += m["std"]
        gaps = [snap_up(ch + s / a.util / usable, SITE_H) for s in std]
        y = snap_up(MARGIN["bottom"] + gaps[0], SITE_H)
    for i, row in enumerate(rows):
        rh = max(m["h"] for m, _ in row)
        for m, x in row:                # a mirrored macro sits against the top of its row, next to the gap its pins face
            out.append({"path": m["path"], "type": "hardmacro", "x": x, "y": snap_up(y + rh - m["h"], SITE_H) if m.get("flip") else y,
                        "orientation": "mx" if m.get("flip") else "r0", "master": m["macro"]})
        y = snap_up(y + rh + (gaps[i + 1] if a.style == "cluster" else gap), SITE_H)
    height = snap_up(y + MARGIN["top"], SITE_H)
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
                f.write(f" - {m['path'].split('/', 1)[1]} {m['master']} + FIXED ( {u(m['x'])} {u(m['y'])} ) {'FS' if m['orientation'] == 'mx' else 'N'} ;\n")
            f.write("END COMPONENTS\nEND DESIGN\n")
    if a.stats:
        print(f"{a.config} {a.top}: die {width:.0f} x {height:.0f} um = {width * height / 1e6:.1f} mm2; {len(macros)} macros "
              f"{sum(m['w'] * m['h'] for m in macros) / 1e6:.1f} mm2; standard-cell band {std_h:.0f} um tall for {a.std_area_mm2} mm2 "
              f"at {a.util:.0%}; {len(rows)} macro rows, style {a.style}, row gap "
              + (f"{min(gaps):.0f}-{max(gaps):.0f} um, {len(groups)} groups, gap above last row {gaps[-1]:.0f} um" if a.style == "cluster" else f"{gap:.0f} um"), file=sys.stderr)
        for i, row in enumerate(rows if a.style == "cluster" else []):
            names = sorted({m["group"].split("/", 1)[-1] for m, _ in row})
            print(f"  row {i}: gap under {gaps[i]:.0f} um, {len(row)} macros ({sum(m['flip'] for m, _ in row)} pins up), height {max(m['h'] for m, _ in row):.0f} um: " + ", ".join(names), file=sys.stderr)


if __name__ == "__main__":
    main()
