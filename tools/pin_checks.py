"""The pins a vendor command drives or reads: DIO (0x8E), the Pro's target supply (0x8F) and its analog
input (0x86, 0x90)."""

from cycles import Machine, Model, ORDINARY_GPIO, Target, symbols
from image_support import BOARD_PRO, Checker, IOCON, shared_offsets, short_enums


# The Pro's DIO pins (src/dio.c): DIO0 to DIO3, then IO_DIR1 and IO_DIR2, as (port, pin), and the
# direction pin each DIO pin's translator takes.
DIO_PINS = ((0, 20), (0, 26), (1, 2), (1, 3), (1, 1), (1, 25))
DIO_DIR_OF = (4, 4, 4, 5)
CAP_DIO = 1 << 6
CAP_TARGET_POWER = 1 << 7
EXT_CAP_DIO_AUX = 1 << 6
EXT_CAP_MARKS = 1 << 7
EXT_CAP_CAPTURE_ID = 1 << 8
EXT_CAP_DIO_STREAM = 1 << 10
# The ordinary GPIO's port-wide registers, which the hook below sees: SET, CLR, NOT, DIRSET, DIRCLR,
# DIRNOT, one word per port each.
GPIO_PORT_REGS = {0x2200: "SET", 0x2280: "CLR", 0x2300: "NOT", 0x2380: "DIRSET", 0x2400: "DIRCLR", 0x2480: "DIRNOT"}


def watch_gpio_ports(probe, store) -> None:
    """Calls store(address, value) for each store to the ordinary GPIO's port registers. The page
    becomes MMIO over its own bytes rather than taking a write hook: under a write hook unicorn
    2.1.4 ran an instruction at a 1 KiB boundary after an IT block's conditional store as if it
    were still conditional, and dio_set's GPIO stores are all conditional."""
    page = ORDINARY_GPIO + 0x2000
    memory = bytearray(probe.uc.mem_read(page, 0x1000))
    probe.uc.mem_unmap(page, 0x1000)

    def read(uc, offset, size, user) -> int:
        return int.from_bytes(memory[offset:offset + size], "little")

    def write(uc, offset, size, value, user) -> None:
        memory[offset:offset + size] = value.to_bytes(size, "little")
        if min(GPIO_PORT_REGS) - 0x2000 <= offset < max(GPIO_PORT_REGS) + 0x80 - 0x2000:
            store(page + offset, value)

    probe.uc.mmio_map(page, 0x1000, read, None, write, None)


class DioPins:
    """Every store to the ordinary GPIO's port registers, replayed onto the DIO pins: each pin's
    translator input (A) and header (B) level after each store. A is driven by the probe's pin while
    it is an output, by the translator from the header while its direction pin is low, and otherwise
    keeps its level; the header follows A while the direction pin is high and is the target's ("z")
    otherwise. A direction pin is high only as an output with its latch set: the pull-down holds it
    low as an input."""

    def __init__(self, probe) -> None:
        self.latch = [0, 0]
        self.dir = [0, 0]
        self.stores: list[tuple[str, int, int]] = []
        self.a = ["z"] * 4
        self.header = ["z"] * 4
        self.moves = [0] * 4
        self.fights: list[str] = []
        watch_gpio_ports(probe, self._store)

    def bit(self, words: list[int], index: int) -> int:
        port, pin = DIO_PINS[index]
        return (words[port] >> pin) & 1

    def _store(self, address: int, value: int) -> None:
        offset = address - ORDINARY_GPIO
        reg, port = GPIO_PORT_REGS.get(offset & ~0x7F, "?"), (offset & 0x7F) // 4
        self.stores.append((reg, port, value))
        if port > 1 or reg not in ("SET", "CLR", "DIRSET", "DIRCLR"):
            self.fights.append(f"{reg}[{port}] {value:#x}")
            return
        words = self.latch if reg in ("SET", "CLR") else self.dir
        words[port] = words[port] | value if reg in ("SET", "DIRSET") else words[port] & ~value
        for n in range(4):
            toward_header = self.bit(self.dir, DIO_DIR_OF[n]) and self.bit(self.latch, DIO_DIR_OF[n])
            driving = self.bit(self.dir, n)
            if driving and not toward_header:
                self.fights.append(f"DIO{n}: the probe and the translator both drive A after {reg}[{port}]")
            self.a[n] = str(self.bit(self.latch, n)) if driving else "z" if not toward_header else self.a[n]
            header = self.a[n] if toward_header else "z"
            if header != self.header[n]:
                self.moves[n] += 1
                self.header[n] = header

    def step(self) -> None:
        self.stores.clear()
        self.moves = [0] * 4
        self.fights.clear()


