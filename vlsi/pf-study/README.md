# Prefetcher fast-synthesis study (sky130, 3-level BLOOM, 40 ns)

Measures how well fast synthesis techniques predict a prefetcher's area and critical path, against full
in-context synthesis. Code is here; outputs are in `/nscratch/raghavgupta/sky130-flow/pf-study/`.

| Path under `sky130-flow/pf-study/` | Contents |
|---|---|
| `runs/<run_id>/` | One directory per run: `run.json`, Hammer config, logs, `syn-rundir/` or `par-rundir/` |
| `elab/<CONFIG>/` | One elaboration per config: `elab.json`, `mems.tsv`, estimated macros, SRAM library list |
| `queue/` | Specs waiting (`*.json`), started (`dispatched/`), or stopped by a failed dependency (`blocked/`) |
| `runs-db/` | `runs.sqlite` and a CSV per table, rebuilt by `collect.py` |
| `logs/` | Launch logs and the scheduler log |

## Running

```bash
P=/nscratch/raghavgupta/sky130-flow/chipyard/vlsi/pf-study
python3 -I $P/specs.py wave1 > /tmp/w1.json && python3 -I $P/pf.py add /tmp/w1.json   # queue runs
tmux new -s pfsched "SSH_AUTH_SOCK=$SSH_AUTH_SOCK python3 -I $P/pf.py sched 2>&1 | tee -a /nscratch/raghavgupta/sky130-flow/pf-study/logs/sched.log"
python3 -I $P/pf.py status                                                            # what is running
python3 -I $P/collect.py -q "select * from run_summary"                               # database query
```

Run one scheduler only, on a15. It starts jobs over SSH on a15 (8 slots), firesim1 (7) and amd3 (10), honours
`after`, marks runs whose process died as failed, and rebuilds the database every five minutes.

## Rules that keep parallel runs apart

- **A run id is used once.** `pf.py run` creates `runs/<run_id>/` and refuses if it exists. To redo a run, give it
  a new id.
- **Never use `make syn` or `make par` for study runs.** They write `chipyard/vlsi/output.json` and
  `hammer-vlsi-*.log` in the shared directory. `pf.py` calls Hammer with its own `--obj_dir`, `-o` and `--log`.
- **One elaboration per config**, through an `elab` run. `elab.py` gives make a private `OBJ_DIR` with an empty
  `hammer.d` so make never starts Hammer.
- **Do not edit Scala while anything is queued or elaborating.** The next `make` rebuilds the shared jar; several
  at once corrupt it. Change Scala, build once, then queue.
- `make clean` in `chipyard/vlsi` deletes the jar and all generated RTL.

## Spec fields (`pf.py add`)

| Field | Meaning |
|---|---|
| `run_id`, `kind` | Unique id; `elab`, `syn`, `par` or `cmd` (a list of shell steps) |
| `config`, `top` | Chipyard config; top module, or `slot:L1D` / `slot:L2` / `slot:LLC` for the prefetcher in that slot |
| `technique`, `prefetcher`, `family`, `slot` | Labels for the database |
| `after`, `hosts`, `priority` | Run ids that must complete first; hosts in order of preference; lower runs first |
| `clock`, `clock_ports` | Overrides of 40 ns / 2 ns setup / 0.2 ns hold uncertainty; clock port names |
| `sdc_files`, `sdc_source` | Extra SDC files, and a note on where they came from |
| `boundary_opto` | `slots:false` or a list of `{module, value}`: Genus boundary optimization per module |
| `extract` | `slots` or a list of `{inst, tag}` (instance path below the top): boundary extraction after synthesis (below) |
| `settings`, `confs` | Extra Hammer keys; extra Hammer config files |
| `rtl` | `hoist`: use the rewritten copies of LSU and TLToAXI4 (below). Required for any run that contains the core |
| `syn_from`, `placement` | For `par`: the synthesis run to continue; placement constraints |
| `boundary_from` | `{run, slot}`: constrain a block run with the SDC extracted for that slot of a full-chip run |
| `inc` | `{parent, child, slot, opt}`: incremental swap (below) instead of a synthesis from RTL |
| `hier` | `{step, blocks, sdc, syn_from, children, util}`: one step of the bottom-up ILM flow (below) |
| `floorplan`, `mem_gb` | Automatic floorplan `{std_area_mm2 or from_run, util}`; memory the scheduler must find free before launch |

## Boundary extraction

After a synthesis with `extract`, a second short Genus session loads the saved database and runs
`tcl/pf_extract.tcl`, writing `syn-rundir/pfstudy/<slot>.0.*`: instance area, what boundary optimization changed,
slack through every pin, worst paths in, out and inside, and the instance's in-context constraints as SDC
(`create_derived_design -sdc_only`). It can be re-run by hand: `source enter; $GENUS_BIN -files pfstudy_extract.tcl`.

## Bottom-up ILM flow (`hier`)

