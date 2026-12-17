#!/usr/bin/env python3
"""specs.py WAVE: print the run specs of one wave of the study as a JSON list (pipe into a file, then `pf.py add`).

  elab    one elaboration per config
  wave1   base runs, ground truth, naive out-of-context
  wave2   out-of-context with boundary constraints extracted from base-B-h and base-S-h2
  inc     incremental pilot: swap a separately synthesized prefetcher into a finished full-chip database
  blockpar  place-and-route of the naive out-of-context netlists
  ilmA    Hammer bottom-up flow, run A: the three prefetchers of the DPC4 stack as blocks (syn, PAR, ILM), then ChipTop
Full-chip runs carry the suffix -h: they use the rewritten LSU and TLToAXI4 ("rtl": "hoist", see README).
Fields are documented in README.md. Module names are resolved at run time from each config's elab.json
("slot:L1D", extract "slots", boundary_opto "slots:false"), so everything can be queued up front.
"""
import json
import sys

HERE = "/nscratch/raghavgupta/sky130-flow/chipyard/vlsi/pf-study"
BIG, SMALL = ["amd3", "firesim1", "a15"], ["a15", "firesim1", "amd3"]
# name -> (slot, family, config)
PICKS = {
    "IPCP": ("L1D", "IPCP", "IPCPL1DBloom3LConfig"), "Berti": ("L1D", "Berti", "BertiL1DBloom3LConfig"),
    "Bingo": ("L1D", "Bingo", "BingoL1DBloom3LConfig"), "MLOP": ("L1D", "MLOP", "MLOPL1DBloom3LConfig"),
    "EDP": ("L1D", "EDP", "EDPL1DBloom3LConfig"), "BOP": ("L2", "BOP", "BOPL2Bloom3LConfig"),
    "AMPM": ("L2", "AMPM", "AMPML2Bloom3LConfig"), "SPP": ("L2", "SPP", "SPPL2Bloom3LConfig"),
    "Pythia": ("L2", "Pythia", "PythiaL2Bloom3LConfig"),
}
EXTRA = {"GBerti": ("L1D", "Berti", "GBertiL1DBloom3LConfig"), "BertiGO": ("L1D", "Berti", "BertiGOL1DBloom3LConfig")}
BASES = {"DPC4StackBloom3LConfig": "Berti+Pythia+ANeLin", "StubAllBloom3LConfig": "Stub"}
GROUND_TRUTH = ["Berti", "Bingo", "Pythia", "GBerti", "BertiGO"]
ALL = dict(PICKS, **EXTRA)


def elab():
    cfgs = list(BASES) + [c for _, _, c in ALL.values()]
    return [{"run_id": f"elab-{c}", "kind": "elab", "config": c, "top": "ChipTop", "technique": "elab", "hosts": ["a15"], "priority": 1} for c in cfgs]


def chip(run_id, config, technique, prefetcher, slot="all", family=None, **kw):
    return dict({"run_id": run_id, "kind": "syn", "technique": technique, "config": config, "top": "ChipTop", "prefetcher": prefetcher,
                 "family": family, "slot": slot, "extract": "slots", "after": [f"elab-{config}"], "hosts": BIG, "priority": 2,
                 "rtl": "hoist", "mem_gb": 120}, **kw)


def wave1():
    d = "DPC4StackBloom3LConfig"
    out = [
        chip("base-A-h", d, "topdown", BASES[d], notes="Base, full boundary optimization everywhere."),
        chip("base-B-h", d, "topdown-pfboundary", BASES[d], boundary_opto="slots:false",
             notes="Base with boundary_opto=false on the three prefetcher modules only; source of boundary SDCs."),
        chip("base-S-h2", "StubAllBloom3LConfig", "topdown-stub", "Stub", boundary_opto="slots:false",
             notes="Stub prefetcher (a flop on every pin) in all slots; environment-only boundary SDCs."),
    ]
    for n in GROUND_TRUTH:
        slot, fam, cfg = ALL[n]
        out.append(chip(f"gt-{n}-h", cfg, "topdown", n, slot=slot, family=fam, priority=3, notes="Ground truth: full chip, in context."))
    for n, (slot, fam, cfg) in ALL.items():
        out.append({"run_id": f"ooc-naive-{n}", "kind": "syn", "technique": "ooc-naive", "config": cfg, "top": f"slot:{slot}", "prefetcher": n,
                    "family": fam, "slot": slot, "clock_ports": ["clock"], "sdc_files": [f"{HERE}/sdc/ooc_io50.sdc"], "sdc_source": "naive: 50% IO budget",
                    "after": [f"elab-{cfg}"], "hosts": SMALL, "priority": 1, "notes": "Prefetcher module alone, 50% input/output delay."})
    return out


