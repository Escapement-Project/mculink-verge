"""The UARTs: SWO's baud rates, and the consoles' clocks and DMA."""

import re

from cycles import Machine, Model, RETURN_MAGIC, Target, u32
from unicorn.arm_const import UC_ARM_REG_PC
from image_support import Checker, model_syscon, shared_offsets, short_enums


def nxp_baudrate(src: int, want: int) -> tuple[int, int, bool]:
    """NXP's USART_SetBaudRate search, transcribed: oversampling 15 down to 4, 3% allowed error.
    The console's driver; SWO has its own search (swo_rate)."""
    best_diff, best_osr, best_brg = 1 << 32, 0xF, (1 << 32) - 1
    allowed = (want // 100) * 3
    for osr in range(0xF, 3, -1):
        if osr <= 8 and best_diff <= allowed:
            break
        brg = (((src * 10) // ((osr + 1) * want)) - 5) // 10
        if brg > 0xFFFF:
            continue
        actual = src // ((osr + 1) * (brg + 1))
        diff = abs(actual - want)
        if diff < best_diff:
            best_diff, best_osr, best_brg = diff, osr, brg
    actual = src // ((best_osr + 1) * (best_brg + 1))
    return actual, best_osr, best_diff <= allowed


def swo_rate(clock: int, want: int) -> tuple[int, int, float]:
    """swo_uart_divisors in src/swo_ring.h: the rate, its oversampling and its error. For each
    oversampling only the two dividers either side of the ideal can be closest. The C is tested
    against an exhaustive search on the host (tools/swo_ring_test.c)."""
    periods = {}
    for o in range(5, 17):
        below = clock // (o * want)
        for d in (below, below + 1):
            if 1 <= d <= 65536:
                periods.setdefault(o * d, o)
    period = min(periods, key=lambda p: (abs(clock - want * p) / p, -max(o for o in range(5, 17) if p % o == 0)))
    oversampling = max(o for o in range(5, 17) if period % o == 0 and period // o <= 65536)
    return clock // period, oversampling, abs(clock - want * period) / period / want


FRG_LIMIT = 100_000_000  # UM11126 4.5.49
UART_LIMIT = 10_000_000  # LPC55S6x data sheet 7.26.3.4, asynchronous


def swo_clock(fro: int, main: int, want: int) -> tuple[int, int, int, float]:
    """swo_uart_clock in src/swo_ring.h: the function clock, the rate, its oversampling and its
    error. The first source within 0.5% of the rate, in order: the 96 MHz clock, the main clock
    through the fractional divider within its limit, then above it; with none that close, the
    closest of the three."""
    def best(clocks: list[int]) -> tuple[int, int, int, float] | None:
        found = [(f, *swo_rate(f, want)) for f in clocks]
        found = [t for t in found if t[3] <= 0.03]
        return min(found, key=lambda t: t[3]) if found else None

    outputs = [main * 256 // (256 + mult) for mult in range(256)]
    sources = [best([fro]), best([f for f in outputs if f <= FRG_LIMIT]), best([f for f in outputs if f > FRG_LIMIT])]
    close = next((t for t in sources if t and t[3] <= 0.005), None)
    found = close or min((t for t in sources if t), key=lambda t: t[3], default=None)
    return found if found else (0, 0, 0, 1.0)


def check_swo_baudrate(c: Checker, config: str, fro: int, main: int) -> None:
    """SWO_Baudrate clamps every request to SWO_UART_MAX_BAUDRATE and refuses a rate more than 3%
    from any it can make, so a maximum it cannot make fails every request at or above it. Which of
    NXP's limits the maximum passes is a note: docs/wires.md's "Past NXP's limits" is where a user
    reads it, and a change here belongs there too."""
    m = re.search(r"^#define\s+SWO_UART_MAX_BAUDRATE\s+(\d+)U?", open(config).read(), re.M)
    if not m:
        c.note("SWO_UART_MAX_BAUDRATE not found; the SWO rate not checked")
        return
    want = int(m.group(1))
    clock, actual, oversampling, error = swo_clock(fro, main, want)
    c.check(
        error <= 0.03,
        f"SWO's maximum of {want} Hz is {error * 100:.2f}% from anything the Flexcomm's clocks can"
        " produce, so every request at or above it fails",
    )
    past = ([f"the UART's {UART_LIMIT // 1_000_000} Mbit/s"] if want > UART_LIMIT else []) + (
        [f"the fractional divider's {FRG_LIMIT // 1_000_000} MHz"] if clock > FRG_LIMIT else [])
    c.note(f"SWO maximum {want / 1e6:g} MHz -> {actual / 1e6:g} MHz from {clock / 1e6:g} MHz,"
           f" {error * 100:.2f}% out, oversampling {oversampling}"
           + (f"; past {' and '.join(past)}" if past else ""))


# DMA0 and the consoles' Flexcomms. A descriptor may hold either alias of a FIFO.
DMA0_BASE, USART_BASES = 0x4008_2000, (0x4008_6000, 0x4008_7000)
SECURE_ALIAS = 0x1000_0000
DMA_XFERCFG_RX = 0x1 | 0x2 | 0x4 | 0x10 | (1 << 14) | (1023 << 16)  # CFGVALID RELOAD SWTRIG SETINTA DSTINC 1024
USART_FIFOCFG, USART_FIFOWR, USART_FIFORD = 0xE00, 0xE20, 0xE30
FIFOCFG_DMATX, FIFOCFG_DMARX = 1 << 12, 1 << 13
VCOM_RX_RING_BYTES = 4096


def check_console_dma(c: Checker, probe, name: str, count: int, table: int) -> None:
    """After dma0_init and vcom_init, DMA0 is on with its table in dap_shared, and each console's
    receive ring runs into its own buffer, round a circle of descriptors, and its send channel
    points at its UART, both with DMA requests on. USART_Init leaves the requests off and
    USART_Deinit turns them off, so a console that loses them receives nothing and reports no
    error. Console i is Flexcomm i on both boards with no jumper fitted. The channel enables are
    write-only, so the model cannot say whether they took."""
    def word(at: int) -> int:
        return int.from_bytes(probe.uc.mem_read(at, 4), "little")

    def same(a: int, b: int) -> bool:
        return (a & ~SECURE_ALIAS) == (b & ~SECURE_ALIAS)

    # The model maps the non-secure alias, which is the one the image's registers are at.
    dma = DMA0_BASE
    before = len(c.problems)
    c.check(word(dma) & 1, f"{name} board: DMA0 is not enabled")
    c.check(same(word(dma + 0x8), table), f"{name} board: DMA0's SRAMBASE is {word(dma + 0x8):#x}, not dap_shared.dma_table")
    for i in range(count):
        usart = USART_BASES[i]
        rx, tx = 4 + 2 * i, 5 + 2 * i
        entry_rx, entry_tx = table + 16 * rx, table + 16 * tx
        ring = probe.sym["vcom_rx_ring"] + VCOM_RX_RING_BYTES * i
        c.check(same(word(entry_rx + 4), usart + USART_FIFORD) and word(entry_rx + 8) == ring + 1023,
                f"{name} board: console {i}'s receive entry does not run from its FIFO into its ring")
        link, ends = word(entry_rx + 12), []
        segments = VCOM_RX_RING_BYTES // 1024
        for k in range(1, segments + 1):
            ends.append(word(link + 8))
            # Descriptor k raises INTA (bit 4) when k is even and INTB (bit 5) when odd (src/dma_ring.h).
            flag = 0x10 if k % segments % 2 == 0 else 0x20
            c.check(word(link) == (DMA_XFERCFG_RX & ~(0x4 | 0x10)) | flag and same(word(link + 4), usart + USART_FIFORD),
                    f"{name} board: console {i}'s ring descriptor at {link:#x} is not a reloading segment"
                    f" raising {'INTA' if flag == 0x10 else 'INTB'}")
            link = word(link + 12)
        c.check(link == word(entry_rx + 12) and ends == [ring + 1024 * (k + 2) - 1 for k in range(len(ends) - 1)] + [ring + 1023],
                f"{name} board: console {i}'s ring descriptors do not fill its ring in order and come round")
        c.check(word(dma + 0x400 + 0x10 * rx + 8) == DMA_XFERCFG_RX,
                f"{name} board: console {i}'s receive channel was not started as a ring of 1024-byte segments")
        c.check(same(word(entry_tx + 8), usart + USART_FIFOWR),
                f"{name} board: console {i}'s send entry does not write its FIFO")
        for channel in (rx, tx):
            c.check(word(dma + 0x400 + 0x10 * channel) & 1,
                    f"{name} board: DMA0 channel {channel} does not take requests from console {i}")
        fifocfg = word(usart + USART_FIFOCFG)
        c.check((fifocfg & (FIFOCFG_DMATX | FIFOCFG_DMARX)) == FIFOCFG_DMATX | FIFOCFG_DMARX,
                f"{name} board: console {i}'s UART has its DMA requests off, so DMA0 moves nothing")
    if len(c.problems) == before:
        c.note(f"after boot, {name} board: {count} console{'s' if count > 1 else ''} on DMA0, receive rings running")


def check_clocks(c: Checker, elf: str, request_slots: int) -> None:
    """Run the boot-time clock setup and read the clock each console's UART was set up with.

    This is the fix that would be invisible on the bench: the 96 MHz output of FRO192M is off out
    of reset and the board support never enables it, and FROHFDIV is halted as well, so a Flexcomm
    attached to FRO_HF_DIV gets nothing and a UART with no clock reports no error -- it just never
    reaches a baud rate. Running it against the register model says what the driver would read,
    and src/vcom.c keeps what it read for each console. On the plain board that is VCOM alone; on
    the Pro VCOM2 too, Flexcomm 1.
    """
    from vcom_checks import VCOM_BYTES

    offsets = shared_offsets(request_slots, "board", "dma_table", small_enums=short_enums(elf))
    board = offsets["board"]
    for name, kind, consoles in (("plain", 0, 1), ("Pro", 1, 2)):
        probe = Machine(elf, Target([]), restart_at=set(), model=Model())
        for symbol in ("board_clocks_init", "dma0_init", "vcom_init", "vcom", "vcom_count", "vcom_rx_ring"):
            if symbol not in probe.sym:
                c.note(f"{symbol} was inlined away; the console clocks not checked")
                return
        probe.uc.mem_write(probe.sym["dap_shared"] + board, bytes([kind]))
        for port in range(2):
            probe.uc.mem_write(0x40086ff8 + port * 4096, u32(0x10))  # USART present
        model_syscon(probe)
        probe.call("board_clocks_init")
        probe.call("dma0_init", timeout_insns=100_000)
        probe.call("vcom_init", timeout_insns=1_000_000)
        if not c.check(probe.uc.reg_read(UC_ARM_REG_PC) == RETURN_MAGIC,
                       f"{name} board: vcom_init did not return; a driver waits on a register the model lacks"):
            continue
        count = int.from_bytes(probe.uc.mem_read(probe.sym["vcom_count"], 4), "little")
        if not c.check(count == consoles, f"{name} board: {count} consoles started, wanted {consoles}"):
            continue
        # SWO's Flexcomm is CPU 1's and attaches to the same FRO_HF_DIV, so this is its check too.
        clocks = [int.from_bytes(probe.uc.mem_read(probe.sym["vcom"] + VCOM_BYTES * i + 4, 4), "little") for i in range(count)]
        for i, clock in enumerate(clocks):
            c.check(
                clock == 96_000_000,
                f"{name} board: console {i} has {clock} Hz; its fractional divider is not back to one",
            )
        c.note(f"after boot, {name} board: console Flexcomms at {', '.join(f'{k / 1e6:g}' for k in clocks)} MHz, "
               "from the FRO_HF_DIV SWO uses as well")
        check_console_dma(c, probe, name, count, probe.sym["dap_shared"] + offsets["dma_table"])

    # What a host can actually ask a console for. The driver accepts anything within 3%, which
    # leaves a link no room for the other end's error, so check the rates against a tighter bound.
    console = 96_000_000
    worst = max(
        (abs(nxp_baudrate(console, r)[0] - r) / r, r) for r in (9600, 115200, 921600, 1_000_000, 3_000_000)
    )
    c.check(
        worst[0] < 0.01,
        f"the console is {worst[0] * 100:.2f}% out at {worst[1]} baud, which leaves a link nothing",
    )
    c.note(f"console baud error at worst {worst[0] * 100:.2f}%, at {worst[1]}")