# J8 on the plain board (src/dio.c): DIO0 to DIO3 are PIO1_0 to PIO1_3, wired straight to the pads.
J8_PINS = ((1, 0), (1, 1), (1, 2), (1, 3))


class J8Pins:
    """Every store to the ordinary GPIO's port registers, replayed onto J8: each pad is its pin's
    latch while the pin is an output and the target's ("z") otherwise. A store that reaches any pin
    but J8's is a stray."""

    def __init__(self, probe) -> None:
        self.latch = 0
        self.dir = 0
        self.stores: list[tuple[str, int, int]] = []
        self.strays: list[str] = []
        self.header = ["z"] * 4
        self.moves = [0] * 4
        watch_gpio_ports(probe, self._store)

    def _store(self, address: int, value: int) -> None:
        offset = address - ORDINARY_GPIO
        reg, port = GPIO_PORT_REGS.get(offset & ~0x7F, "?"), (offset & 0x7F) // 4
        self.stores.append((reg, port, value))
        if port != 1 or value & ~0x0F or reg not in ("SET", "CLR", "DIRSET", "DIRCLR"):
            self.strays.append(f"{reg}[{port}] {value:#x}")
            return
        if reg in ("SET", "CLR"):
            self.latch = self.latch | value if reg == "SET" else self.latch & ~value
        else:
            self.dir = self.dir | value if reg == "DIRSET" else self.dir & ~value
        for n in range(4):
            header = str(self.latch >> n & 1) if self.dir >> n & 1 else "z"
            if header != self.header[n]:
                self.moves[n] += 1
                self.header[n] = header

    def step(self) -> None:
        self.stores.clear()
        self.strays.clear()
        self.moves = [0] * 4


