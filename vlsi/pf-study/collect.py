#!/usr/bin/env python3
"""collect.py: rebuild the prefetcher-study runs database from the run directories.

Every run leaves pf-study/runs/<run_id>/run.json (written by pf.py) plus the tool's own reports. This script is the
only writer of pf-study/runs-db/: it rebuilds runs.sqlite from scratch into a temp file and renames it into place,
then exports each table as CSV. Safe to run at any time, from any host; the scheduler runs it every few minutes.

  python3 -I collect.py                                  rebuild
  python3 -I collect.py -q "select * from run_summary"   query (no sqlite3 CLI on these hosts)

Report parsers follow sky130-flow/runs-db/build_db.py (which this does not touch or import).
"""
import csv
import datetime as dt
import glob
import gzip
import json
import os
import re
import sqlite3

FLOW = "/nscratch/raghavgupta/sky130-flow"
STUDY = f"{FLOW}/pf-study"
RUNS, DB_DIR = f"{STUDY}/runs", f"{STUDY}/runs-db"
ANSI = re.compile(r"\x1b\[[0-9;]*m")

SCHEMA = """
CREATE TABLE runs (run_id TEXT PRIMARY KEY, seq INTEGER, kind TEXT, technique TEXT, design TEXT, top TEXT, prefetcher TEXT, family TEXT,
  slot TEXT, parent_run_id TEXT, base_run_id TEXT, host TEXT, tool_version TEXT, status TEXT, failure TEXT, started TEXT, ended TEXT,
  wall_s REAL, cpu_s REAL, peak_mem_mb REAL, log_path TEXT, run_dir TEXT, config_json TEXT, git_json TEXT, steps_json TEXT, notes TEXT);
CREATE TABLE targets (run_id TEXT PRIMARY KEY, clock TEXT, period_ns REAL, freq_mhz REAL, setup_uncertainty_ns REAL,
  hold_uncertainty_ns REAL, setup_corner TEXT, hold_corners TEXT, sdc_path TEXT, sdc_source TEXT);
CREATE TABLE metrics (run_id TEXT, metric TEXT, scope TEXT, value REAL, unit TEXT, PRIMARY KEY (run_id, metric, scope));
CREATE TABLE artifacts (run_id TEXT, kind TEXT, path TEXT, exists_ INTEGER, size_bytes INTEGER, mtime TEXT, PRIMARY KEY (run_id, kind));
CREATE VIEW run_summary AS
  SELECT r.run_id, r.kind, r.technique, r.design, r.top, r.slot, r.prefetcher, r.host, r.status,
    substr(r.started, 6, 11) AS started, ROUND(r.wall_s/3600.0, 2) AS wall_h, ROUND(r.cpu_s/3600.0, 2) AS cpu_h,
    ROUND(r.peak_mem_mb/1024.0, 1) AS peak_gb, t.period_ns,
    (SELECT ROUND(value, 3) FROM metrics WHERE run_id=r.run_id AND metric='setup_wns' AND scope='design') AS setup_wns_ns,
    (SELECT ROUND(value, 1) FROM metrics WHERE run_id=r.run_id AND metric='setup_tns' AND scope='design') AS setup_tns_ns,
    (SELECT value FROM metrics WHERE run_id=r.run_id AND metric='setup_violating_paths' AND scope='design') AS viol_paths,
    (SELECT ROUND(value, 1) FROM metrics WHERE run_id=r.run_id AND metric='fmax_est_mhz' AND scope='design') AS fmax_mhz,
    (SELECT ROUND(value/1e6, 4) FROM metrics WHERE run_id=r.run_id AND metric='cell_area_um2' AND scope='design') AS area_mm2,
    (SELECT value FROM metrics WHERE run_id=r.run_id AND metric='instances' AND scope='design') AS insts,
    (SELECT ROUND(value/1e6, 4) FROM metrics WHERE run_id=r.run_id AND metric='area_um2' AND scope=r.slot) AS pf_area_mm2,
    (SELECT ROUND(value, 3) FROM metrics WHERE run_id=r.run_id AND metric='setup_wns' AND scope=r.slot) AS pf_wns_ns,
    (SELECT value FROM metrics WHERE run_id=r.run_id AND metric='hold_wns' AND scope='design') AS hold_wns_ns,
    (SELECT value FROM metrics WHERE run_id=r.run_id AND metric='drc_geometry_markers' AND scope='design') AS drc_geo,
    r.failure
  FROM runs r LEFT JOIN targets t USING (run_id) ORDER BY r.seq;
CREATE VIEW pf_compare AS
  SELECT r.slot, r.prefetcher, r.technique, r.run_id, r.status, ROUND(r.wall_s/3600.0, 2) AS wall_h,
    ROUND(a.value/1e6, 4) AS pf_area_mm2, ROUND(w.value, 3) AS pf_wns_ns, ROUND(i.value, 3) AS pf_internal_wns_ns
  FROM runs r
    LEFT JOIN metrics a ON a.run_id=r.run_id AND a.metric='area_um2' AND a.scope=r.slot
    LEFT JOIN metrics w ON w.run_id=r.run_id AND w.metric='setup_wns' AND w.scope=r.slot
    LEFT JOIN metrics i ON i.run_id=r.run_id AND i.metric='setup_wns_internal' AND i.scope=r.slot
  WHERE r.kind='syn' AND r.slot IS NOT NULL AND r.slot != 'all' ORDER BY r.slot, r.prefetcher, r.technique;
"""


