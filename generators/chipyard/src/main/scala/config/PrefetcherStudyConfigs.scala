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

// ------------------------------------------------------------------ BLOOM (BOOM v5 + MiracleGro)
// BLOOM is MegaBoomMGBigCacheConfig (BoomConfigs.scala): a MegaBoom v5 core with the MiracleGro core features, a 256-bit
// system bus and 64 GiB of DRAM. This setup keeps the clustered-coherency inclusive cache, so MiracleGro's L2 features
// (RRIP, EarlyAcquire, ResponseBypass, L2PageAhead, L2 counters) are not included; see STUDY.md, BLOOM.
// In the study bases BLOOM's own prefetchers are off (L1D next-line / L1DStreamFill / StreamFillPort, and StreamAhead
// at the tile port) so the study slots own prefetching; the L1I prefetch is kept. TMA / trace instrumentation is
// available (boom.v5.common.WithBoomTMACounters etc.) but off.

/** BLOOM's core and memory-system half, shared by both study bases. Tiles are created InSubsystem. */
class BloomCoreAndBus extends Config(
  new chipyard.config.WithoutBoomV5L1DPrefetchers ++
  new boom.v5.common.WithMiracleGro ++                         // MiracleGro core features
  new chipyard.config.WithBoomMemIdPool ++                     // MiracleGro memory system: unique AXI ID per DRAM read
  new chipyard.config.WithBoomLowLatencyMissPath ++            // MiracleGro memory system: BOOM MSHR flags + registered tile crossing
  new boom.v5.common.WithNMegaBoomsBigCaches(1) ++
  new chipyard.config.WithSystemBusWidth(256) ++
  new freechips.rocketchip.subsystem.WithEdgeDataBits(256) ++
  new freechips.rocketchip.subsystem.WithExtMemSize((1L << 30) * 64))

/** Two levels, as BLOOM ships: L1 -> shared 1 MiB, 4-bank L2 (the LLC). Slots: L1D, and the tile port into the L2. */
class StudyBaseBloomConfig extends Config(
  new chipyard.config.WithStudyTilePortPrefetchers ++
  new BloomCoreAndBus ++
  new chipyard.config.WithInclusiveCacheWriteBytes(32) ++
  new freechips.rocketchip.subsystem.WithNBanks(4) ++
  new freechips.rocketchip.subsystem.WithInclusiveCache(capacityKB = 1024, nWays = 8) ++
  new chipyard.config.AbstractConfig)

/** Three levels, as the other study bases: L1 -> private 256 KiB cluster L2 -> shared 1 MiB, 4-bank L3.
  * Slots: L1D, L2 (tile port), LLC (cluster port). */
class StudyBaseBloom3LConfig extends Config(
  new chipyard.config.WithStudyClusterPortPrefetchers ++
  new chipyard.config.WithStudyTilePortPrefetchers ++
  new chipyard.config.WithTilesInCluster(0) ++
  new BloomCoreAndBus ++
  new freechips.rocketchip.subsystem.WithInclusiveCacheLevel(3) ++
  new freechips.rocketchip.subsystem.WithClusterInclusiveCache(0, capacityKB=256) ++
  new freechips.rocketchip.subsystem.WithCluster(0) ++
  new freechips.rocketchip.subsystem.WithClusterBanks(0) ++
  new chipyard.config.WithInclusiveCacheWriteBytes(32) ++
  new freechips.rocketchip.subsystem.WithNBanks(4) ++
  new freechips.rocketchip.subsystem.WithInclusiveCache(capacityKB = 1024, nWays = 8) ++
  new chipyard.config.AbstractConfig)

/** Reference: BLOOM with its own prefetchers (L1D next-line + L1DStreamFill + StreamFillPort, StreamAhead into the
  * L2), two levels, no instrumentation. Same as MegaBoomMGBigCacheConfig without the tracer and TMA devices. */
class BloomReferenceConfig extends Config(
  new chipyard.config.WithMiracleGro ++                        // MemIdPool + LowLatencyMissPath + StreamAhead
  new boom.v5.common.WithMiracleGro ++
  new boom.v5.common.WithNMegaBoomsBigCaches(1) ++
  new chipyard.config.WithSystemBusWidth(256) ++
  new freechips.rocketchip.subsystem.WithEdgeDataBits(256) ++
  new chipyard.config.WithInclusiveCacheWriteBytes(32) ++
  new freechips.rocketchip.subsystem.WithNBanks(4) ++
  new freechips.rocketchip.subsystem.WithInclusiveCache(capacityKB = 1024, nWays = 8) ++
  new freechips.rocketchip.subsystem.WithExtMemSize((1L << 30) * 64) ++
  new chipyard.config.AbstractConfig)

