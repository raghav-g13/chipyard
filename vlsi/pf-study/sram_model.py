#!/usr/bin/env python3
"""sram_model.py - ESTIMATED abstract SRAM macros for sky130, fitted to the 22 real SRAM22 macros.

Usage:
  python3 -I sram_model.py --outdir DIR [--spec spec.json]
                           [--area-per-extra-port X] [--delay-per-extra-port Y] [--check]

Step 1 (always): parse every real macro in --real-dir (LEF SIZE + the three .lib corners), fit simple
monotone models of words W and bits B by non-negative least squares, and write
<outdir>/fit_report.json and <outdir>/fit_report.md (coefficients + leave-one-out error).

Step 2 (with --spec): for every entry of the spec list
  {"name": "pfmem_256x64_1r1w_m8", "depth": 256, "width": 64, "mask_gran": 8 or null,
   "ports": ["r", "w"], "mux": optional column mux used for the aspect ratio only}
write <outdir>/<name>/<name>{_ss_100C_1v60,_tt_025C_1v80,_ff_n40C_1v95}.lib, <name>.lef, <name>.v and
<name>.mdf.json, plus <outdir>/macros.json and <outdir>/sram-cache.json (real entries + generated ones).

The generated macros are ESTIMATES for area/timing comparison only. They have no layout and are not
manufacturable.

Model summary (details and numbers are in fit_report.md):
  * area   = a + b*W*B + c*B + d*W                       (b, c, d >= 0, least squares on the relative
                                                          error), no mux term so it is monotone
  * timing = a + b*log2(W) + c*W + d*B + e*W*B           (b..e >= 0; the subset of terms is chosen per
    and caps                                              quantity by leave-one-out error)
  * leakage = exp(a) * (W*B)^b, robust log-log fit, tt corner only (the real ss/ff libs carry 0)
  * every prediction is floored at the smallest value seen in the real macros
  * aspect ratio: LEF width ~ columns (B*mux), height ~ rows (W/mux); mux is picked from the mux values
    used by the real macros so that width/height is closest to the real geometric mean, then clamped to the
    real aspect-ratio range. The area always comes from the area model.
  * multi-port: area multiplier = 1 + area_per_extra_port*(nports-1) (also applied to leakage),
    delay multiplier = 1 + delay_per_extra_port*(nports-1) applied to every delay/constraint table.
    Pin capacitance, output slew and per-clock internal energy are left at the single-port values.

Standard library only.
"""
import argparse
import glob
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys

CORNERS = ["ss_100C_1v60", "tt_025C_1v80", "ff_n40C_1v95"]
HERE = os.path.dirname(os.path.abspath(__file__))
FLOW_ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
DEFAULT_REAL_DIR = os.path.join(FLOW_ROOT, "sram22_sky130_macros")
DEFAULT_HAMMER_CACHE = os.path.join(FLOW_ROOT, "hammer-working", "hammer", "technology", "sky130",
                                    "sram-cache.json")

# sky130 geometry, in nanometres (integers, so everything stays on the 5 nm manufacturing grid)
GRID = 5
SITE_W, SITE_H = 460, 2720          # unithd site
V_TRACK_PITCH, V_TRACK_OFF = 460, 230   # met2/li1 vertical routing tracks (x)
H_TRACK_PITCH, H_TRACK_OFF = 340, 170   # met1 horizontal routing tracks (y)
PIN_LAYER = "met1"                  # the real SRAM22 signal pins are met1 squares on the bottom edge
PWR_LAYER = "met2"                  # the real vdd/vss pins are horizontal met2 straps
PIN_SMALL, PIN_BIG = 140, 320       # real: 0.14 um squares for din/dout/wmask, 0.32 um for the rest
STRAP_W, STRAP_PITCH = 320, 1360    # real: 0.32 um straps, vdd/vss interleaved every 0.68 um
VDD_Y0, VSS_Y0, VDD_XM, VSS_XM = 5920, 5240, 160, 2880

FEATS = {
    "1": lambda W, B, m: 1.0,
    "log2W": lambda W, B, m: math.log2(W),
    "W": lambda W, B, m: float(W),
    "B": lambda W, B, m: float(B),
    "WB": lambda W, B, m: float(W * B),
    "rows": lambda W, B, m: W / float(m),
    "cols": lambda W, B, m: float(B * m),
}
STD_FAMILIES = [[], ["log2W"], ["B"], ["log2W", "B"], ["W", "B"], ["log2W", "W", "B"],
                ["W", "B", "WB"], ["log2W", "W", "B", "WB"]]
AREA_FAMILY = ["WB", "B", "W"]
CHECK_W = [4, 6, 8, 16, 32, 64, 100, 128, 256, 512, 1000, 1024, 2048, 4096, 8192]
CHECK_B = list(range(1, 513))


# ----------------------------------------------------------------------------------------------
# Liberty reader (small tokenizer; enough for Liberate-style libs)
# ----------------------------------------------------------------------------------------------
class Group(object):
    __slots__ = ("name", "args", "attrs", "groups")

    def __init__(self, name, args):
        self.name, self.args, self.attrs, self.groups = name, args, [], []

    def get(self, key, default=None):
        for k, v in self.attrs:
            if k == key:
                return v
        return default

    def find(self, name):
        return [g for g in self.groups if g.name == name]


_LIB_TOK = re.compile(r'/\*.*?\*/|"(?:[^"\\]|\\.)*"|\\\n|[{}();:,]|[^\s{}();:,"\\]+', re.S)


def parse_liberty(text):
    toks = [t for t in _LIB_TOK.findall(text) if not t.startswith("/*") and t != "\\\n"]
    root = Group("root", "")
    stack = [root]
    pos, n = 0, len(toks)
    while pos < n:
        t = toks[pos]
        if t == "}":
            if len(stack) == 1:
                raise ValueError("liberty: unbalanced '}'")
            stack.pop()
            pos += 1
            continue
        if t == ";":
            pos += 1
            continue
        if pos + 1 >= n:
            raise ValueError("liberty: dangling token %r" % t)
        nxt = toks[pos + 1]
        if nxt == ":":
            j, val = pos + 2, []
            while j < n and toks[j] not in (";", "}"):
                val.append(toks[j])
                j += 1
            stack[-1].attrs.append((t, " ".join(val).strip('"')))
            pos = j + (1 if j < n and toks[j] == ";" else 0)
        elif nxt == "(":
            j, args = pos + 2, []
            while j < n and toks[j] != ")":
                args.append(toks[j])
                j += 1
            if j >= n:
                raise ValueError("liberty: unterminated '(' after %r" % t)
            j += 1
            if j < n and toks[j] == "{":
                g = Group(t, "".join(a.strip('"') for a in args))
                stack[-1].groups.append(g)
                stack.append(g)
                pos = j + 1
            else:
                stack[-1].attrs.append((t, [a.strip('"') for a in args if a != ","]))
                pos = j
        else:
            raise ValueError("liberty: cannot parse near %r %r" % (t, nxt))
    if len(stack) != 1:
        raise ValueError("liberty: unbalanced '{'")
    return root


def _floats(strs):
    out = []
    for s in strs:
        out.extend(float(x) for x in s.replace(",", " ").split())
    return out


# ----------------------------------------------------------------------------------------------
# Real macro extraction
# ----------------------------------------------------------------------------------------------
def load_real(real_dir):
    """Returns (macros, ref). macros: one dict per real macro. ref[corner]: header text, table
    descriptions and constants taken from the first real macro (identical across macros, checked)."""
    macros, ref = [], {}
    dirs = sorted(d for d in glob.glob(os.path.join(real_dir, "sram22_*")) if os.path.isdir(d))
    for d in dirs:
        name = os.path.basename(d)
        m = re.match(r"sram22_(\d+)x(\d+)m(\d+)w(\d+)$", name)
        if not m:
            continue
        W, B, mux, wg = (int(x) for x in m.groups())
        lef = open(os.path.join(d, name + ".lef")).read()
        sz = re.search(r"SIZE\s+([\d.]+)\s+BY\s+([\d.]+)", lef)
        mac = {"name": name, "W": W, "B": B, "mux": mux, "mask_gran": wg,
               "lef_w": float(sz.group(1)), "lef_h": float(sz.group(2)), "scal": {}, "tabs": {}}
        for c in CORNERS:
            text = open(os.path.join(d, "%s_%s.lib" % (name, c))).read()
            lib = parse_liberty(text).groups[0]
            cell = lib.find("cell")[0]
            scal, tabs, tinfo = {}, {}, {}
            scal["leakage"] = float(cell.get("cell_leakage_power", 0))
            consts = {}
            for g in cell.groups:
                if g.name not in ("bus", "pin"):
                    continue
                cls = g.args
                pins = g.find("pin") if g.name == "bus" else [g]
                caps = [float(p.get("capacitance")) for p in pins if p.get("capacitance") is not None]
                if caps:
                    scal["cap:" + cls] = max(caps)
                for p in pins[:1]:
                    for k in ("max_transition", "max_capacitance"):
                        if p.get(k) is not None:
                            consts[k] = p.get(k)
                for t in g.find("timing"):
                    for tg in t.groups:
                        tid = "%s:%s:%s" % (cls, t.get("timing_type"), tg.name)
                        tabs[tid] = _floats(tg.get("values"))
                        tinfo[tid] = (tg.args, tg.get("index_1"), tg.get("index_2"))
                for ip in g.find("internal_power"):
                    for tg in ip.groups:
                        # constant-vs-slew tables in the real libs: keep one scalar
                        tid = "pw:%s:%s:%s" % (ip.get("related_pg_pin"), tg.name.split("_")[0],
                                               ip.get("when"))
                        vals = _floats(tg.get("values"))
                        scal[tid] = max(vals)
                        tinfo["pw"] = (tg.args, tg.get("index_1"), None)
            for tid, vals in tabs.items():
                scal[tid] = max(vals)
            mac["scal"][c], mac["tabs"][c] = scal, tabs
            if c not in ref:
                head = text[:text.index("\n  cell (")]
                head = re.sub(r"\n  type \([^)]*\) \{.*?\n  \}", "", head, flags=re.S)
                ref[c] = {"header": head, "tinfo": tinfo, "consts": consts, "src": name}
            elif ref[c]["tinfo"] != tinfo:
                raise SystemExit("table templates/indices of %s (%s) differ from %s; the shared-shape "
                                 "assumption does not hold" % (name, c, ref[c]["src"]))
        macros.append(mac)
    if len(macros) < 8:
        raise SystemExit("found only %d real macros under %s" % (len(macros), real_dir))
    return macros, ref