def read(path):
    if not path or not os.path.isfile(path):
        return ""
    with (gzip.open if path.endswith(".gz") else open)(path, "rt", encoding="latin-1", errors="replace") as f:
        return ANSI.sub("", f.read())


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def num(s):
    return float(s.replace(",", ""))


def hms(s):
    parts = [float(x) for x in s.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0.0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def sdc_targets(txt):
    out = {}
    m = re.search(r"^create_clock\b.*$", txt, re.M)
    if m:
        per, name = re.search(r"-period\s+([\d.]+)", m.group(0)), re.search(r"-name\s+\"?([\w\[\]./]+)", m.group(0))
        if per:
            out["period_ns"] = float(per.group(1))
        if name:
            out["clock"] = name.group(1)
    for kind in ("setup", "hold"):
        m = re.search(rf"set_clock_uncertainty -{kind} ([\d.]+)", txt)
        if m:
            out[f"{kind}_uncertainty_ns"] = float(m.group(1))
    if "setup_uncertainty_ns" not in out:
        m = re.search(r"set_clock_uncertainty ([\d.]+)", txt)
        if m:
            out["setup_uncertainty_ns"] = out["hold_uncertainty_ns"] = float(m.group(1))
    return out


def worst_slack_ns(path):
    m = re.search(r"Path 1: \w+ \((-?[\d.]+) ps\)", read(path))
    return float(m.group(1)) / 1e3 if m else None


def syn_metrics(r, sd):
    """-> ({(metric, scope): (value, unit)}, tool_version)"""
    met, D = {}, "design"
    txt = read(f"{sd}/reports/final.rpt")
    view = txt.split("View :")[1] if "View :" in txt else txt
    # One column per write_reports tag. A run restored from a parent database (incremental swap) has the parent's
    # "final" column first, then "*linked" (after the swap) and its own final ("final1"): the last column is this run's.
    hdr = re.search(r"^Metric\s+(.*)$", txt, re.M)
    cols = hdr.group(1).split() if hdr else ["final"]

    def col(pat, text, i=-1):
        m = re.search(pat + r"[ \t]+(.*)$", text, re.M)
        v = m.group(1).split() if m else []
        return num(v[i]) if len(v) == len(cols) and re.fullmatch(r"-?[\d,.]+", v[i]) else None

    slack_block = view[view.find("Slack (ps):"):view.find("TNS (ps):")] if "Slack (ps):" in view else ""
    for i, sfx in [(-1, "")] + ([(cols.index("*linked"), "_linked")] if "*linked" in cols else []):
        for pat, name, unit, scale in [(r"^Slack \(ps\):", "setup_wns", "ns", 1e-3), (r"^TNS \(ps\):", "setup_tns", "ns", 1e-3),
                                       (r"^Failing Paths:", "setup_violating_paths", "", 1), (r"^Cell Area:", "cell_area_um2", "um2", 1),
                                       (r"^Leaf Instances:", "instances", "", 1)]:
            # area and instance counts follow the last view's block, so search the whole report for them
            v = col(pat, txt if unit == "um2" or name == "instances" else view, i)
            if v is not None:
                met[(name + sfx, D)] = (v * scale, unit)
        for grp in ("R2R", "I2R", "R2O", "I2O"):
            v = col(rf"^\s+{grp} \(ps\):", slack_block, i)
            if v is not None:
                met[(f"setup_wns_{grp.lower()}{sfx}", D)] = (v * 1e-3, "ns")
    m = re.search(r"^Total Memory \(MB\):\s+([\d,.]+)", view, re.M)
    if m:
        met[("genus_memory_mb", D)] = (num(m.group(1)), "MB")
    for cls, cnt, area in re.findall(r"^(timing_model|sequential|inverter|buffer|logic|clock_gating_integrated_cell)\s+(\d+)\s+([\d.]+)\s+[\d.]+", read(f"{sd}/reports/final_gates.rpt"), re.M):
        name = {"timing_model": "macro", "clock_gating_integrated_cell": "clock_gate"}.get(cls, cls)
        met[(f"{name}_count", D)] = (float(cnt), "")
        met[(f"{name}_area_um2", D)] = (float(area), "um2")
    glog = read(f"{sd}/genus.log")
    for pat, name in [(r"Real Runtime \(h:m:s\):\s+([\d:]+)", "genus_wall_s"), (r"CPU  Runtime \(h:m:s\):\s+([\d:]+)", "genus_cpu_s")]:
        m = re.findall(pat, txt)
        if m:
            met[(name, D)] = (hms(m[-1]), "s")
    for step in ("syn_generic", "syn_map", "syn_opt"):
        m = re.findall(rf"End {step} .*?real=([\d:]+)", glog)
        if m:
            met[(f"{step}_wall_s", D)] = (hms(m[-1]), "s")
    ver = re.search(r"^Version: (\d\S+)", glog, re.M)
    # prefetcher-instance numbers from the boundary extraction
    slot = r.get("slot")
    for ln in read(f"{sd}/pfstudy/extract_summary.tsv").splitlines()[1:]:
        f = ln.split("\t")
        if len(f) < 7:
            continue
        tag, n = f[0], 0
        while (f"area_um2", tag) in met:            # second instance of the same tag
            n += 1
            tag = f"{f[0]}.{n}"
        b = f"{sd}/pfstudy/{f[0]}.{n}"
        met[("area_um2", tag)] = (float(f[3]), "um2")
        met[("boundary_pins_in", tag)] = (float(f[5]), "")
        met[("boundary_pins_out", tag)] = (float(f[6]), "")
        ws = {k: worst_slack_ns(f"{b}.timing_{k}.rpt") for k in ("in", "out", "internal")}
        for k, v in ws.items():
            if v is not None:
                met[(f"setup_wns_{k}", tag)] = (v, "ns")
        if any(v is not None for v in ws.values()):
            met[("setup_wns", tag)] = (min(v for v in ws.values() if v is not None), "ns")
        chg = [x for x in read(f"{b}.boundary_opt.rpt").splitlines() if re.search(r"\s(gobbled|constant [01] propagated|pushed|inverted|merged)", x)]
        met[("boundary_opt_pin_changes", tag)] = (float(len(chg)), "pins")
        for sub, cnt, area in re.findall(r"^\s*\S+\s+(\S+)\s+(\d+)\s+([\d.]+)\s+[\d.]+\s+[\d.]+\s*$", read(f"{b}.area.rpt"), re.M)[:1]:
            met[("cells", tag)] = (float(cnt), "")
    # Incremental swap: macros whose libraries were added to the parent session have no LEF there, and Genus (area from
    # LEF) counts them as zero area (PHYS-141). Timing is unaffected. Add their library area back, and record how much.
    fix, gates = 0.0, read(f"{sd}/reports/final_gates.rpt")
    for lib in re.findall(r"(/[^\s{}]+_ss_100C_1v60\.lib)", read(f"{sd}/pf_inc_run.tcl")):
        m = re.search(r"cell \((\w+)\) \{\s*area : ([\d.e+]+);", read(lib))
        z = re.search(rf"^{m.group(1)}\s+(\d+)\s+0\.000\s", gates, re.M) if m else None
        if z:
            fix += int(z.group(1)) * float(m.group(2))
    if fix:
        met[("macro_area_added_um2", D)] = (fix, "um2")
        for key in [("cell_area_um2", D), ("cell_area_um2_linked", D), ("macro_area_um2", D), ("area_um2", (r.get("inc") or {}).get("slot"))]:
            if key in met:
                met[key] = (met[key][0] + fix, met[key][1])
    # ILM top-level synthesis: each block is an interface-logic model, so the chip report counts only its boundary logic.
    # Record what was counted, the blocks' full synthesized area, and the chip area with the full blocks put back.
    h = r.get("hier") or {}
    if h.get("step") == "top-syn" and ("cell_area_um2", D) in met:
        rpt, ilm, full = read(f"{sd}/reports/final_area.rpt"), 0.0, 0.0
        for child in h.get("children", []):
            c = read_json(f"{RUNS}/{child}/run.json") or {}
            mod, src = c.get("top"), (c.get("hier") or {}).get("syn_from")
            a = re.search(rf"^\s+\S+\s+{mod}\s+\d+\s+([\d.]+)", rpt, re.M)
            b = re.search(rf"^{mod}\s+\S+\s+\d+\s+([\d.]+)", read(f"{RUNS}/{src}/syn-{mod}/reports/final_area.rpt"), re.M)
            if not (a and b):
                ilm = full = None
                break
            ilm, full = ilm + float(a.group(1)), full + float(b.group(1))
        if full:
            met[("ilm_counted_area_um2", D)] = (ilm, "um2")
            met[("ilm_blocks_full_area_um2", D)] = (full, "um2")
            met[("cell_area_with_blocks_um2", D)] = (met[("cell_area_um2", D)][0] - ilm + full, "um2")
    # a block-level run is the prefetcher itself: mirror its numbers under the slot so techniques line up
    if slot and slot != "all" and r.get("top") != "ChipTop":
        for src, dst in (("cell_area_um2", "area_um2"), ("setup_wns", "setup_wns"), ("setup_wns_r2r", "setup_wns_internal"),
                         ("setup_wns_i2r", "setup_wns_in"), ("setup_wns_r2o", "setup_wns_out"), ("instances", "cells")):
            if (src, D) in met and (dst, slot) not in met:
                met[(dst, slot)] = met[(src, D)]
    return met, ("Genus " + ver.group(1)) if ver else None


def timing_summary(path, kind):
    txt, out = read(path), {}
    for key, name, unit in [("WNS \\(ns\\)", "wns", "ns"), ("TNS \\(ns\\)", "tns", "ns"), ("Violating Paths", "violating_paths", ""), ("All Paths", "all_paths", "")]:
        m = re.search(r"\|\s+" + key + r":\|\s*([-\d.]+)", txt)
        if m:
            out[(f"{kind}_{name}", "design")] = (float(m.group(1)), unit)
    if kind == "setup":
        m = re.search(r"Density: ([\d.]+)%", txt)
        if m:
            out[("std_cell_density_pct", "design")] = (float(m.group(1)), "%")
    return out


def par_metrics(pd, top):
    met, tr = {}, f"{pd}/timingReports"
    met.update(timing_summary(f"{tr}/{top}_postRoute.summary.gz", "setup"))
    met.update(timing_summary(f"{tr}/{top}_postRoute_hold.summary.gz", "hold"))
    txt = read(f"{pd}/innovus.log")
    for pat, name in [(r"\.\.\. (\d+) geometry drc markers are saved", "drc_geometry_markers"), (r"\.\.\. (\d+) antenna drc markers are saved", "drc_antenna_markers")]:
        m = re.findall(pat, txt)
        if m:
            met[(name, "design")] = (float(m[-1]), "markers")
    m = re.findall(r'Ending "Innovus" \(totcpu=([\d:]+), real=([\d:]+), mem=([\d.]+)M\)', txt)
    if m:
        met[("innovus_wall_s", "design")] = (hms(m[-1][1]), "s")
        met[("innovus_cpu_s", "design")] = (hms(m[-1][0]), "s")
    fp = re.search(r"-die_size \{ ([\d.]+) ([\d.]+)", read(f"{pd}/floorplan.tcl"))
    if fp:
        met[("die_area_um2", "design")] = (float(fp.group(1)) * float(fp.group(2)), "um2")
    ver = re.search(r"^Version:\s+(v\d\S+)", txt, re.M)
    return met, ("Innovus " + ver.group(1)) if ver else None


def derived(t, met):
    p, su, hu, out = t.get("period_ns"), t.get("setup_uncertainty_ns") or 0.0, t.get("hold_uncertainty_ns"), {}
    if not p:
        return out
    for (name, scope), (v, _) in list(met.items()):
        if name == "setup_wns":
            out[("setup_wns_pct_period", scope)] = (100 * v / p, "%")
            if p - v > 0:
                out[("fmax_est_mhz", scope)] = (1e3 / (p - v), "MHz")
            if p - v - su > 0:
                out[("fmax_est_mhz_no_uncertainty", scope)] = (1e3 / (p - v - su), "MHz")
            out[("critical_path_ns", scope)] = (p - su - v, "ns")
        if name == "hold_wns" and hu is not None:
            out[("hold_wns_excl_uncertainty", scope)] = (v + hu, "ns")
    return out


def artifacts_of(r, rd):
    top, kind = r.get("top", "ChipTop"), r["kind"]
    arts = {"run_json": f"{rd}/run.json"}
    for s in r.get("steps", []):
        arts[f"log_{s['name']}"] = s["log"]
    if kind == "syn":
        sd = r.get("tool_dir") or f"{rd}/syn-rundir"
        arts.update({"netlist": f"{sd}/{top}.mapped.v", "sdc": f"{sd}/{top}.mapped.sdc", "sdf": f"{sd}/{top}.mapped.sdf", "genus_log": f"{sd}/genus.log",
                     "syn_tcl": f"{sd}/syn.tcl", "final_rpt": f"{sd}/reports/final.rpt", "qor_rpt": f"{sd}/reports/final_qor.rpt",
                     "area_rpt": f"{sd}/reports/final_area.rpt", "gates_rpt": f"{sd}/reports/final_gates.rpt", "db_final": f"{sd}/pre_run_genus",
                     "hammer_output": f"{sd}/syn-output-full.json", "boundary_extract": f"{sd}/pfstudy", "run_config": f"{rd}/run-config.json"})
    elif kind == "par":
        pd = r.get("tool_dir") or f"{rd}/par-rundir"
        arts.update({"def": f"{pd}/{top}.def", "gds": f"{pd}/{top}.gds", "netlist_lvs": f"{pd}/{top}.lvs.v", "netlist_sim": f"{pd}/{top}.sim.v",
                     "sdf": f"{pd}/{top}.par.sdf", "spef_ss": f"{pd}/{top}.ss_100C_1v60.par.spef", "db_final": f"{pd}/post_write_design",
                     "innovus_log": f"{pd}/innovus.log", "par_tcl": f"{pd}/par.tcl", "floorplan_tcl": f"{pd}/floorplan.tcl",
                     "timing_reports": f"{pd}/timingReports", "hammer_output": f"{pd}/par-output-full.json", "ilm": f"{pd}/{top}ILMDir"})
    elif kind == "elab":
        ed = f"{STUDY}/elab/{r['config']}"
        arts.update({"elab_json": f"{ed}/elab.json", "mems": f"{ed}/mems.tsv", "sram_libs": f"{ed}/sram-libs.json", "macros": f"{ed}/macros"})
    return arts


def path_size(p):
    if os.path.isfile(p):
        return os.path.getsize(p)
    n = 0
    for d, _, fs in os.walk(p):
        for f in fs:
            try:
                n += os.lstat(os.path.join(d, f)).st_size
            except OSError:
                pass
    return n


def main():
    os.makedirs(DB_DIR, exist_ok=True)
    tmp = f"{DB_DIR}/.runs.sqlite.{os.getpid()}"
    if os.path.exists(tmp):
        os.remove(tmp)
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    recs = sorted((r for r in (read_json(p) for p in glob.glob(f"{RUNS}/*/run.json")) if r), key=lambda r: (r["started"], r["run_id"]))
    for seq, r in enumerate(recs, 1):
        rid, rd, kind, top = r["run_id"], r["run_dir"], r["kind"], r.get("top", "ChipTop")
        wall = r.get("wall_s")
        if r["status"] == "running":
            wall = (dt.datetime.now() - dt.datetime.fromisoformat(r["started"])).total_seconds()
        met, ver, t, sdc = {}, None, {}, None
        if kind == "syn":
            sd = r.get("tool_dir") or f"{rd}/syn-rundir"
            met, ver = syn_metrics(r, sd)
            sdc = f"{sd}/{top}.mapped.sdc"
            t = sdc_targets(read(sdc))
            if not t:        # still running: fall back to the constraints Hammer wrote at start
                sdc = f"{sd}/clock_constraints_fragment.sdc"
                t = sdc_targets(read(sdc))
            mm = re.search(r"set_analysis_view -setup \{ (\S+) \} -hold \{ ([^}]*)\}", read(f"{sd}/mmmc.tcl"))
        elif kind == "par":
            pd = r.get("tool_dir") or f"{rd}/par-rundir"
            met, ver = par_metrics(pd, top)
            mmmc = read(f"{pd}/mmmc.tcl")
            mm = re.search(r"set_analysis_view -setup \{ (\S+) \} -hold \{ ([^}]*)\}", mmmc)
            m = re.search(r"sdc_files \[list ([^\]]*)\]", mmmc)
            for f in (m.group(1).split() if m else []):   # later files override earlier ones
                tt = sdc_targets(read(f))
                t.update(tt)
                if tt.get("period_ns"):
                    sdc = f
        else:
            mm = None
        met.update(derived(t, met))
        cfg = {k: r[k] for k in ("config", "top", "clock", "clock_ports", "sdc_files", "settings", "boundary_opto", "extract", "confs", "syn_from",
                                 "placement_note", "model", "after", "hosts", "pre_generic_tcl", "post_map_tcl", "rtl", "elab", "inc", "inc_pins",
                                 "boundary_from", "floorplan", "mem_gb") if k in r}
        steps = r.get("steps", [])
        con.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (rid, seq, kind, r.get("technique"), r.get("config"), top, r.get("prefetcher"), r.get("family"), r.get("slot"),
                     r.get("parent_run_id") or (r.get("inc") or {}).get("parent") or r.get("syn_from"),
                     r.get("base_run_id") or (r.get("boundary_from") or {}).get("run"), r["host"], ver, r["status"], r.get("failure"), r["started"], r.get("ended"),
                     wall, r.get("cpu_s"), r.get("peak_mem_mb"), steps[-1]["log"] if steps else None, rd, json.dumps(cfg, sort_keys=True),
                     json.dumps(r.get("git")), json.dumps(steps), "; ".join([r.get("notes") or ""] + r.get("warnings", [])).strip("; ") or None))
        if kind in ("syn", "par"):
            con.execute("INSERT INTO targets VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (rid, t.get("clock"), t.get("period_ns"), 1e3 / t["period_ns"] if t.get("period_ns") else None, t.get("setup_uncertainty_ns"),
                         t.get("hold_uncertainty_ns"), mm.group(1) if mm else None, mm.group(2).strip() if mm else None, sdc, r.get("sdc_source")))
        for (name, scope), (v, u) in met.items():
            con.execute("INSERT OR REPLACE INTO metrics VALUES (?,?,?,?,?)", (rid, name, scope, v, u))
        for k, p in artifacts_of(r, rd).items():
            ok = bool(p) and os.path.exists(p)
            con.execute("INSERT OR REPLACE INTO artifacts VALUES (?,?,?,?,?,?)",
                        (rid, k, p, int(ok), path_size(p) if ok else None,
                         dt.datetime.fromtimestamp(os.path.getmtime(p)).isoformat(sep=" ", timespec="seconds") if ok else None))
    con.commit()
    for table in ("runs", "targets", "metrics", "artifacts", "run_summary", "pf_compare"):
        cur = con.execute(f"SELECT * FROM {table}")
        part = f"{DB_DIR}/.{table}.csv.{os.getpid()}"   # per-process name: two collectors may run at once
        with open(part, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow([c[0] for c in cur.description])
            w.writerows(cur)
        os.replace(part, f"{DB_DIR}/{table}.csv")
    con.close()
    os.replace(tmp, f"{DB_DIR}/runs.sqlite")
    print(f"wrote {DB_DIR}/runs.sqlite ({len(recs)} runs)")


def query(sql):
    """Print a query as an aligned table (there is no sqlite3 command-line tool on these hosts)."""
    con = sqlite3.connect(f"file:{DB_DIR}/runs.sqlite?mode=ro", uri=True)
    cur = con.execute(sql)
    rows = [[c[0] for c in cur.description]] + [["" if v is None else str(v) for v in r] for r in cur]
    w = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(v.ljust(w[i]) for i, v in enumerate(r)).rstrip())


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "-q":
        query(sys.argv[2])
    else:
        main()
