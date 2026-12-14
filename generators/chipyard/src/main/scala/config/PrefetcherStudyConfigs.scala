package chipyard

import org.chipsalliance.cde.config.{Config}
import freechips.rocketchip.subsystem._
import barf.study._

// =====================================================================================
// Prefetcher study configs (see generators/bar-fetchers/STUDY.md).
//
// Hierarchy for every study config: core + L1D -> private cluster L2 (InclusiveCache,
// 256 KiB) -> shared system LLC (InclusiveCache, level 3). Three prefetcher slots:
//   L1D : in the core's D$ (Rocket: HellaCache wrapper, virtual addresses + PC;
//         BOOM: inside the D$, physical addresses + PC)
//   L2  : tile master port, trains on L1D misses, Hints into the cluster L2 (no PC)
//   LLC : cluster master port, trains on L2 misses, Hints into the LLC (no PC)
// Pick prefetchers with barf.study.WithStudyRocketL1DPrefetcher / WithStudyBoomL1DPrefetcher /
// WithStudyL2Prefetcher / WithStudyLLCPrefetcher on top of a base below.
// =====================================================================================

/** Shared, core-independent part: cluster 0 with a private L2, the system cache as L3. */
class StudyHierarchy extends Config(
  new freechips.rocketchip.subsystem.WithInclusiveCacheLevel(3) ++
  new freechips.rocketchip.subsystem.WithClusterInclusiveCache(0, capacityKB=256) ++
  new freechips.rocketchip.subsystem.WithCluster(0) ++
  new freechips.rocketchip.subsystem.WithClusterBanks(0) ++
  new chipyard.config.AbstractConfig)

/** Single Rocket core (non-blocking L1D) with all three prefetcher slots present but empty. */
class StudyBaseRocketConfig extends Config(
  new chipyard.config.WithStudyClusterPortPrefetchers ++
  new chipyard.config.WithStudyTilePortPrefetchers ++
  new chipyard.config.WithStudyNonblockingL1D(nMSHRs=8) ++
  new freechips.rocketchip.rocket.WithNHugeCores(1, location=InCluster(0)) ++
  new StudyHierarchy)

/** Single BOOM v3 core (Large) in the same hierarchy. */
class StudyBaseLargeBoomV3Config extends Config(
  new chipyard.config.WithStudyClusterPortPrefetchers ++
  new chipyard.config.WithStudyTilePortPrefetchers ++
  new chipyard.config.WithStudyNonblockingL1D(nMSHRs=8) ++
  new chipyard.config.WithTilesInCluster(0) ++
  new boom.v3.common.WithNLargeBooms(1) ++
  new StudyHierarchy)

/** Single BOOM v4 core (Large) in the same hierarchy. */
class StudyBaseLargeBoomV4Config extends Config(
  new chipyard.config.WithStudyClusterPortPrefetchers ++
  new chipyard.config.WithStudyTilePortPrefetchers ++
  new chipyard.config.WithStudyNonblockingL1D(nMSHRs=8) ++
  new chipyard.config.WithTilesInCluster(0) ++
  new boom.v4.common.WithNLargeBooms(1) ++
  new StudyHierarchy)

// ------------------------------------------------------------------ smoke test (all slots)
class StudyNextLineAllRocketConfig extends Config(
  new WithStudyLLCPrefetcher(NextLineParams()) ++
  new WithStudyL2Prefetcher(NextLineParams()) ++
  new WithStudyRocketL1DPrefetcher(NextLineParams()) ++
  new StudyBaseRocketConfig)

class StudyNextLineAllLargeBoomV3Config extends Config(
  new WithStudyLLCPrefetcher(NextLineParams()) ++
  new WithStudyL2Prefetcher(NextLineParams()) ++
  new WithStudyBoomL1DPrefetcher(NextLineParams()) ++
  new StudyBaseLargeBoomV3Config)

// ------------------------------------------------------------------ single-slot baselines (Rocket)
// One prefetcher in one slot, other slots empty. L1D = in the core's D$; L2 = tile port into the
// private L2; LLC = cluster port into the shared L3.
class IPCPL1DRocketConfig   extends Config(new WithStudyRocketL1DPrefetcher(IPCPParams())  ++ new StudyBaseRocketConfig)
class BertiL1DRocketConfig  extends Config(new WithStudyRocketL1DPrefetcher(BertiParams()) ++ new StudyBaseRocketConfig)
class BingoL1DRocketConfig  extends Config(new WithStudyRocketL1DPrefetcher(BingoParams()) ++ new StudyBaseRocketConfig)
class MLOPL1DRocketConfig   extends Config(new WithStudyRocketL1DPrefetcher(MLOPParams())  ++ new StudyBaseRocketConfig)
class EDPL1DRocketConfig    extends Config(new WithStudyRocketL1DPrefetcher(EDPParams())   ++ new StudyBaseRocketConfig)

