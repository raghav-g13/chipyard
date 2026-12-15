# Agent notes: prefetcher study

Work on branch `prefetcher-study-bloom` (BLOOM + prefetcher study). `bloom` is BLOOM on the clustered-coherency setup with no study code; `prefetcher-study` is the pre-BLOOM study (Rocket, BOOM v3/v4). Submodules point at the `raghav-g13` forks on the branch of the same name.

Full detail, results and open issues: `generators/bar-fetchers/STUDY.md`. Read it before changing a prefetcher.

## Environment

Run these in every new shell, before any `make`, `cmake` or `sbt` (`env.sh` needs `conda` on PATH, e.g. from `~/miniforge3`):

```
cd /scratch/raghavgupta/incremental-chipyard
source env.sh                     # activates .conda-env: RISC-V toolchain, verilator, sbt/java
export FIRTOOL_BIN=/scratch/raghavgupta/v80-chipyard/.conda-env/bin/firtool   # CIRCT not installed in this checkout
export JAVA_TOOL_OPTIONS="-Xmx8G -Xss512M -Djava.io.tmpdir=$PWD/.java_tmp"     # big stack for MacroCompiler
```

- Pass `FIRTOOL_BIN=$FIRTOOL_BIN` to `make` (or put firtool on PATH).
- Test binaries build with CMake into `tests/build` (`cmake -S tests -B tests/build` if it is missing).
- The `conda-reqs/` files carry local, uncommitted changes: leave them out of commits.

## Where things are

- Configs: `generators/chipyard/src/main/scala/config/PrefetcherStudyConfigs.scala`
- Chipyard fragments (port slots, MSHRs, clusters): `generators/chipyard/src/main/scala/config/fragments/StudyPrefetchFragments.scala`
- Prefetchers: `generators/bar-fetchers/src/main/scala/study/prefetchers/`; parameter catalog in `study/Catalog.scala`
- Slot fragments: `generators/bar-fetchers/src/main/scala/study/Configs.scala`
- BOOM L1D hook: `generators/boom/src/main/scala/v{3,4,5}/lsu/{dcache,mshrs}.scala` (`BoomStudyL1DPrefetcherKey`)

## Using a prefetcher

Stack slot fragments on a base config. Each takes one `*Params` from the catalog (`NextLineParams`, `IPCPParams`, `BertiParams`, `EDPParams`, `BingoParams`, `MLOPParams`, `BOPParams`, `AMPMParams`, `SPPParams`, `SPPPPFParams`, `PythiaParams`, `ANeLinParams`, `BingoPlusParams`):

```scala
class MyConfig extends Config(
  new barf.study.WithStudyLLCPrefetcher(barf.study.ANeLinParams(missLatencyThresh = 60)) ++  // cluster port -> LLC
  new barf.study.WithStudyL2Prefetcher(barf.study.PythiaParams()) ++                        // tile port -> next level
  new barf.study.WithStudyBoomL1DPrefetcher(barf.study.BertiParams()) ++                    // Rocket: WithStudyRocketL1DPrefetcher
  new chipyard.StudyBaseBloom3LConfig)
```

| Base | Core | Levels | Slots |
|---|---|---|---|
| `StudyBaseBloomConfig` | BLOOM (BOOM v5 MegaBoom + MiracleGro) | L1 → 1 MiB LLC | L1D; `WithStudyL2Prefetcher` = tile port into the LLC |
| `StudyBaseBloom3LConfig` | BLOOM | L1 → 256 KiB L2 → 1 MiB L3 | L1D, L2, LLC |
| `StudyBaseRocketConfig` | Rocket | 3 | L1D, L2, LLC |
| `StudyBaseLargeBoomV3Config` / `V4` | Large BOOM | 3 | L1D, L2, LLC |

`BloomReferenceConfig` is BLOOM with its own prefetchers, for comparison. Named single-slot and stack configs (e.g. `BertiL1DBloomConfig`, `DPC4StackBloom3LConfig`, `PythiaL2RocketConfig`) are listed in STUDY.md, "Using it".

## Gotchas

- The BOOM L1D hook requires the core's own L1D prefetching off. The BLOOM bases do this with `WithoutBoomV5L1DPrefetchers`; keep it if you build a new BLOOM base.
- Pick the L1D fragment that matches the core: `WithStudyRocketL1DPrefetcher` for Rocket, `WithStudyBoomL1DPrefetcher` for BOOM v3/v4/v5.
- `ANeLinParams.missLatencyThresh` must sit above the LLC hit latency seen at the cluster port (60 for the 3-level bases; not recalibrated for BLOOM). ANeLin makes no decision in short runs.
- L2/LLC designs that used a PC run on a PC proxy and print a `FLAG` line at elaboration (SPP-PPF, Pythia, ANeLin, Bingo+).
- Simulator printfs only appear with `+verbose`.
- Configs build and run independently: run them in parallel up to the machine's limits, splitting `make -j` between builds and starting elaborations a minute apart.

## Checking a change

```
cd sims/verilator      # after the Environment steps
make -j8 CONFIG=BertiL1DBloomConfig FIRTOOL_BIN=$FIRTOOL_BIN run-binary-fast BINARY=../../tests/build/pf-microbench.riscv LOADMEM=1
```

- `make CONFIG=... firrtl`: quick elaboration check.
- `tests/pf-microbench.c`: one-core smoke test, prints cycles per kernel (results in STUDY.md). Build with `cmake --build tests/build --target pf-microbench`.
- `tests/coherence-stress.c`: 4-hart coherence test for multi-core configs (`StudyCoherence*`).
- Unit level: `sbt "barf/Test/runMain barf.study.PFSanity"` runs every prefetcher on canonical traces in a behavioural cache model; per-design tests are `barf.study.<Name>Test`.
