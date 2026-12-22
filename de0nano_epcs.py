"""
The on-board EPCS64 serial flash of the DE0-Nano as the flash of the system.

The EPCS64 (8 MiB) is wired to the dedicated configuration pins of the FPGA
(DCLK, nCSO, ASDO, DATA0), not to the GPIO header, and in user mode those pins
are reached through the ASMI block of the Cyclone IV: the primitive
`cycloneive_asmiblock`, which Quartus accepts in an instantiation. It is the
same block the ASMI Parallel IP is built on, with the SPI signals left as they
are (nothing in the way of the reader's own protocol).

    asmiblock port   direction   what
    --------------   ---------   -------------------------------------------
    dclkin           in          SCLK, goes to DCLK
    scein            in          chip select, active low, goes to nCSO
    sdoin            in          MOSI, goes to ASDO
    oe               in          active low: 0 connects the three above
    data0out         out         MISO (the name is the flash's DATA0 output)

The FPGA configuration lives at the start of the chip (the Cyclone IV EP4CE22
needs about 740 KiB). The system's flash window of 1 MiB starts at FLASH_BASE,
the second megabyte, which stays clear of it. Nothing in this module can write
to the chip; flashtool.py does, with the same window (offsets from the start of
the window) and it never touches the configuration.

The ASMI block needs a short time after the configuration before it can be
used, so the port does not accept a request for STARTUP_CYCLES clocks after
the reset of the design.

DE0NanoEPCS has the same shape as DE0NanoSPIFlash (one read only MemoryPort,
`bus`), so it plugs into the same system.flash connection.
"""
from amaranth import Instance, Module, Signal
from amaranth.lib.wiring import Component, In, connect

from memory_port import MemoryPort
from spi_flash import FLASH_ADDR_WIDTH, SPIFlashPins, SPIFlashReader

FLASH_BASE = 1 << 20
STARTUP_CYCLES = 1 << 16        # 1.3 ms at 50 MHz


class DE0NanoEPCSPhy(Component):
    """Maps the SPIFlashPins signature onto the ASMI block."""
    spi: In(SPIFlashPins())

    def elaborate(self, platform):
        m = Module()
        s = self.spi
        m.submodules.asmi = Instance(
            'cycloneive_asmiblock',
            i_dclkin=s.sclk,
            i_scein=s.cs_n,
            i_sdoin=s.mosi,
            i_oe=0,
            o_data0out=s.miso,
        )
        return m


class DE0NanoEPCS(Component):
    """EPCS64 reader plus the ASMI block, behind a read-only MemoryPort."""
    bus: In(MemoryPort(FLASH_ADDR_WIDTH))

    def __init__(self, *, half_period=2, base=FLASH_BASE,
                 startup_cycles=STARTUP_CYCLES, phy=DE0NanoEPCSPhy):
        super().__init__()
        self.phy_class = phy        # a stand-in for the ASMI block in a simulation
        self.half_period = half_period
        self.base = base
        self.startup_cycles = startup_cycles

    def elaborate(self, platform):
        m = Module()
        m.submodules.reader = reader = SPIFlashReader(
            half_period=self.half_period, base=self.base
        )
        m.submodules.phy = phy = self.phy_class()
        connect(m, reader.spi, phy.spi)

        # no request before the ASMI block is up
        wait = Signal(range(self.startup_cycles + 1), init=self.startup_cycles)
        up = Signal()
        with m.If(wait != 0):
            m.d.sync += wait.eq(wait - 1)
        m.d.comb += up.eq(wait == 0)

        bus, rbus = self.bus, reader.bus
        m.d.comb += [
            rbus.req.valid.eq(bus.req.valid & up),
            rbus.req.we.eq(bus.req.we),
            rbus.req.byte_hi.eq(bus.req.byte_hi),
            rbus.req.byte_lo.eq(bus.req.byte_lo),
            rbus.req.addr.eq(bus.req.addr),
            rbus.req.wdata.eq(bus.req.wdata),
            bus.req.ready.eq(rbus.req.ready & up),
            bus.resp.valid.eq(rbus.resp.valid),
            bus.resp.data.eq(rbus.resp.data),
        ]
        return m