def check_j8_dio(c: Checker, elf: str, request_slots: int) -> None:
    """The plain board's DIO pins on J8: inputs pulled down from boot, each pin turned on its own,
    each pad moving at most once a command and no other pin stored to."""
    offsets = shared_offsets(request_slots, "board", "jumpers", "led_sio", small_enums=short_enums(elf))
    probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())
    shared = probe.sym["dap_shared"]
    probe.uc.mem_write(shared + offsets["board"], bytes([0]))
    probe.call("board_debug_pins_init")
    pins = J8Pins(probe)
    probe.call("dio_init")
    iocon = [int.from_bytes(probe.uc.mem_read(IOCON + 4 * (32 * port + pin), 4), "little") for port, pin in J8_PINS]
    # IOCON: function 0, MODE 1 (pull-down), digital.
    c.check(all(v & 0x13F == 0x110 for v in iocon), f"plain: J8's pins are not pulled-down digital GPIO: "
            f"IOCON {[hex(v) for v in iocon]}")
    c.check(pins.dir == 0 and pins.header == ["z"] * 4 and not pins.strays,
            f"plain: dio_init left J8 {pins.header}, directions {pins.dir:#x}, strays {pins.strays}")
    info = probe.command(bytes([0x82]))
    flags = info[7]
    extended = int.from_bytes(info[14 + info[8]:18 + info[8]], "little")
    c.check(bool(flags & CAP_DIO), f"plain: vendor 0x82 flags {flags:#04x} lack the DIO pins")
    c.check(bool(extended & EXT_CAP_DIO_AUX), f"plain: vendor 0x82 extended {extended:#x} lacks DIO on Verge Aux")
    c.check(bool(extended & EXT_CAP_DIO_STREAM), f"plain: vendor 0x82 extended {extended:#x} lacks DIO streams")
    c.check(not extended & (EXT_CAP_MARKS | EXT_CAP_CAPTURE_ID),
            f"plain: vendor 0x82 extended {extended:#x} claims markers or capture identity without energy capture")

    def dio(mask: int, outputs: int, levels: int) -> tuple[bool, list[int]]:
        pins.step()
        reply = probe.command(bytes([0x8E, mask, outputs, levels]))
        return reply[1] == 0, [reply[2], reply[3], reply[5], *reply[6:]]

    # (mask, outputs, levels), whether it is taken, outputs and latch after it, and the pins DIO has.
    steps = (
        ((0x00, 0x00, 0x00), True, 0x00, 0x00, 0x0F),
        ((0x10, 0x10, 0x10), False, 0x00, 0x00, 0x0F),  # no DIO4
        ((0x01, 0x01, 0x01), True, 0x01, 0x01, 0x0F),  # one pin alone: each is its own group
        ((0x02, 0x02, 0x00), True, 0x03, 0x01, 0x0F),
        ((0x0C, 0x08, 0x0C), True, 0x0B, 0x0D, 0x0F),  # DIO2's level set while it stays an input
        ((0x04, 0x04, 0x04), True, 0x0F, 0x0D, 0x0F),
        ((0x0F, 0x02, 0x02), True, 0x02, 0x02, 0x0F),
    )
    for request, taken, outputs, latch, have in steps:
        ok, state = dio(*request)
        want = [outputs, latch, have, 4, 0x01, 0x02, 0x04, 0x08]
        c.check(ok == taken and state == want, f"plain: vendor 0x8E {bytes(request).hex()} answered {ok}, "
                f"{[hex(v) for v in state]}; wanted {taken}, {[hex(v) for v in want]}")
        headers = ["z" if not outputs >> n & 1 else str(latch >> n & 1) for n in range(4)]
        c.check(not pins.strays and max(pins.moves) <= 1 and pins.header == headers and (taken or not pins.stores),
                f"plain: vendor 0x8E {bytes(request).hex()} left J8 {pins.header} (wanted {headers}), moved it "
                f"{pins.moves} times, strays {pins.strays or 'none'}, stores {pins.stores}")

    c.note("DIO on J8: pulled-down inputs from boot, each pin its own group, no stray store or double move")


