"""
Test of flashtool.py against a software model of the bridge and the chips
(MX25L8005 and EPCS64: WEL and WIP bits, 1->0 only programming, page wrap, block
protection, the sector size, the data below the window). Plain Python:
python flashtool_test.py
"""
import os
import random
import tempfile

import flashtool


class FakeChip:
    def __init__(self, profile, size):
        self.profile = profile
        self.mem = bytearray(b'\xff' * size)
        self.sr = 0
        self.busy_polls = 0
        self.cmd = bytearray()
        self.erases = 0
        self.programs = 0

    def select(self):
        self.cmd = bytearray()

    def deselect(self):
        c = self.cmd
        if c[:1] == bytes([flashtool.CMD_WREN]):
            self.sr |= 2
        elif c[:1] == bytes([flashtool.CMD_WRSR]) and self.sr & 2:
            bp = self.profile.sr_bp
            self.sr = self.sr & ~bp | c[1] & bp
            self.sr &= ~2
            self.busy_polls = 2
        elif c[:1] == bytes([self.profile.cmd_se]) and self.sr & 2:
            n = self.profile.sector
            a = (c[1] << 16 | c[2] << 8 | c[3]) & ~(n - 1)
            assert not self.sr & self.profile.sr_bp
            self.mem[a:a + n] = b'\xff' * n
            self.sr &= ~2
            self.busy_polls = 5
            self.erases += 1
        elif c[:1] == bytes([flashtool.CMD_CE]) and self.sr & 2:
            self.mem[:] = b'\xff' * len(self.mem)
            self.sr &= ~2
            self.busy_polls = 9
        elif c[:1] == bytes([flashtool.CMD_PP]) and self.sr & 2 and len(c) > 4:
            assert not self.sr & self.profile.sr_bp
            a = c[1] << 16 | c[2] << 8 | c[3]
            page = a & ~0xff
            assert len(c) - 4 <= 256
            for i, b in enumerate(c[4:]):
                p = page + ((a + i) & 0xff)
                self.mem[p] &= b
            self.sr &= ~2
            self.busy_polls = 2
            self.programs += 1
        self.cmd = bytearray()

    def shift(self, byte):
        """One byte on MOSI -> the byte on MISO."""
        c = self.cmd
        c.append(byte)
        n = len(c)
        op = c[0]
        if op == flashtool.CMD_RDID:
            return ([0] + list(self.profile.ids[0]))[n - 1] if n <= 4 else 0xff
        if op == flashtool.CMD_RES:
            return self.profile.signature or 0xff if n == 5 else 0
        if op == flashtool.CMD_RDSR:
            if n == 1:
                return 0
            sr = self.sr
            if self.busy_polls:
                sr |= flashtool.SR_WIP
                self.busy_polls -= 1
            return sr
        if op == flashtool.CMD_READ and n > 4:
            a = (c[1] << 16 | c[2] << 8 | c[3]) + n - 5
            return self.mem[a % len(self.mem)]
        return 0


class FakeSerial:
    """The bridge protocol of spi_bridge.py, byte by byte, in front of a chip."""

    def __init__(self, chip):
        self.chip = chip
        self.out = bytearray()
        self.state = 'CMD'
        self.left = 0

    def reset_input_buffer(self):
        self.out.clear()

    def write(self, data):
        for b in data:
            if self.state == 'CMD':
                if b == flashtool.CS_HIGH:
                    self.chip.deselect()
                    self.out.append(b)
                elif b == flashtool.CS_LOW:
                    self.chip.select()
                    self.out.append(b)
                elif b == flashtool.XFER:
                    self.state = 'LEN'
                else:
                    self.out.append(0xff)
            elif self.state == 'LEN':
                self.left = b or 256
                self.state = 'DATA'
            else:
                self.out.append(self.chip.shift(b))
                self.left -= 1
                if not self.left:
                    self.state = 'CMD'

    def read(self, n):
        data = bytes(self.out[:n])
        del self.out[:n]
        return data


def run(chip, *argv):
    flashtool.main(['port', *argv], port=FakeSerial(chip))


def make(name):
    profile = flashtool.CHIPS[name]
    chip = FakeChip(profile, 1 << 20 if name == 'mx25l8005' else 8 << 20)
    return chip, profile.base, ['--chip', name]