class StudyNextLineAllBloomConfig extends Config(
  new WithStudyL2Prefetcher(NextLineParams()) ++
  new WithStudyBoomL1DPrefetcher(NextLineParams()) ++
  new StudyBaseBloomConfig)
class StudyNextLineAllBloom3LConfig extends Config(
  new WithStudyLLCPrefetcher(NextLineParams()) ++
  new WithStudyL2Prefetcher(NextLineParams()) ++
  new WithStudyBoomL1DPrefetcher(NextLineParams()) ++
  new StudyBaseBloom3LConfig)

class BertiL1DBloomConfig extends Config(new WithStudyBoomL1DPrefetcher(BertiParams()) ++ new StudyBaseBloomConfig)
class IPCPL1DBloomConfig  extends Config(new WithStudyBoomL1DPrefetcher(IPCPParams())  ++ new StudyBaseBloomConfig)
class BertiL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(BertiParams()) ++ new StudyBaseBloom3LConfig)

/** DPC-4 stack on BLOOM, three levels: Berti at L1D, Pythia at L2, ANeLin at LLC. */
class DPC4StackBloom3LConfig extends Config(
  new WithStudyLLCPrefetcher(ANeLinParams(missLatencyThresh = 60)) ++
  new WithStudyL2Prefetcher(PythiaParams()) ++
  new WithStudyBoomL1DPrefetcher(BertiParams()) ++
  new StudyBaseBloom3LConfig)

// ------------------------------------------------------------------ family steps
// Each family step in the same slot so a family can be compared one step at a time:
//   BOP -> MLOP, SMS -> Bingo, Berti -> GBerti -> BertiGO, IPStride -> IPCP.
// Every step has an L1D config on Rocket, BLOOM and BLOOM 3-level; BOP and MLOP also have L2 configs.
// BOP prints a designed-for warning at L1D, MLOP at L2. IPStrideSkipZero = IPCP-style zero-stride handling.
// Some names already exist above (e.g. BertiL1DRocketConfig) and are not repeated.
class BOPL1DRocketConfig extends Config(new WithStudyRocketL1DPrefetcher(BOPParams()) ++ new StudyBaseRocketConfig)
class SMSL1DRocketConfig extends Config(new WithStudyRocketL1DPrefetcher(SMSParams()) ++ new StudyBaseRocketConfig)
class GBertiL1DRocketConfig extends Config(new WithStudyRocketL1DPrefetcher(GBertiParams()) ++ new StudyBaseRocketConfig)
class BertiGOL1DRocketConfig extends Config(new WithStudyRocketL1DPrefetcher(BertiGOParams()) ++ new StudyBaseRocketConfig)
class IPStrideL1DRocketConfig extends Config(new WithStudyRocketL1DPrefetcher(IPStrideParams()) ++ new StudyBaseRocketConfig)
class IPStrideSkipZeroL1DRocketConfig extends Config(new WithStudyRocketL1DPrefetcher(IPStrideParams(skipZeroStride = true)) ++ new StudyBaseRocketConfig)
class MLOPL2RocketConfig extends Config(new WithStudyL2Prefetcher(MLOPParams()) ++ new StudyBaseRocketConfig)
class BOPL1DBloomConfig extends Config(new WithStudyBoomL1DPrefetcher(BOPParams()) ++ new StudyBaseBloomConfig)
class MLOPL1DBloomConfig extends Config(new WithStudyBoomL1DPrefetcher(MLOPParams()) ++ new StudyBaseBloomConfig)
class SMSL1DBloomConfig extends Config(new WithStudyBoomL1DPrefetcher(SMSParams()) ++ new StudyBaseBloomConfig)
class BingoL1DBloomConfig extends Config(new WithStudyBoomL1DPrefetcher(BingoParams()) ++ new StudyBaseBloomConfig)
class GBertiL1DBloomConfig extends Config(new WithStudyBoomL1DPrefetcher(GBertiParams()) ++ new StudyBaseBloomConfig)
class BertiGOL1DBloomConfig extends Config(new WithStudyBoomL1DPrefetcher(BertiGOParams()) ++ new StudyBaseBloomConfig)
class IPStrideL1DBloomConfig extends Config(new WithStudyBoomL1DPrefetcher(IPStrideParams()) ++ new StudyBaseBloomConfig)
class IPStrideSkipZeroL1DBloomConfig extends Config(new WithStudyBoomL1DPrefetcher(IPStrideParams(skipZeroStride = true)) ++ new StudyBaseBloomConfig)
class BOPL2BloomConfig extends Config(new WithStudyL2Prefetcher(BOPParams()) ++ new StudyBaseBloomConfig)
class MLOPL2BloomConfig extends Config(new WithStudyL2Prefetcher(MLOPParams()) ++ new StudyBaseBloomConfig)
class BOPL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(BOPParams()) ++ new StudyBaseBloom3LConfig)
class MLOPL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(MLOPParams()) ++ new StudyBaseBloom3LConfig)
class SMSL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(SMSParams()) ++ new StudyBaseBloom3LConfig)
class BingoL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(BingoParams()) ++ new StudyBaseBloom3LConfig)
class GBertiL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(GBertiParams()) ++ new StudyBaseBloom3LConfig)
class BertiGOL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(BertiGOParams()) ++ new StudyBaseBloom3LConfig)
class IPStrideL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(IPStrideParams()) ++ new StudyBaseBloom3LConfig)
class IPStrideSkipZeroL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(IPStrideParams(skipZeroStride = true)) ++ new StudyBaseBloom3LConfig)
class IPCPL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(IPCPParams()) ++ new StudyBaseBloom3LConfig)
class BOPL2Bloom3LConfig extends Config(new WithStudyL2Prefetcher(BOPParams()) ++ new StudyBaseBloom3LConfig)
class MLOPL2Bloom3LConfig extends Config(new WithStudyL2Prefetcher(MLOPParams()) ++ new StudyBaseBloom3LConfig)