def flops():
    """Sensitivity check: the naive out-of-context runs again with memories as flip-flops wherever that is smaller."""
    out = []
    for n, (slot, fam, cfg) in ALL.items():
        out.append({"run_id": f"elabflops-{cfg}", "kind": "elab", "config": cfg, "variant": "flops", "top": "ChipTop", "technique": "elab-flops",
                    "after": [f"elab-{cfg}"], "hosts": ["a15"], "priority": 1})
        out.append({"run_id": f"ooc-naive-flops-{n}", "kind": "syn", "technique": "ooc-naive-flops", "config": cfg, "elab": f"{cfg}+flops",
                    "top": f"slot:{slot}", "prefetcher": n, "family": fam, "slot": slot, "clock_ports": ["clock"],
                    "sdc_files": [f"{HERE}/sdc/ooc_io50.sdc"], "sdc_source": "naive: 50% IO budget", "after": [f"elabflops-{cfg}"], "hosts": SMALL,
                    "priority": 1, "notes": "As ooc-naive, but memories smaller as flip-flops than as macros are flip-flops."})
    return out


def small():
    """Reduced-cache design for the physical runs: logical synthesis, then place-and-route on an automatic floorplan."""
    c = "DPC4StackBloom3LSmallCacheConfig"
    return [
        chip("small-syn-h", c, "topdown", BASES["DPC4StackBloom3LConfig"], hosts=SMALL, priority=1,
             notes="Reduced-cache base (128 KiB L2, 512 KiB L3) for physical runs."),
        {"run_id": "small-par-h", "kind": "par", "technique": "par", "config": c, "top": "ChipTop", "prefetcher": BASES["DPC4StackBloom3LConfig"],
         "slot": "all", "syn_from": "small-syn-h", "floorplan": {"util": 0.45}, "settings": {"par.inputs.gds_merge": False}, "after": ["small-syn-h"],
         "mem_gb": 100, "hosts": ["firesim1", "a15", "amd3"], "priority": 1,
         "notes": "Automatic floorplan (floorplan.py), best effort. No GDS merge: estimated macros have no layout."},
    ]


def wave2():
    """Each pick alone, constrained by what its slot sees in a full-chip base run (create_derived_design -sdc_only)."""
    out = []
    for src, tag, what in (("base-B-h", "B", "the real DPC4 stack"), ("base-S-h2", "S", "the stub prefetchers")):
        for n, (slot, fam, cfg) in ALL.items():
            out.append({"run_id": f"ooc-{tag}-{n}", "kind": "syn", "technique": f"ooc-{tag}", "config": cfg, "top": f"slot:{slot}", "prefetcher": n,
                        "family": fam, "slot": slot, "boundary_from": {"run": src, "slot": slot}, "after": [src, f"elab-{cfg}"], "hosts": SMALL,
                        "priority": 1, "notes": f"Prefetcher module alone, boundary constraints of the {slot} slot of {src} ({what})."})
    return out


def inc():
    """Incremental pilot on the L1D slot. Two parents: the Berti ground truth (children with Berti's exact pin list) and
    the stub base (its stub has every PFIO pin, so any child fits). The child netlist comes from the naive
    out-of-context run. opt: none = swap and time only, local = re-optimize the prefetcher only, all = whole chip.
    The control runs re-optimize the parent with no swap, to show how much syn_opt alone moves the numbers."""
    out = []
    for parent, tag, kids in (("gt-Berti-h", "gtBerti", ["GBerti", "BertiGO"]), ("base-S-h2", "S", ["Berti", "GBerti", "BertiGO", "Bingo"])):
        out.append({"run_id": f"inc-{tag}-control-all", "kind": "syn", "technique": "inc-control-all", "config": None, "top": "ChipTop",
                    "prefetcher": None, "family": None, "slot": "L1D", "inc": {"parent": parent, "child": None, "slot": "L1D", "opt": "all"},
                    "after": [parent], "hosts": BIG, "mem_gb": 100, "priority": 2, "notes": f"Control: {parent} re-optimized with no swap."})
        for n in kids:
            slot, fam, cfg = ALL[n]
            for opt in ("none", "local", "all"):
                out.append({"run_id": f"inc-{tag}-{n}-{opt}", "kind": "syn", "technique": f"inc-{tag}-{opt}", "config": cfg, "top": "ChipTop",
                            "prefetcher": n, "family": fam, "slot": slot, "inc": {"parent": parent, "child": f"ooc-naive-{n}", "slot": slot, "opt": opt},
                            "after": [parent, f"ooc-naive-{n}"], "hosts": BIG, "mem_gb": 100, "priority": 2,
                            "notes": f"{n} netlist from ooc-naive-{n} swapped into {parent}; optimization after the swap: {opt}."})
    return out


