"""
A model of the EPCS64 at the level of the SPI commands, for the programs that
use the flash on the model of the system (system_model.py): the window of the
system's flash is the second megabyte of the chip (de0nano_epcs.py), and the
CPU reaches the chip itself through the SPI master at 0xf048.

Commands: READ (03), RDSR (05), WREN (06), WRSR (01), RDID (9f), RES (ab),
sector erase (d8, 64 KiB) and page program (02, 256 bytes, the page wraps, only
1 -> 0), with WEL and WIP. A command is done when CS goes high. After an erase
or a program the chip is busy for `busy_polls` reads of the status register.

What a real chip answers with rubbish or ignores is noted in `violations`: a
command other than RDSR while busy, a READ of the window while busy or while
the master has CS (the hardware holds the CPU's read until the master is done,
which stalls code that runs from the flash).

`size` is the part of the chip that is modelled (the addresses above it read
0xff and are not written).
"""
BASE = 1 << 20
SECTOR = 1 << 16
PAGE = 256


class EPCS:
    def __init__(self, window=b'', *, config=b'', size=2 << 20, busy_polls=3,
                 ident=bytes([0x20, 0x20, 0x17])):
        self.mem = bytearray(b'\xff' * size)
        self.mem[:len(config)] = config
        self.mem[BASE:BASE + len(window)] = window
        self.busy_polls = busy_polls
        self.ident = ident
        self.wel = 0
        self.busy = 0
        self.bp = 0
        self.selected = False
        self.cmd = []
        self.violations = []
        self.erased = []        # the addresses of the sectors that were erased
        self.programmed = 0     # page programs

    # the master

    def select(self):
        self.selected = True
        self.cmd = []

    def xfer(self, b):
        """One byte on the pins: the byte that comes back."""
        c = self.cmd
        c.append(b)
        n = len(c)
        op = c[0]
        if n == 1:
            if self.busy and op != 0x05:
                self.violations.append('command %02x while busy' % op)
            return 0
        if op == 0x05:
            st = (1 if self.busy else 0) | self.wel << 1 | self.bp << 2
            if self.busy:
                self.busy -= 1
            return st
        if op == 0x9f and n <= 4:
            return self.ident[n - 2]
        if op == 0xab and n == 5:
            return 0x16
        if op == 0x03 and n >= 5:
            if self.busy:
                self.violations.append('READ while busy')
                return 0
            a = self.addr_of(c) + n - 5
            return self.mem[a] if a < len(self.mem) else 0xff
        return 0

    @staticmethod
    def addr_of(c):
        return c[1] << 16 | c[2] << 8 | c[3]

    def deselect(self):
        if not self.selected:
            return
        self.selected = False
        c, self.cmd = self.cmd, []
        if not c:
            return
        op = c[0]
        if op == 0x06 and len(c) == 1:
            self.wel = 1
        elif op == 0x01 and len(c) == 2 and self.wel:
            self.bp = c[1] >> 2 & 7
            self.wel = 0
        elif op == 0xd8 and len(c) == 4 and self.wel and not self.busy:
            a = self.addr_of(c) & ~(SECTOR - 1)
            self.erased.append(a)
            if a + SECTOR <= len(self.mem):
                self.mem[a:a + SECTOR] = b'\xff' * SECTOR
            self.wel, self.busy = 0, self.busy_polls
        elif op == 0x02 and len(c) > 4 and self.wel and not self.busy:
            a = self.addr_of(c)
            for i, v in enumerate(c[4:]):
                p = a & ~(PAGE - 1) | (a + i) & (PAGE - 1)
                if p < len(self.mem):
                    self.mem[p] &= v
            self.programmed += 1
            self.wel, self.busy = 0, self.busy_polls
        elif op in (0x06, 0x01, 0xd8, 0x02):
            self.violations.append('command %02x ignored (WEL %d, %d bytes)' % (op, self.wel, len(c)))

    # the window of the system

    def window_word(self, i):
        """The word at byte offset i (even) of the window."""
        if self.busy:
            self.violations.append('window read while busy')
            return 0
        if self.selected:
            self.violations.append('window read while the master has CS')
            return 0
        a = BASE + i
        if a + 1 < len(self.mem):
            return self.mem[a] | self.mem[a + 1] << 8
        return 0xffff