def test_chip(name):
    rng = random.Random(5)
    chip, base, opt = make(name)
    sector = chip.profile.sector
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'a.bin')
    if base:    # the FPGA configuration below the window
        chip.mem[:base] = bytes(rng.getrandbits(8) for _ in range(base))
    config = bytes(chip.mem[:base])
    m = chip.mem

    run(chip, 'id', *opt)

    # write into an erased chip: programmed, no erase
    data = bytes(rng.getrandbits(8) for _ in range(10000))
    open(path, 'wb').write(data)
    run(chip, 'write', path, '--offset', '0x1234', *opt)
    assert m[base + 0x1234:base + 0x1234 + len(data)] == data
    assert m[base:base + 0x1234] == b'\xff' * 0x1234
    assert chip.erases == 0

    # the same again: nothing to do
    programs = chip.programs
    run(chip, 'write', path, '--offset', '0x1234', *opt)
    assert chip.programs == programs and chip.erases == 0

    # different data over it: erased, and the neighbours of the range are kept
    data2 = bytes(rng.getrandbits(8) for _ in range(3000))
    open(path, 'wb').write(data2)
    before = bytes(m)
    run(chip, 'write', path, '--offset', '0x2100', *opt)
    a = base + 0x2100
    assert m[a:a + 3000] == data2
    assert m[:a] == before[:a]
    assert m[a + 3000:] == before[a + 3000:] or sector > 4096   # a bigger sector is rewritten whole
    assert m[a + 3000:base + sector] == before[a + 3000:base + sector]
    assert chip.erases == 1      # 0x2100..0x2cb8 is inside one sector

    # clearing bits only: no erase
    erases = chip.erases
    open(path, 'wb').write(bytes(len(data2)))
    run(chip, 'write', path, '--offset', '0x2100', *opt)
    assert chip.erases == erases and m[a:a + 3000] == bytes(3000)

    # block protection is cleared
    chip.sr |= chip.profile.sr_bp
    open(path, 'wb').write(b'\x55' * 300)
    run(chip, 'write', path, '--offset', '0x80000', *opt)
    a = base + 0x80000
    assert m[a:a + 300] == b'\x55' * 300 and not chip.sr & chip.profile.sr_bp

    # read back through the tool, verify
    out = os.path.join(tmp, 'b.bin')
    run(chip, 'read', out, '--offset', '0x80000', '--length', '300', *opt)
    assert open(out, 'rb').read() == b'\x55' * 300
    run(chip, 'verify', path, '--offset', '0x80000', *opt)
    m[a + 0x10] ^= 1
    try:
        run(chip, 'verify', path, '--offset', '0x80000', *opt)
        raise AssertionError('verify did not fail')
    except SystemExit as e:
        assert '0x080010' in str(e)

    # erase a range and everything
    run(chip, 'erase', '--offset', '0x80000', '--length', '300', *opt)
    assert m[a:a + sector] == b'\xff' * sector
    run(chip, 'erase', *opt)
    assert m[base:] == b'\xff' * (len(m) - base)

    # the data below the window is never touched, and the tool cannot go there
    assert bytes(m[:base]) == config
    for argv in (['write', path, '--offset', '-1'],
                 ['write', path, '--offset', hex(flashtool.WINDOW - 100)],
                 ['read', out, '--offset', '0x0', '--length', hex(flashtool.WINDOW + 1)],
                 ['erase', '--offset', hex(flashtool.WINDOW - 10), '--length', '20']):
        try:
            run(chip, *argv, *opt)
            raise AssertionError(argv)
        except SystemExit as e:
            assert 'outside the flash window' in str(e), e
    assert bytes(m[:base]) == config

    # a wrong chip is refused
    chip2, _, _ = make(name)
    chip2.shift = lambda byte: 0
    try:
        run(chip2, 'id', *opt)
        raise AssertionError('wrong id accepted')
    except SystemExit as e:
        assert 'unexpected flash ID' in str(e)


def test_epcs_signature():
    """A chip without RDID (answers 00 00 00) is fine if its signature is 0x16."""
    chip, _, opt = make('epcs64')
    shift = chip.shift
    chip.shift = lambda byte: 0 if chip.cmd and chip.cmd[0] == flashtool.CMD_RDID else shift(byte)
    run(chip, 'id', *opt)


def test_all():
    for name in flashtool.CHIPS:
        test_chip(name)
    test_epcs_signature()
    print('flashtool tests passed')


if __name__ == '__main__':
    test_all()
