"""
Flash programmer design for the DE0-Nano: a UART to SPI bridge on the flash of
the system and the UART pins of the CPU design, so nothing needs to be rewired.
The flash is the on-board EPCS64 (de0nano_epcs.py) or, with --gpio, the
MX25L8005 on the GPIO header (de0nano_spi_flash.py).

    python de0nano_flash_programmer.py [baud] [--gpio]

builds the design and loads it into the FPGA (volatile, JTAG). Then use
flashtool.py with the same baud rate. Baud rates up to 1 Mbaud work if the
USB serial adapter supports them; 115200 is the default.

LED 0: the flash is selected (CS# low). LED 1: the bridge is working on a
command.
"""
import sys

from amaranth import Elaboratable, Module
from amaranth.build import Pins, Resource
from amaranth.lib import wiring

from de0nano_epcs import DE0NanoEPCSPhy
from de0nano_spi_flash import DE0NanoSPIFlashPhy
from spi_bridge import SPIBridge


class FlashProgrammer(Elaboratable):
    def __init__(self, baud=115200, gpio=False):
        self.baud = baud
        self.gpio = gpio

    def elaborate(self, platform):
        m = Module()
        m.submodules.bridge = bridge = SPIBridge(
            divisor=round(50_000_000 / self.baud)
        )
        m.submodules.phy = phy = (DE0NanoSPIFlashPhy if self.gpio else DE0NanoEPCSPhy)()
        wiring.connect(m, bridge.spi, phy.spi)

        platform.add_resources([
            Resource('tx', 0, Pins('8', dir='o', conn=('gpio', 0))),
            Resource('rx', 0, Pins('10', dir='i', conn=('gpio', 0))),
        ])
        tx_pin = platform.request('tx')
        rx_pin = platform.request('rx')
        m.d.comb += [
            tx_pin.o.eq(bridge.serial.tx),
            bridge.serial.rx.eq(rx_pin.i),
            platform.request('led', 0).o.eq(~bridge.spi.cs_n),
            platform.request('led', 1).o.eq(bridge.busy),
        ]
        return m


if __name__ == '__main__':
    from amaranth_boards.de0nano import DE0NanoPlatform

    args = [a for a in sys.argv[1:] if a != '--gpio']
    baud = int(args[0]) if args else 115200
    DE0NanoPlatform().build(
        FlashProgrammer(baud, gpio='--gpio' in sys.argv), do_program=True
    )