# ----------------------------------------------------------------------------------------------
# Least squares (normal equations + Gaussian elimination), non-negative via subset enumeration
# ----------------------------------------------------------------------------------------------
def gauss_solve(A, b):
    n = len(A)
    M = [list(A[i]) + [b[i]] for i in range(n)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(M[r][c]))
        if abs(M[p][c]) < 1e-13:
            return None
        M[c], M[p] = M[p], M[c]
        piv = M[c][c]
        for r in range(n):
            if r != c and M[r][c] != 0.0:
                f = M[r][c] / piv
                Mr, Mc = M[r], M[c]
                for k in range(c, n + 1):
                    Mr[k] -= f * Mc[k]
    return [M[i][n] / M[i][i] for i in range(n)]


class Design(object):
    """Scaled feature matrix for the real macros with cached Gram matrices per sample subset."""

    def __init__(self, samples):
        self.names = list(FEATS)
        raw = [[FEATS[f](*s) for f in self.names] for s in samples]
        self.scale = [max(abs(r[j]) for r in raw) or 1.0 for j in range(len(self.names))]
        self.X = [[r[j] / self.scale[j] for j in range(len(self.names))] for r in raw]
        self.samples = list(samples)
        self._gram = {}

    def gram(self, idx):
        key = tuple(idx)
        G = self._gram.get(key)
        if G is None:
            n = len(self.names)
            G = [[0.0] * n for _ in range(n)]
            for i in key:
                r = self.X[i]
                for a in range(n):
                    for b in range(a, n):
                        G[a][b] += r[a] * r[b]
            for a in range(n):
                for b in range(a):
                    G[a][b] = G[b][a]
            self._gram[key] = G
        return G

    def fit(self, y, fam, idx, rel=False):
        """Least squares of y on [1] + fam over samples idx; intercept free, other coefficients >= 0
        (exact NNLS by enumerating which terms are active). rel=True minimises the relative error
        (weights 1/y^2) instead of the absolute one. Returns {feature: coefficient}."""
        n = len(self.names)
        if rel:
            G = [[sum(self.X[i][a] * self.X[i][b] / (y[i] * y[i]) for i in idx) for b in range(n)]
                 for a in range(n)]
            b = [sum(self.X[i][a] / y[i] for i in idx) for a in range(n)]
            yty = float(len(idx))
        else:
            G = self.gram(idx)
            b = [sum(self.X[i][a] * y[i] for i in idx) for a in range(n)]
            yty = sum(y[i] * y[i] for i in idx)
        f = [self.names.index(x) for x in fam]
        best = None
        for k in range(len(f) + 1):
            for sub in itertools.combinations(f, k):
                cols = (0,) + sub
                c = gauss_solve([[G[i][j] for j in cols] for i in cols], [b[i] for i in cols])
                if c is None or any(v < 0 for v in c[1:]):
                    continue
                sse = yty - sum(ci * b[j] for ci, j in zip(c, cols))
                if best is None or sse < best[0] - 1e-12 * yty:
                    best = (sse, cols, c)
        coef = dict((x, 0.0) for x in ["1"] + list(fam))
        for j, cj in zip(best[1], best[2]):
            coef[self.names[j]] = cj / self.scale[j]
        return coef


def evalc(coef, W, B, mux=1):
    return sum(v * FEATS[k](W, B, mux) for k, v in coef.items() if v)


def predict(model, W, B, mux=1):
    """Evaluate one fitted scalar model with its floor."""
    if model["kind"] == "loglog":
        v = math.exp(model["coef"]["1"] + model["coef"]["log2WB"] * math.log2(W * B))
    else:
        v = evalc(model["coef"], W, B, mux)
    return max(v, model["floor"])


def fit_scalar(design, y, families, idx_all, rel=False):
    """Pick the family with the lowest mean leave-one-out error, then fit on everything.
    y may contain None (sample unusable)."""
    idx = [i for i in idx_all if y[i] is not None]
    best = None
    for fam in families:
        preds = {}
        for i in idx:
            tr = [j for j in idx if j != i]
            coef = design.fit(y, fam, tr, rel)
            s = design.samples[i]
            preds[i] = max(evalc(coef, *s), min(y[j] for j in tr))
        mean = sum(abs(preds[i] - y[i]) / abs(y[i]) for i in idx) / len(idx)
        if best is None or mean < best[0] - 5e-4:      # needs >0.05 % gain to prefer a later family
            best = (mean, fam, preds)
    return best[1], best[2], idx


def _median(v):
    s = sorted(v)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _linfit(xs, ys):
    n = float(len(xs))
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    b = max(0.0, sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx) if sxx > 0 else 0.0
    return my - b * mx, b


def fit_loglog(macros, y):
    """ln(y) = a + b*log2(W*B), b >= 0, with MAD-based outlier rejection (the real leakage numbers
    contain two macros that are >10x off the trend)."""
    xs = [math.log2(m["W"] * m["B"]) for m in macros]
    ly = [math.log(v) for v in y]
    keep = list(range(len(y)))
    for _ in range(6):
        a, b = _linfit([xs[i] for i in keep], [ly[i] for i in keep])
        res = [ly[i] - a - b * xs[i] for i in keep]
        med = _median(res)
        mad = _median([abs(r - med) for r in res])
        thr = max(3 * 1.4826 * mad, math.log(2.0))
        new = [i for i, r in zip(keep, res) if abs(r - med) <= thr]
        if new == keep:
            break
        keep = new
    preds = {}
    for i in keep:
        tr = [j for j in keep if j != i]
        a2, b2 = _linfit([xs[j] for j in tr], [ly[j] for j in tr])
        preds[i] = max(math.exp(a2 + b2 * xs[i]), min(y[j] for j in tr))
    model = {"kind": "loglog", "coef": {"1": a, "log2WB": b}, "floor": min(y[i] for i in keep),
             "features": ["log2WB"], "excluded": [macros[i]["name"] for i in range(len(y)) if i not in keep]}
    return model, preds, keep


def _err(preds, y, idx):
    e = [abs(preds[i] - y[i]) / abs(y[i]) * 100.0 for i in idx]
    return {"loo_mean_pct": round(sum(e) / len(e), 3), "loo_max_pct": round(max(e), 3), "n": len(e)}


def choose_geometry(geom, W, B, area, mux=None):
    """Aspect ratio from the row/column models; area is imposed. Returns (width_um, height_um, mux, ar)."""
    best = None
    for m in ([mux] if mux else geom["mux_values"]):
        ar = predict(geom["width"], W, B, m) / predict(geom["height"], W, B, m)
        d = abs(math.log(ar / geom["ar_typical"]))
        if best is None or d < best[0]:
            best = (d, m, ar)
    ar = min(max(best[2], geom["ar_min"]), geom["ar_max"])
    return math.sqrt(area * ar), math.sqrt(area / ar), best[1], ar


def fit_geometry(design, macros, idx):
    wy = [m["lef_w"] for m in macros]
    hy = [m["lef_h"] for m in macros]
    ars = [wy[i] / hy[i] for i in idx]
    g = {"mux_values": sorted(set(macros[i]["mux"] for i in idx)),
         "ar_typical": math.exp(sum(math.log(a) for a in ars) / len(ars)),      # geometric mean
         "ar_min": min(ars), "ar_max": max(ars)}
    for key, y, fam in (("width", wy, ["cols", "log2W"]), ("height", hy, ["rows", "cols"])):
        g[key] = {"kind": "linear", "coef": design.fit(y, fam, idx, True), "floor": min(y[i] for i in idx),
                  "features": fam}
    return g