class BOPL2RocketConfig     extends Config(new WithStudyL2Prefetcher(BOPParams())    ++ new StudyBaseRocketConfig)
class AMPML2RocketConfig    extends Config(new WithStudyL2Prefetcher(AMPMParams())   ++ new StudyBaseRocketConfig)
class SPPL2RocketConfig     extends Config(new WithStudyL2Prefetcher(SPPParams(SPPConfig.spp.copy(issueLowTier = true))) ++ new StudyBaseRocketConfig)
class SPPPPFL2RocketConfig  extends Config(new WithStudyL2Prefetcher(SPPPPFParams()) ++ new StudyBaseRocketConfig)   // FLAG: PC proxy
class PythiaL2RocketConfig  extends Config(new WithStudyL2Prefetcher(PythiaParams()) ++ new StudyBaseRocketConfig)   // FLAG: PC-free features

// ANeLin's miss-latency filter must sit above the L3 hit latency seen at the cluster port.
class ANeLinLLCRocketConfig extends Config(new WithStudyLLCPrefetcher(ANeLinParams(missLatencyThresh = 60)) ++ new StudyBaseRocketConfig) // FLAG
class BingoPlusLLCRocketConfig extends Config(new WithStudyLLCPrefetcher(BingoPlusParams()) ++ new StudyBaseRocketConfig)               // FLAG

/** DPC-4-style stack: Berti at L1D, Pythia at L2, ANeLin at LLC (BertiGO's components, ported separately). */
class DPC4StackRocketConfig extends Config(
  new WithStudyLLCPrefetcher(ANeLinParams(missLatencyThresh = 60)) ++
  new WithStudyL2Prefetcher(PythiaParams()) ++
  new WithStudyRocketL1DPrefetcher(BertiParams()) ++
  new StudyBaseRocketConfig)

// ------------------------------------------------------------------ BOOM (v3, Large)
class StudyBaseLargeBoomConfig extends Config(new StudyBaseLargeBoomV3Config)
class BertiL1DLargeBoomConfig  extends Config(new WithStudyBoomL1DPrefetcher(BertiParams()) ++ new StudyBaseLargeBoomV3Config)
class IPCPL1DLargeBoomConfig   extends Config(new WithStudyBoomL1DPrefetcher(IPCPParams())  ++ new StudyBaseLargeBoomV3Config)
class PythiaL2LargeBoomConfig  extends Config(new WithStudyL2Prefetcher(PythiaParams())     ++ new StudyBaseLargeBoomV3Config)
class DPC4StackLargeBoomConfig extends Config(
  new WithStudyLLCPrefetcher(ANeLinParams(missLatencyThresh = 60)) ++
  new WithStudyL2Prefetcher(PythiaParams()) ++
  new WithStudyBoomL1DPrefetcher(BertiParams()) ++
  new StudyBaseLargeBoomV3Config)

// ------------------------------------------------------------------ coherence checks with prefetching
// Four cores in cluster 0 with next-line prefetching in every slot, for tests/coherence-stress.c:
// prefetched lines must take part in probes and writebacks like demand lines.
class StudyCoherenceNextLineQuadRocketConfig extends Config(
  new WithStudyLLCPrefetcher(NextLineParams()) ++
  new WithStudyL2Prefetcher(NextLineParams()) ++
  new WithStudyRocketL1DPrefetcher(NextLineParams()) ++
  new chipyard.config.WithStudyClusterPortPrefetchers ++
  new chipyard.config.WithStudyTilePortPrefetchers ++
  new chipyard.config.WithStudyNonblockingL1D(nMSHRs=8) ++
  new freechips.rocketchip.rocket.WithNHugeCores(4, location=InCluster(0)) ++
  new StudyHierarchy)

class StudyCoherenceNextLineQuadSmallBoomConfig extends Config(
  new WithStudyLLCPrefetcher(NextLineParams()) ++
  new WithStudyL2Prefetcher(NextLineParams()) ++
  new WithStudyBoomL1DPrefetcher(NextLineParams()) ++
  new chipyard.config.WithStudyClusterPortPrefetchers ++
  new chipyard.config.WithStudyTilePortPrefetchers ++
  new chipyard.config.WithTilesInCluster(0) ++
  new boom.v3.common.WithNSmallBooms(4) ++
  new StudyHierarchy)
