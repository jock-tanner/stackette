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


# ---- the master and the reader on the same pins -----------------------------

class Chip:
    """A model of the chip at the level of the SPI commands: READ, RDSR, WREN,
    sector erase (64 KiB), page program, with WEL and WIP. Everything that a
    real chip would answer with rubbish or ignore is noted in `violations`."""

    ERASE_TICKS = 300
    PROGRAM_TICKS = 60

    def __init__(self, spi, size=2 << 20):
        self.spi = spi
        self.mem = bytearray(byte_at(i) for i in range(size))
        self.wel = 0
        self.busy = 0
        self.violations = []
        self.reads = 0

    async def run(self, ctx):
        spi = self.spi
        prev_sclk = 0
        prev_cs = 1
        bits = []
        miso = 0
        async for _ in ctx.tick():
            cs_n, sclk, mosi = ctx.get(spi.cs_n), ctx.get(spi.sclk), ctx.get(spi.mosi)
            if self.busy:
                self.busy -= 1
            if cs_n and sclk:
                self.violations.append('SCLK high while CS# is high')
            if prev_cs and not cs_n:
                bits = []
            if not prev_cs and cs_n:
                self.finish(bits)
            if not cs_n and sclk and not prev_sclk:
                bits.append(mosi)
                if len(bits) == 8 and self.byte(bits, 0) != 0x05 and self.busy:
                    self.violations.append('command %02x while busy' % self.byte(bits, 0))
                if len(bits) == 32 and self.byte(bits, 0) == 0x03:
                    self.reads += 1
                    if self.busy:
                        self.violations.append('READ while busy')
            if prev_sclk and not sclk:
                miso = self.out_bit(bits)       # SO changes after the falling edge
            if cs_n:
                miso = 0
            prev_sclk, prev_cs = sclk, cs_n
            ctx.set(spi.miso, miso)

    @staticmethod
    def byte(bits, n):
        v = 0
        for b in bits[8 * n:8 * n + 8]:
            v = v << 1 | b
        return v

    def addr(self, bits):
        return self.byte(bits, 1) << 16 | self.byte(bits, 2) << 8 | self.byte(bits, 3)

    def out_bit(self, bits):
        """The bit on SO after the rising edges that are in `bits`."""
        n = len(bits)
        if n < 8:
            return 0
        cmd = self.byte(bits, 0)
        if cmd == 0x05:
            status = (1 if self.busy else 0) | self.wel << 1
            return status >> (7 - (n - 8) % 8) & 1
        if cmd == 0x03 and n >= 32 and not self.busy:
            k = n - 32
            return self.mem[self.addr(bits) + k // 8] >> (7 - k % 8) & 1
        return 0

    def finish(self, bits):
        if len(bits) < 8 or len(bits) % 8:
            if bits:
                self.violations.append('a command of %d bits' % len(bits))
            return
        cmd = self.byte(bits, 0)
        if cmd == 0x06 and len(bits) == 8:
            self.wel = 1
        elif cmd == 0xd8 and len(bits) == 32 and self.wel and not self.busy:
            a = self.addr(bits) & ~0xffff
            self.mem[a:a + 0x10000] = b'\xff' * 0x10000
            self.wel, self.busy = 0, self.ERASE_TICKS
        elif cmd == 0x02 and len(bits) > 32 and self.wel and not self.busy:
            a = self.addr(bits)
            for i in range(len(bits) // 8 - 4):
                p = a & ~0xff | (a + i) & 0xff      # the page wraps
                self.mem[p] &= self.byte(bits, 4 + i)
            self.wel, self.busy = 0, self.PROGRAM_TICKS


class ChipPhy(Component):
    """The phy of a simulation: nothing in it, the chip model drives MISO."""
    spi: In(SPIFlashPins())

    def elaborate(self, platform):
        return Module()


async def ctl_write(ctx, bus, reg, value):
    req = bus.req
    ctx.set(req.addr, reg)
    ctx.set(req.we, 1)
    ctx.set(req.byte_lo, 1)
    ctx.set(req.byte_hi, 0)
    ctx.set(req.wdata, value)
    ctx.set(req.valid, 1)
    await ctx.tick().until(req.ready)
    ctx.set(req.valid, 0)
    ctx.set(req.we, 0)


async def ctl_read(ctx, bus, reg):
    req = bus.req
    ctx.set(req.addr, reg)
    ctx.set(req.we, 0)
    ctx.set(req.byte_lo, 1)
    ctx.set(req.byte_hi, 0)
    ctx.set(req.valid, 1)
    await ctx.tick().until(req.ready)
    ctx.set(req.valid, 0)
    await ctx.tick().until(bus.resp.valid)
    return ctx.get(bus.resp.data)


async def command(ctx, bus, tx):
    """One command: CS, the bytes out, the bytes that came in, CS off."""
    await ctl_write(ctx, bus, 1, 1)
    rx = []
    for b in tx:
        await ctl_write(ctx, bus, 0, b)
        rx.append(await ctl_read(ctx, bus, 0) & 0xff)
    await ctl_write(ctx, bus, 1, 0)
    return rx


async def wait_ready(ctx, bus):
    for _ in range(100):
        st = (await command(ctx, bus, [0x05, 0]))[1]
        if not st & 1:
            return
    raise AssertionError('the chip stays busy')


def addr3(a):
    return [a >> 16 & 0xff, a >> 8 & 0xff, a & 0xff]


def make_epcs(startup=0):
    dut = DE0NanoEPCS(startup_cycles=startup, phy=ChipPhy)
    sim = Simulator(dut)
    sim.add_clock(1e-6)
    return dut, sim


def test_master_erases_and_programs():
    dut, sim = make_epcs()
    chip = Chip(None)

    async def chip_proc(ctx):
        chip.spi = dut.phy.spi
        await chip.run(ctx)

    async def bench(ctx):
        base = 1 << 20
        # the window, before
        w = await read_word(ctx, dut.bus, 0x8000)
        a = base + 2 * 0x8000
        assert w == byte_at(a) | byte_at(a + 1) << 8
        # erase the sector that holds it, and program a page in it
        sector = a & ~0xffff
        await command(ctx, dut.ctl, [0x06])
        await command(ctx, dut.ctl, [0xd8, *addr3(sector)])
        await wait_ready(ctx, dut.ctl)
        assert chip.mem[sector:sector + 0x10000] == b'\xff' * 0x10000
        await command(ctx, dut.ctl, [0x06])
        await command(ctx, dut.ctl, [0x02, *addr3(a), 0x11, 0x22, 0x33, 0x44])
        await wait_ready(ctx, dut.ctl)
        # the window sees it
        assert await read_word(ctx, dut.bus, 0x8000) == 0x2211
        assert await read_word(ctx, dut.bus, 0x8001) == 0x4433
        assert await read_word(ctx, dut.bus, 0x8002) == 0xffff
        # and the rest of the chip is as it was
        assert await read_word(ctx, dut.bus, 0) == byte_at(base) | byte_at(base + 1) << 8
        assert chip.violations == [], chip.violations

    sim.add_testbench(chip_proc, background=True)
    sim.add_testbench(bench)
    sim.run()


def test_reads_wait_while_the_master_has_the_chip():
    dut, sim = make_epcs()
    chip = Chip(None)

    async def chip_proc(ctx):
        chip.spi = dut.phy.spi
        await chip.run(ctx)

    async def bench(ctx):
        base = 1 << 20
        # an open READ (sequential words), then the master asks for CS
        assert await read_word(ctx, dut.bus, 0) == byte_at(base) | byte_at(base + 1) << 8
        await ctl_write(ctx, dut.ctl, 1, 1)
        await ctx.tick().repeat(100)
        reads = chip.reads
        # a read of the window does not go through while CS is the master's
        req = dut.bus.req
        ctx.set(req.addr, 5)
        ctx.set(req.we, 0)
        ctx.set(req.byte_hi, 1)
        ctx.set(req.byte_lo, 1)
        ctx.set(req.valid, 1)
        for _ in range(200):
            await ctx.tick()
            assert not ctx.get(req.ready)
        assert chip.reads == reads
        await ctl_write(ctx, dut.ctl, 1, 0)
        await ctx.tick().until(req.ready)
        ctx.set(req.valid, 0)
        await ctx.tick().until(dut.bus.resp.valid)
        a = base + 10
        assert ctx.get(dut.bus.resp.data) == byte_at(a) | byte_at(a + 1) << 8
        assert chip.violations == [], chip.violations

    sim.add_testbench(chip_proc, background=True)
    sim.add_testbench(bench)
    sim.run()
