package chipyard

import freechips.rocketchip.subsystem.{
  MBUS,
  WithCoherentBusTopology,
  WithExtMemSize,
  WithNMemoryChannels,
  WithNoMemPort
}
import org.chipsalliance.cde.config.Config
import testchipip.serdes.{
  DecoupledExternalSyncSerialPhyParams,
  ManagerRAMParams,
  SerialTLClientParams,
  SerialTLManagerParams,
  SerialTLParams,
  WithSerialTL
}
import testchipip.soc.{WithNoScratchpads, WithOffchipBus, WithOffchipBusClient}

// freqMHz must match the clock period in vlsi/example-designs: it sets the UART reset divisor and device-tree clocks
class SoCConfigNoIO(freqMHz: Int = 25) extends Config(
  new chipyard.config.WithBroadcastManager ++
  new WithNoScratchpads ++
  new WithSerialTL(Seq(SerialTLParams(
    manager = Some(SerialTLManagerParams(
      memParams = Seq(ManagerRAMParams(
        address = BigInt("80000000", 16),
        size = BigInt("100000000", 16)
      )),
      isMemoryDevice = true
    )),
    client = Some(SerialTLClientParams()),
    phyParams = DecoupledExternalSyncSerialPhyParams(phitWidth = 1, flitWidth = 16)
  ))) ++
  new WithNoMemPort ++
  new WithNMemoryChannels(1) ++
  new chipyard.clocking.WithSingleClockBroadcastClockGenerator(freqMHz = freqMHz) ++
  new chipyard.config.WithUniformBusFrequencies(freqMHz) ++
  new WithOffchipBusClient(MBUS) ++
  new WithOffchipBus ++
  new WithExtMemSize(1L << 30) ++
  new WithCoherentBusTopology ++
  new chipyard.config.AbstractConfig)

class Sky130RocketConfigNoIO extends Config(
  new freechips.rocketchip.rocket.WithNSmallCores(1) ++
  new freechips.rocketchip.rocket.WithL1ICacheSets(64) ++
  new freechips.rocketchip.rocket.WithL1ICacheWays(1) ++
  new freechips.rocketchip.rocket.WithL1DCacheSets(64) ++
  new freechips.rocketchip.rocket.WithL1DCacheWays(1) ++
  new SoCConfigNoIO)
