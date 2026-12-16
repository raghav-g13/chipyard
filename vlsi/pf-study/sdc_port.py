#!/usr/bin/env python3
"""sdc_port.py SRC.sdc TARGET.sv [-o OUT.sdc]: retarget a boundary SDC onto another module's ports.

SRC.sdc is what tcl/pf_extract.tcl wrote for a prefetcher instance in a full-chip run (create_derived_design).
TARGET.sv is the prefetcher module to synthesize out of context. firtool removes ports a design does not use, so
two prefetchers in the same slot have different port lists; this script
  * drops constraints on ports TARGET does not have (and bits outside its ranges),
  * drops the clock definition, its uncertainty, current_design and set_dont_use: Hammer writes those,
  * gives ports TARGET has but SRC does not constrain the worst (largest) delay SRC gives any port of that
    direction, so they are timed conservatively and not left unconstrained,
  * reports what it did as comments at the top of the output and as JSON on stderr.
The clock keeps SRC's name: tell Hammer {name: <that name>, path: clock}.
"""
import argparse
import json
import re
import sys


def ports_of(sv, module=None):
    txt = open(sv).read()
    m = re.search(r"^module\s+(\w+)\s*\((.*?)\);", txt, re.M | re.S)
    out = {}
    for d, rng, name in re.findall(r"\b(input|output)\s+(?:wire\s+|logic\s+)?(?:\[(\d+):0\]\s*)?(\w+)", m.group(2)):
        out[name] = (d, int(rng) + 1 if rng else 1)
    return m.group(1), out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src")
    ap.add_argument("target")
    ap.add_argument("-o", "--out")
    a = ap.parse_args()
    mod, ports = ports_of(a.target)
    kept, dropped, seen, clock = [], 0, {}, None
    worst = {"input": 0.0, "output": 0.0}
    for ln in open(a.src):
        s = ln.strip()
        cmd = s.split(" ", 1)[0] if s else ""
        if cmd == "create_clock":
            clock = re.search(r'-name\s+"?([\w\[\]./]+)', s).group(1)
            continue
        if cmd in ("current_design", "set_clock_uncertainty", "set_dont_use", "set_clock_groups", "group_path"):
            continue
        refs = re.findall(r"\[get_ports \{?([\w$]+)(?:\[(\d+)\])?\}?\]", s)
        if refs:
            ok = all(n in ports and (b == "" or int(b) < ports[n][1]) for n, b in refs)
            if not ok:
                dropped += 1
                continue
            for n, b in refs:
                if cmd in ("set_input_delay", "set_output_delay"):
                    seen.setdefault(n, set()).add(b)
            m = re.search(r"-max\s+(-?[\d.]+)", s)
            if m and cmd == "set_input_delay" and not any(ports[n][0] == "input" and n == "clock" for n, _ in refs):
                worst["input"] = max(worst["input"], float(m.group(1)))
            if m and cmd == "set_output_delay":
                worst["output"] = max(worst["output"], float(m.group(1)))
        kept.append(ln)
    if clock is None:
        sys.exit(f"{a.src}: no create_clock")
    extra, missing = [], []
    for n, (d, w) in sorted(ports.items()):
        if n in ("clock",) or n in seen:
            continue
        missing.append(n)
        opt = "set_input_delay" if d == "input" else "set_output_delay"
        tgt = f"[get_ports {{{n}[*]}}]" if w > 1 else f"[get_ports {n}]"
        extra.append(f"{opt} -clock [get_clocks {clock}] -add_delay -max {worst[d]} {tgt}\n")
    rep = {"target_module": mod, "clock": clock, "kept": len(kept), "dropped_no_such_port": dropped, "ports_filled_with_worst_case": missing,
           "worst_input_delay": worst["input"], "worst_output_delay": worst["output"]}
    head = [f"# Boundary constraints for {mod}, retargeted by sdc_port.py from\n#   {a.src}\n",
            f"# kept {len(kept)} lines, dropped {dropped} on ports {mod} does not have\n",
            f"# {len(missing)} ports not constrained by the source get its worst delay (in {worst['input']}, out {worst['output']}): {' '.join(missing)}\n"]
    with (open(a.out, "w") if a.out else sys.stdout) as f:
        f.writelines(head + kept + extra)
    print(json.dumps(rep), file=sys.stderr)


if __name__ == "__main__":
    main()