def ilm(tag="ilmA", sdc="naive"):
    """Bottom-up ILM flow on the DPC4 stack. sdc: "naive" (50% IO budget) or {"run": <full-chip run>} for extracted
    boundary constraints. Run ids: <tag>-syn-<Module>, <tag>-par-<Module>, <tag>-top."""
    cfg = "DPC4StackBloom3LConfig"
    blocks = {"BertiPrefetcher": ("Berti", "L1D"), "PythiaPrefetcher": ("Pythia", "L2"), "ANeLinPrefetcher": ("ANeLin", "LLC")}
    what = "naive 50% IO budget" if sdc == "naive" else f"boundary constraints from {sdc['run']}"
    deps = [f"elab-{cfg}"] + ([] if sdc == "naive" else [sdc["run"]])
    out, pars = [], []
    for m, (n, slot) in blocks.items():
        base = {"config": cfg, "top": m, "prefetcher": n, "family": n, "slot": slot, "rtl": "hoist", "hosts": SMALL, "priority": 1}
        out.append(dict(base, run_id=f"{tag}-syn-{m}", kind="syn", technique=f"{tag}-block-syn", after=deps,
                        hier={"step": "block-syn", "blocks": list(blocks), "sdc": sdc}, notes=f"ILM block synthesis, {what}."))
        out.append(dict(base, run_id=f"{tag}-par-{m}", kind="par", technique=f"{tag}-block-par", after=[f"{tag}-syn-{m}"],
                        hier={"step": "block-par", "blocks": list(blocks), "syn_from": f"{tag}-syn-{m}", "util": 0.45},
                        notes="ILM block place-and-route on an automatic floorplan; writes the ILM."))
        pars.append(f"{tag}-par-{m}")
    out.append({"run_id": f"{tag}-top", "kind": "syn", "technique": f"{tag}-top", "config": cfg, "top": "ChipTop", "prefetcher": BASES[cfg],
                "family": None, "slot": "all", "rtl": "hoist", "hier": {"step": "top-syn", "blocks": list(blocks), "children": pars},
                "after": pars, "hosts": BIG, "mem_gb": 120, "priority": 2, "notes": f"ChipTop synthesis over the three prefetcher ILMs ({what})."})
    return out


def blockpar():
    """Place-and-route of each naive out-of-context netlist on an automatic floorplan (45% standard-cell utilisation).
    IPCP and SPP already ran as smoke-par-<n>; BertiGO is left out (its netlist misses 40 ns by 157 ns)."""
    return [{"run_id": f"par-naive-{n}", "kind": "par", "technique": "par-block-flat", "config": cfg, "top": f"slot:{slot}",
             "prefetcher": n, "family": fam, "slot": slot, "syn_from": f"ooc-naive-{n}", "after": [f"ooc-naive-{n}"],
             "floorplan": {"util": 0.45}, "settings": {"par.inputs.gds_merge": False}, "hosts": SMALL, "priority": 3,
             "notes": "Place-and-route of the naive out-of-context netlist on an automatic floorplan."}
            for n, (slot, fam, cfg) in ALL.items() if n not in ("IPCP", "SPP", "BertiGO")]


def wave3():
    """Coverage for every pick once the pilot results were in: ground truth for the picks that had none, and the
    incremental technique that matched ground truth in the pilot (swap into the stub base, re-optimize the whole chip)
    for the picks it had not been run on. Full-chip synthesis stays off firesim1, where syn_generic takes about twice as long."""
    out = []
    for n, (slot, fam, cfg) in PICKS.items():
        if n not in GROUND_TRUTH:
            out.append(chip(f"gt-{n}-h", cfg, "topdown", n, slot=slot, family=fam, priority=3, hosts=["amd3", "a15"],
                            notes="Ground truth: full chip, in context."))
        if n not in ("Berti", "Bingo"):
            out.append({"run_id": f"inc-S-{n}-all", "kind": "syn", "technique": "inc-S-all", "config": cfg, "top": "ChipTop",
                        "prefetcher": n, "family": fam, "slot": slot, "inc": {"parent": "base-S-h2", "child": f"ooc-naive-{n}", "slot": slot, "opt": "all"},
                        "after": ["base-S-h2", f"ooc-naive-{n}"], "hosts": ["amd3", "a15"], "mem_gb": 100, "priority": 2,
                        "notes": f"{n} netlist from ooc-naive-{n} swapped into base-S-h2; optimization after the swap: all."})
    return out


def tight():
    """Naive out-of-context synthesis at 20 ns and 10 ns. At 40 ns Genus stops once timing is met, so most prefetchers
    report zero slack and their critical paths cannot be ranked; an over-constrained run shows what each can reach.
    BertiGO is left out (it already misses 40 ns by 157 ns)."""
    return [{"run_id": f"ooc-naive-{n}-p{per}", "kind": "syn", "technique": f"ooc-naive-p{per}", "config": cfg, "top": f"slot:{slot}", "prefetcher": n,
             "family": fam, "slot": slot, "clock_ports": ["clock"], "clock": {"period_ns": float(per)},
             "sdc_files": [f"{HERE}/sdc/ooc_io50_p{per}.sdc"], "sdc_source": f"naive: 50% IO budget of a {per} ns clock",
             "after": [f"elab-{cfg}"], "hosts": ["amd3", "firesim1", "a15"], "priority": pri,
             "notes": f"Prefetcher module alone at a {per} ns clock, 50% input/output delay."}
            for per, pri in ((20, 2), (10, 3)) for n, (slot, fam, cfg) in ALL.items() if n != "BertiGO"]


if __name__ == "__main__":
    json.dump({"elab": elab, "wave1": wave1, "wave2": wave2, "inc": inc, "ilmA": ilm, "flops": flops, "small": small, "blockpar": blockpar, "wave3": wave3, "tight": tight}[sys.argv[1]](), sys.stdout, indent=1)
