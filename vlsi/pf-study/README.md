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
sqlite3 -header -column /nscratch/raghavgupta/sky130-flow/pf-study/runs-db/runs.sqlite "select * from run_summary"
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
| `syn_from`, `placement` | For `par`: the synthesis run to continue; placement constraints |

## Boundary extraction

After a synthesis with `extract`, a second short Genus session loads the saved database and runs
`tcl/pf_extract.tcl`, writing `syn-rundir/pfstudy/<slot>.0.*`: instance area, what boundary optimization changed,
slack through every pin, worst paths in, out and inside, and the instance's in-context constraints as SDC
(`create_derived_design -sdc_only`). It can be re-run by hand: `source enter; $GENUS_BIN -files pfstudy_extract.tcl`.

## Memories

All 22 SRAM22 macros are single-port. `elab.py` maps single-port memories to them through MacroCompiler and
gives every other memory an **estimated** macro from `sram_model.py` (Liberty, LEF and a Verilog model fitted to
the 22 real macros). Estimated macros are named `pfm_<depth>x<width>_<ports>`; `mems.tsv` lists every memory and
how it was mapped. They are for comparison only and cannot be manufactured.

## Database

`runs`, `targets`, `metrics` (one row per run, metric and scope: `design`, or a slot for the prefetcher instance),
`artifacts`, and the views `run_summary` (one line per run) and `pf_compare` (prefetcher area and slack by
technique). `collect.py` is the only writer and rebuilds everything from the run directories.