def fit_all(macros, ref):
    n = len(macros)
    idx_all = list(range(n))
    design = Design([(m["W"], m["B"], m["mux"]) for m in macros])
    models = {"corners": {}, "shapes": {}}
    loo = {"corners": {}}          # leave-one-out predictions, used for the derived error rows

    # --- area (um^2, from LEF SIZE) -----------------------------------------------------------
    ya = [m["lef_w"] * m["lef_h"] for m in macros]
    fam, preds, idx = fit_scalar(design, ya, [AREA_FAMILY], idx_all, True)
    models["area"] = {"kind": "linear", "coef": design.fit(ya, fam, idx, True), "floor": min(ya),
                      "features": fam}
    models["area"].update(_err(preds, ya, idx))
    loo["area"] = preds

    # --- aspect ratio / LEF size ---------------------------------------------------------------
    models["geom"] = fit_geometry(design, macros, idx_all)
    gw, gh, mux_ok = {}, {}, 0
    for i in idx_all:
        tr = [j for j in idx_all if j != i]
        g = fit_geometry(design, macros, tr)
        w, h, mx, _ = choose_geometry(g, macros[i]["W"], macros[i]["B"], loo["area"][i])
        gw[i], gh[i] = w, h
        mux_ok += (mx == macros[i]["mux"])
    models["geom"]["lef_width_via_area_and_aspect"] = _err(gw, [m["lef_w"] for m in macros], idx_all)
    models["geom"]["lef_height_via_area_and_aspect"] = _err(gh, [m["lef_h"] for m in macros], idx_all)
    models["geom"]["mux_rule_matches_real"] = "%d/%d" % (mux_ok, n)

    # --- per-corner scalars ----------------------------------------------------------------------
    keys = []
    for c in CORNERS:
        for k in macros[0]["scal"][c]:
            if k not in keys:
                keys.append(k)
    for c in CORNERS:
        models["corners"][c] = {}
        loo["corners"][c] = {}
    for k in keys:
        cs = [c for c in CORNERS if k in macros[0]["scal"][c]]
        ys = {}
        for c in cs:
            y = [m["scal"][c].get(k) for m in macros]
            ys[c] = [v if (v is not None and v > 0) else None for v in y]   # 0 = not characterised
        cs = [c for c in cs if sum(v is not None for v in ys[c]) >= max(8, n // 2)]
        if not cs:
            continue
        if k == "leakage":
            for c in cs:
                if any(v is None for v in ys[c]):
                    continue
                model, preds, idx = fit_loglog(macros, ys[c])
                model.update(_err(preds, ys[c], idx))
                models["corners"][c][k] = model
                loo["corners"][c][k] = preds
            continue
        # one model family per quantity, chosen on the leave-one-out error pooled over the corners
        best = None
        for fam in STD_FAMILIES:
            tot, res = 0.0, {}
            for c in cs:
                _, preds, idx = fit_scalar(design, ys[c], [fam], idx_all)
                res[c] = (preds, idx)
                tot += sum(abs(preds[i] - ys[c][i]) / ys[c][i] for i in idx) / len(idx)
            if best is None or tot < best[0] - 5e-4 * len(cs):
                best = (tot, fam, res)
        for c in cs:
            preds, idx = best[2][c]
            model = {"kind": "linear", "coef": design.fit(ys[c], best[1], idx),
                     "floor": min(ys[c][i] for i in idx), "features": best[1]}
            model.update(_err(preds, ys[c], idx))
            if len(idx) < n:
                model["excluded"] = [macros[i]["name"] for i in idx_all if i not in idx]
            models["corners"][c][k] = model
            loo["corners"][c][k] = preds

    # --- table shapes (mean over the real macros of table - fitted scalar) -----------------------
    for c in CORNERS:
        shapes = {}
        for tid, (tmpl, i1, i2) in ref[c]["tinfo"].items():
            if tid == "pw":
                shapes[tid] = {"template": tmpl, "index_1": i1, "index_2": None}
                continue
            cls, ttype, tname = tid.split(":")
            if "slew" in tname or "transition" in tname:
                refkey = None                       # output slews: absolute, same driver in every macro
            elif tname.startswith("retaining_"):
                refkey = "%s:%s:cell_%s" % (cls, ttype, tname.split("_")[1])
            else:
                refkey = tid
            tabs = [[v - (m["scal"][c][refkey] if refkey else 0.0) for v in m["tabs"][c][tid]]
                    for m in macros]
            mean = [sum(col) / n for col in zip(*tabs)]
            spread = max(abs(v - mu) for t in tabs for v, mu in zip(t, mean))
            shapes[tid] = {"template": tmpl, "index_1": i1, "index_2": i2, "ref": refkey,
                           "offset": mean, "max_dev_from_mean_shape": round(spread, 5)}
        models["shapes"][c] = shapes

    models["derived_loo"] = derived_errors(macros, loo)
    models["fit_range"] = {"W": [min(m["W"] for m in macros), max(m["W"] for m in macros)],
                           "B": [min(m["B"] for m in macros), max(m["B"] for m in macros)]}
    models["sanity"] = sanity_check(models)
    return models


def derived_errors(macros, loo):
    """Leave-one-out error of the 'worst value' quantities people actually quote."""
    out = {}

    def add(name, c, members, how):
        have = [k for k in members if k in loo["corners"][c]]
        if not have:
            return
        idx = [i for i in range(len(macros)) if all(i in loo["corners"][c][k] for k in have)]
        if not idx:
            return
        real = dict((i, how(macros[i]["scal"][c][k] for k in have)) for i in idx)
        pred = dict((i, how(loo["corners"][c][k][i] for k in have)) for i in idx)
        out.setdefault(name, {})[c] = _err(pred, real, idx)

    for c in CORNERS:
        add("clk_to_q", c, ["dout:rising_edge:cell_rise", "dout:rising_edge:cell_fall"], max)
        for cls in ("addr", "din", "wmask", "we", "ce", "rstb"):
            for tt in ("setup", "hold"):
                add("%s_%s" % (tt, cls), c, ["%s:%s_rising:%s_constraint" % (cls, tt, e)
                                             for e in ("rise", "fall")], max)
        add("min_period", c, ["clk:minimum_period:rise_constraint", "clk:minimum_period:fall_constraint"], max)
        add("min_pulse_width", c, ["clk:min_pulse_width:rise_constraint",
                                   "clk:min_pulse_width:fall_constraint"], max)
        for cls in ("clk", "addr", "din", "wmask", "we", "ce", "rstb"):
            add("cap_%s" % cls, c, ["cap:%s" % cls], max)
        add("leakage", c, ["leakage"], max)
        for nm, when in (("write", "we&ce"), ("read", "!we&ce"), ("idle", "!we&!ce")):
            add("clk_energy_%s_vdd" % nm, c, ["pw:vdd:rise:%s" % when, "pw:vdd:fall:%s" % when], sum)
    return out


def sanity_check(models):
    """Every scalar model must be > 0 and non-decreasing in W and in B over W in [4,8192], B in [1,512]."""
    bad = []
    items = [("area", models["area"])]
    for c in CORNERS:
        items += [("%s/%s" % (c, k), m) for k, m in models["corners"][c].items()]
    for name, m in items:
        grid = [[predict(m, W, B) for B in CHECK_B] for W in CHECK_W]
        ok = all(v > 0 for row in grid for v in row)
        ok = ok and all(a <= b + 1e-12 * abs(b) for row in grid for a, b in zip(row, row[1:]))
        ok = ok and all(a <= b + 1e-12 * abs(b) for r0, r1 in zip(grid, grid[1:]) for a, b in zip(r0, r1))
        if not ok:
            bad.append(name)
    return {"grid": "W in %s x B in 1..512" % CHECK_W, "positive_and_monotone": not bad, "violations": bad}


# ----------------------------------------------------------------------------------------------
# Fit report
# ----------------------------------------------------------------------------------------------
def _fmt_model(m):
    if m["kind"] == "loglog":
        return "exp(%.4g) * (W*B)^%.4g" % (m["coef"]["1"], m["coef"]["log2WB"] / math.log(2.0))
    terms = ["%.5g" % m["coef"]["1"]]
    for k in m["features"]:
        if m["coef"].get(k):
            terms.append("%.5g*%s" % (m["coef"][k], k))
    return " + ".join(terms)


def write_fit_report(outdir, models, macros, args):
    rep = {"note": "ESTIMATE models fitted to the real SRAM22 sky130 macros; see fit_report.md",
           "real_dir": os.path.abspath(args.real_dir), "real_macros": [m["name"] for m in macros],
           "features": "W = words, B = bits, rows = W/mux, cols = B*mux; all non-intercept coefficients >= 0",
           "loo_note": "leave-one-out: refit without the macro, predict it, abs % error. The model family "
                       "per quantity was selected on this same error, so it is slightly optimistic.",
           "area": models["area"], "geometry": models["geom"], "corners": models["corners"],
           "derived_loo": models["derived_loo"], "fit_range": models["fit_range"],
           "sanity": models["sanity"],
           "table_shapes": dict((c, dict((k, dict((kk, vv) for kk, vv in s.items()))
                                         for k, s in models["shapes"][c].items())) for c in CORNERS)}
    with open(os.path.join(outdir, "fit_report.json"), "w") as f:
        json.dump(rep, f, indent=1, sort_keys=True)

    L = ["# SRAM22-fitted estimate model: fit report", "",
         "Generated by `sram_model.py` from %d real macros in `%s`." % (len(macros), os.path.abspath(args.real_dir)),
         "W = words, B = bits. Least squares via normal equations; area and LEF size minimise the relative",
         "error, everything else the absolute error. All non-intercept coefficients are constrained >= 0 and every prediction is",
         "floored at the smallest real value, so the models are positive and non-decreasing in W and B.",
         "Sanity check over %s: **%s**%s." % (models["sanity"]["grid"],
                                             "pass" if models["sanity"]["positive_and_monotone"] else "FAIL",
                                             "" if not models["sanity"]["violations"] else
                                             " " + ", ".join(models["sanity"]["violations"])),
         "Fitted range: W %d..%d, B %d..%d. Anything outside is extrapolation." % (
             models["fit_range"]["W"][0], models["fit_range"]["W"][1],
             models["fit_range"]["B"][0], models["fit_range"]["B"][1]), "",
         "## Leave-one-out error (abs %, mean / max over the real macros)", "",
         "Timing rows are the worst value over the table and over rise/fall, as quoted in a datasheet.", "",
         "| quantity | " + " | ".join(CORNERS) + " |", "|---|" + "---|" * len(CORNERS)]
    a = models["area"]
    g = models["geom"]
    L.append("| area (LEF SIZE) | %.2f / %.2f (corner independent) | | |" % (a["loo_mean_pct"], a["loo_max_pct"]))
    for nm in ("lef_width_via_area_and_aspect", "lef_height_via_area_and_aspect"):
        L.append("| %s | %.2f / %.2f (corner independent) | | |" % (nm, g[nm]["loo_mean_pct"], g[nm]["loo_max_pct"]))
    for q, per in models["derived_loo"].items():
        L.append("| %s | " % q + " | ".join(
            "%.2f / %.2f%s" % (per[c]["loo_mean_pct"], per[c]["loo_max_pct"],
                               "" if per[c]["n"] == len(macros) else " (n=%d)" % per[c]["n"])
            if c in per else "n/a" for c in CORNERS) + " |")
    L += ["", "n/a: the real libs carry no (or zero) data for that corner; the generated lib then has none either.",
          "(n=..): macros whose real value is 0 or a >3-sigma outlier were excluded from fit and error.", "",
          "## Model forms and coefficients", "",
          "area_um2 = %s   (floor %.0f)" % (_fmt_model(a), a["floor"]), "",
          "Aspect ratio only (needs a column mux): width ~ %s ; height ~ %s." % (
              _fmt_model(g["width"]), _fmt_model(g["height"])),
          "mux is picked from %s so that width/height is closest to the real geometric mean %.2f, then the ratio is" % (
              g["mux_values"], g["ar_typical"]),
          "clamped to the real range [%.2f, %.2f]; that rule reproduces the real mux for %s macros." % (
              g["ar_min"], g["ar_max"], g["mux_rule_matches_real"]), ""]
    for c in CORNERS:
        L += ["### %s" % c, "", "| scalar (max of table) | model | floor | LOO mean % | LOO max % |", "|---|---|---|---|---|"]
        for k, m in models["corners"][c].items():
            L.append("| `%s` | %s | %.5g | %.2f | %.2f |" % (k.replace("|", "\\|"), _fmt_model(m), m["floor"],
                                                           m["loo_mean_pct"], m["loo_max_pct"]))
        L.append("")
    L += ["## Table shapes", "",
          "Generated tables = fitted scalar + mean over the real macros of (table - scalar); output slews are",
          "the mean real table. Largest deviation of any real macro from that mean shape (ns):", "",
          "| table | " + " | ".join(CORNERS) + " |", "|---|" + "---|" * len(CORNERS)]
    for tid in models["shapes"][CORNERS[0]]:
        if tid != "pw":
            L.append("| `%s` | " % tid + " | ".join(
                "%.4f" % models["shapes"][c][tid]["max_dev_from_mean_shape"] if tid in models["shapes"][c]
                else "n/a" for c in CORNERS) + " |")
    L += ["", "## Multi-port assumptions (not fitted, there is no multi-port data)", "",
          "area multiplier = 1 + area_per_extra_port*(nports-1), also applied to leakage;",
          "delay multiplier = 1 + delay_per_extra_port*(nports-1), applied to all delay and constraint tables.",
          "Defaults: area_per_extra_port = 1.0, delay_per_extra_port = 0.0.", ""]
    with open(os.path.join(outdir, "fit_report.md"), "w") as f:
        f.write("\n".join(L))


# ----------------------------------------------------------------------------------------------
# Macro description
# ----------------------------------------------------------------------------------------------
def clog2(n):
    return max(1, int(math.ceil(math.log2(n))))


def family_name(ports):
    nrw, nr, nw = ports.count("rw"), ports.count("r"), ports.count("w")
    s = ("%drw" % nrw) if nrw else ""
    s += ("%dr" % nr) if nr else ""
    s += ("%dw" % nw) if nw else ""
    return s


def build_macro(spec, models, args):
    name = spec.get("name")
    if not isinstance(name, str) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
        raise SystemExit("spec: bad macro name %r" % (name,))
    if name.startswith("sram22_"):
        raise SystemExit("spec: name %r is reserved for the real SRAM22 macros (sram22_ prefix)" % name)
    depth, width, gran, ports = spec.get("depth"), spec.get("width"), spec.get("mask_gran"), spec.get("ports")
    if not isinstance(depth, int) or depth < 2 or not isinstance(width, int) or width < 1:
        raise SystemExit("spec %s: depth must be an int >= 2 and width an int >= 1" % name)
    if not isinstance(ports, list) or not ports or any(p not in ("r", "w", "rw") for p in ports):
        raise SystemExit('spec %s: ports must be a non-empty list of "r", "w", "rw"' % name)
    if gran is not None and (not isinstance(gran, int) or gran < 1 or width % gran):
        raise SystemExit("spec %s: mask_gran must be null or a divisor of width" % name)
    nports = len(ports)
    am = 1.0 + args.area_per_extra_port * (nports - 1)
    dm = 1.0 + args.delay_per_extra_port * (nports - 1)
    if am <= 0 or dm <= 0:
        raise SystemExit("area/delay multiplier must be positive")
    aw = clog2(depth)
    mw = (width // gran) if gran else 0
    single = (ports == ["rw"])
    counters = {"r": 0, "w": 0, "rw": 0}
    plist, pins = [], []           # pins: dicts name, width, dir, cls, clk, port index

    def pin(pname, w, d, cls, clk, pi, **kw):
        p = {"name": pname, "width": w, "dir": d, "cls": cls, "clk": clk, "port": pi}
        p.update(kw)
        pins.append(p)
        return pname

    for pi, kind in enumerate(ports):
        pre = "" if single else "%s%d_" % (kind, counters[kind])
        counters[kind] += 1
        P = {"kind": kind, "prefix": pre}
        clk = pre + "clk"
        if kind == "rw":
            P["addr"] = pin(pre + "addr", aw, "input", "addr", clk, pi)
            P["en"] = pin(pre + "ce", 1, "input", "ce", clk, pi)
            P["we"] = pin(pre + "we", 1, "input", "we", clk, pi)
            P["clk"] = pin(clk, 1, "input", "clk", clk, pi)
            if single:
                P["rstb"] = pin("rstb", 1, "input", "rstb", clk, pi)
            if mw:
                P["wmask"] = pin(pre + "wmask", mw, "input", "wmask", clk, pi)
            P["din"] = pin(pre + "din", width, "input", "din", clk, pi)
            P["dout"] = pin(pre + "dout", width, "output", "dout", clk, pi, when=P["en"])
        elif kind == "r":
            P["addr"] = pin(pre + "addr", aw, "input", "addr", clk, pi)
            P["en"] = pin(pre + "en", 1, "input", "ce", clk, pi)
            P["clk"] = pin(clk, 1, "input", "clk", clk, pi)
            P["dout"] = pin(pre + "dout", width, "output", "dout", clk, pi, when=P["en"])
        else:
            P["addr"] = pin(pre + "addr", aw, "input", "addr", clk, pi)
            P["en"] = pin(pre + "en", 1, "input", "we", clk, pi)
            P["clk"] = pin(clk, 1, "input", "clk", clk, pi)
            if mw:
                P["wmask"] = pin(pre + "wmask", mw, "input", "wmask", clk, pi)
            P["din"] = pin(pre + "din", width, "input", "din", clk, pi)
        plist.append(P)

    base_area = predict(models["area"], depth, width)
    w_um, h_um, mux, ar = choose_geometry(models["geom"], depth, width, base_area * am, spec.get("mux"))
    wn = max(1, int(round(w_um * 1000.0 / SITE_W))) * SITE_W
    hn = max(1, int(round(h_um * 1000.0 / SITE_H))) * SITE_H
    fr = models["fit_range"]
    mac = {"name": name, "depth": depth, "width": width, "mask_gran": gran, "ports": ports,
           "family": family_name(ports), "mux": mux, "addr_width": aw, "mask_width": mw,
           "plist": plist, "pins": pins, "w_nm": wn, "h_nm": hn, "am": am, "dm": dm,
           "base_area": base_area, "aspect": ar,
           "extrapolated": not (fr["W"][0] <= depth <= fr["W"][1] and fr["B"][0] <= width <= fr["B"][1]),
           "single": single}
    mac["notes"] = [
        "ESTIMATE ONLY - not manufacturable, no layout. Abstract macro generated by sram_model.py from a",
        "model fitted to the real SRAM22 sky130 macros; for area/timing comparison, never for tapeout.",
        "shape: depth=%d width=%d mask_gran=%s ports=%s (family %s); column mux %d assumed for the aspect ratio"
        % (depth, width, gran if gran else "none", ",".join(ports), mac["family"], mux),
        "multi-port assumption: area multiplier = 1 + %g*(%d-1) = %g (--area-per-extra-port %g)"
        % (args.area_per_extra_port, nports, am, args.area_per_extra_port),
        "multi-port assumption: delay multiplier = 1 + %g*(%d-1) = %g (--delay-per-extra-port %g)"
        % (args.delay_per_extra_port, nports, dm, args.delay_per_extra_port)]
    if mac["extrapolated"]:
        mac["notes"].append("WARNING: depth/width outside the fitted range (W %d..%d, B %d..%d): extrapolated"
                            % (fr["W"][0], fr["W"][1], fr["B"][0], fr["B"][1]))
    return mac


def bits(p):
    """LEF/Liberty bit names of a pin, MSB first. One-bit buses are scalars, as in the real macros."""
    if p["width"] == 1:
        return [p["name"]]
    return ["%s[%d]" % (p["name"], i) for i in range(p["width"] - 1, -1, -1)]


# ----------------------------------------------------------------------------------------------
# Liberty writer
# ----------------------------------------------------------------------------------------------
def _num(v):
    return "%.6g" % v


def _table(L, ind, tname, shape, vals):
    L.append("%s%s (%s) {" % (ind, tname, shape["template"]))
    i1 = shape["index_1"][0]
    L.append('%s  index_1 ("%s");' % (ind, i1))
    ncol = len(vals)                               # 1-D table: a single row
    if shape.get("index_2"):
        L.append('%s  index_2 ("%s");' % (ind, shape["index_2"][0]))
        ncol = len(shape["index_2"][0].split(","))
    rows = [vals[i:i + ncol] for i in range(0, len(vals), ncol)]
    L.append("%s  values ( \\" % ind)
    for k, r in enumerate(rows):
        L.append('%s    "%s"%s \\' % (ind, ", ".join(_num(v) for v in r), "," if k < len(rows) - 1 else ""))
    L.append("%s  );" % ind)
    L.append("%s}" % ind)


def lib_corner_values(mac, models, c):
    """All scalars of one corner for this macro (single-port model at W, B with floors)."""
    return dict((k, predict(m, mac["depth"], mac["width"])) for k, m in models["corners"][c].items())


def table_values(mac, models, c, sc, tid):
    sh = models["shapes"][c][tid]
    if sh["ref"] is None:
        return list(sh["offset"])
    return [mac["dm"] * (sc[sh["ref"]] + o) for o in sh["offset"]]


def write_lib(path, mac, models, ref, c):
    sc = lib_corner_values(mac, models, c)
    shapes = models["shapes"][c]
    name = mac["name"]
    consts = ref[c]["consts"]
    summary = {}
    L = ["/* " + mac["notes"][0]]
    L += ["   " + s for s in mac["notes"][1:]]
    L += ["   corner %s; header conventions copied from %s */" % (c, ref[c]["src"])]
    types = []
    for p in mac["pins"]:
        if p["width"] > 1:
            types += ["  type (bus_%s_%s_%d_0) {" % (name, p["name"], p["width"] - 1),
                      "    base_type : array;", "    data_type : bit;",
                      "    bit_width : %d;" % p["width"], "    bit_from  : %d;" % (p["width"] - 1),
                      "    bit_to    : 0;", "    downto    : true;", "  }"]
    for line in ref[c]["header"].split("\n"):
        if line.startswith("library ("):
            line = "library (%s) {" % name
        elif "Models written by" in line:
            continue
        elif line.strip().startswith("comment :"):
            line = '  comment : "ESTIMATE fitted to SRAM22 by sram_model.py - not manufacturable";'
        L.append(line)
        if line.strip().startswith("bus_naming_style"):
            L += types
    area = mac["w_nm"] * mac["h_nm"] * 1e-6
    leak = sc.get("leakage", 0.0) * mac["am"] if "leakage" in sc else 0.0
    L += ["  cell (%s) {" % name, "    area : %s;" % _num(area), "    cell_leakage_power : %s;" % _num(leak),
          "    dont_touch : true;", "    dont_use : true;", "    interface_timing : true;",
          "    is_macro_cell : true;",
          "    pg_pin (vdd) {", "      direction : inout;", "      pg_type : primary_power;",
          '      voltage_name : "vdd";', "    }",
          "    pg_pin (vss) {", "      direction : inout;", "      pg_type : primary_ground;",
          '      voltage_name : "vss";', "    }"]
    if "leakage" in sc:
        L += ["    leakage_power () {", "      value : %s;" % _num(leak), "      related_pg_pin : vdd;", "    }",
              "    leakage_power () {", "      value : 0;", "      related_pg_pin : vss;", "    }"]
    L += ["    memory () {", "      address_width : %d;" % mac["addr_width"], "      type : ram;",
          "      word_width : %d;" % mac["width"], "    }"]

    def pin_attrs(ind, p):
        out = ["%srelated_ground_pin : vss;" % ind, "%srelated_power_pin : vdd;" % ind]
        if p["dir"] == "output":
            out.insert(0, '%spower_down_function : "(!vdd) + (vss)";' % ind)
            out.append("%smax_capacitance : %s;" % (ind, consts["max_capacitance"]))
        else:
            cap = _num(sc["cap:" + p["cls"]])
            out += ["%smax_transition : %s;" % (ind, consts["max_transition"]),
                    "%scapacitance : %s;" % (ind, cap), "%srise_capacitance : %s;" % (ind, cap),
                    "%sfall_capacitance : %s;" % (ind, cap)]
        return out

    def timing(ind, p):
        out = []
        if p["dir"] == "output":
            out += ["%stiming () {" % ind, '%s  related_pin : "%s";' % (ind, p["clk"]),
                    '%s  sdf_cond : "%s == 1\'b1";' % (ind, p["when"]), "%s  timing_sense : non_unate;" % ind,
                    "%s  timing_type : rising_edge;" % ind, '%s  when : "%s";' % (ind, p["when"])]
            for tid in shapes:
                if tid.startswith("dout:rising_edge:"):
                    vals = table_values(mac, models, c, sc, tid)
                    if tid.split(":")[2] in ("cell_rise", "cell_fall"):
                        summary["clk_to_q_ns"] = max(summary.get("clk_to_q_ns", 0.0), max(vals))
                    _table(out, ind + "  ", tid.split(":")[2], shapes[tid], vals)
            out.append("%s}" % ind)
            return out
        if p["cls"] == "clk":
            for tt, key in (("min_pulse_width", "min_pulse_width_ns"), ("minimum_period", "min_period_ns")):
                tids = [t for t in shapes if t.startswith("clk:%s:" % tt)]
                if not tids:
                    continue
                out += ["%stiming () {" % ind, '%s  related_pin : "%s";' % (ind, p["clk"]),
                        "%s  timing_type : %s;" % (ind, tt)]
                for tid in tids:
                    vals = table_values(mac, models, c, sc, tid)
                    summary[key] = max(summary.get(key, 0.0), max(vals))
                    _table(out, ind + "  ", tid.split(":")[2], shapes[tid], vals)
                out.append("%s}" % ind)
            return out + internal_power(ind, p)
        for tt in ("hold", "setup"):
            tids = [t for t in shapes if t.startswith("%s:%s_rising:" % (p["cls"], tt))]
            if not tids:
                continue
            out += ["%stiming () {" % ind, '%s  related_pin : "%s";' % (ind, p["clk"]),
                    "%s  sdf_edges : both_edges;" % ind, "%s  timing_type : %s_rising;" % (ind, tt)]
            for tid in tids:
                vals = table_values(mac, models, c, sc, tid)
                if p["cls"] != "rstb":
                    summary[tt + "_ns"] = max(summary.get(tt + "_ns", 0.0), max(vals))
                _table(out, ind + "  ", tid.split(":")[2], shapes[tid], vals)
            out.append("%s}" % ind)
        return out

    def internal_power(ind, p):
        """Clock-pin internal energy per state, mapped from the real 1rw states (we, ce)."""
        P = mac["plist"][p["port"]]
        if "pw" not in shapes:
            return []
        if P["kind"] == "rw":
            states = [("%s&%s" % (P["we"], P["en"]), "we&ce"), ("%s&!%s" % (P["we"], P["en"]), "we&!ce"),
                      ("!%s&%s" % (P["we"], P["en"]), "!we&ce"), ("!%s&!%s" % (P["we"], P["en"]), "!we&!ce")]
        elif P["kind"] == "r":
            states = [(P["en"], "!we&ce"), ("!" + P["en"], "!we&!ce")]
        else:
            states = [(P["en"], "we&ce"), ("!" + P["en"], "we&!ce")]
        out = []
        nidx = len(shapes["pw"]["index_1"][0].split(","))
        for when, real in states:
            for pg in ("vdd", "vss"):
                e = {}
                for edge in ("rise", "fall"):
                    k = "pw:%s:%s:%s" % (pg, edge, real)
                    idle = "pw:%s:%s:%s" % (pg, edge, "!we&!ce")
                    if k in sc:
                        e[edge] = max(sc[k], sc.get(idle, 0.0))     # an active cycle is never below idle
                if not e:
                    continue
                out += ["%sinternal_power () {" % ind, '%s  when : "%s";' % (ind, when),
                        "%s  related_pg_pin : %s;" % (ind, pg)]
                for edge in ("rise", "fall"):
                    if edge in e:
                        _table(out, ind + "  ", edge + "_power", shapes["pw"], [e[edge]] * nidx)
                out.append("%s}" % ind)
        return out

    for p in mac["pins"]:
        if p["width"] > 1:
            L += ["    bus (%s) {" % p["name"],
                  "      bus_type : bus_%s_%s_%d_0;" % (name, p["name"], p["width"] - 1),
                  "      direction : %s;" % p["dir"]]
            for b in bits(p):
                L += ["      pin (%s) {" % b] + pin_attrs("        ", p) + ["      }"]
            L += timing("      ", p) + ["    }"]
        else:
            L += ["    pin (%s) {" % p["name"]]
            if p["cls"] == "clk":
                L.append("      clock : true;")
            L += ["      direction : %s;" % p["dir"]] + pin_attrs("      ", p) + timing("      ", p) + ["    }"]
    L += ["  }", "}", ""]
    with open(path, "w") as f:
        f.write("\n".join(L))
    summary["leakage_nW"] = leak
    return dict((k, round(v, 6)) for k, v in summary.items())


# ----------------------------------------------------------------------------------------------
# LEF writer
# ----------------------------------------------------------------------------------------------
def place_pins(mac):
    """Signal pins as met1 squares on the macro edges, centred on routing tracks, at >= 2 track
    pitches. Bottom edge first (like the real macros); top, then left/right only if they do not fit."""
    W, H = mac["w_nm"], mac["h_nm"]
    names = []
    for p in mac["pins"]:
        size = PIN_SMALL if p["cls"] in ("din", "dout", "wmask") else PIN_BIG
        names += [(b, size) for b in bits(p)]
    edges = []
    for edge, length, pitch, off in (("bottom", W, V_TRACK_PITCH, V_TRACK_OFF), ("top", W, V_TRACK_PITCH, V_TRACK_OFF),
                                     ("left", H, H_TRACK_PITCH, H_TRACK_OFF), ("right", H, H_TRACK_PITCH, H_TRACK_OFF)):
        margin = min(10 * pitch, length // 4)
        k0 = int(math.ceil((margin - off) / float(pitch)))
        k1 = (length - margin - off) // pitch
        nslots = max(0, k1 - k0 + 1)
        edges.append({"edge": edge, "pitch": pitch, "off": off, "k0": k0, "nslots": nslots,
                      "cap": (nslots + 1) // 2})
    n = len(names)
    use = None
    for cnt in (1, 2, 4):
        if sum(e["cap"] for e in edges[:cnt]) >= n:
            use = edges[:cnt]
            break
    if use is None:
        raise SystemExit("%s: %d signal pins do not fit on the edges of a %.2f x %.2f um macro"
                         % (mac["name"], n, W / 1000.0, H / 1000.0))
    total = sum(e["cap"] for e in use)
    quota, left = [], n
    for i, e in enumerate(use):
        q = min(e["cap"], int(math.ceil(n * e["cap"] / float(total)))) if i < len(use) - 1 else left
        q = min(q, left)
        quota.append(q)
        left -= q
    out, pos = {}, 0
    for e, q in zip(use, quota):
        if q == 0:
            continue
        step = max(2, (e["nslots"] - 1) // max(1, q - 1)) if q > 1 else 2
        start = e["k0"] + ((e["nslots"] - 1) - step * (q - 1)) // 2
        for j in range(q):
            nm, size = names[pos]
            pos += 1
            ctr = e["off"] + e["pitch"] * (start + step * j)
            lo, hi = ctr - size // 2, ctr + size // 2
            if e["edge"] == "bottom":
                rect = (lo, 0, hi, size)
            elif e["edge"] == "top":
                rect = (lo, H - size, hi, H)
            elif e["edge"] == "left":
                rect = (0, lo, size, hi)
            else:
                rect = (W - size, lo, W, hi)
            out[nm] = rect
    return out


def power_straps(mac):
    W, H = mac["w_nm"], mac["h_nm"]
    res = {}
    for net, y0, xm in (("vdd", VDD_Y0, VDD_XM), ("vss", VSS_Y0, VSS_XM)):
        xm = min(xm, W // 8 // GRID * GRID)
        rects, y = [], y0
        while y + STRAP_W <= H - y0:
            rects.append((xm, y, W - xm, y + STRAP_W))
            y += STRAP_PITCH
        if not rects:                       # macro shorter than ~12 um: one strap per net
            y = (H // 3 if net == "vss" else 2 * H // 3) // GRID * GRID
            rects.append((xm, y, W - xm, y + min(STRAP_W, H // 8 // GRID * GRID)))
        res[net] = rects
    return res


def _um(v):
    return "%.3f" % (v / 1000.0)


def write_lef(path, mac):
    name = mac["name"]
    rects = place_pins(mac)
    L = ["# " + s for s in mac["notes"]]
    L += ["# signal pins: %s on the macro edge; power: horizontal %s straps; OBS on met1+met2 as in SRAM22"
          % (PIN_LAYER, PWR_LAYER),
          "VERSION 5.8 ;", 'BUSBITCHARS "[]" ;', 'DIVIDERCHAR "/" ;', "MACRO %s" % name,
          "    CLASS BLOCK ;", "    FOREIGN %s ;" % name, "    ORIGIN 0.000 0.000 ;",
          "    SIZE %s BY %s ;" % (_um(mac["w_nm"]), _um(mac["h_nm"])), "    SYMMETRY X Y R90 ;"]
    for p in mac["pins"]:
        for b in bits(p):
            r = rects[b]
            L += ["    PIN %s" % b, "        DIRECTION %s ;" % p["dir"].upper(), "        USE SIGNAL ;"]
            if p["dir"] == "output":
                L.append("        ANTENNADIFFAREA 0.448000 LAYER met2 ;")
            else:
                L.append("        ANTENNAGATEAREA 0.126000 LAYER %s ;" % PIN_LAYER)
            L += ["        PORT", "            LAYER %s ;" % PIN_LAYER,
                  "                RECT %s %s %s %s ;" % tuple(_um(v) for v in r),
                  "        END", "    END %s" % b]
    for net, rs in power_straps(mac).items():
        L += ["    PIN %s" % net, "        DIRECTION INOUT ;",
              "        USE %s ;" % ("POWER" if net == "vdd" else "GROUND"),
              "        PORT", "            LAYER %s ;" % PWR_LAYER]
        L += ["                RECT %s %s %s %s ;" % tuple(_um(v) for v in r) for r in rs]
        L += ["        END", "    END %s" % net]
    L += ["    OBS"]
    for layer in ("met1", "met2"):
        L += ["        LAYER %s ;" % layer,
              "            RECT 0.000 0.000 %s %s ;" % (_um(mac["w_nm"]), _um(mac["h_nm"]))]
    L += ["    END", "END %s" % name, "END LIBRARY", ""]
    with open(path, "w") as f:
        f.write("\n".join(L))


# ----------------------------------------------------------------------------------------------
# Verilog writer
# ----------------------------------------------------------------------------------------------
def write_verilog(path, mac):
    name, width, depth, gran = mac["name"], mac["width"], mac["depth"], mac["mask_gran"]
    L = ["// " + s for s in mac["notes"]]
    L += ["// Behavioural model / black box: synchronous read and write, one always block per port.",
          "// Words: %d" % depth, "// Word size: %d" % width, "// Write size: %s" % (gran if gran else width), "",
          "module %s(" % name, "`ifdef USE_POWER_PINS", "  vdd,", "  vss,", "`endif",
          "  " + ",".join(p["name"] for p in mac["pins"]), ");", "",
          "  localparam DATA_WIDTH = %d;" % width, "  localparam ADDR_WIDTH = %d;" % mac["addr_width"],
          "  localparam WMASK_WIDTH = %d;" % max(1, mac["mask_width"]),
          "  localparam RAM_DEPTH = %d;" % depth, "",
          "`ifdef USE_POWER_PINS", "  inout vdd; // power", "  inout vss; // ground", "`endif"]
    for p in mac["pins"]:
        par = {"addr": "ADDR_WIDTH", "din": "DATA_WIDTH", "dout": "DATA_WIDTH", "wmask": "WMASK_WIDTH"}.get(p["cls"])
        rng = "" if p["width"] == 1 else "[%s-1:0] " % par
        L.append("  %s %s%s;" % ("output reg" if p["dir"] == "output" else "input", rng, p["name"]))
    multi_wr = sum(P["kind"] != "r" for P in mac["plist"]) > 1
    if multi_wr:       # several write ports drive mem from different clocks; fine for a model
        L += ["", "  /* verilator lint_off MULTIDRIVEN */"]
    L += ["", "  reg [DATA_WIDTH-1:0] mem [0:RAM_DEPTH-1];", "",
          "  // unused-parameter guard for linters: every localparam is referenced at least once",
          "  wire [31:0] _unused_params = ADDR_WIDTH + WMASK_WIDTH;", ""]

    def write_stmts(ind, P):
        if "wmask" not in P:
            return ["%smem[%s] <= %s;" % (ind, P["addr"], P["din"])]
        out = []
        for i in range(mac["mask_width"]):
            hi, lo = (i + 1) * gran - 1, i * gran
            sel = P["wmask"] if mac["mask_width"] == 1 else "%s[%d]" % (P["wmask"], i)
            src = P["din"] if width == 1 else "%s[%d:%d]" % (P["din"], hi, lo)
            out.append("%sif (%s) mem[%s][%d:%d] <= %s;" % (ind, sel, P["addr"], hi, lo, src))
        return out

    for P in mac["plist"]:
        L.append("  always @(posedge %s) begin" % P["clk"])
        if P["kind"] == "rw":
            en = "%s && rstb" % P["en"] if "rstb" in P else P["en"]
            L += ["    if (%s) begin" % en, "      if (%s) begin" % P["we"]] + write_stmts("        ", P)
            L += ["      end else begin", "        %s <= mem[%s];" % (P["dout"], P["addr"]), "      end", "    end"]
        elif P["kind"] == "r":
            L += ["    if (%s) begin" % P["en"], "      %s <= mem[%s];" % (P["dout"], P["addr"]), "    end"]
        else:
            L += ["    if (%s) begin" % P["en"]] + write_stmts("      ", P) + ["    end"]
        L += ["  end", ""]
    if multi_wr:
        L += ["  /* verilator lint_on MULTIDRIVEN */", ""]
    L += ["endmodule", ""]
    with open(path, "w") as f:
        f.write("\n".join(L))


# ----------------------------------------------------------------------------------------------
# MDF (Hammer sram-cache.json schema, consumed by MacroCompiler)
# ----------------------------------------------------------------------------------------------
def mdf_entry(mac):
    ports = []
    for P in mac["plist"]:
        d = {"address port name": P["addr"], "address port polarity": "active high",
             "clock port name": P["clk"], "clock port polarity": "active high"}
        if P["kind"] == "rw":
            d.update({"chip enable port name": P["en"], "chip enable port polarity": "active high",
                      "write enable port name": P["we"], "write enable port polarity": "active high"})
        elif P["kind"] == "r":
            d.update({"read enable port name": P["en"], "read enable port polarity": "active high"})
        else:
            d.update({"write enable port name": P["en"], "write enable port polarity": "active high"})
        if "dout" in P:
            d.update({"output port name": P["dout"], "output port polarity": "active high"})
        if "din" in P:
            d.update({"input port name": P["din"], "input port polarity": "active high"})
        if "wmask" in P:
            d.update({"mask port name": P["wmask"], "mask granularity": mac["mask_gran"],
                      "mask port polarity": "active high"})
        ports.append(d)
    e = {"type": "sram", "name": mac["name"], "source": "sram_model.py estimate (fitted to sram22)",
         "comment": " ".join(mac["notes"]), "depth": str(mac["depth"]), "width": mac["width"],
         "family": mac["family"], "mask": "true" if mac["mask_gran"] else "false", "vt": "svt",
         "mux": mac["mux"], "ports": ports}
    if mac["single"]:
        e["extra ports"] = [{"name": "rstb", "width": 1, "type": "constant", "value": 1}]
    return e


# ----------------------------------------------------------------------------------------------
# Generation driver
# ----------------------------------------------------------------------------------------------
def generate(args, models, ref):
    spec = json.load(open(args.spec))
    if not isinstance(spec, list):
        raise SystemExit("spec must be a JSON list of macro objects")
    real_entries = json.load(open(args.hammer_cache))
    taken = set(e["name"] for e in real_entries)
    macs = []
    for s in spec:
        mac = build_macro(s, models, args)
        if mac["name"] in taken:
            raise SystemExit("spec: duplicate or already existing macro name %s" % mac["name"])
        taken.add(mac["name"])
        macs.append(mac)
    summary, mdfs = [], []
    for mac in macs:
        d = os.path.join(os.path.abspath(args.outdir), mac["name"])
        os.makedirs(d, exist_ok=True)
        files = {"lib": {}, "lef": os.path.join(d, mac["name"] + ".lef"),
                 "verilog": os.path.join(d, mac["name"] + ".v"),
                 "mdf": os.path.join(d, mac["name"] + ".mdf.json")}
        corners = {}
        for c in CORNERS:
            files["lib"][c] = os.path.join(d, "%s_%s.lib" % (mac["name"], c))
            corners[c] = write_lib(files["lib"][c], mac, models, ref, c)
        write_lef(files["lef"], mac)
        write_verilog(files["verilog"], mac)
        entry = mdf_entry(mac)
        with open(files["mdf"], "w") as f:
            json.dump(entry, f, indent=1)
        mdfs.append(entry)
        summary.append({
            "name": mac["name"], "depth": mac["depth"], "width": mac["width"], "mask_gran": mac["mask_gran"],
            "ports": mac["ports"], "family": mac["family"], "mux_assumed": mac["mux"],
            "area_um2": round(mac["w_nm"] * mac["h_nm"] * 1e-6, 3),
            "width_um": mac["w_nm"] / 1000.0, "height_um": mac["h_nm"] / 1000.0,
            "single_port_model_area_um2": round(mac["base_area"], 1),
            "area_per_extra_port": args.area_per_extra_port, "delay_per_extra_port": args.delay_per_extra_port,
            "area_multiplier": mac["am"], "delay_multiplier": mac["dm"],
            "extrapolated_outside_fit_range": mac["extrapolated"],
            "estimate": "ESTIMATE fitted to SRAM22; not manufacturable",
            "pins": [p["name"] + ("" if p["width"] == 1 else "[%d:0]" % (p["width"] - 1)) for p in mac["pins"]],
            "corners": corners, "files": files})
    with open(os.path.join(args.outdir, "macros.json"), "w") as f:
        json.dump(summary, f, indent=1)
    with open(os.path.join(args.outdir, "sram-cache.json"), "w") as f:
        json.dump(real_entries + mdfs, f, indent=1)
    return summary


# ----------------------------------------------------------------------------------------------
# Self-check of generated outputs (--check)
# ----------------------------------------------------------------------------------------------
def lib_pin_names(cell, lib):
    """(signal pins expanded to bits, pg pins, list of problems) of a parsed Liberty cell."""
    types = dict((g.args, g) for g in lib.find("type"))
    names, probs = [], []
    for g in cell.groups:
        if g.name == "pin":
            names.append(g.args)
        elif g.name == "bus":
            t = types.get(g.get("bus_type"))
            if t is None:
                probs.append("bus %s: undefined bus_type %s" % (g.args, g.get("bus_type")))
                continue
            hi, lo = int(t.get("bit_from")), int(t.get("bit_to"))
            exp = ["%s[%d]" % (g.args, i) for i in range(max(hi, lo), min(hi, lo) - 1, -1)]
            if int(t.get("bit_width")) != len(exp):
                probs.append("bus %s: bit_width does not match bit_from/bit_to" % g.args)
            listed = [p.args for p in g.find("pin")]
            if sorted(listed) != sorted(exp):
                probs.append("bus %s: pin() groups do not match the bus type" % g.args)
            names += exp
    return names, [g.args for g in cell.find("pg_pin")], probs


def parse_lef(text):
    sz = re.search(r"SIZE\s+([\d.]+)\s+BY\s+([\d.]+)", text)
    size = (float(sz.group(1)), float(sz.group(2)))
    pins = {}
    for m in re.finditer(r"^\s*PIN (\S+)\s*\n(.*?)^\s*END \1\s*$", text, re.S | re.M):
        layer, rects = None, []
        for ln in m.group(2).split("\n"):
            t = ln.split()
            if t[:1] == ["LAYER"] and len(t) == 3:
                layer = t[1]
            elif t[:1] == ["RECT"]:
                rects.append((layer,) + tuple(float(x) for x in t[1:5]))
        pins[m.group(1)] = {"rects": rects, "direction": re.search(r"DIRECTION (\w+)", m.group(2)),
                            "use": re.search(r"USE (\w+)", m.group(2))}
    return size, pins


def find_tool(name):
    cands = [shutil.which(name)] + [os.path.join(FLOW_ROOT, "chipyard", ".conda-env", sub, name)
                                    for sub in ("bin", os.path.join("riscv-tools", "bin"))]
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def check_outputs(outdir, summary):
    probs, notes = [], []
    iverilog, verilator = find_tool("iverilog"), find_tool("verilator")
    notes.append("verilog check tool: %s" % (iverilog or verilator or "NONE FOUND (verilog not linted)"))
    cache = json.load(open(os.path.join(outdir, "sram-cache.json")))
    by_name = dict((e["name"], e) for e in cache)
    if len(by_name) != len(cache):
        probs.append("sram-cache.json: duplicate names")
    json.load(open(os.path.join(outdir, "fit_report.json")))
    for s in json.load(open(os.path.join(outdir, "macros.json"))):
        nm = s["name"]

        def bad(msg):
            probs.append("%s: %s" % (nm, msg))
        # --- LEF
        lef_text = open(s["files"]["lef"]).read()
        (lw, lh), lpins = parse_lef(lef_text)
        if abs(lw - s["width_um"]) > 1e-6 or abs(lh - s["height_um"]) > 1e-6:
            bad("LEF SIZE differs from macros.json")
        for v, unit in ((lw, SITE_W), (lh, SITE_H)):
            if int(round(v * 1000)) % unit:
                bad("LEF SIZE %.3f is not a multiple of the unithd site" % v)
        by_layer = {}
        for pn, p in lpins.items():
            if not p["rects"]:
                bad("LEF pin %s has no geometry" % pn)
            if p["direction"] is None or p["use"] is None:
                bad("LEF pin %s lacks DIRECTION or USE" % pn)
            for (layer, x0, y0, x1, y1) in p["rects"]:
                if not (0 <= x0 < x1 <= lw + 1e-9 and 0 <= y0 < y1 <= lh + 1e-9):
                    bad("LEF pin %s rect outside SIZE" % pn)
                if any(abs(v * 200 - round(v * 200)) > 1e-6 for v in (x0, y0, x1, y1)):
                    bad("LEF pin %s rect off the 5 nm grid" % pn)
                by_layer.setdefault(layer, []).append((x0, y0, x1, y1, pn))
        for layer, rs in by_layer.items():       # sweep for overlaps between different pins
            if sum(r[2] - r[0] for r in rs) * lh > sum(r[3] - r[1] for r in rs) * lw:
                rs = [(r[1], r[0], r[3], r[2], r[4]) for r in rs]      # wide straps: sweep in y
            rs.sort()
            for i, a in enumerate(rs):
                for b in rs[i + 1:]:
                    if b[0] >= a[2] - 1e-9:
                        break
                    if a[4] != b[4] and min(a[3], b[3]) - max(a[1], b[1]) > 1e-9:
                        bad("LEF pins %s and %s overlap on %s" % (a[4], b[4], layer))
        if not re.search(r"CLASS BLOCK", lef_text) or "OBS" not in lef_text:
            bad("LEF lacks CLASS BLOCK or OBS")
        lef_sig = sorted(p for p in lpins if p not in ("vdd", "vss"))
        # --- Liberty
        lib_sig = None
        for c, path in s["files"]["lib"].items():
            text = open(path).read()
            stripped = re.sub(r'/\*.*?\*/|"(?:[^"\\]|\\.)*"', "", text, flags=re.S)
            if stripped.count("{") != stripped.count("}") or stripped.count("(") != stripped.count(")"):
                bad("%s lib: unbalanced braces/parentheses" % c)
            try:
                root = parse_liberty(text)
            except ValueError as e:
                bad("%s lib: %s" % (c, e))
                continue
            lib = root.groups[0]
            cells = lib.find("cell")
            if len(root.groups) != 1 or lib.name != "library" or len(cells) != 1 or cells[0].args != nm:
                bad("%s lib: expected one library with one cell %s" % (c, nm))
                continue
            cell = cells[0]
            names, pg, pp = lib_pin_names(cell, lib)
            for m in pp:
                bad("%s lib: %s" % (c, m))
            if sorted(pg) != ["vdd", "vss"] or not all(k in lpins for k in ("vdd", "vss")):
                bad("%s lib: pg pins are not vdd/vss in both lib and LEF" % c)
            if sorted(names) != lef_sig:
                bad("%s lib: pins differ from LEF: lib-only %s, LEF-only %s"
                    % (c, sorted(set(names) - set(lef_sig))[:5], sorted(set(lef_sig) - set(names))[:5]))
            lib_sig = names
            if abs(float(cell.get("area")) - lw * lh) > 1e-3 * lw * lh:
                bad("%s lib: area differs from LEF SIZE" % c)
            tmpl = set(g.args for g in lib.groups if "template" in g.name)
            clocks = set(g.args for g in cell.find("pin") if g.get("clock") == "true")
            allp = set(g.args for g in cell.groups if g.name in ("pin", "bus"))
            for g in cell.groups:
                if g.name not in ("pin", "bus"):
                    continue
                direction = g.get("direction")
                tts = [t.get("timing_type") for t in g.find("timing")]
                if direction == "output" and "rising_edge" not in tts:
                    bad("%s lib: output %s has no clock-to-output arc" % (c, g.args))
                if direction == "input" and g.args not in clocks and not ("setup_rising" in tts and "hold_rising" in tts):
                    bad("%s lib: input %s lacks setup/hold arcs" % (c, g.args))
                for sub in (g.find("pin") if g.name == "bus" else [g]):
                    if direction == "input" and not float(sub.get("capacitance", 0)) > 0:
                        bad("%s lib: %s has no pin capacitance" % (c, sub.args))
                for t in g.find("timing") + g.find("internal_power"):
                    if t.name == "timing" and t.get("related_pin") not in clocks:
                        bad("%s lib: %s arc related to non-clock %s" % (c, g.args, t.get("related_pin")))
                    for w in re.findall(r"[A-Za-z_]\w*", (t.get("when") or "")):
                        if w not in allp:
                            bad("%s lib: 'when' of %s names unknown pin %s" % (c, g.args, w))
                    for tg in t.groups:
                        vals = _floats(tg.get("values"))
                        n1 = len(_floats(tg.get("index_1")))
                        n2 = len(_floats(tg.get("index_2"))) if tg.get("index_2") else 1
                        if tg.args not in tmpl or len(vals) != n1 * n2:
                            bad("%s lib: table %s of %s has bad template/size" % (c, tg.name, g.args))
                        if any(v != v or v < 0 for v in vals):
                            bad("%s lib: table %s of %s has negative/NaN values" % (c, tg.name, g.args))
            if not float(cell.get("area")) > 0 or cell.get("is_macro_cell") != "true":
                bad("%s lib: missing area or is_macro_cell" % c)
        # --- Verilog
        vtext = open(s["files"]["verilog"]).read()
        vports = set(re.findall(r"^\s*(?:input|output reg|output)\s+(?:\[[^\]]*\]\s+)?(\w+)\s*;", vtext, re.M))
        if lib_sig is not None and vports != set(re.sub(r"\[\d+\]", "", x) for x in lib_sig):
            bad("verilog ports differ from the lib pins")
        tool = iverilog or verilator
        if tool:
            cmd = ([tool, "-g2012", "-t", "null", s["files"]["verilog"]] if iverilog else
                   [tool, "--lint-only", "--top-module", nm, s["files"]["verilog"]])
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
            if r.returncode != 0:
                bad("verilog check failed: %s" % r.stdout.strip()[-400:])
        # --- MDF
        e = json.load(open(s["files"]["mdf"]))
        if by_name.get(nm) != e:
            bad("mdf.json is not in sram-cache.json")
        for port in e["ports"]:
            for k, v in port.items():
                if k.endswith("port name") and v not in vports:
                    bad("mdf %r = %s is not a pin" % (k, v))
        if not isinstance(e["depth"], str) or e["family"] != s["family"]:
            bad("mdf depth/family malformed")
        for path in [s["files"]["lef"], s["files"]["verilog"]] + list(s["files"]["lib"].values()):
            if "ESTIMATE" not in open(path).read(1000):
                bad("%s lacks the ESTIMATE header" % os.path.basename(path))
    return probs, notes


# ----------------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Fit SRAM22 and generate ESTIMATED abstract SRAM macros (sky130).")
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--spec", help="JSON list of macros to generate; without it only the fit is run")
    ap.add_argument("--area-per-extra-port", type=float, default=1.0,
                    help="area multiplier = 1 + X*(nports-1) (default 1.0)")
    ap.add_argument("--delay-per-extra-port", type=float, default=0.0,
                    help="delay multiplier = 1 + Y*(nports-1) (default 0.0)")
    ap.add_argument("--real-dir", default=DEFAULT_REAL_DIR, help="directory with the real sram22_* macros")
    ap.add_argument("--hammer-cache", default=DEFAULT_HAMMER_CACHE, help="Hammer sky130 sram-cache.json")
    ap.add_argument("--check", action="store_true", help="self-check the generated files")
    args = ap.parse_args()
    if args.area_per_extra_port < 0 or args.delay_per_extra_port < 0:
        raise SystemExit("--area-per-extra-port and --delay-per-extra-port must be >= 0")
    os.makedirs(args.outdir, exist_ok=True)
    macros, ref = load_real(args.real_dir)
    models = fit_all(macros, ref)
    write_fit_report(args.outdir, models, macros, args)
    print("fit: %d real macros; area LOO %.1f%% mean / %.1f%% max; report in %s"
          % (len(macros), models["area"]["loo_mean_pct"], models["area"]["loo_max_pct"],
             os.path.join(os.path.abspath(args.outdir), "fit_report.md")))
    if not models["sanity"]["positive_and_monotone"]:
        raise SystemExit("model sanity check failed: %s" % models["sanity"]["violations"])
    if not args.spec:
        return 0
    summary = generate(args, models, ref)
    for s in summary:
        tt = s["corners"]["tt_025C_1v80"]
        print("  %-28s %-5s %9.2f x %8.2f um  area %10.0f um2  tt clk2q %.3f ns setup %.3f ns%s"
              % (s["name"], s["family"], s["width_um"], s["height_um"], s["area_um2"], tt["clk_to_q_ns"],
                 tt.get("setup_ns", float("nan")), "  [extrapolated]" if s["extrapolated_outside_fit_range"] else ""))
    if args.check:
        probs, notes = check_outputs(args.outdir, summary)
        for n in notes:
            print("check: " + n)
        for p in probs:
            print("check: FAIL " + p)
        print("check: %d macros, %d problems" % (len(summary), len(probs)))
        return 1 if probs else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
