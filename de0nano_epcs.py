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
the second megabyte, which stays clear of it.

Two ports share the pins:

  * `bus`, the read only window of the system (the reader, spi_flash.py).
  * `ctl`, the register port of an SPI master (spi_master.py, same registers,
    and a different address on the peripheral bus): with it the CPU sends any
    command to the chip, WREN, RDSR, sector erase, page program, with the
    chip addresses (not the window's: the whole chip, the configuration
    included; nothing in the hardware protects it).

The master gets the pins when it asks for CS (CONTROL bit 0) and the reader is
idle: the reader closes its open READ, takes no request, and the CPU's reads of
the flash wait (they are held, not answered with rubbish) until the master has
let CS go. A read that starts after the end of an erase or a program command
is answered by the chip with rubbish unless WIP in the status register is
clear: the software polls RDSR before the next read of the flash. Code that
runs from the flash while this is going on stalls, so the code that writes the
chip runs from the RAM.

The ASMI block needs a short time after the configuration before it can be
used, so the port does not accept a request for STARTUP_CYCLES clocks after
the reset of the design.

"""
from amaranth import Instance, Module, Mux, Signal
from amaranth.lib.wiring import Component, In, connect, flipped

from memory_port import MemoryPort
from spi_flash import FLASH_ADDR_WIDTH, SPIFlashPins, SPIFlashReader
from spi_master import SPI_ADDR_WIDTH, SPIMaster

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
    """EPCS64 reader and SPI master with the ASMI block behind them."""
    bus: In(MemoryPort(FLASH_ADDR_WIDTH))
    ctl: In(MemoryPort(SPI_ADDR_WIDTH))

    def __init__(self, *, half_period=2, base=FLASH_BASE,
                 startup_cycles=STARTUP_CYCLES, phy=DE0NanoEPCSPhy):
        super().__init__()
        self.phy_class = phy        # a stand-in for the ASMI block in a simulation
        self.half_period = half_period
        self.base = base
        self.startup_cycles = startup_cycles
        self.phy = None

    def elaborate(self, platform):
        m = Module()
        m.submodules.reader = reader = SPIFlashReader(
            half_period=self.half_period, base=self.base
        )
        m.submodules.master = master = SPIMaster()
        m.submodules.phy = phy = self.phy = self.phy_class()

        # no request before the ASMI block is up
        wait = Signal(range(self.startup_cycles + 1), init=self.startup_cycles)
        up = Signal()
        with m.If(wait != 0):
            m.d.sync += wait.eq(wait - 1)
        m.d.comb += up.eq(wait == 0)

        # who has the pins. The master asks (want), the reader is told to let
        # go (park) and says when it has (parked), the pins change over while
        # both have CS# high, and the master starts (grant).
        owner = Signal()
        m.d.comb += [
            reader.park.eq(master.want | owner),
            master.grant.eq(owner),
        ]
        with m.If(~owner):
            with m.If(master.want & reader.parked & up):
                m.d.sync += owner.eq(1)
        with m.Elif(~master.want):
            m.d.sync += owner.eq(0)
        s, rs, ms = phy.spi, reader.spi, master.pins
        m.d.comb += [
            s.cs_n.eq(Mux(owner, ms.cs_n, rs.cs_n)),
            s.sclk.eq(Mux(owner, ms.sclk, rs.sclk)),
            s.mosi.eq(Mux(owner, ms.mosi, rs.mosi)),
            rs.miso.eq(s.miso),
            ms.miso.eq(s.miso),
            ms.int.eq(1),
        ]

        connect(m, flipped(self.ctl), master.bus)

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