def check_dio(c: Checker, elf: str, request_slots: int) -> None:
    """Vendor 0x8E drives the DIO pins: the Pro's, below, and the plain board's on J8
    (check_j8_dio). Refused, and no pin stored to, on an on-board MCU-Link and on a Pro with J15
    fitted. On the Pro it turns a group round whole or not at all, the probe and a translator never
    drive the same line, each header moves at most once a command, and every reply carries the
    state and the groups."""
    if "dio_init" not in symbols(elf):
        c.problems.append("no dio_init symbol, so the DIO pins' setup cannot be run")
        return
    check_j8_dio(c, elf, request_slots)
    offsets = shared_offsets(request_slots, "board", "jumpers", "led_sio", "energy_available", small_enums=short_enums(elf))
    for name, board, jumpers in (("on-board", 2, 0), ("Pro", BOARD_PRO, 0), ("Pro with J15", BOARD_PRO, 4)):
        probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())
        shared = probe.sym["dap_shared"]
        probe.uc.mem_write(shared + offsets["board"], bytes([board]))
        probe.uc.mem_write(shared + offsets["jumpers"], bytes([jumpers]))
        probe.call("board_debug_pins_init")
        pins = DioPins(probe)
        probe.call("dio_init")
        iocon = [int.from_bytes(probe.uc.mem_read(IOCON + 4 * (32 * port + pin), 4), "little") for port, pin in DIO_PINS]
        info = probe.command(bytes([0x82]))
        flags = info[7]
        extended = int.from_bytes(info[14 + info[8]:18 + info[8]], "little")

        def dio(mask: int, outputs: int, levels: int) -> tuple[bool, list[int]]:
            pins.step()
            reply = probe.command(bytes([0x8E, mask, outputs, levels]))
            return reply[1] == 0, [reply[2], reply[3], reply[5], *reply[6:]]

        if name != "Pro":
            c.check(not any(iocon) and not pins.stores,
                    f"{name} board: the DIO pins were set up: IOCON {[hex(v) for v in iocon]}, stores {pins.stores}")
            c.check(not flags & CAP_DIO, f"{name} board: vendor 0x82 claims the DIO pins")
            c.check(not extended & EXT_CAP_DIO_AUX, f"{name} board: vendor 0x82 claims the DIO pins on Verge Aux")
            c.check(not extended & EXT_CAP_DIO_STREAM, f"{name} board: vendor 0x82 claims DIO streams")
            c.check(not extended & EXT_CAP_MARKS, f"{name} board: vendor 0x82 claims markers without energy capture")
            c.check(not extended & EXT_CAP_CAPTURE_ID, f"{name} board: vendor 0x82 claims capture identity")
            ok, state = dio(0x0F, 0x0F, 0x0F)
            c.check(not ok and state == [0, 0, 0, 0] and not pins.stores,
                    f"{name} board: vendor 0x8E answered {ok}, {state}, stores {pins.stores}")
            continue
        c.check(all(v & 0x13F == 0x100 for v in iocon), f"{name}: the DIO pins are not plain digital GPIO: "
                f"IOCON {[hex(v) for v in iocon]}")
        c.check(not pins.fights and pins.dir[1] & 0x2000002 == 0x2000002 and not pins.latch[1] & 0x2000002
                and all(not pins.bit(pins.dir, n) for n in range(4)),
                f"{name}: dio_init left the directions {pins.dir}, latches {pins.latch}: {pins.fights}")
        c.check(bool(flags & CAP_DIO), f"{name}: vendor 0x82 flags {flags:#04x} lack the DIO pins")
        c.check(bool(extended & EXT_CAP_DIO_AUX), f"{name}: vendor 0x82 extended {extended:#x} lacks DIO on Verge Aux")
        # A Pro records its DIO pins beside energy capture where it has it, and in a DIO stream where
        # it does not.
        for energy in (0, 1):
            probe.uc.mem_write(probe.sym["dap_shared"] + offsets["energy_available"], bytes([energy]))
            info = probe.command(bytes([0x82]))
            streams = bool(int.from_bytes(info[14 + info[8]:18 + info[8]], "little") & EXT_CAP_DIO_STREAM)
            c.check(streams != bool(energy), f"{name} with energy capture {energy}: vendor 0x82 says DIO streams {streams}")
        probe.uc.mem_write(probe.sym["dap_shared"] + offsets["energy_available"], b"\x00")
        # (mask, outputs, levels), whether it is taken, and outputs, latch and the LED after it.
        steps = (
            ((0x00, 0x00, 0x00), True, 0x00, 0x00, 0),
            ((0x01, 0x01, 0x01), False, 0x00, 0x00, 0),  # DIO0 alone splits its group
            ((0x10, 0x10, 0x10), False, 0x00, 0x00, 0),  # no DIO4
            ((0x07, 0x07, 0x05), True, 0x07, 0x05, 1),
            ((0x01, 0x00, 0x00), False, 0x07, 0x05, 1),  # DIO0 back alone splits it too
            ((0x08, 0x08, 0x08), True, 0x0F, 0x0D, 1),
            ((0x02, 0x02, 0x02), True, 0x0F, 0x0F, 1),  # a level alone, the group staying out
            ((0x0F, 0x07, 0x02), True, 0x07, 0x02, 1),  # DIO3 in while the others change level
            ((0x0F, 0x08, 0x08), True, 0x08, 0x08, 1),  # both groups turned at once
            ((0x0F, 0x00, 0x00), True, 0x00, 0x00, 0),
        )
        for request, taken, outputs, latch, lit in steps:
            ok, state = dio(*request)
            sio = probe.uc.mem_read(shared + offsets["led_sio"], 1)[0]
            want = [outputs, latch, 0x0F, 2, 0x07, 0x08]
            c.check(ok == taken and state == want and sio == lit,
                    f"{name}: vendor 0x8E {bytes(request).hex()} answered {ok}, {[hex(v) for v in state]}, SIO LED {sio}; "
                    f"wanted {taken}, {[hex(v) for v in want]}, {lit}")
            headers = ["z" if not outputs >> n & 1 else str(latch >> n & 1) for n in range(4)]
            c.check(not pins.fights and max(pins.moves) <= 1 and pins.header == headers and (taken or not pins.stores),
                    f"{name}: vendor 0x8E {bytes(request).hex()} left headers {pins.header} (wanted {headers}), "
                    f"moved them {pins.moves} times, {pins.fights or 'no fights'}, stores {pins.stores}")
        # SPI's stamp for the edge gap (src/dio.c): taken while CPU 0 has seen every earlier transfer,
        # kept while it lags (the pins have been off since then), and none before an energy capture
        # has clocked CTimer 4, which is then not read.
        spi = shared_offsets(request_slots, "dio_spi_turns", "dio_spi_stamp", "dio_spi_seen", small_enums=short_enums(elf))
        word = lambda name, value: probe.uc.mem_write(shared + spi[name], value.to_bytes(4, "little"))
        read = lambda name: int.from_bytes(probe.uc.mem_read(shared + spi[name], 4), "little")
        stamps = []
        for timer_on, tc, caught_up in ((True, 0x100, True), (True, 0x900, False), (True, 0x2000, True),
                                        (False, 0x3000, True)):
            probe.uc.mem_write(AHBCLKCTRL2, (AHBCLKCTRL2_TIMER4 if timer_on else 0).to_bytes(4, "little"))
            probe.uc.mem_write(CTIMER4_TC, tc.to_bytes(4, "little"))
            if caught_up:
                word("dio_spi_seen", read("dio_spi_turns"))
            began = probe.call("dio_spi_begin") & 0xFF
            stamps.append((began, read("dio_spi_stamp")))
            probe.call("dio_spi_end")
        c.check(stamps == [(1, 0x100), (1, 0x100), (1, 0x2000), (1, 0)],
                f"{name}: SPI's stamps (taken, stamp) for a fresh, a lagging, a caught-up and an unclocked start: "
                f"{[(t, hex(v)) for t, v in stamps]}")
    c.note("DIO: vendor 0x8E on the Pro and J8 only, J15 honoured, groups turned whole without a fight or a double move, "
           "state and groups in every reply; SPI's gap stamp kept while CPU 0 lags, unread before a capture")