Hammer's hierarchical flow, one study run per step, each in its own run directory (no shared `obj_dir`):

| Step | Kind | What runs | Output used by the next step |
|---|---|---|---|
| `block-syn` | `syn` | `syn-<Module>` with a generated `hier-conf.json` (ChipTop over `blocks`) | `syn-<Module>/syn-output-full.json` |
| `block-par` | `par` | `syn-to-par`, then `par-<Module>` on an automatic floorplan sized from the block synthesis | `par-<Module>/par-output-full.json` (ILM) |
| `top-syn` | `syn` | `hier-par-to-syn`, then `syn-ChipTop` reading every block's ILM; then boundary extraction | reports, `pfstudy/` |

Blocks are constrained like out-of-context runs: `sdc: naive` (50% IO budget) or `sdc: {run: <full-chip run>}` (the
slot's extracted boundary SDC). Hammer's `hier-par-to-syn` keeps only the last block's ILM when given several block
results, so `top-syn` passes the others through `sibling-ilms.json`. Run A (`specs.py ilmA`) uses the three
prefetchers of the DPC4 stack as blocks.

## Incremental swap (`inc`)

`tcl/pf_inc.tcl` loads the parent's final database (`pre_run_genus` of a full-chip run), reads the child's mapped
netlist (every module renamed `pfinc_<name>` so names cannot collide), re-links the prefetcher instance to it with
`change_link`, and then, by `opt`: `none` reports only (the block netlist timed in context), `local` runs `syn_opt`
with every module outside the prefetcher preserved, `all` runs `syn_opt` on the whole chip. It writes the same
reports and boundary extraction as a synthesis run, so the database treats it as one. A child pin that the parent's
prefetcher does not have would float, so the run refuses; the stub base (`base-S-h2`) has every PFIO pin in every
slot and accepts any child. `syn_opt` on an unchanged netlist already moves area by about 2%: compare against the
`inc-*-control-all` runs, not against the parent.

Memory-macro models are generated per config, so a parent database usually lacks the child's macros. `pf.py` passes
the missing `.lib` files and the script adds them with `update_library_set` (about 6 minutes on a full-chip
database). Their LEFs cannot be added to a restored session, so Genus counts those macros as zero area (PHYS-141);
`collect.py` adds their library area back and records the amount as `macro_area_added_um2`. Genus reports a failed
`read_netlist` or `change_link` as a message, not a Tcl error, so the script checks each step by its effect and
exits with code 2 on failure. The summary report of an incremental run has three columns (the parent's `final`,
`*linked` after the swap, and its own `final1`): the database stores the last as the run's numbers and the
`*linked` column as `<metric>_linked`.

## RTL rewrite for Genus elaboration (`rtl: hoist`)

firtool writes a table read `VEC[idx]` out at every use, and Genus builds one mux per copy during `elaborate`. The
BOOM v5 load-store unit reads its 1024-entry store-set table through two index signals 2,049 times each, so
Genus built 4,098 separate 1024:1 muxes: 37 GB and no result after 3 hours, for every full-chip run. `hoist_index.py`
declares one wire per repeated read and substitutes it (a renaming of an expression, nothing else); with it the
load-store unit elaborates in under 7 minutes at 6 GB. `fix_rtl.py`, run at the end of `elab.py`, writes the rewritten
copies to `elab/<CONFIG>/rtlfix/` and never touches the generated files. Only reads whose cost (uses x table entries)
is at least 50,000 are rewritten: LSU (6 reads) and TLToAXI4 (1 read). Prefetcher modules are never changed, so block
runs and full-chip runs see the same prefetcher RTL.

Every rewritten file is checked exactly (`hoist_index.verify`, recorded as `verified` in `rtlfix.json`): the new
names do not occur in the original, each table and index is declared once in its module, and undoing the
substitution gives the original file back byte for byte. A random-input simulation comparing every register and
output also showed no difference, but it is not evidence: it did not detect a deliberately wrong rewrite of the
store-set read either, because random inputs do not exercise that logic.

To find which module is slow in a future case: `set_db hdl_track_module_elab_memory_and_runtime true` before
`elaborate` prints time and memory per module.

## Memories

All 22 SRAM22 macros are single-port. `elab.py` maps single-port memories to them through MacroCompiler and
gives every other memory an **estimated** macro from `sram_model.py` (Liberty, LEF and a Verilog model fitted to
the 22 real macros). Estimated macros are named `pfm_<depth>x<width>_<ports>`; `mems.tsv` lists every memory and
how it was mapped. They are for comparison only and cannot be manufactured.

## Database

`runs`, `targets`, `metrics` (one row per run, metric and scope: `design`, or a slot for the prefetcher instance),
`artifacts`, and the views `run_summary` (one line per run) and `pf_compare` (prefetcher area and slack by
technique). `collect.py` is the only writer and rebuilds everything from the run directories.
