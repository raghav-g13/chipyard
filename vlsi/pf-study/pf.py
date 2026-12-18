#!/usr/bin/env python3
"""pf.py: launcher and scheduler for the prefetcher fast-synthesis study (sky130).

  pf.py add SPEC.json ...     queue run specs (see README.md for the fields)
  pf.py sched                 scheduler loop: run it once, on a15, in tmux, with SSH_AUTH_SOCK set
  pf.py run SPEC.json         run one spec on this host (the scheduler calls this over ssh)
  pf.py status                one line per run and queued spec

Isolation rules this file enforces:
  * every run owns pf-study/runs/<run_id>/ and refuses to start if it exists;
  * Hammer is called directly with --obj_dir, -o and --log inside that directory and cwd set to it, never through
    `make syn/par`, so nothing is written to chipyard/vlsi/output.json or chipyard/vlsi/hammer-vlsi-*.log;
  * RTL is elaborated only by `elab` runs, one per CONFIG, started by the scheduler one minute apart.
Stdlib only: runs with /usr/bin/python3 -I on any host. Hammer itself runs under the Chipyard conda python.
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

FLOW = "/nscratch/raghavgupta/sky130-flow"
CY = f"{FLOW}/chipyard"
VLSI = f"{CY}/vlsi"
HERE = f"{VLSI}/pf-study"
HAMMER = f"{FLOW}/hammer-working"
CONDA_BIN = f"{CY}/.conda-env/bin"
STUDY = f"{FLOW}/pf-study"
RUNS, QUEUE, ELAB, LOGS = (f"{STUDY}/{d}" for d in ("runs", "queue", "elab", "logs"))
ENV_YML = f"{VLSI}/env-sky130-ubuntu.yml"
BASE_CONFS = [f"{VLSI}/example-tools.yml", f"{VLSI}/example-sky130.yml", f"{VLSI}/site-sky130.yml"]
SLOTS = {"a15": 8, "firesim1": 7, "amd3": 10}   # concurrent 8-thread jobs per host (about 90% of cores)
HOST = socket.gethostname().split(".")[0]
CLOCK = {"period_ns": 40.0, "setup_unc_ns": 2.0, "hold_unc_ns": 0.2}


def now():
    return dt.datetime.now().isoformat(sep=" ", timespec="seconds")


def write_json(path, obj):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def git_sha(d):
    r = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], capture_output=True, text=True)
    return r.stdout.strip() or None


def tool_env():
    env = dict(os.environ)
    env["PYTHONPATH"] = HAMMER + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PATH"] = f"{CONDA_BIN}:{CY}/.conda-env/riscv-tools/bin:" + env.get("PATH", "/usr/bin:/bin")
    return env


def timed(name, cmd, cwd, rec, env=None, shell=False):
    """Run one step under /usr/bin/time -v; append its cost to rec['steps']. Returns the exit code."""
    tfile, log = os.path.join(rec["run_dir"], f"time.{name}.txt"), os.path.join(rec["run_dir"], f"{name}.log")
    full = ["/usr/bin/time", "-v", "-o", tfile] + (["bash", "-c", cmd] if shell else cmd)
    t0 = time.time()
    with open(log, "w") as lf:
        lf.write(f"# {now()} {HOST} cwd={cwd}\n# {cmd if shell else ' '.join(cmd)}\n")
        lf.flush()
        rc = subprocess.run(full, cwd=cwd, env=env or tool_env(), stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL).returncode
    step = {"name": name, "exit_code": rc, "wall_s": round(time.time() - t0, 1), "log": log}
    txt = open(tfile).read() if os.path.exists(tfile) else ""
    m = re.search(r"User time \(seconds\): ([\d.]+)", txt)
    s = re.search(r"System time \(seconds\): ([\d.]+)", txt)
    r = re.search(r"Maximum resident set size \(kbytes\): (\d+)", txt)
    if m and s:
        step["cpu_s"] = round(float(m.group(1)) + float(s.group(1)), 1)
    if r:
        step["peak_mem_mb"] = round(int(r.group(1)) / 1024.0, 1)
    rec.setdefault("steps", []).append(step)
    write_json(os.path.join(rec["run_dir"], "run.json"), rec)
    return rc


def last_error(*paths):
    for p in paths:
        if not p or not os.path.exists(p):
            continue
        with open(p, errors="replace") as f:
            lines = f.readlines()[-4000:]
        hits = [ln.strip() for ln in lines if re.search(r"^\s*(Error\s*:|\*\*ERROR|ERROR[: ]|\[<global>\] .*[Ee]rror|Traceback|\w*Error:|make.*\*\*\*)", ln)]
        if hits:
            return " | ".join(hits[-3:])[:600]
    return None


def hammer(action, confs, rd, out, extra=(), obj=None):
    cmd = [f"{CONDA_BIN}/python", f"{HERE}/pf-vlsi", "-e", ENV_YML]
    for c in confs:
        cmd += ["-p", c]
    return cmd + ["--obj_dir", obj or rd, "-o", out, "--log", os.path.join(rd, f"hammer-{action}.log"), *extra, action]


def clocks_cfg(spec, elab):
    c = dict(CLOCK, **spec.get("clock", {}))
    names = spec.get("clock_ports") or (elab.get("chiptop_clocks") if spec["top"] == "ChipTop" else ["clock"])
    defs = spec.get("clock_defs") or [{"name": n} for n in names]     # clock_defs: [{name, path}] when name != port
    return [dict(d, period=f"{c['period_ns']}ns", uncertainty=f"{c['setup_unc_ns']}ns", hold_uncertainty=f"{c['hold_unc_ns']}ns") for d in defs]


def std_area_mm2(run_id):
    """Standard-cell area of a finished synthesis run: total cell area minus macros (Genus final_gates.rpt)."""
    r = read_json(f"{RUNS}/{run_id}/run.json") or {}
    txt = open(f"{r.get('tool_dir') or RUNS + '/' + run_id + '/syn-rundir'}/reports/final_gates.rpt").read()
    area = {k: float(a) for k, a in re.findall(r"^(timing_model|total)\s+\d+\s+([\d.]+)", txt, re.M)}
    return round((area["total"] - area.get("timing_model", 0.0)) / 1e6, 3)


def auto_floorplan(edir, top, inst, fp, rd, rec, def_out=None):
    """Run floorplan.py; fp = {std_area_mm2 | from_run, util}. Returns (placement constraints, error)."""
    std = fp["std_area_mm2"] if "std_area_mm2" in fp else std_area_mm2(fp["from_run"])
    cmd = ["/usr/bin/python3", "-I", f"{HERE}/floorplan.py", edir, "--top", top, "--inst", inst, "--std-area-mm2", str(std),
           "--util", str(fp.get("util", 0.45)), "--style", fp.get("style", "band"), "--stats"] + (["--def", def_out] if def_out else [])
    if fp.get("style") == "cluster":     # macros grouped by module: needs the synthesis run's hierarchical area report
        r = read_json(f"{RUNS}/{fp['from_run']}/run.json") or {}
        cmd += ["--area-rpt", f"{r.get('tool_dir') or RUNS + '/' + fp['from_run'] + '/syn-rundir'}/reports/final_area.rpt",
                "--order", ",".join(fp.get("order", [])), "--flip", ",".join(fp.get("flip", [])),
                "--cluster-frac", str(fp.get("cluster_frac", 0.12))]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return None, f"floorplan: {r.stderr.strip()[-300:]}"
    rec["floorplan_note"] = r.stderr.strip()
    return json.loads(r.stdout), None


def parse_enter(path):
    env = tool_env()
    for k, v in re.findall(r'^export (\w+)="([^"]*)"', open(path).read(), re.M):
        env[k] = v
    return env


# ---------------------------------------------------------------------------------------------- run kinds
def run_syn(spec, rd, rec):
    if spec.get("hier"):
        return run_hier(spec, rd, rec)
    rec["tool_dir"] = f"{rd}/syn-rundir"
    edir = spec.get("elab") or spec["config"]          # "elab": "<CONFIG>+flops" selects a memory-mapping variant
    elab = read_json(f"{ELAB}/{edir}/elab.json")
    if not elab:
        return 1, f"no elaboration for {edir} (pf-study/elab/{edir}/elab.json)"
    slots = {s["slot"]: s["module"] for s in elab["slots"]}
    top = spec["top"]
    if top.startswith("slot:"):          # the prefetcher module sitting in that slot of this config
        top = slots[top[5:]]
    rec["top"] = spec["top"] = top
    if spec.get("extract") == "slots":   # every prefetcher instance, tagged by slot
        spec["extract"] = [{"inst": s["inst"].split("/", 1)[1], "tag": s["slot"]} for s in elab["slots"]]
    if isinstance(spec.get("boundary_opto"), str):   # "slots:false" -> that value on every prefetcher module
        val = spec["boundary_opto"].split(":")[1]
        spec["boundary_opto"] = [{"module": m, "value": val} for m in sorted(set(slots.values()))]
    rec.update(extract=spec.get("extract"), boundary_opto=spec.get("boundary_opto"))
    if spec.get("boundary_from"):        # {"run": <full-chip run id>, "slot": <slot>}: use that instance's extracted SDC
        b = spec["boundary_from"]
        src = f"{RUNS}/{b['run']}/syn-rundir/pfstudy/{b['slot']}.0.derived.ss_100C_1v60.setup_view.sdc"
        sv = next(f for f in elab["rtl_files"] if os.path.basename(f) == f"{top}.sv")
        r = subprocess.run(["/usr/bin/python3", "-I", f"{HERE}/sdc_port.py", src, sv, "-o", f"{rd}/boundary.sdc"], capture_output=True, text=True)
        if r.returncode != 0:
            return 1, f"boundary SDC: {r.stderr.strip()[-300:]}"
        rec["boundary_sdc"] = json.loads(r.stderr.strip().splitlines()[-1])
        spec["sdc_files"] = spec.get("sdc_files", []) + [f"{rd}/boundary.sdc"]
        spec["clock_defs"] = [{"name": rec["boundary_sdc"]["clock"], "path": "clock"}]
        rec.update(sdc_files=spec["sdc_files"], sdc_source=f"derived from {b['run']} {b['slot']} instance")
    rtl = elab["rtl_files"]
    if spec.get("rtl") == "hoist":       # repeated table reads shared through one wire (fix_rtl.py); needed for LSU
        fx = read_json(f"{ELAB}/{edir}/rtlfix.json")
        if not fx:
            return 1, f"no rewritten RTL for {edir}: run fix_rtl.py {edir}"
        rtl = [fx["files"].get(f, f) for f in rtl]
        rec.update(rtl="hoist", rtl_rewritten=sorted(os.path.basename(f)[:-3] for f in fx["files"]))
    cfg = {
        "synthesis.inputs.top_module": top,
        "synthesis.inputs.input_files": rtl,
        "vlsi.inputs.clocks": clocks_cfg(spec, elab),
        "vlsi.inputs.custom_sdc_files": spec.get("sdc_files", []),
        "vlsi.inputs.power_spec_mode": "auto",
        "vlsi.inputs.placement_constraints": spec.get("placement") or [
            {"path": top, "type": "toplevel", "x": 0, "y": 0, "width": 10000, "height": 10000,
             "margins": {"left": 0, "right": 0, "top": 0, "bottom": 0}}],
        "pfstudy.boundary_opto": spec.get("boundary_opto", []),
        "pfstudy.pre_generic_tcl": spec.get("pre_generic_tcl", []),
        "pfstudy.post_map_tcl": spec.get("post_map_tcl", []),
    }
    env = tool_env()
    if spec.get("floorplan"):            # {"std_area_mm2": X, "util": U}: physical synthesis on an automatic floorplan
        inst = next((s["inst"] for s in elab["slots"] if s["module"] == top), "ChipTop")
        place, err = auto_floorplan(edir, top, inst, spec["floorplan"], rd, rec, def_out=f"{rd}/floorplan.def")
        if err:
            return 1, err
        cfg["vlsi.inputs.placement_constraints"] = place
        cfg["pfstudy.floorplan_def"] = f"{rd}/floorplan.def"
        cfg["par.innovus.innovus_bin"] = "/ecad/tools/cadence/DDI/DDI251/bin/innovus"
        env["PFSTUDY_FLOORPLAN_DEF"] = "1"
    cfg.update(spec.get("settings", {}))
    write_json(f"{rd}/run-config.json", cfg)
    confs = BASE_CONFS + [elab["sram_libs"]] + spec.get("confs", []) + [f"{rd}/run-config.json"]
    rc = timed("syn", hammer("syn", confs, rd, f"{rd}/syn-hammer-out.json"), rd, rec, env=env)
    sd = f"{rd}/syn-rundir"
    netlist = f"{sd}/{top}.mapped.v"
    if rc != 0 or not (os.path.exists(netlist) and os.path.getsize(netlist) > 0):
        return rc or 1, last_error(f"{sd}/genus.log", f"{rd}/syn.log") or "synthesis produced no netlist"
    if spec.get("extract"):
        specs = " ".join("{%s %s}" % (e["inst"], e["tag"]) for e in spec["extract"])
        with open(f"{sd}/pfstudy_extract.tcl", "w") as f:
            f.write(f"read_db {sd}/pre_run_genus\nset pf_extract_specs {{ {specs} }}\n"
                    f"if {{[catch {{source {HERE}/tcl/pf_extract.tcl}} e]}} {{ puts \"PFSTUDY-ERROR: $e\" }}\nquit\n")
        env = parse_enter(f"{sd}/enter")
        erc = timed("extract", [env["GENUS_BIN"], "-no_gui", "-batch", "-files", "pfstudy_extract.tcl", "-log", "pfstudy_extract"], sd, rec, env=env)
        if erc != 0 or not os.path.exists(f"{sd}/pfstudy/extract_summary.tsv"):
            rec.setdefault("warnings", []).append("boundary extraction failed; re-run pfstudy_extract.tcl in syn-rundir")
    return 0, None


def run_par(spec, rd, rec):
    if spec.get("hier"):
        return run_hier(spec, rd, rec)
    rec["tool_dir"] = f"{rd}/par-rundir"
    syn_rd = f"{RUNS}/{spec['syn_from']}"
    syn_out = f"{syn_rd}/syn-rundir/syn-output-full.json"
    if not os.path.exists(syn_out):
        return 1, f"{syn_out} missing"
    rec["top"] = spec["top"] = (read_json(f"{syn_rd}/run.json") or {}).get("top", spec["top"])   # resolves "slot:<S>"
    rc = timed("syn-to-par", hammer("syn-to-par", [syn_out], rd, f"{rd}/par-input.json"), rd, rec)
    if rc != 0:
        return rc, last_error(f"{rd}/syn-to-par.log") or "syn-to-par failed"
    cfg = {"vlsi.inputs.custom_sdc_files": spec.get("sdc_files", [])}
    if spec.get("placement"):
        cfg["vlsi.inputs.placement_constraints"] = spec["placement"]
    if spec.get("floorplan"):            # {"util": U}: automatic floorplan sized from the synthesis run's own area
        syn = read_json(f"{syn_rd}/run.json")
        edir, top = syn.get("elab") or syn["config"], syn["top"]
        elab = read_json(f"{ELAB}/{edir}/elab.json")
        inst = next((s["inst"] for s in elab["slots"] if s["module"] == top), "ChipTop")
        place, err = auto_floorplan(edir, top, inst, dict({"from_run": spec["syn_from"]}, **spec["floorplan"]), rd, rec)
        if err:
            return 1, err
        cfg["vlsi.inputs.placement_constraints"] = place
    cfg.update(spec.get("settings", {}))
    write_json(f"{rd}/run-config.json", cfg)
    confs = [f"{rd}/par-input.json"] + spec.get("confs", []) + [f"{rd}/run-config.json"]
    rc = timed("par", hammer("par", confs, rd, f"{rd}/par-hammer-out.json"), rd, rec)
    pd = f"{rd}/par-rundir"
    if rc != 0 or not os.path.exists(f"{pd}/par-output-full.json"):
        return rc or 1, last_error(f"{pd}/innovus.log", f"{rd}/par.log") or "place-and-route did not finish"
    return 0, None


def hier_conf(spec, elab, edir, rd):
    """Hammer hierarchical (bottom-up ILM) configuration for one group: ChipTop over hier.blocks. Each block is
    constrained like an out-of-context run: hier.sdc = "naive" (50% IO budget) or {"run": R} (the slot's boundary
    SDC extracted from full-chip run R). Deterministic, so every step of the group regenerates the same file."""
    h = spec["hier"]
    c = dict(CLOCK, **spec.get("clock", {}))
    clk = lambda **d: dict(d, period=f"{c['period_ns']}ns", uncertainty=f"{c['setup_unc_ns']}ns", hold_uncertainty=f"{c['hold_unc_ns']}ns")  # noqa: E731
    rtl = elab["rtl_files"]
    if spec.get("rtl") == "hoist":
        fx = read_json(f"{ELAB}/{edir}/rtlfix.json")
        rtl = [fx["files"].get(f, f) for f in rtl]
    slot_of = {s_["module"]: s_["slot"] for s_ in elab["slots"]}
    cons = []
    for m in h["blocks"]:
        if h.get("sdc", "naive") == "naive":
            cons.append({m: {"vlsi.inputs.clocks": [clk(name="clock")], "vlsi.inputs.custom_sdc_files": [f"{HERE}/sdc/ooc_io50.sdc"]}})
            continue
        src = f"{RUNS}/{h['sdc']['run']}/syn-rundir/pfstudy/{slot_of[m]}.0.derived.ss_100C_1v60.setup_view.sdc"
        sv = next(f for f in elab["rtl_files"] if os.path.basename(f) == f"{m}.sv")
        r = subprocess.run(["/usr/bin/python3", "-I", f"{HERE}/sdc_port.py", src, sv, "-o", f"{rd}/boundary-{m}.sdc"], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"boundary SDC for {m}: {r.stderr.strip()[-300:]}")
        name = json.loads(r.stderr.strip().splitlines()[-1])["clock"]
        cons.append({m: {"vlsi.inputs.clocks": [clk(name=name, path="clock")], "vlsi.inputs.custom_sdc_files": [f"{rd}/boundary-{m}.sdc"]}})
    top_place = [{"path": "ChipTop", "type": "toplevel", "x": 0, "y": 0, "width": 10000, "height": 10000,
                  "margins": {"left": 0, "right": 0, "top": 0, "bottom": 0}}]
    cons.append({"ChipTop": {"vlsi.inputs.clocks": [clk(name=n) for n in elab["chiptop_clocks"]], "vlsi.inputs.custom_sdc_files": [],
                             "vlsi.inputs.placement_constraints": top_place}})
    cfg = {
        "vlsi.inputs.hierarchical.config_source": "manual",
        "vlsi.inputs.hierarchical.top_module": "ChipTop",
        "vlsi.inputs.hierarchical.manual_modules": [{"ChipTop": h["blocks"]}],
        "vlsi.inputs.hierarchical.constraints": cons,
        "synthesis.inputs.top_module": "ChipTop",
        "synthesis.inputs.input_files": rtl,
        "vlsi.inputs.power_spec_mode": "auto",
        "vlsi.inputs.placement_constraints": top_place,
        "par.inputs.gds_merge": False,          # estimated macros have no layout
        "pfstudy.boundary_opto": [], "pfstudy.pre_generic_tcl": [], "pfstudy.post_map_tcl": [],
    }
    cfg.update(spec.get("settings", {}))
    write_json(f"{rd}/hier-conf.json", cfg)
    return f"{rd}/hier-conf.json"


def run_hier(spec, rd, rec):
    """One step of a Hammer bottom-up (ILM) flow. Every step has its own obj_dir (its run directory), like a flat
    run; steps are chained through Hammer's output JSON files, which hold absolute paths.
      hier: {step: block-syn | block-par | top-syn, blocks: [all block modules of the group], sdc: "naive" | {run},
             syn_from: <block-syn run> (block-par), children: [block-par runs] (top-syn), util: floorplan utilization}"""
    h, mod = spec["hier"], spec["top"]
    edir = spec.get("elab") or spec["config"]
    elab = read_json(f"{ELAB}/{edir}/elab.json")
    if h["step"] == "block-syn":
        rec["tool_dir"] = f"{rd}/syn-{mod}"
        conf = hier_conf(spec, elab, edir, rd)
        rc = timed("syn", hammer(f"syn-{mod}", BASE_CONFS + [elab["sram_libs"], conf], rd, f"{rd}/syn-hammer-out.json"), rd, rec)
        ok = os.path.exists(f"{rd}/syn-{mod}/syn-output-full.json")
    elif h["step"] == "block-par":
        rec["tool_dir"] = f"{rd}/par-{mod}"
        src = f"{RUNS}/{h['syn_from']}/syn-{mod}/syn-output-full.json"
        if not os.path.exists(src):
            return 1, f"{src} missing"
        inst = next((s_["inst"] for s_ in elab["slots"] + elab["blocks"] if s_["module"] == mod), None)
        place, err = auto_floorplan(edir, mod, inst, {"from_run": h["syn_from"], "util": h.get("util", 0.45)}, rd, rec)
        if err:
            return 1, err
        write_json(f"{rd}/par-place.json", {"vlsi.inputs.placement_constraints": place})
        rc = timed("syn-to-par", hammer("syn-to-par", [src], rd, f"{rd}/par-input.json"), rd, rec)
        if rc == 0:
            rc = timed("par", hammer(f"par-{mod}", [f"{rd}/par-input.json", f"{rd}/par-place.json"], rd, f"{rd}/par-hammer-out.json"), rd, rec)
        ok = os.path.exists(f"{rd}/par-{mod}/par-output-full.json")
    elif h["step"] == "top-syn":
        rec["tool_dir"] = f"{rd}/syn-{mod}"
        outs = []
        for c in h["children"]:
            cr = read_json(f"{RUNS}/{c}/run.json") or {}
            outs.append(f"{RUNS}/{c}/par-{cr.get('top')}/par-output-full.json")
        missing = [o for o in outs if not os.path.exists(o)]
        if missing:
            return 1, f"missing block results: {missing}"
        # Hammer's hier-par-to-syn keeps only the last -p file's ILM list, so hand it the other blocks' ILMs explicitly
        others = [i for o in outs[:-1] for i in read_json(o)["par.outputs.output_ilms"]]
        write_json(f"{rd}/sibling-ilms.json", {"vlsi.inputs.ilms": others})
        rc = timed("hier-par-to-syn", hammer("hier-par-to-syn", [outs[-1], f"{rd}/sibling-ilms.json"], rd, f"{rd}/syn-input.json"), rd, rec)
        if rc == 0:
            # Hammer's Genus plugin reads the ILMs of par.outputs.output_ilms (the direct children), which here still
            # holds only the last block: make it the full list, or the other blocks are synthesized from RTL.
            si = read_json(f"{rd}/syn-input.json")
            si["par.outputs.output_ilms"] = si["vlsi.inputs.ilms"]
            if h.get("ilm_sdc") == "no-transitions":
                # Each post-route ILM SDC is one set_annotated_transition [get_pins -hierarchical ...] per block pin, and
                # Genus reads every file once per view at about 0.2 s a pin on the full chip (hours per block). Hand it
                # copies without those lines; the set_case_analysis lines stay.
                os.makedirs(f"{rd}/ilm-sdc", exist_ok=True)
                for i in si["vlsi.inputs.ilms"]:
                    light = []
                    for src in i.get("sdcs", []):
                        dst = f"{rd}/ilm-sdc/{os.path.basename(src)}"
                        with open(src) as fi, open(dst, "w") as fo:
                            fo.writelines(ln for ln in fi if not ln.startswith("set_annotated_transition"))
                        light.append(dst)
                    i["sdcs"] = light
            write_json(f"{rd}/syn-input.json", si)
            if sorted(i["module"] for i in si["vlsi.inputs.ilms"]) != sorted(h["blocks"]):
                return 1, f"ILM list {[i['module'] for i in si['vlsi.inputs.ilms']]} does not match blocks {h['blocks']}"
            rc = timed("syn", hammer(f"syn-{mod}", [f"{rd}/syn-input.json"], rd, f"{rd}/syn-hammer-out.json"), rd, rec)
            tcl = open(f"{rd}/syn-{mod}/syn.tcl").read() if os.path.exists(f"{rd}/syn-{mod}/syn.tcl") else ""
            if any(f"-module_name {b}" not in tcl for b in h["blocks"]):
                return 1, "top-level synthesis did not read every block ILM"
        ok = os.path.exists(f"{rd}/syn-{mod}/syn-output-full.json")
        if rc == 0 and ok:
            sd = rec["tool_dir"]
            specs = " ".join("{%s %s}" % (s_["inst"].split("/", 1)[1], s_["slot"]) for s_ in elab["slots"])
            with open(f"{sd}/pfstudy_extract.tcl", "w") as f:
                f.write(f"read_db {sd}/pre_run_genus\nset pf_extract_specs {{ {specs} }}\n"
                        f"if {{[catch {{source {HERE}/tcl/pf_extract.tcl}} e]}} {{ puts \"PFSTUDY-ERROR: $e\" }}\nquit\n")
            env = parse_enter(f"{sd}/enter")
            timed("extract", [env["GENUS_BIN"], "-no_gui", "-batch", "-files", "pfstudy_extract.tcl", "-log", "pfstudy_extract"], sd, rec, env=env)
    else:
        return 1, f"unknown hier step {h['step']}"
    if rc != 0 or not ok:
        return rc or 1, last_error(f"{rec['tool_dir']}/genus.log", f"{rec['tool_dir']}/innovus.log", f"{rd}/syn.log", f"{rd}/par.log") or "step produced no output"
    return 0, None


def run_elab(spec, rd, rec):
    var = spec.get("variant")
    cmd = f"{CONDA_BIN}/python {HERE}/elab.py {spec['config']}" + (f" {var}" if var else "")
    rc = timed("elab", cmd, rd, rec, shell=True)
    if rc != 0 or not os.path.exists(f"{ELAB}/{spec['config']}" + (f"+{var}" if var else "") + "/elab.json"):
        return rc or 1, last_error(f"{rd}/elab.log") or "elaboration failed"
    return 0, None


def run_cmd(spec, rd, rec):
    """Free-form step list, for experiments that are not a single Hammer action: [{name, cmd}] run in order."""
    for st in spec["steps"]:
        rc = timed(st["name"], st["cmd"].replace("@RUN_DIR@", rd), rd, rec, shell=True)
        if rc != 0:
            return rc, last_error(f"{rd}/{st['name']}.log") or f"step {st['name']} failed"
    return 0, None


def prefix_modules(netlist, prefix="pfinc_"):
    """Rename every module a structural netlist defines, in its definition and wherever it is instantiated."""
    mods = re.findall(r"^\s*module\s+(\w+)", netlist, re.M)
    ren = lambda m: m.group(1) + prefix + m.group(2)      # noqa: E731
    out = re.sub(r"^(\s*module\s+)(\w+)", ren, netlist, flags=re.M)
    return re.sub(r"^(\s*)(%s)(?=\s+[\w\\])" % "|".join(sorted(map(re.escape, mods), key=len, reverse=True)), ren, out, flags=re.M)


def run_inc(spec, rd, rec):
    """Incremental swap: load the parent's final database, re-link one prefetcher instance to the child's netlist,
    optionally re-optimize (tcl/pf_inc.tcl). inc = {parent, child (or None: control), slot, opt: none|local|all}."""
    inc, sd = spec["inc"], f"{rd}/syn-rundir"
    rec["tool_dir"] = sd
    psd = f"{RUNS}/{inc['parent']}/syn-rundir"
    prun = read_json(f"{RUNS}/{inc['parent']}/run.json")
    if not prun or prun["status"] != "complete" or not os.path.exists(f"{psd}/pre_run_genus"):
        return 1, f"parent run {inc['parent']} has no final database"
    pelab = read_json(f"{ELAB}/{prun.get('elab') or prun['config']}/elab.json")
    pslot = next((s for s in pelab["slots"] if s["slot"] == inc["slot"]), None)
    if not pslot:
        return 1, f"parent {inc['parent']} has no {inc['slot']} prefetcher"
    top = rec["top"] = spec["top"] = prun["top"]
    os.makedirs(sd)
    for f in ("mmmc.tcl", "enter"):
        shutil.copy(f"{psd}/{f}", f"{sd}/{f}")
    child_v = child_top = ""
    libsets = lambda path: {n: l.split() for n, l in re.findall(  # noqa: E731
        r"^create_library_set -name (\S+) -timing \[list ([^\]]*)\]", open(path).read(), re.M)}
    extra = {}
    if inc.get("child"):
        crun = read_json(f"{RUNS}/{inc['child']}/run.json")
        src = f"{RUNS}/{inc['child']}/syn-rundir/{crun['top']}.mapped.v" if crun and crun["status"] == "complete" else None
        if not src or not os.path.exists(src):
            return 1, f"child run {inc['child']} has no netlist"
        txt = open(src).read()
        txt = prefix_modules(txt)                                # keep the child's module names apart from the parent's
        child_v, child_top = f"{sd}/child.v", "pfinc_" + crun["top"]
        with open(child_v, "w") as f:
            f.write(txt)
        # Memory-macro models are generated per config: give the parent session the child's libraries it lacks.
        have = libsets(f"{sd}/mmmc.tcl")
        for n, libs in libsets(f"{RUNS}/{inc['child']}/syn-rundir/mmmc.tcl").items():
            names = {os.path.basename(x) for x in have.get(n, [])}
            extra[n] = [x for x in libs if os.path.basename(x) not in names]
        rec["inc_extra_libs"] = {n: len(v) for n, v in extra.items()}
        port = lambda sv, mod: set(re.findall(r"^\s*(?:input|output)\s+(?:\[[^\]]*\]\s*)?(\w+)", re.search(  # noqa: E731
            r"^module %s\b(.*?)^\);" % mod, open(sv).read(), re.M | re.S).group(1), re.M))
        celab = read_json(f"{ELAB}/{crun.get('elab') or crun['config']}/elab.json")
        pp = port(next(f for f in pelab["rtl_files"] if os.path.basename(f) == pslot["module"] + ".sv"), pslot["module"])
        cp = port(next(f for f in celab["rtl_files"] if os.path.basename(f) == crun["top"] + ".sv"), crun["top"])
        rec["inc_pins"] = {"child_not_in_parent": sorted(cp - pp), "parent_not_in_child": sorted(pp - cp)}
        if cp - pp:
            return 1, f"child pins with no connection in the parent: {sorted(cp - pp)} (use a parent whose slot is a superset)"
    mm = re.search(r"set_analysis_view -setup \{ (\S+) \}", open(f"{sd}/mmmc.tcl").read())
    inst = pslot["inst"].split("/", 1)[1]
    with open(f"{sd}/pf_inc_run.tcl", "w") as f:
        f.write(f"set pf_parent_db {psd}/pre_run_genus\nset pf_top {top}\nset pf_inst {inst}\nset pf_child_v {{{child_v}}}\n"
                f"set pf_child_top {{{child_top}}}\nset pf_opt {inc.get('opt', 'none')}\nset pf_view {mm.group(1)}\n"
                f"set pf_extra_libs {{{' '.join('%s {%s}' % (n, ' '.join(v)) for n, v in extra.items() if v)}}}\nsource {HERE}/tcl/pf_inc.tcl\n")
    env = parse_enter(f"{sd}/enter")
    rc = timed("syn", [env["GENUS_BIN"], "-no_gui", "-batch", "-files", "pf_inc_run.tcl", "-log", "genus"], sd, rec, env=env)
    if rc != 0 or not os.path.exists(f"{sd}/reports/final.rpt") or "PFSTUDY-ERROR" in open(f"{rd}/syn.log", errors="ignore").read():
        return rc or 1, last_error(f"{rd}/syn.log") or "incremental step failed"
    with open(f"{sd}/pfstudy_extract.tcl", "w") as f:
        f.write(f"read_db {sd}/pre_run_genus\nset pf_extract_specs {{ {{{inst} {inc['slot']}}} }}\n"
                f"if {{[catch {{source {HERE}/tcl/pf_extract.tcl}} e]}} {{ puts \"PFSTUDY-ERROR: $e\" }}\nquit\n")
    timed("extract", [env["GENUS_BIN"], "-no_gui", "-batch", "-files", "pfstudy_extract.tcl", "-log", "pfstudy_extract"], sd, rec, env=env)
    return 0, None


KINDS = {"syn": lambda spec, rd, rec: run_inc(spec, rd, rec) if spec.get("inc") else run_syn(spec, rd, rec),
         "par": run_par, "elab": run_elab, "cmd": run_cmd}


def cmd_run(a):
    spec = read_json(a.spec)
    rid = spec["run_id"]
    rd = spec.get("run_dir") or f"{RUNS}/{rid}"
    os.makedirs(RUNS, exist_ok=True)
    os.mkdir(rd)            # FileExistsError if this run id was ever started: never reuse a run directory
    rec = dict(spec, status="running", host=HOST, pid=os.getpid(), started=now(), run_dir=rd,
               git={"chipyard": git_sha(CY), "hammer": git_sha(HAMMER), **{os.path.basename(s): git_sha(f"{CY}/generators/{s}")
                    for s in ("bar-fetchers", "boom", "rocket-chip", "rocket-chip-inclusive-cache")}})
    write_json(f"{rd}/run.json", rec)
    try:
        rc, failure = KINDS[spec["kind"]](spec, rd, rec)
    except Exception as e:      # noqa: BLE001 - whatever went wrong must end up in run.json
        rc, failure = 1, f"launcher exception: {e!r}"
    steps = rec.get("steps", [])
    rec.update(status="complete" if rc == 0 else "failed", exit_code=rc, failure=failure, ended=now(),
               wall_s=round(sum(s["wall_s"] for s in steps), 1), cpu_s=round(sum(s.get("cpu_s", 0) for s in steps), 1),
               peak_mem_mb=max([s.get("peak_mem_mb", 0) for s in steps] or [0]))
    write_json(f"{rd}/run.json", rec)
    return rc


# ---------------------------------------------------------------------------------------------- queue
def cmd_add(a):
    os.makedirs(QUEUE, exist_ok=True)
    for p in a.specs:
        specs = read_json(p)
        for spec in specs if isinstance(specs, list) else [specs]:
            rid = spec["run_id"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", rid):
                sys.exit(f"bad run_id {rid!r}")
            hits = [d for d in ("", "dispatched/", "blocked/") if os.path.exists(f"{QUEUE}/{d}{rid}.json")]
            if os.path.exists(f"{RUNS}/{rid}") or hits:
                print(f"skip {rid}: already queued or run")
                continue
            spec.setdefault("hosts", ["amd3", "firesim1", "a15"])
            spec["queued"] = now()
            write_json(f"{QUEUE}/{rid}.json", spec)
            print(f"queued {rid}")


def all_runs():
    return {r["run_id"]: r for r in (read_json(p) for p in glob.glob(f"{RUNS}/*/run.json")) if r}


def ssh(host, cmd, timeout=60, capture=True):
    """capture=False for commands that leave a background job: nothing may hold our pipes open."""
    io = dict(capture_output=True, text=True) if capture else dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if host == HOST:
        return subprocess.run(["bash", "-c", cmd], timeout=timeout, **io)
    return subprocess.run(["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", host, cmd], timeout=timeout, **io)


_mem_cache = {}


def mem_ok(host, need_gb, reserved):
    """A run that declares mem_gb starts only where that much memory, plus 100 GB of headroom for the host's other
    users and what running big jobs are still expected to claim, is available."""
    if not need_gb:
        return True
    t, avail = _mem_cache.get(host, (0, 0))
    if time.time() - t > 60:
        try:
            out = ssh(host, "free -g | awk '/^Mem/{print $7}'", timeout=30).stdout.strip()
            avail = int(out)
        except (subprocess.TimeoutExpired, ValueError):
            avail = 0
        _mem_cache[host] = (time.time(), avail)
    return avail - reserved.get(host, 0) >= need_gb + 100


def reap_dead(runs):
    """Mark runs whose launcher process is gone (host reboot, kill -9) as failed."""
    for host in SLOTS:
        live = [r for r in runs.values() if r["status"] == "running" and r["host"] == host]
        if not live:
            continue
        try:
            out = ssh(host, "for p in %s; do kill -0 $p 2>/dev/null || echo dead $p; done" % " ".join(str(r["pid"]) for r in live))
        except subprocess.TimeoutExpired:
            continue
        if out.returncode != 0:
            continue
        dead = {int(x) for x in re.findall(r"dead (\d+)", out.stdout)}
        for r in live:
            cur = read_json(f"{r['run_dir']}/run.json")
            if r["pid"] in dead and cur and cur["status"] == "running":
                cur.update(status="failed", failure="launcher process disappeared (host reboot or kill)", ended=now())
                write_json(f"{r['run_dir']}/run.json", cur)


def cmd_sched(a):
    for d in ("", "/dispatched", "/blocked"):
        os.makedirs(QUEUE + d, exist_ok=True)
    os.makedirs(LOGS, exist_ok=True)
    launched, last_elab, tick = {}, 0.0, 0
    print(f"{now()} scheduler on {HOST}, slots {SLOTS}", flush=True)
    while True:
        runs = all_runs()
        if tick % 15 == 0:
            reap_dead(runs)
            runs = all_runs()
            subprocess.run([sys.executable, "-I", f"{HERE}/collect.py"], capture_output=True)
        tick += 1
        launched = {rid: v for rid, v in launched.items() if rid not in runs and time.time() - v[1] < 300}
        used = {h: sum(1 for r in runs.values() if r["status"] == "running" and r["host"] == h) +
                sum(1 for v in launched.values() if v[0] == h) for h in SLOTS}
        specs = [s for s in (read_json(p) for p in glob.glob(f"{QUEUE}/*.json")) if s]
        # Memory still to be claimed by big runs that have not reached their peak yet: a run declares mem_gb, and
        # until it has been going for two hours the part it has not yet allocated is held back from the host.
        reserved = {}
        for r in runs.values():
            if r["status"] == "running" and r.get("mem_gb"):
                age = (dt.datetime.now() - dt.datetime.fromisoformat(r["started"])).total_seconds()
                if age < 7200:
                    reserved[r["host"]] = reserved.get(r["host"], 0) + r["mem_gb"] * (1 - age / 7200)
        for spec in sorted(specs, key=lambda s: (s.get("priority", 5), s["queued"])):
            rid, sp = spec["run_id"], f"{QUEUE}/{spec['run_id']}.json"
            if rid in runs or rid in launched:
                if rid in runs and os.path.exists(sp):     # started, but the spec is still in the queue
                    shutil.move(sp, f"{QUEUE}/dispatched/{rid}.json")
                continue
            dep = [runs.get(d, {}).get("status") for d in spec.get("after", [])]
            if "failed" in dep:
                shutil.move(sp, f"{QUEUE}/blocked/{rid}.json")
                print(f"{now()} BLOCKED {rid}: a dependency failed {spec['after']}", flush=True)
                continue
            if any(s != "complete" for s in dep):
                continue
            if spec["kind"] == "elab" and time.time() - last_elab < 60:
                continue
            host = next((h for h in spec["hosts"] if used.get(h, 99) < SLOTS.get(h, 0) and mem_ok(h, spec.get("mem_gb", 0), reserved)), None)
            if not host:
                continue
            dst = f"{QUEUE}/dispatched/{rid}.json"
            shutil.move(sp, dst)
            cmd = f"cd {STUDY} || exit 1; setsid nohup /usr/bin/python3 -I {HERE}/pf.py run {dst} > {LOGS}/{rid}.launch.log 2>&1 < /dev/null &"
            try:
                r = ssh(host, cmd, capture=False)
                ok = r.returncode == 0
            except subprocess.TimeoutExpired:
                ok = False
            if not ok:
                shutil.move(dst, sp)
                print(f"{now()} could not launch {rid} on {host}; will retry", flush=True)
                continue
            launched[rid] = (host, time.time())
            reserved[host] = reserved.get(host, 0) + spec.get("mem_gb", 0)
            used[host] += 1
            if spec["kind"] == "elab":
                last_elab = time.time()
            print(f"{now()} launched {rid} on {host} ({used[host]}/{SLOTS[host]})", flush=True)
        if a.once:
            return
        time.sleep(20)


def cmd_status(a):
    runs = all_runs()
    for r in sorted(runs.values(), key=lambda r: r["started"]):
        wall = r.get("wall_s") or (dt.datetime.now() - dt.datetime.fromisoformat(r["started"])).total_seconds()
        print(f"{r['run_id']:34s} {r['kind']:5s} {r['status']:9s} {r['host']:9s} {r['started'][5:16]} {wall / 3600:6.2f}h  {(r.get('failure') or '')[:90]}")
    for d, label in (("", "queued"), ("blocked/", "BLOCKED")):
        for p in sorted(glob.glob(f"{QUEUE}/{d}*.json")):
            s = read_json(p)
            if s and s["run_id"] not in runs:
                print(f"{s['run_id']:34s} {s['kind']:5s} {label:9s} after={s.get('after', [])}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run"); p.add_argument("spec"); p.set_defaults(f=cmd_run)
    p = sub.add_parser("add"); p.add_argument("specs", nargs="+"); p.set_defaults(f=cmd_add)
    p = sub.add_parser("sched"); p.add_argument("--once", action="store_true"); p.set_defaults(f=cmd_sched)
    p = sub.add_parser("status"); p.set_defaults(f=cmd_status)
    a = ap.parse_args()
    sys.exit(a.f(a) or 0)


if __name__ == "__main__":
    main()