def check_target_power(c: Checker, elf: str, request_slots: int) -> None:
    """The Pro's switched supply defaults off; other boards leave P0_8 alone."""
    if "target_power_init" not in symbols(elf):
        c.problems.append("no target_power_init symbol, so the Pro's supply setup cannot be run")
        return

    offsets = shared_offsets(request_slots, "board", small_enums=short_enums(elf))["board"]
    mask = 1 << 8
    for name, board in (("plain", 0), ("on-board", 2), ("Pro", BOARD_PRO)):
        probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())
        probe.uc.mem_write(probe.sym["dap_shared"] + offsets, bytes([board]))
        probe.call("board_debug_pins_init")
        stores = []

        def record(address: int, value: int) -> None:
            offset = address - ORDINARY_GPIO
            reg = GPIO_PORT_REGS.get(offset & ~0x7F, "?")
            stores.append((reg, (offset & 0x7F) // 4, value))

        watch_gpio_ports(probe, record)
        probe.call("target_power_init")
        if board == BOARD_PRO:
            pin = int.from_bytes(probe.uc.mem_read(IOCON + 4 * 8, 4), "little")
            want_pin = 0x100  # GPIO function, no pull, digital input buffer.
            c.check(stores == [("CLR", 0, mask), ("DIRSET", 0, mask)]
                    and pin == want_pin,
                    f"{name}: supply init stores {stores}, P0_8 mode {pin:#x}")
            info = probe.command(bytes([0x82]))
            c.check(bool(info[7] & CAP_TARGET_POWER), f"{name}: vendor 0x82 lacks target supply capability")
            steps = ((2, 0, 0, None), (1, 0, 1, ("SET", 0, mask)),
                     (1, 0, 1, ("SET", 0, mask)), (2, 0, 1, None),
                     (0, 0, 0, ("CLR", 0, mask)), (3, 0xFF, 0, None))
            for mode, status, state, store in steps:
                before = len(stores)
                reply = probe.command(bytes([0x8F, mode]))
                c.check(reply == bytes([0x8F, status, state]),
                        f"{name}: vendor 0x8F mode {mode} answered {reply.hex()}")
                added = stores[before:]
                want = [] if store is None else [store]
                c.check(added == want,
                        f"{name}: vendor 0x8F mode {mode} wrote {added}, wanted {want}")
        else:
            c.check(not stores, f"{name}: setup touched the absent supply: {stores}")
            info = probe.command(bytes([0x82]))
            c.check(not info[7] & CAP_TARGET_POWER, f"{name}: vendor 0x82 claims target supply")
            reply = probe.command(bytes([0x8F, 1]))
            c.check(reply == bytes([0x8F, 0xFF, 0]) and not stores,
                    f"{name}: vendor 0x8F answered {reply.hex()}, stores {stores}")

    c.note("target supply: Pro-only P0_8 control starts disabled; unsupported boards leave it untouched")


def check_analog_input(c: Checker, elf: str, request_slots: int) -> None:
    """PIO1_0, the Pro's analog input, is an analog pin there. Elsewhere the energy setup leaves it
    alone: the plain board's J8 has it as DIO0."""
    if "energy_monitor_init" not in symbols(elf):
        c.problems.append("no energy_monitor_init symbol, so the analog input's setup cannot be run")
        return
    offset = shared_offsets(request_slots, "board", small_enums=short_enums(elf))["board"]
    before = 0x5A5
    for name, board in (("plain", 0), ("on-board", 2), ("Pro", BOARD_PRO)):
        probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())
        probe.uc.mem_write(probe.sym["dap_shared"] + offset, bytes([board]))
        probe.call("board_debug_pins_init")
        probe.uc.mem_write(IOCON + 4 * 32, before.to_bytes(4, "little"))
        outputs = []

        def record(address: int, value: int) -> None:
            register = GPIO_PORT_REGS.get((address - ORDINARY_GPIO) & ~0x7F)
            if register in ("DIRSET", "DIRNOT") and (address & 0x7F) // 4 == 1:
                outputs.append(value & 1)

        watch_gpio_ports(probe, record)
        probe.call("energy_monitor_init")
        pin = int.from_bytes(probe.uc.mem_read(IOCON + 4 * 32, 4), "little")
        # Function 0, no pull, the digital buffer off (DIGIMODE, bit 8) and the analog switch closed
        # (ASW, bit 10; silicon revision 1B, UM11126 Table 337).
        want = 0x400 if board == BOARD_PRO else before
        c.check(pin == want and not any(outputs), f"{name}: PIO1_0's mode is {pin:#x}, wanted {want:#x}; driven {outputs}")
    c.note("analog input: PIO1_0 is an analog pin on a Pro, and the energy setup leaves it alone elsewhere")


# nRESET and the direction pin of its buffer, on the debug port (src/board_pins.h).
RESET_PIN = 19
RESET_TXEN_PIN = 13
CAP_FRAMING = 0x02  # vendor 0x82's flag byte: an OScan format is framing


def check_nreset(c: Checker, elf: str) -> None:
    """nRESET is open-drain: the probe pulls it low or lets it go, and no store along the way drives
    it high or passes an input's level through the buffer. Every kind of connect leaves it as the
    host set it, and a disconnect lets it go."""
    probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())
    probe.call("board_debug_pins_init")

    def line() -> str:
        if not (probe.dir >> RESET_TXEN_PIN) & 1 or not (probe.level >> RESET_TXEN_PIN) & 1:
            return "let go"
        if not (probe.dir >> RESET_PIN) & 1:
            return "an input passed through"
        return "high" if (probe.level >> RESET_PIN) & 1 else "low"

    step = ["board_debug_pins_init"]
    driven: list[str] = []
    apply = probe._gpio_store

    def store(offset: int, value: int) -> bool:
        applied = apply(offset, value)
        if line() in ("high", "an input passed through"):
            driven.append(f"{line()} in {step[0]}, after a store to {offset:#x}")
        return applied

    probe._gpio_store = store
    c.check(line() == "let go", f"nRESET {line()} after board_debug_pins_init, wanted let go")

    def pins(level: int) -> bytes:
        return bytes([0x10, level, 0x80, 0, 0, 0, 0])  # DAP_SWJ_Pins: nRESET alone, no wait

    framing = None
    steps = (
        ("DAP_Connect(1)", bytes([0x02, 1]), bytes([0x02, 1]), "let go"),
        ("DAP_SWJ_Pins nRESET low", pins(0x00), None, "low"),
        ("DAP_Connect(1) with nRESET held", bytes([0x02, 1]), bytes([0x02, 1]), "low"),
        ("DAP_Connect(2) with nRESET held", bytes([0x02, 2]), bytes([0x02, 2]), "low"),
        ("DAP_SWJ_Pins nRESET high", pins(0x80), None, "let go"),
        ("DAP_Connect(2)", bytes([0x02, 2]), bytes([0x02, 2]), "let go"),
        ("DAP_Disconnect", bytes([0x03]), bytes([0x03, 0]), "let go"),
        ("vendor 0x95 OScan1, disconnected", bytes([0x95, 9]), bytes([0x95, 0]), "let go"),
        ("DAP_SWJ_Pins nRESET low, disconnected", pins(0x00), None, "low"),
        ("DAP_Connect(3) with nRESET held", bytes([0x02, 3]), bytes([0x02, 3]), "low"),
        ("DAP_Disconnect with nRESET held", bytes([0x03]), bytes([0x03, 0]), "let go"),
    )
    for name, request, want_reply, want in steps:
        step[0] = name
        reply = probe.command(request)
        if want_reply is not None:
            c.check(reply == want_reply, f"{name} answered {reply.hex()}, wanted {want_reply.hex()}")
        c.check(line() == want, f"nRESET {line()} after {name}, wanted {want}")
        if name.startswith("DAP_Connect(3)"):
            step[0] = "vendor 0x82"
            framing = bool(probe.command(bytes([0x82]))[7] & CAP_FRAMING)
    c.check(framing is True, "DAP_Connect(3) did not start framing, so the cJTAG connect was not the one checked")
    c.check(not driven, "the probe drove nRESET: " + "; ".join(driven))
    c.note(f"nRESET: open-drain through {len(steps)} commands, every connect leaving it as the host set it")


AHBCLKCTRL2, AHBCLKCTRL2_TIMER4, CTIMER4_TC = 0x40000208, 1 << 22, 0x4002A008
