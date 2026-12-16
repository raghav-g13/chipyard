#!/usr/bin/env python3
"""elab.py CONFIG [flops]: elaborate one Chipyard config for the prefetcher synthesis study. Run once per CONFIG.

With `flops` (after the plain elaboration): same RTL, written to pf-study/elab/<CONFIG>+flops/, but every memory
that would be smaller as flip-flops than as its macro(s) is left as a register array.

Writes pf-study/elab/<CONFIG>/:
  elab.json        what synthesis runs need: RTL file list, SRAM libraries, clock ports, prefetcher modules
  mems.tsv         every memory: shape, ports, how it was mapped
  macros/          estimated macros for memories that SRAM22 cannot implement (sram_model.py)
  top.mems.v       MacroCompiler output (kept here, not in generated-src)
  sram-libs.json   Hammer extra_libraries for every macro the design uses, real and estimated

Shared-state rules: Chipyard's make is used only up to the firtool/uniquify outputs, with OBJ_DIR pointed at a
private directory holding an empty hammer.d and HAMMER_D_DEPS empty, so make never runs Hammer (which would write
chipyard/vlsi/output.json). MacroCompiler is called directly.
"""
import json
import os
import re
import subprocess
import sys

FLOW = "/nscratch/raghavgupta/sky130-flow"
CY = f"{FLOW}/chipyard"
VLSI = f"{CY}/vlsi"
HERE = f"{VLSI}/pf-study"
ELAB = f"{FLOW}/pf-study/elab"
SRAM22 = f"{FLOW}/sram22_sky130_macros"
ENV = f"source {os.path.expanduser('~')}/miniforge3/etc/profile.d/conda.sh && source {CY}/env.sh >/dev/null 2>&1 && export JAVA_TOOL_OPTIONS='-Xmx16G -Xss512M' && "
CORNERS = [("ss_100C_1v60", "slow", "100.0 C", "1.6 V"), ("ff_n40C_1v95", "fast", "-40.0 C", "1.95 V"), ("tt_025C_1v80", "typical", "25.0 C", "1.8 V")]
SRAM22_CACHE = f"{FLOW}/hammer-working/hammer/technology/sky130/sram-cache.json"
FLOP_BIT_UM2 = 30.03   # sky130_fd_sc_hd__edfxtp_1, for the "what if this memory were flops" column of mems.tsv
LIB_NULLS = ["ccs_liberty_file", "ccs_library_file", "ecsm_liberty_file", "ecsm_library_file", "itf_files", "klayout_techfile",
             "spice_file", "milkyway_lib_in_dir", "milkyway_techfile", "nldm_library_file", "openaccess_techfile", "qrc_techfile",
             "tluplus_files", "tluplus_map_file", "verilog_synth", "spice_model_file", "power_grid_library", "extra_prefixes", "def_file"]


