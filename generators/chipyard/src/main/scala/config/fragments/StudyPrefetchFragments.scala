package chipyard.config

import org.chipsalliance.cde.config.{Config}
import freechips.rocketchip.subsystem._
import freechips.rocketchip.tile._
import barf.study._

// Insert barf.study TileLink prefetch adapters at master ports.
//
//  WithStudyTilePortPrefetchers    : every tile's master port, wherever the tile lives (subsystem or
//                                    cluster). Trains on L1 misses, prefetches into the next level.
//  WithStudyClusterPortPrefetchers : every cluster's master port. Trains on cluster-L2 misses,
//                                    prefetches into the system LLC.
//
// Which prefetcher each adapter runs is chosen by barf.study.WithStudyL2Prefetcher /
// WithStudyLLCPrefetcher. An adapter with no prefetcher selected is a pass-through.
// Both must come *after* (to the left of) the fragments that create the tiles / clusters.

class WithStudyTilePortPrefetchers extends Config((site, here, up) => {
  case TilesLocated(loc) => up(TilesLocated(loc), site) map {
    case tp: RocketTileAttachParams => tp.copy(crossingParams = tp.crossingParams.copy(
      master = StudyPrefetchingMasterPortParams(StudyTilePortPrefetcherKey, tp.crossingParams.master)))
    case tp: boom.v3.common.BoomTileAttachParams => tp.copy(crossingParams = tp.crossingParams.copy(
      master = StudyPrefetchingMasterPortParams(StudyTilePortPrefetcherKey, tp.crossingParams.master)))
    case tp: boom.v4.common.BoomTileAttachParams => tp.copy(crossingParams = tp.crossingParams.copy(
      master = StudyPrefetchingMasterPortParams(StudyTilePortPrefetcherKey, tp.crossingParams.master)))
    case tp: boom.v5.common.BoomTileAttachParams => tp.copy(crossingParams = tp.crossingParams.copy(
      master = StudyPrefetchingMasterPortParams(StudyTilePortPrefetcherKey, tp.crossingParams.master)))
    case other => other
  }
})

class WithStudyClusterPortPrefetchers extends Config((site, here, up) => {
  case ClustersLocated(loc) => up(ClustersLocated(loc), site) map {
    case cp: ClusterAttachParams => cp.crossingParams match {
      case rc: RocketCrossingParams => cp.copy(crossingParams = rc.copy(
        master = StudyPrefetchingMasterPortParams(StudyClusterPortPrefetcherKey, rc.master)))
      case other =>
        throw new Exception(s"WithStudyClusterPortPrefetchers: unsupported cluster crossing params $other")
    }
    case other => other
  }
})

/** Give every tile's L1D `nMSHRs` MSHRs, so all study cores have the same miss-handling capacity
  * for prefetches to use. Rocket: WithNHugeCores builds a blocking L1D, this makes it non-blocking.
  * BOOM: Large BOOM has 4. */
class WithStudyNonblockingL1D(nMSHRs: Int = 8) extends Config((site, here, up) => {
  case TilesLocated(loc) => up(TilesLocated(loc), site) map {
    case tp: RocketTileAttachParams => tp.copy(tileParams = tp.tileParams.copy(
      dcache = tp.tileParams.dcache.map(_.copy(nMSHRs = nMSHRs))))
    case tp: boom.v3.common.BoomTileAttachParams => tp.copy(tileParams = tp.tileParams.copy(
      dcache = tp.tileParams.dcache.map(_.copy(nMSHRs = nMSHRs))))
    case tp: boom.v4.common.BoomTileAttachParams => tp.copy(tileParams = tp.tileParams.copy(
      dcache = tp.tileParams.dcache.map(_.copy(nMSHRs = nMSHRs))))
    case tp: boom.v5.common.BoomTileAttachParams => tp.copy(tileParams = tp.tileParams.copy(
      dcache = tp.tileParams.dcache.map(_.copy(nMSHRs = nMSHRs))))
    case other => other
  }
})

/** Move every tile created so far in the subsystem into cluster `clusterId`, re-pointing its ports
  * at the cluster's buses. Lets tile fragments that only know InSubsystem (e.g. BOOM's) be used
  * with the clustered L2 hierarchy. */
class WithTilesInCluster(clusterId: Int) extends Config((site, here, up) => {
  case TilesLocated(InSubsystem) => Nil
  case TilesLocated(InCluster(`clusterId`)) => {
    val loc = InCluster(clusterId)
    def fix(rc: RocketCrossingParams) = rc.copy(
      master = HierarchicalElementMasterPortParams.locationDefault(loc),
      slave = HierarchicalElementSlavePortParams.locationDefault(loc),
      mmioBaseAddressPrefixWhere = CCBUS(clusterId))
    up(TilesLocated(loc), site) ++ up(TilesLocated(InSubsystem), site).map {
      case tp: RocketTileAttachParams => tp.copy(crossingParams = fix(tp.crossingParams))
      case tp: boom.v3.common.BoomTileAttachParams => tp.copy(crossingParams = fix(tp.crossingParams))
      case tp: boom.v4.common.BoomTileAttachParams => tp.copy(crossingParams = fix(tp.crossingParams))
      case tp: boom.v5.common.BoomTileAttachParams => tp.copy(crossingParams = fix(tp.crossingParams))
      case other => throw new Exception(s"WithTilesInCluster: unsupported tile $other")
    }
  }
})

/** Turn off BOOM v5's own L1D prefetchers (the built-in next-line slot, L1DStreamFill and StreamFillPort) so a
  * barf.study L1D prefetcher, or none, owns the L1D. The L1I prefetch (ICacheStreamFill) is left alone. */
class WithoutBoomV5L1DPrefetchers extends Config((site, here, up) => {
  case TilesLocated(loc) => up(TilesLocated(loc), site) map {
    case tp: boom.v5.common.BoomTileAttachParams => tp.copy(tileParams = tp.tileParams.copy(
      core = tp.tileParams.core.copy(
        enablePrefetching    = false,
        enableL1DStreamFill  = false,
        enableStreamFillPort = false)))
    case other => other
  }
})
