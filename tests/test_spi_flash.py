import pytest
from amaranth import Module
from amaranth.lib.wiring import Component, In
from amaranth.sim import Simulator

from de0nano_epcs import DE0NanoEPCS
from spi_flash import SPIFlashPins, SPIFlashReader


def byte_at(addr):
    return (addr * 7 + (addr >> 8) * 13 + 3) & 0xff


class SPISlave:
    """A READ (03h) only slave in SPI mode 0 that remembers the addresses it saw."""

    def __init__(self, spi):
        self.spi = spi
        self.commands = []

    async def run(self, ctx):
        prev = 0
        rises = 0
        cmd = 0
        async for _ in ctx.tick():
            cs_n, sclk, mosi = ctx.get(self.spi.cs_n), ctx.get(self.spi.sclk), ctx.get(self.spi.mosi)
            if cs_n:
                rises = 0
                cmd = 0
            elif sclk and not prev:
                if rises < 32:
                    cmd = cmd << 1 | mosi
                    if rises == 31:
                        self.commands.append(cmd)
                rises += 1
            prev = sclk
            if not cs_n and rises >= 32:
                k = rises - 32
                addr = (cmd & 0xffffff) + k // 8
                ctx.set(self.spi.miso, byte_at(addr) >> (7 - k % 8) & 1)
            else:
                ctx.set(self.spi.miso, 0)


async def read_word(ctx, bus, addr):
    ctx.set(bus.req.addr, addr)
    ctx.set(bus.req.we, 0)
    ctx.set(bus.req.byte_hi, 1)
    ctx.set(bus.req.byte_lo, 1)
    ctx.set(bus.req.valid, 1)
    await ctx.tick().until(bus.req.ready)
    ctx.set(bus.req.valid, 0)
    await ctx.tick().until(bus.resp.valid)
    return ctx.get(bus.resp.data)


@pytest.mark.parametrize('base', [0, 1 << 20, 3 << 20])
def test_reader_base(base):
    dut = SPIFlashReader(base=base)
    slave = SPISlave(dut.spi)
    sim = Simulator(dut)
    sim.add_clock(1e-6)
    sim.add_testbench(slave.run, background=True)

    async def bench(ctx):
        for addr in (0, 1, 2, 0x1234, 0x7ffff):
            got = await read_word(ctx, dut.bus, addr)
            b = base + 2 * addr
            assert got == byte_at(b) | byte_at(b + 1) << 8, (hex(addr), hex(got))
        # the commands: READ and the 24-bit byte address of the words 0, 0x1234, 0x7ffff
        # (the words 1 and 2 are sequential: no new command)
        assert slave.commands == [0x03000000 | base + 2 * a for a in (0, 0x1234, 0x7ffff)]

    sim.add_testbench(bench)
    sim.run()


def test_reader_rejects_unaligned_base():
    for base in (0x1000, 16 << 20):
        with pytest.raises(AssertionError):
            SPIFlashReader(base=base)


class SimPhy(Component):
    """Stands in for the ASMI block: a slave that never answers."""
    spi: In(SPIFlashPins())

    def elaborate(self, platform):
        m = Module()
        m.d.comb += self.spi.miso.eq(0)
        return m


def test_epcs_waits_for_startup():
    dut = DE0NanoEPCS(startup_cycles=20, phy=SimPhy)
    req = dut.bus.req
    sim = Simulator(dut)
    sim.add_clock(1e-6)

    async def bench(ctx):
        ctx.set(req.valid, 1)
        for _ in range(19):
            await ctx.tick()
            assert not ctx.get(req.ready)
        # then the request is taken (ready for one cycle, the reader starts the READ)
        seen = False
        for _ in range(4):
            await ctx.tick()
            seen = seen or ctx.get(req.ready)
        assert seen

    sim.add_testbench(bench)
    sim.run()


def test_epcs_base_in_the_address():
    """The EPCS64 reader starts its READs a megabyte into the chip."""
    dut = DE0NanoEPCS(startup_cycles=0, phy=SimPhy)
    assert dut.base == 1 << 20


def test_epcs_verilog():
    """The ASMI block is instantiated under the name Quartus knows."""
    from amaranth.back import rtlil
    text = rtlil.convert(DE0NanoEPCS(), name='epcs', ports=[])
    assert 'cycloneive_asmiblock' in text