// ------------------------------------------------------------------ synthesis study (vlsi/pf-study)
// Configs the sky130 fast-synthesis study needs on BLOOM 3-level that the family steps above do not cover.
/** barf.study.StubParams in every slot: a synthesis-only block with a flop on every slot pin. Do not simulate. */
class StubAllBloom3LConfig extends Config(
  new WithStudyLLCPrefetcher(StubParams()) ++
  new WithStudyL2Prefetcher(StubParams()) ++
  new WithStudyBoomL1DPrefetcher(StubParams()) ++
  new StudyBaseBloom3LConfig)
class EDPL1DBloom3LConfig extends Config(new WithStudyBoomL1DPrefetcher(EDPParams()) ++ new StudyBaseBloom3LConfig)
class AMPML2Bloom3LConfig extends Config(new WithStudyL2Prefetcher(AMPMParams()) ++ new StudyBaseBloom3LConfig)
class SPPL2Bloom3LConfig extends Config(new WithStudyL2Prefetcher(SPPParams(SPPConfig.spp.copy(issueLowTier = true))) ++ new StudyBaseBloom3LConfig)
class PythiaL2Bloom3LConfig extends Config(new WithStudyL2Prefetcher(PythiaParams()) ++ new StudyBaseBloom3LConfig)   // FLAG: PC-free features

// Reduced-cache BLOOM 3-level, for physical runs only. Same core, L1 caches, bus and prefetcher slots as
// StudyBaseBloom3LConfig; the cluster L2 is 128 KiB (was 256 KiB) and the L3 is one 512 KiB bank (was four 1 MiB
// banks). In sky130 the full L3 alone is about 250 mm2 of SRAM macros, which makes a full-chip layout impractical.
class StudyBaseBloom3LSmallCacheConfig extends Config(
  new chipyard.config.WithStudyClusterPortPrefetchers ++
  new chipyard.config.WithStudyTilePortPrefetchers ++
  new chipyard.config.WithTilesInCluster(0) ++
  new BloomCoreAndBus ++
  new freechips.rocketchip.subsystem.WithInclusiveCacheLevel(3) ++
  new freechips.rocketchip.subsystem.WithClusterInclusiveCache(0, capacityKB=128) ++
  new freechips.rocketchip.subsystem.WithCluster(0) ++
  new freechips.rocketchip.subsystem.WithClusterBanks(0) ++
  new chipyard.config.WithInclusiveCacheWriteBytes(32) ++
  new freechips.rocketchip.subsystem.WithNBanks(1) ++
  new freechips.rocketchip.subsystem.WithInclusiveCache(capacityKB = 512, nWays = 8) ++
  new chipyard.config.AbstractConfig)

/** DPC-4 stack (Berti L1D, Pythia L2, ANeLin LLC) on the reduced-cache base: the design the physical runs use. */
class DPC4StackBloom3LSmallCacheConfig extends Config(
  new WithStudyLLCPrefetcher(ANeLinParams(missLatencyThresh = 60)) ++
  new WithStudyL2Prefetcher(PythiaParams()) ++
  new WithStudyBoomL1DPrefetcher(BertiParams()) ++
  new StudyBaseBloom3LSmallCacheConfig)