def sh(cmd, check=True):
    print(f"+ {cmd}", flush=True)
    r = subprocess.run(["bash", "-c", ENV + cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    print(r.stdout[-6000:], flush=True)
    if check and r.returncode != 0:
        sys.exit(f"FAILED ({r.returncode}): {cmd}")
    return r


def parse_mems(path):
    mems = []
    for ln in open(path):
        t = ln.split()
        if not t:
            continue
        d = dict(zip(t[0::2], t[1::2]))
        ports = d["ports"].split(",")
        mems.append({"name": d["name"], "depth": int(d["depth"]), "width": int(d["width"]),
                     "mask_gran": int(d["mask_gran"]) if "mask_gran" in d else None, "conf_ports": ports})
    return mems


def est_name(m):
    kinds = [{"read": "r", "write": "w", "mwrite": "w", "rw": "rw", "mrw": "rw"}[p] for p in m["conf_ports"]]
    fam = "".join(f"{kinds.count(k)}{k}" for k in ("rw", "r", "w") if kinds.count(k))
    return f"pfm_{m['depth']}x{m['width']}_{fam}" + (f"_m{m['mask_gran']}" if m["mask_gran"] else ""), kinds


def wrapper(m, macro_v):
    """Verilog for <mem>_ext (the black box firtool left) that instantiates the estimated macro 1:1."""
    macro = m["macro"]
    pins = set(re.findall(r"\b(?:input|output)\b[^;,)]*?(\w+)\s*[;,)]", open(macro_v).read()))
    aw, w = max(1, (m["depth"] - 1).bit_length()), m["width"]
    mw = w // m["mask_gran"] if m["mask_gran"] else 0
    decl, conn, n = [], [], {"read": 0, "write": 0, "rw": 0}
    for p in m["conf_ports"]:
        kind = {"mwrite": "write", "mrw": "rw"}.get(p, p)
        i = n[kind]
        n[kind] += 1
        masked = p.startswith("m")
        if kind == "read":
            P, q = f"R{i}", f"r{i}"
            decl += [f"input [{aw - 1}:0] {P}_addr", f"input {P}_en", f"input {P}_clk", f"output [{w - 1}:0] {P}_data"]
            conn += [(f"{q}_addr", f"{P}_addr"), (f"{q}_en", f"{P}_en"), (f"{q}_clk", f"{P}_clk"), (f"{q}_dout", f"{P}_data")]
        elif kind == "write":
            P, q = f"W{i}", f"w{i}"
            decl += [f"input [{aw - 1}:0] {P}_addr", f"input {P}_en", f"input {P}_clk", f"input [{w - 1}:0] {P}_data"]
            conn += [(f"{q}_addr", f"{P}_addr"), (f"{q}_en", f"{P}_en"), (f"{q}_clk", f"{P}_clk"), (f"{q}_din", f"{P}_data")]
            if masked:
                decl.append(f"input [{mw - 1}:0] {P}_mask")
                conn.append((f"{q}_wmask", f"{P}_mask"))
        else:           # a single read/write port uses the SRAM22 pin names
            P = f"RW{i}"
            decl += [f"input [{aw - 1}:0] {P}_addr", f"input {P}_en", f"input {P}_clk", f"input {P}_wmode", f"input [{w - 1}:0] {P}_wdata",
                     f"output [{w - 1}:0] {P}_rdata"]
            conn += [("addr", f"{P}_addr"), ("ce", f"{P}_en"), ("clk", f"{P}_clk"), ("we", f"{P}_wmode"), ("din", f"{P}_wdata"), ("dout", f"{P}_rdata")]
            if masked:
                decl.append(f"input [{mw - 1}:0] {P}_wmask")
                conn.append(("wmask", f"{P}_wmask"))
            if "rstb" in pins:
                conn.append(("rstb", "1'b1"))
    missing = [a for a, _ in conn if a not in pins]
    extra = pins - {a for a, _ in conn} - {"vdd", "vss"}
    if missing or extra:
        sys.exit(f"{macro}: wrapper and macro pins disagree (missing {missing}, unconnected {sorted(extra)})")
    return (f"module {m['name']}(\n  " + ",\n  ".join(decl) + f"\n);\n  {macro} mem_0_0 (\n    "
            + ",\n    ".join(f".{a}({b})" for a, b in conn) + "\n  );\nendmodule\n\n")


def lib_entries(name, base):
    out = []
    for corner, speed, temp, vdd in CORNERS:
        lib = {k: None for k in LIB_NULLS}
        lib.update(name=name, corner={"nmos": speed, "pmos": speed, "temperature": temp}, supplies={"GND": "0 V", "VDD": vdd},
                   nldm_liberty_file=f"{base}/{name}_{corner}.lib", lef_file=f"{base}/{name}.lef", verilog_sim=f"{base}/{name}.v",
                   gds_file=f"{base}/{name}.gds" if os.path.exists(f"{base}/{name}.gds") else None,
                   provides=[{"lib_type": "sram", "vt": "svt"}])
        for f in (lib["nldm_liberty_file"], lib["lef_file"]):
            if not os.path.exists(f):
                sys.exit(f"missing macro file {f}")
        out.append({"library": lib})
    return out


def flop_module(m):
    """Synthesizable <mem>_ext: a register array with registered read addresses (what a SyncReadMem is without a macro).
    All write ports share one always block (a later port wins on a same-address collision); separate blocks would make
    the array multiply driven, and Genus then removes it."""
    aw, w, d, g = max(1, (m["depth"] - 1).bit_length()), m["width"], m["depth"], m["mask_gran"]
    decl, body, writes, wclk, n = [], [f"  reg [{w - 1}:0] ram [0:{d - 1}];"], [], None, {"read": 0, "write": 0, "rw": 0}

    def write(en, addr, data, mask, masked):
        if not masked:
            return [f"    if ({en}) ram[{addr}] <= {data};"]
        return [f"    if ({en} && {mask}[{i}]) ram[{addr}][{i * g + g - 1}:{i * g}] <= {data}[{i * g + g - 1}:{i * g}];" for i in range(w // g)]

    for p in m["conf_ports"]:
        kind, masked = {"mwrite": "write", "mrw": "rw"}.get(p, p), p.startswith("m")
        i = n[kind]
        n[kind] += 1
        if kind == "read":
            P = f"R{i}"
            decl += [f"input [{aw - 1}:0] {P}_addr", f"input {P}_en", f"input {P}_clk", f"output [{w - 1}:0] {P}_data"]
            body += [f"  reg [{aw - 1}:0] {P}_addr_q;", f"  always @(posedge {P}_clk) if ({P}_en) {P}_addr_q <= {P}_addr;", f"  assign {P}_data = ram[{P}_addr_q];"]
        elif kind == "write":
            P = f"W{i}"
            decl += [f"input [{aw - 1}:0] {P}_addr", f"input {P}_en", f"input {P}_clk", f"input [{w - 1}:0] {P}_data"] + ([f"input [{w // g - 1}:0] {P}_mask"] if masked else [])
            writes += write(f"{P}_en", f"{P}_addr", f"{P}_data", f"{P}_mask", masked)
            wclk = wclk or f"{P}_clk"
        else:
            P = f"RW{i}"
            decl += [f"input [{aw - 1}:0] {P}_addr", f"input {P}_en", f"input {P}_clk", f"input {P}_wmode", f"input [{w - 1}:0] {P}_wdata",
                     f"output [{w - 1}:0] {P}_rdata"] + ([f"input [{w // g - 1}:0] {P}_wmask"] if masked else [])
            body += [f"  reg [{aw - 1}:0] {P}_addr_q;", f"  always @(posedge {P}_clk) if ({P}_en && !{P}_wmode) {P}_addr_q <= {P}_addr;",
                     f"  assign {P}_rdata = ram[{P}_addr_q];"]
            writes += write(f"{P}_en && {P}_wmode", f"{P}_addr", f"{P}_wdata", f"{P}_wmask", masked)
            wclk = wclk or f"{P}_clk"
    if writes:
        body += [f"  always @(posedge {wclk}) begin"] + writes + ["  end"]
    return f"module {m['name']}(\n  " + ",\n  ".join(decl) + "\n);\n" + "\n".join(body) + "\nendmodule\n\n"


def find_slots(node, path, parent_mod, out):
    name, mod = node["instance_name"], node["module_name"]
    p = path + [name]
    full = "/".join(p)
    if mod in out["mem_macros"]:     # a memory wrapper: record every macro instance under it, for floorplanning
        out["macro_insts"] += [{"path": f"{full}/{inst}", "macro": macro} for macro, inst in out["mem_macros"][mod]]
        out["mem_instances"][mod] = out["mem_instances"].get(mod, 0) + 1
    if re.fullmatch(r"\w*Prefetcher(_\d+)?", mod) and not mod.startswith("StudyTL"):   # firtool may add _<n> when it cannot deduplicate
        slot = "L1D" if name == "spf" else "L2" if "coupler_from_boom_tile" in full else "LLC" if "coupler_from_cluster" in full else None
        if slot:
            out["slots"].append({"slot": slot, "module": mod, "inst": full})
    elif mod == "BoomTile" or mod.startswith("InclusiveCache") and "Control" not in mod or mod == "BoomNonBlockingDCache":
        out["blocks"].append({"module": mod, "inst": full})
    for c in node.get("instances", []):
        find_slots(c, p, mod, out)


def main():
    config = sys.argv[1]
    variant = sys.argv[2] if len(sys.argv) > 2 else None
    ln = f"chipyard.harness.TestHarness.{config}"
    gen, out = f"{VLSI}/generated-src/{ln}", f"{ELAB}/{config}" + (f"+{variant}" if variant else "")
    if os.path.exists(f"{out}/elab.json"):
        print(f"{os.path.basename(out)} already elaborated")
        return
    os.makedirs(ELAB, exist_ok=True)
    os.mkdir(out)           # fails if another elaboration of this CONFIG started: one writer per generated-src dir
    flops = set()
    if variant == "flops":
        # Same RTL as the plain elaboration (make is not run again); only the memory mapping differs. A memory becomes
        # flip-flops when that is smaller than the macro(s) the plain elaboration gave it.
        base = json.load(open(f"{ELAB}/{config}/elab.json"))
        flops = {m["name"] for m in base["mems"] if m["depth"] * m["width"] * FLOP_BIT_UM2 < m["macro_area_um2"]}
    elif variant:
        sys.exit(f"unknown variant {variant}")
    else:
        os.makedirs(f"{out}/make-objdir")
        open(f"{out}/make-objdir/hammer.d", "w").close()
        sh(f"make -C {VLSI} CONFIG={config} tech_name=sky130 OBJ_DIR={out}/make-objdir HAMMER_D_DEPS= {gen}/{ln}.top.f {gen}/{ln}.top.mems.conf")

    conf = f"{gen}/{ln}.top.mems.conf"
    mems = parse_mems(conf)
    conf_lines = {ln_.split()[1]: ln_ for ln_ in open(conf) if ln_.strip()}
    forced = set()
    for attempt in range(12):
        # Single-port memories go to real SRAM22 macros through MacroCompiler and Hammer's stock cache.
        # Everything else gets an estimated macro of its exact shape and mask, wired up 1:1 by wrapper() below:
        # MacroCompiler cannot do it (it needs power-of-two mask granularities and overflows on wide bit masks).
        spec = []
        for m in mems:
            single = len(m["conf_ports"]) == 1 and m["conf_ports"][0] in ("rw", "mrw")
            if m["name"] in flops:
                m["mapping"], m["macro"] = "flops", None
                continue
            if single and m["name"] not in forced:
                m["mapping"], m["macro"] = "sram22", None
                continue
            m["macro"], kinds = est_name(m)
            m["mapping"] = "estimated" if not single else "estimated (SRAM22 mapping failed)"
            if m["macro"] not in [x["name"] for x in spec]:
                spec.append({"name": m["macro"], "depth": m["depth"], "width": m["width"], "mask_gran": m["mask_gran"], "ports": kinds})
        with open(f"{out}/sp.mems.conf", "w") as f:
            f.writelines(conf_lines[m["name"]] for m in mems if m["mapping"] == "sram22")
        r = sh(f"cd {CY} && java -cp {CY}/.classpath_cache/tapeout.jar tapeout.macros.MacroCompiler -n {out}/sp.mems.conf "
               f"-v {out}/sp.mems.v -f {out}/sp.mems.fir -l {SRAM22_CACHE} -hir {out}/mems.hammer.json --mode strict", check=False)
        if r.returncode == 0:
            break
        bad = re.search(r"Target memory (\w+) could not be compiled", r.stdout)
        if not bad or bad.group(1) in forced:
            sys.exit("MacroCompiler failed")
        forced.add(bad.group(1))
        print(f"MacroCompiler could not map {bad.group(1)} to SRAM22; using an estimated macro for it", flush=True)
    else:
        sys.exit("MacroCompiler: too many unmappable memories")
    with open(f"{out}/macro-spec.json", "w") as f:
        json.dump(spec, f, indent=1)
    sh(f"python3 -I {HERE}/sram_model.py --outdir {out}/macros --spec {out}/macro-spec.json")
    with open(f"{out}/top.mems.v", "w") as f:
        f.write(open(f"{out}/sp.mems.v").read())
        f.write("\n// ---- estimated macros (pf-study/elab.py), one per memory, exact shape ----\n")
        for m in mems:
            if m["macro"]:
                f.write(wrapper(m, f"{out}/macros/{m['macro']}/{m['macro']}.v"))
        if flops:
            f.write("\n// ---- memories left as flip-flops (smaller than their macro) ----\n")
            for m in mems:
                if m["mapping"] == "flops":
                    f.write(flop_module(m))

    memv = open(f"{out}/top.mems.v").read()
    used = sorted(set(re.findall(r"^\s*((?:sram22|pfm)_\w+)\s+\w+\s*\(", memv, re.M)))
    libs = []
    for name in used:
        libs += lib_entries(name, f"{SRAM22}/{name}" if name.startswith("sram22_") else f"{out}/macros/{name}")
    with open(f"{out}/sram-libs.json", "w") as f:
        json.dump({"vlsi.technology.extra_libraries": libs, "vlsi.technology.extra_libraries_meta": "append"}, f, indent=1)

    # per-memory macro instance counts, from each <mem>_ext wrapper module in top.mems.v
    for m in mems:
        body = re.search(rf"^module {re.escape(m['name'])}\b(.*?)^endmodule", memv, re.M | re.S)
        pairs = re.findall(r"^\s*((?:sram22|pfm)_\w+)\s+(\w+)\s*\(", body.group(1), re.M) if body else []
        insts = [a for a, _ in pairs]
        m["macro_insts"] = pairs
        m["macros_per_instance"] = {n: insts.count(n) for n in sorted(set(insts))}
    rtl = sorted(set(x.strip() for x in open(f"{gen}/{ln}.top.f") if x.strip())) + [f"{out}/top.mems.v"]
    hier = {"slots": [], "blocks": [], "macro_insts": [], "mem_instances": {}, "mem_macros": {m["name"]: m.pop("macro_insts") for m in mems}}
    for m in mems:
        m["instances"] = 0
    find_slots(json.load(open(f"{gen}/top_module_hierarchy.json")), [], None, hier)
    for m in mems:
        m["instances"] = hier["mem_instances"].get(m["name"], 0)
    with open(f"{out}/mems.tsv", "w") as f:
        f.write("memory\tinstances\tdepth\twidth\tmask_gran\tports\tbits\tmapping\tmacros_per_instance\tmacro_area_um2\tflop_area_um2\n")
        areas = {}
        for name in used:
            lef = open(f"{SRAM22}/{name}/{name}.lef" if name.startswith("sram22_") else f"{out}/macros/{name}/{name}.lef").read()
            w, h = re.search(r"SIZE\s+([\d.]+)\s+BY\s+([\d.]+)", lef).groups()
            areas[name] = float(w) * float(h)
        for m in mems:
            f.write(f"{m['name']}\t{m['instances']}\t{m['depth']}\t{m['width']}\t{m['mask_gran'] or ''}\t{','.join(m['conf_ports'])}\t{m['depth'] * m['width']}\t"
                    f"{m['mapping']}\t{json.dumps(m['macros_per_instance'])}\t"
                    f"{sum(areas[n] * c for n, c in m['macros_per_instance'].items()):.0f}\t{m['depth'] * m['width'] * FLOP_BIT_UM2:.0f}\n")
            m["macro_area_um2"] = sum(areas[n] * c for n, c in m["macros_per_instance"].items())

    ports = re.search(r"^module ChipTop\((.*?)\);", open(f"{gen}/gen-collateral/ChipTop.sv").read(), re.M | re.S).group(1)
    all_clocks = re.findall(r"input\s+(\w*(?:clock|TCK)\w*)\s*[,/]", ports)
    elab = {"config": config, "variant": variant, "long_name": ln, "gen_dir": gen, "rtl_files": rtl, "sram_libs": f"{out}/sram-libs.json",
            "chiptop_clocks": [c for c in all_clocks if c == "clock_uncore"] or all_clocks[:1], "chiptop_clock_inputs": all_clocks,
            "slots": hier["slots"], "blocks": hier["blocks"], "macros_used": used, "mems": mems, "macro_insts": hier["macro_insts"],
            "study_log": [x.strip() for x in open(f"{gen}/{ln}.chisel.log") if "[barf.study]" in x]}
    tmp = f"{out}/elab.json.tmp"
    with open(tmp, "w") as f:
        json.dump(elab, f, indent=1)
    os.replace(tmp, f"{out}/elab.json")
    print(f"elaborated {config}: {len(rtl)} RTL files, {len(mems)} memories, {len(used)} macro types, slots {hier['slots']}")
    # rewritten copies of the modules Genus cannot elaborate as emitted (see hoist_index.py); used by runs with "rtl": "hoist"
    subprocess.run(["/usr/bin/python3", "-I", f"{os.path.dirname(os.path.abspath(__file__))}/fix_rtl.py", os.path.basename(out)], check=True)


if __name__ == "__main__":
    main()
