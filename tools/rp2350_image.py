# /// script
# requires-python = ">=3.11"
# dependencies = ["unicorn", "capstone", "pyelftools"]
# ///
"""Run the image for Verge's own probe design, and use it as a computer would.

tools/rp2350_sim.py runs both cores. Here a USB host enumerates the probe and sends CMSIS-DAP commands to
two SWD targets, whose power, and the host itself, go away at bad moments. While any of it runs, no wire
of a target may be driven without that target's power, and its reset may never be driven high on target 1
(src/rp2350/board.h).

    uv run tools/rp2350_image.py build-rp2350/verge_rp2350.elf [--only NAME]
"""

import argparse
import concurrent.futures
import itertools
import os
import pathlib
import struct
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from elftools.elf.elffile import ELFFile  # noqa: E402

from rp2350_sim import HARD_FAULT, Chip, SwDp  # noqa: E402

# src/rp2350/board.h
SWCLK, SWDIO, RESET, POWER, CONSOLE_TX = (2, 10), (3, 11), (1, 9), (6, 14), (4, 12)
BUTTON = 18
UART_OF = (1, 0)
DPIDR = (0x6BA0_2477, 0x4C01_3477)
AVAILABLE, FULL, STALL, PID = 1 << 10, 1 << 15, 1 << 11, 1 << 13


class Host:
    """A computer on the other end of the cable."""

    def __init__(self, chip: Chip):
        self.chip = chip
        self.toggle: dict[tuple[int, bool], int] = {}

    def _word(self, at: int) -> int:
        return struct.unpack("<I", bytes(self.chip.dpram[at : at + 4]))[0]

    def _control_at(self, endpoint: int, inward: bool) -> int:
        return 0x80 + 8 * endpoint + (0 if inward else 4)

    def _buffer_at(self, endpoint: int, inward: bool) -> int:
        if endpoint == 0:
            return 0x100
        control = self._word(8 * endpoint + (0 if inward else 4))
        assert control >> 31, f"endpoint {endpoint} is not enabled"
        assert not control >> 30 & 1, f"endpoint {endpoint} uses both its buffers, which the model doesn't have"
        return control & 0xFFC0

    def _finish(self, endpoint: int, inward: bool, control: int) -> None:
        at = self._control_at(endpoint, inward)
        self.chip.dpram[at : at + 4] = struct.pack("<I", control)
        self.chip.buffer_status |= 1 << 2 * endpoint + (not inward)
        self.toggle[endpoint, inward] = 1 - self.toggle.get((endpoint, inward), 0)

    def _check_toggle(self, endpoint: int, inward: bool, control: int) -> None:
        want = self.toggle.get((endpoint, inward), 0)
        assert bool(control & PID) == bool(want), f"endpoint {endpoint} {'IN' if inward else 'OUT'}: DATA{1 - want}, wanted DATA{want}"

    def take(self, endpoint: int) -> bytes | None:
        """One IN packet, if the probe has one."""
        control = self._word(self._control_at(endpoint, True))
        if control & (AVAILABLE | FULL) != AVAILABLE | FULL:
            return None
        self._check_toggle(endpoint, True, control)
        at, length = self._buffer_at(endpoint, True), control & 0x3FF
        data = bytes(self.chip.dpram[at : at + length])
        self._finish(endpoint, True, control & ~(AVAILABLE | FULL))
        return data

    def give(self, endpoint: int, data: bytes) -> bool:
        """One OUT packet, if the probe takes it."""
        control = self._word(self._control_at(endpoint, False))
        if control & (AVAILABLE | FULL) != AVAILABLE:
            return False
        assert len(data) <= control & 0x3FF, f"{len(data)} bytes for a buffer of {control & 0x3FF}"
        self._check_toggle(endpoint, False, control)
        at = self._buffer_at(endpoint, False)
        self.chip.dpram[at : at + len(data)] = data
        self._finish(endpoint, False, control & ~(AVAILABLE | 0x3FF) | FULL | len(data))
        return True

    def _stalled(self, inward: bool) -> bool:
        return bool(self._word(self._control_at(0, inward)) & STALL)

    def _answer(self, what: str) -> bytes | None:
        """The next IN packet of a control transfer. None if the probe stalls it."""
        def ready():
            packet = self.take(0)
            return (packet,) if packet is not None else (None,) if self._stalled(True) else False

        return self.chip.run_until(ready, what)[0]

    def control(self, kind: int, request: int, value: int = 0, index: int = 0, length: int = 0, data: bytes = b"") -> bytes | None:
        """A control transfer. None if the probe stalls it."""
        chip = self.chip
        for inward in (True, False):  # a setup packet ends a stall, and the data after it is DATA1
            at = self._control_at(0, inward)
            chip.dpram[at : at + 4] = struct.pack("<I", self._word(at) & ~(STALL | AVAILABLE | FULL))
            self.toggle[0, inward] = 1
        chip.dpram[0:8] = struct.pack("<BBHHH", kind, request, value, index, length or len(data))
        chip.usb[chip.SIE_STATUS] = chip.usb.get(chip.SIE_STATUS, 0) | chip.SETUP_REC
        got = b""
        if kind & 0x80:
            while True:
                packet = self._answer(f"data of request {request:#x}")
                if packet is None:
                    return None
                got += packet
                if len(packet) < 64 or len(got) == length:
                    break
            self.toggle[0, False] = 1
            chip.run_until(lambda: self.give(0, b""), "the status stage")
            return got
        if data:
            if chip.run_until(lambda: self.give(0, data) or (self._stalled(False) and "stalled"), "the data stage") == "stalled":
                return None
        self.toggle[0, True] = 1
        return self._answer(f"the status stage of request {request:#x}")

    def bus_reset(self) -> None:
        self.toggle.clear()
        self.chip.usb[self.chip.SIE_STATUS] = self.chip.BUS_RESET
        self.chip.run(12)

    def connect(self) -> None:
        """What a computer does first, up to the configuration."""
        chip = self.chip
        chip.run_until(lambda: chip.usb.get(chip.SIE_CTRL, 0) >> 16 & 1, "the pull-up that shows the probe")
        self.bus_reset()
        self.device = self.control(0x80, 6, 0x0100, 0, 18)
        assert self.control(0, 5, 42) == b"", "the address was refused"
        chip.run_until(lambda: chip.usb[chip.ADDRESS] & 0x7F == 42, "the address taken", turns=50)
        head = self.control(0x80, 6, 0x0200, 0, 9)
        self.configuration = self.control(0x80, 6, 0x0200, 0, struct.unpack_from("<H", head, 2)[0])
        assert self.control(0, 9, 1) == b"", "the configuration was refused"
        chip.run(3)

    def string(self, index: int) -> str:
        raw = self.control(0x80, 6, 0x0300 | index, 0x0409, 255)
        assert raw[0] == len(raw) and raw[1] == 3, f"string {index}: {raw.hex()}"
        return raw[2:].decode("utf-16-le")

    # -- CMSIS-DAP ------------------------------------------------------------------------------------
    def ask(self, target: int, *requests: bytes) -> list[bytes]:
        """Sends all of them as fast as the probe takes them, and collects the replies. Each answers the
        command it should."""
        waiting, replies = list(requests), []

        def step() -> bool:
            if waiting and self.give(1 + target, waiting[0]):
                waiting.pop(0)
            reply = self.take(1 + target)
            if reply is not None:
                replies.append(reply)
            return len(replies) == len(requests)

        self.chip.run_until(step, f"replies to {len(requests)} commands on target {target + 1}")
        assert [reply[0] for reply in replies] == [request[0] for request in requests], f"replies {[reply.hex() for reply in replies]}"
        return replies

    def info(self, target: int, which: int) -> bytes:
        reply = self.ask(target, bytes([0, which]))[0]
        return reply[2 : 2 + reply[1]]

    def attach(self, target: int, clock: int) -> int | None:
        """Connects as a debugger does. Returns DPIDR, or None if the probe refused."""
        if self.ask(target, bytes([2, 1]))[0] != b"\x02\x01":
            return None
        self.ask(target, b"\x11" + struct.pack("<I", clock))
        reply = self.identify(target)
        return reply[1][0] if reply[0] == 1 else 0

    def identify(self, target: int) -> tuple[int, list[int], int]:
        """The switch to SWD, a line reset, and the read of DPIDR."""
        ones = bytes([0x12, 56]) + b"\xff" * 7
        self.ask(target, ones, bytes([0x12, 16, 0x9E, 0xE7]), ones, bytes([0x12, 8, 0]))
        return self.transfer(target, [(2, None)])

    def transfer(self, target: int, steps: list[tuple[int, int | None]]) -> tuple[int, list[int], int]:
        """DAP_Transfer. Each step is a request byte and, for a write, its word. The last acknowledge, the
        words read, and how many steps ran."""
        request = bytes([5, 0, len(steps)])
        for byte, word in steps:
            request += bytes([byte]) + (struct.pack("<I", word) if word is not None else b"")
        reply = self.ask(target, request)[0]
        words = (len(reply) - 3) // 4
        return reply[2], list(struct.unpack_from(f"<{words}I", reply, 3)), reply[1]

    def power_up(self, target: int) -> None:
        """Turns the debug port on, and points the access port at memory."""
        ack, words, _ = self.transfer(target, [(0x4, 0x5000_0000), (0x6, None), (0x8, 0), (0x1, 0x2300_0052)])
        assert ack == 1 and words[0] >> 28 == 0xF, f"the debug port did not power up: {ack}, {words}"

    def write(self, target: int, address: int, words: list[int]) -> None:
        assert self.transfer(target, [(0x5, address)])[0] == 1
        reply = self.ask(target, struct.pack("<BBHB", 6, 0, len(words), 0xD) + struct.pack(f"<{len(words)}I", *words))[0]
        assert reply == struct.pack("<BHB", 6, len(words), 1), f"block write: {reply.hex()}"

    def read(self, target: int, address: int, count: int) -> list[int]:
        assert self.transfer(target, [(0x5, address)])[0] == 1
        reply = self.ask(target, struct.pack("<BBHB", 6, 0, count, 0xF))[0]
        assert reply[:4] == struct.pack("<BHB", 6, count, 1), f"block read: {reply[:4].hex()}"
        return list(struct.unpack_from(f"<{count}I", reply, 4))


class PowerController:
    """Cuts both supplies once its button has been down for 10 s, and gives target 1 its own back after
    100 ms. Target 2's comes from target 1's program. Asleep, with the supplies off, a press wakes it."""

    def __init__(self, bench: "Bench"):
        self.bench, self.chip = bench, bench.chip
        self.works = True
        self.asleep = False
        self.back_after: int | None = 100_000
        self.dies_after: list[int] = []  # how long after each start target 1's program cuts its own supply
        self.pressed_at: int | None = None
        self.off_at: int | None = None
        self.dies_at: int | None = None
        self.alive_at = 0  # when target 1's debug port answers again
        self.held = False  # in reset
        self.cuts = self.starts = 0
        self.step = 1
        self.presses: list[int] = []

    def look(self) -> None:
        chip, now = self.chip, self.chip.microseconds
        down = chip.pins.drives(BUTTON) == 1
        if down and self.pressed_at is None:
            self.pressed_at = now
        if not down and self.pressed_at is not None:
            self.presses.append(now - self.pressed_at)
            self.pressed_at = None
        step = 1000 if down or self.off_at is not None else 20 if self.starts else 1
        if step != self.step:
            self.step = chip.timer_step = step

        held = chip.pins.drives(RESET[0]) == 0
        powered = chip.pins.outside[POWER[0]]
        if self.held and not held and powered:
            self.starts += 1
            self.alive_at = now + 5000
            self.dies_at = now + self.dies_after.pop(0) if self.dies_after else None
        self.held = held
        self.bench.dp[0].dead = held or not powered or now < self.alive_at

    def turn(self) -> None:
        chip, now = self.chip, self.chip.microseconds
        if self.pressed_at is not None and self.works and self.off_at is None and now - self.pressed_at >= 10_000_000 and self.cuts <= len(self.presses):
            self.cut()
        elif self.pressed_at is not None and self.asleep and now - self.pressed_at >= 96_000:
            self.asleep = False
            chip.board(POWER[0], 1)
        elif self.dies_at is not None and now >= self.dies_at:
            self.dies_at = None
            self.off()
        elif self.off_at is not None and self.back_after is not None and now - self.off_at >= self.back_after:
            self.off_at = None
            chip.board(POWER[0], 1)
        self.look()

    def cut(self) -> None:
        self.cuts += 1
        self.off_at = self.chip.microseconds
        self.off()

    def off(self) -> None:
        for pin in POWER:
            self.chip.board(pin, 0)


class Bench:
    """The probe on a board, watched for what it may never do."""

    def __init__(self, elf: str, targets: int = 2, powered: tuple[int, ...] = (0, 1), latency: tuple[int, int] = (9, 12)):
        self.dp = [SwDp(DPIDR[t], latency[t]) for t in range(2)]
        # A board without target 2 holds its power pin low and leaves its reset open.
        board = {POWER[t]: int(t in powered and t < targets) for t in range(2)}
        pulls = {RESET[0]: 1} | ({RESET[1]: 0} if targets == 2 else {})
        self.chip = Chip(elf, {SWCLK[t]: self.dp[t] for t in range(targets)}, board, pulls)
        self.broken: list[str] = []
        self.driven: set[int] = set()
        self.late = [0, 0]
        self.power = PowerController(self)
        self.chip.on_pins = self._watch
        self.chip.on_turn = self._watch_time
        self.host = Host(self.chip)

    def wires(self, target: int) -> tuple[int, ...]:
        return SWCLK[target], SWDIO[target], RESET[target], CONSOLE_TX[target]

    def _resting(self, target: int) -> set[int]:
        """Target 1's reset, held low while the power is cut. A low wire feeds nothing."""
        cutting = self.power.pressed_at is not None or self.power.off_at is not None
        return {RESET[0]} if target == 0 and cutting and self.chip.pins.drives(RESET[0]) == 0 else set()

    def _watch(self) -> None:
        self.power.look()
        pins = self.chip.pins
        driven = {pin for pin in range(30) if pins.drives(pin) is not None}
        for target in range(2):
            new = (driven - self.driven) & set(self.wires(target)) - self._resting(target)
            # Power can go between the look at it and the store that turns a pad on.
            just_fell = self.chip.turns - self.chip.fell.get(POWER[target], -9) <= 2
            if new and not pins.outside[POWER[target]] and not just_fell:
                self.broken.append(f"GPIO{sorted(new)} driven while target {target + 1} has no power")
        if pins.drives(RESET[0]) == 1:
            self.broken.append("target 1's reset driven high")
        if pins.drives(RESET[1]) == 1 and not pins.strong(RESET[1]):
            self.broken.append("target 2's reset driven high, and not at 12 mA")
        self.driven = driven

    def _watch_time(self) -> None:
        """Every wire let go within two turns of the power going, which is 800 instructions, and within
        ten of the computer."""
        self.power.turn()
        chip = self.chip
        for target in range(2):
            powered = chip.pins.outside[POWER[target]]
            if set(self.drives(target)) - self._resting(target) and not (powered and chip.awake()):
                self.late[target] += 1
                if self.late[target] > (10 if powered else 2):
                    why = "the computer went" if powered else "it lost its power"
                    self.broken.append(f"target {target + 1}'s wires still driven after {why}")
            else:
                self.late[target] = 0

    def drives(self, target: int) -> list[int]:
        return [pin for pin in self.wires(target) if self.chip.pins.drives(pin) is not None]

    def finish(self) -> None:
        for target, dp in enumerate(self.dp):
            self.broken += [f"target {target + 1}: {problem}" for problem in dp.problems]
        short = [press for press in self.power.presses if press < 10_000_000]
        if short:
            self.broken.append(f"the power button pressed for {short} us, which target 1's program sees")
        assert not self.broken, "; ".join(dict.fromkeys(self.broken))


# -- the checks -----------------------------------------------------------------------------------------


def parse(configuration: bytes) -> tuple[list[bytes], list[bytes]]:
    """The interface and endpoint descriptors."""
    at, interfaces, endpoints = 0, [], []
    while at < len(configuration):
        one = configuration[at : at + configuration[at]]
        assert one, "a descriptor of no length"
        {4: interfaces, 5: endpoints}.get(one[1], []).append(one)
        at += len(one)
    return interfaces, endpoints


def check_descriptors(elf: str) -> str:
    """What a computer reads, with both targets and with one."""
    releases, products = set(), set()
    for count in (1, 2):
        bench = Bench(elf, targets=count)
        host = bench.host
        host.connect()
        interfaces, endpoints = parse(host.configuration)
        assert len(host.configuration) == struct.unpack_from("<H", host.configuration, 2)[0]
        assert host.configuration[4] == len({one[2] for one in interfaces}) == 3 * count, "interface count"
        assert host.configuration[8] <= 50, "asks for more than 100 mA"
        assert len({one[2] for one in endpoints}) == len(endpoints) == 5 * count, "endpoints"
        dap = [one for one in interfaces if one[5] == 0xFF]
        assert [one[2] for one in dap] == list(range(count)), "the CMSIS-DAP interfaces come first"
        assert all(one[4] == 2 for one in dap), "CMSIS-DAP v2 wants two bulk endpoints"
        names = [host.string(one[8]) for one in dap]
        assert all("CMSIS-DAP" in name for name in names) and len(set(names)) == count, names
        products.add(host.string(host.device[15]))
        assert host.string(host.device[16]) == host.info(0, 3).rstrip(b"\0").decode() == "EVA1B2C3D487654321", "serial number"
        assert host.string(host.device[15]) == host.info(0, 2).rstrip(b"\0").decode(), "product"
        releases.add(struct.unpack_from("<H", host.device, 12)[0])
        bos = host.control(0x80, 6, 0x0F00, 0, 255)
        size, code = struct.unpack_from("<HB", bos, 5 + 24)
        bound = host.control(0xC0, code, 0, 7, size)
        assert len(bound) == size == struct.unpack_from("<H", bound, 8)[0], "WinUSB set length"
        assert bound.count(b"WINUSB\0\0") == count and bound.count("{CDB3B5AD-293B-4663-AA36-1AAE46463776}".encode("utf-16-le")) == count
        bench.finish()
    assert len(releases) == len(products) == 2, "both boards look the same to a computer"
    return f"{sorted(products)}"


def check_info(elf: str) -> str:
    bench = Bench(elf)
    host = bench.host
    host.connect()
    for target in range(2):
        assert host.info(target, 0xFF) == b"\x40\x00" and host.info(target, 0xFE) == b"\x08", "packet size and count"
        assert host.info(target, 0xF0)[0] & 0b11 == 0b01, "SWD, and no JTAG"
    # As many as a debugger keeps under way, on both at once.
    for target in (0, 1):
        replies = host.ask(target, *(bytes([0, which]) for which in (0xFF, 0xFE, 0xF0) * 8))
        assert replies == [b"\x00\x02\x40\x00", b"\x00\x01\x08", replies[2]] * 8, "replies out of order"
    bench.finish()
    return "packets of 64, 8 at once"


def check_full_queue(elf: str) -> str:
    """A command keeps its request while it runs, with every slot behind it in use."""
    bench = Bench(elf)
    chip, host = bench.chip, bench.host
    host.connect()
    assert host.attach(0, 10_000_000) == DPIDR[0]
    host.power_up(0)
    host.ask(0, struct.pack("<BBHH", 4, 0, 0xFFFF, 0))
    bench.dp[0].stuck = True
    # The first step waits for the target. What follows it is read only afterwards.
    steps = [(0x5, 0x500), (0xD, 0x1234_5678), (0xD, 0x9ABC_DEF0)]
    assert host.give(1, bytes([5, 0, 3]) + b"".join(bytes([byte]) + struct.pack("<I", word) for byte, word in steps))
    chip.run(20)
    behind = bytes([0, 0xFE]) + b"\xff" * 62
    for _ in range(8):
        chip.run_until(lambda: host.give(1, behind), "room for eight commands behind a running one")
    chip.run(20)
    assert host.take(1) is None
    bench.dp[0].stuck = False
    replies = [chip.run_until(lambda: host.take(1), "a reply") for _ in range(9)]
    assert replies == [b"\x05\x03\x01"] + [b"\x00\x01\x08"] * 8, [reply.hex() for reply in replies]
    assert bench.dp[0].memory == {0x500: 0x1234_5678, 0x504: 0x9ABC_DEF0}, bench.dp[0].memory
    bench.finish()
    return "8 behind a running one"


# What the command code keeps that is no target's.
SHARED = {
    "swd_gen_builds": "a count for vendor 0x89",
    "swd_gen_failures": "a count for vendor 0x89",
    "gen_events": "work space of one build",
    "sched": "work space of one build",
    "swclk_pin": "set as a build starts",
    "swdio_pin": "set as a build starts",
    "sweep_words": "work space of one measurement",
    "command_fns": "set as a transfer command starts",
    "gen_stall": "never set on a probe without energy capture",
    "dap_transfer_abort_now": "set by target_select",
}


def check_state(elf: str) -> str:
    """Every variable of the command code either moves with the target or is named above."""
    with open(elf, "rb") as handle:
        image = ELFFile(handle)
        symbols = {symbol.name: symbol for symbol in image.get_section_by_name(".symtab").iter_symbols()}

        def table(name: str) -> list[int]:
            at, size = symbols[name]["st_value"], symbols[name]["st_size"]
            section = next(s for s in image.iter_sections() if s["sh_addr"] <= at < s["sh_addr"] + s["sh_size"] and s["sh_type"] != "SHT_NOBITS")
            words = struct.unpack(f"<{size // 4}I", section.data()[at - section["sh_addr"] :][:size])
            return [address for address in words[::2] if address]

        moved = {address for name in ("dap_per_target", "swd_gen_per_target", "swd_sweep_per_target") for address in table(name)}
    objects = [path for path in pathlib.Path(elf).parent.rglob("*.c.o")
               if path.name in {f"{name}.c.o" for name in ("DAP", "SW_DP", "dap_dispatch", "dap_vendor", "gen", "swd_dp", "swd_gen", "swd_sweep")}]
    assert len(objects) == 8, f"found {[path.name for path in objects]}"
    counted, unnamed = 0, []
    for path in objects:
        with open(path, "rb") as handle:
            one = ELFFile(handle)
            for symbol in one.get_section_by_name(".symtab").iter_symbols():
                if symbol["st_info"]["type"] != "STT_OBJECT" or not isinstance(symbol["st_shndx"], int):
                    continue
                if one.get_section(symbol["st_shndx"])["sh_flags"] & 1 and symbol.name in symbols:  # writable, and linked
                    counted += 1
                    if symbol.name not in SHARED and symbols[symbol.name]["st_value"] not in moved:
                        unnamed.append(f"{symbol.name} ({path.name[:-2]})")
    assert not unnamed, f"neither moved with the target nor shared: {', '.join(unnamed)}"
    return f"{counted} variables, {len(moved)} move with the target"


def check_sessions(elf: str) -> str:
    """Two debuggers, each on a target of its own, at clocks of their own."""
    bench = Bench(elf)
    chip, host = bench.chip, bench.host
    host.connect()
    chip.run(20)
    assert bench.drives(0) == [CONSOLE_TX[0]] and bench.drives(1) == [CONSOLE_TX[1]], "wires driven with no session"
    clocks = (10_000_000, 50_000_000)
    for target in range(2):
        assert host.attach(target, clocks[target]) == DPIDR[target], f"DPIDR of target {target + 1}"
        host.power_up(target)
    assert chip.pins.drives(RESET[1]) == 1 and chip.pins.drives(RESET[0]) is None
    words = [[(0x9E37_79B9 * (i + 1 + 100 * target)) & 0xFFFF_FFFF for i in range(12)] for target in range(2)]
    for turn in range(4):
        for target in range(2):
            host.write(target, 0x2000_0000 + 64 * turn, words[target])
        for target in (1, 0):
            assert host.read(target, 0x2000_0000 + 64 * turn, 12) == words[target], f"target {target + 1} read back something else"
    builds = chip.symbols["swd_gen_builds"]
    before = chip.read(builds, 4)
    for target in (0, 1, 0, 1):
        assert host.transfer(target, [(0x2, None)])[1] == [DPIDR[target]]
    assert chip.read(builds, 4) == before, "moving between targets built code again"
    assert host.ask(0, b"\x03")[0] == b"\x03\x00" and bench.drives(0) == [CONSOLE_TX[0]], "wires driven after DAP_Disconnect"
    assert host.transfer(1, [(0x2, None)])[1] == [DPIDR[1]], "target 2's session ended with target 1's"
    bench.finish()
    return f"{bench.dp[0].transfers} and {bench.dp[1].transfers} transfers"


def check_reset(elf: str) -> str:
    """DAP_SWJ_Pins' nRESET: low or let go on target 1, low or high on target 2."""
    bench = Bench(elf)
    pins, host = bench.chip.pins, bench.host
    host.connect()
    for target in range(2):
        assert host.attach(target, 1_000_000) == DPIDR[target]
        assert host.ask(target, bytes([0x10, 0, 0, 0, 0, 0, 0]))[0][1] >> 7 == 1, f"target {target + 1}'s reset reads low in a new session"
        host.ask(target, bytes([0x10, 0x00, 0x80, 0, 0, 0, 0]))
        assert pins.drives(RESET[target]) == 0, f"target {target + 1}'s reset is not low"
        host.ask(target, bytes([0x10, 0x80, 0x80, 0, 0, 0, 0]))
        assert pins.drives(RESET[target]) == (None, 1)[target], f"target {target + 1}'s reset is not released"
    bench.finish()
    return "low, and let go or high"


def check_power(elf: str) -> str:
    """Power that isn't there, goes in the middle of a transfer, and comes back."""
    bench = Bench(elf, powered=(1,))
    chip, host = bench.chip, bench.host
    host.connect()
    assert host.attach(0, 10_000_000) is None, "connected to a target without power"
    assert not bench.drives(0)
    chip.board(POWER[0], 1)
    for target in range(2):
        assert host.attach(target, 10_000_000) == DPIDR[target]
        host.power_up(target)
    host.write(1, 0x100, [1, 2, 3])

    for target in (0, 1):
        other = 1 - target
        # Nothing but WAIT, so that the transfer is under way when the power goes.
        bench.dp[target].stuck = True
        host.ask(target, struct.pack("<BBHH", 4, 0, 0xFFFF, 0))
        assert host.give(1 + target, bytes([5, 0, 1, 0xF]))
        chip.run(20)
        assert host.take(1 + target) is None, "the transfer has ended already"
        chip.board(POWER[target], 0)
        chip.run(1)
        assert not bench.drives(target), f"target {target + 1}'s wires still driven: GPIO{bench.drives(target)}"
        reply = chip.run_until(lambda: host.take(1 + target), "the reply of a transfer that lost its target")
        assert reply[2] != 1, "a target without power acknowledged"
        bench.dp[target].stuck = False
        # A debugger that tries again without DAP_Connect gets nothing, and costs the other target nothing:
        # a session that had not ended would measure the latency again, which takes a build for each try.
        edges, builds = bench.dp[target].edges, chip.read(chip.symbols["swd_gen_builds"], 4)
        assert host.identify(target) == (0, [], 0) and bench.dp[target].edges == edges, "clocked with no session"
        assert chip.read(chip.symbols["swd_gen_builds"], 4) == builds, "a latency measured with no session"
        assert host.attach(target, 10_000_000) is None
        assert host.transfer(other, [(0x2, None)])[1] == [DPIDR[other]], "the other target's session ended too"
        chip.board(POWER[target], 1)
        chip.run(5)
        assert bench.drives(target) == [CONSOLE_TX[target]], "a session came back by itself"
        assert host.transfer(target, [(0x2, None)]) == (0, [], 0) and bench.dp[target].edges == edges, "clocked with no session"
        assert host.attach(target, 10_000_000) == DPIDR[target]
        host.power_up(target)

    # Whatever core 0 is at, and USB can keep it from its loop for long.
    for moment in range(24):
        target = moment % 2
        chip.cores[0].run(37 * moment + 11)
        chip.board(POWER[target], 0)
        chip.cores[0].run(200)
        assert not bench.drives(target), f"GPIO{bench.drives(target)} still driven 200 instructions after the power went"
        chip.board(POWER[target], 1)
        chip.run(5)
    bench.finish()
    return "let go at once, the other target untouched"


def check_late_power(elf: str) -> str:
    """DAP_Connect waits for target 2's supply, but not for ever, and the session it opens lasts. One whose computer goes
    during the wait opens nothing."""
    connect = b"\x02\x01"
    bench = Bench(elf, powered=(0,))
    chip, host = bench.chip, bench.host
    host.connect()
    assert host.give(2, connect)
    chip.wait(400_000)  # target 1's program takes its time over target 2's supply
    assert host.take(2) is None, "answered before the power came"
    chip.board(POWER[1], 1)
    assert chip.run_until(lambda: host.take(2), "DAP_Connect's reply") == connect
    assert host.identify(1) == (1, [DPIDR[1]], 1), "the session has ended already"
    bench.finish()

    for target, longest in ((0, 100_000), (1, 700_000)):
        bench = Bench(elf, powered=(1 - target,))
        bench.host.connect()
        assert bench.host.give(1 + target, connect)
        bench.chip.wait(longest)
        assert bench.host.take(1 + target) == b"\x02\x00", f"target {target + 1} without power: still waiting after {longest} us"
        bench.finish()

    bench = Bench(elf, powered=(0,))
    chip, host = bench.chip, bench.host
    host.connect()
    assert host.give(2, connect)
    chip.run(20)
    host.connect()
    chip.board(POWER[1], 1)
    chip.run(200)
    assert bench.drives(1) == [CONSOLE_TX[1]], "a gone computer's session"
    bench.finish()
    return "waited for, unless the computer goes"


def check_attach_race(elf: str) -> str:
    """The power goes at each point of core 1's way through target_attach."""
    bench = Bench(elf)
    chip, host = bench.chip, bench.host
    host.connect()
    core0, core1 = chip.cores
    attach = chip.symbols["target_attach"] & ~1
    tried = 0
    for target, into in itertools.product((0, 1), range(0, 72, 2)):
        chip.run(10)  # until core 1 waits again, with its doorbell cleared
        assert host.give(1 + target, b"\x02\x01")
        while not chip.doorbells[1]:
            core0.run(100)
        for _ in range(4000):
            if core1.pc == attach:
                break
            core1.run(1)
        else:
            raise AssertionError("target_attach never ran")
        if into:
            core1.run(into)
        chip.board(POWER[target], 0)
        core0.run(200)
        core1.run(400)
        assert not bench.drives(target), f"GPIO{bench.drives(target)} driven, the power gone {into} instructions into target_attach"
        tried += 1
        chip.board(POWER[target], 1)
        chip.run_until(lambda: host.take(1 + target), "DAP_Connect's reply")
    bench.finish()
    return f"{tried} moments"


def check_power_dip(elf: str) -> str:
    """The power comes on and dips at each point of core 0's way through target_watch. The console works
    once it is back."""
    bench = Bench(elf)
    chip, host = bench.chip, bench.host
    host.connect()
    core0 = chip.cores[0]
    watch = chip.symbols["target_watch"] & ~1
    tried = 0
    for target, into in itertools.product((0, 1), range(1, 160)):
        chip.board(POWER[target], 0)
        chip.run(10)
        while core0.pc != watch:
            core0.run(1)
        chip.board(POWER[target], 1)
        core0.run(into)
        chip.board(POWER[target], 0)
        core0.run(1)
        chip.board(POWER[target], 1)
        chip.run(10)
        assert bench.drives(target) == [CONSOLE_TX[target]], f"GPIO{bench.drives(target)} driven after a dip {into} instructions into target_watch"
        tried += 1
    bench.finish()
    return f"{tried} moments"


def cycle_power(bench: Bench, erase: bool, turns: int = 40_000) -> int:
    """Asks for a power cycle, and waits for the outcome."""
    host = bench.host
    assert host.control(0x40, 6, int(erase)) == b"", "refused"
    assert host.control(0x40, 6, 0) is None, "a second one accepted while one runs"
    for _ in range(turns // 20):
        bench.chip.run(20)
        if (state := host.control(0xC0, 6, 0, 0, 1)[0]) >= 5:
            return state
    raise AssertionError("the power cycle never ended")


DONE, NOT_CUT, NOT_BACK, NOT_ERASED, STOPPED = 5, 6, 7, 8, 9  # src/rp2350/power_cycle.h


def check_power_cycle(elf: str) -> str:
    """The targets' power goes, with no wire left high, and comes back, and target 1 starts again. A power
    controller that doesn't act is reported."""
    bench = Bench(elf)
    chip, host, power = bench.chip, bench.host, bench.power
    host.connect()
    for target in range(2):
        assert host.attach(target, 10_000_000) == DPIDR[target]
        host.power_up(target)
    host.write(0, 0x2000_0000, [1, 2, 3])
    high: set[int] = set()
    watch = chip.on_pins

    def see() -> None:
        watch()
        if power.pressed_at is not None:
            high.update(pin for target in range(2) for pin in bench.wires(target) if chip.pins.drives(pin) == 1)

    chip.on_pins = see
    assert cycle_power(bench, erase=False) == DONE
    assert (power.cuts, power.starts, bench.dp[0].erases) == (1, 1, []), "not one cut and one start, without an erase"
    assert not high, f"GPIO{sorted(high)} high while the power was being cut"
    assert chip.pins.drives(BUTTON) is None and chip.pins.drives(RESET[0]) is None, "button or reset still driven"
    chip.wait(6000)  # the debug port's own start
    assert host.attach(0, 10_000_000) == DPIDR[0], "no session afterwards"
    host.power_up(0)
    assert host.read(0, 0x2000_0000, 3) == [1, 2, 3]
    chip.board(POWER[1], 1)
    assert host.attach(1, 10_000_000) == DPIDR[1], "no session on target 2 afterwards"
    bench.finish()

    bench = Bench(elf)
    bench.host.connect()
    bench.power.works = False
    assert cycle_power(bench, erase=True) == NOT_CUT and not bench.dp[0].erases
    assert bench.power.presses[0] >= 15_000_000
    bench.finish()

    bench = Bench(elf)
    bench.host.connect()
    bench.power.back_after = None
    assert cycle_power(bench, erase=True) == NOT_BACK and not bench.dp[0].erases
    bench.finish()

    # Core 1 stopped in the middle of a press, as a fault would stop it.
    bench = Bench(elf)
    bench.host.connect()
    assert bench.host.control(0x40, 6, 0) == b""
    bench.chip.run_until(lambda: bench.chip.pins.drives(BUTTON) == 1, "the button pressed")
    assert bench.host.control(0x40, 5) == b""
    bench.chip.run(10)
    assert bench.chip.pins.drives(BUTTON) is None, "the button stays pressed once core 1 has stopped"
    assert bench.drives(0) == [CONSOLE_TX[0]], f"GPIO{bench.drives(0)} driven once core 1 has stopped"
    assert bench.host.control(0xC0, 6, 0, 0, 1)[0] == STOPPED

    bench = Bench(elf, targets=1)
    bench.host.connect()
    assert bench.host.control(0x40, 6, 0) is None, "accepted on a board without the button"
    bench.chip.run(100)
    assert not bench.power.presses and bench.power.pressed_at is None
    bench.finish()
    return "restarted, and refused without the button"


def check_power_erase(elf: str) -> str:
    """Target 1 erased as it starts: also if an erase fails once, and if its program cuts its own supply
    before the probe gets to it."""
    for fails, dies, wanted, cuts in ((0, [], DONE, 1), (1, [], DONE, 1), (9, [], NOT_ERASED, 1), (0, [5200], DONE, 2), (0, [5200] * 9, NOT_ERASED, 3)):
        bench = Bench(elf)
        dp, power = bench.dp[0], bench.power
        bench.host.connect()
        dp.memory[0] = 7
        dp.erase_fails = fails
        power.dies_after = dies
        outcome = cycle_power(bench, erase=True)
        assert outcome == wanted, f"outcome {outcome} after {fails} failed erases and {cuts} cuts: {dp.erases}"
        assert power.cuts == cuts, f"{power.cuts} cuts"
        if wanted == DONE:
            assert not dp.memory and dp.erases[-3:] == ["erase", "hard reset", "release"], dp.erases
            assert dp.erases[:-3] == ["erase", "pin reset", "release"] * fails, dp.erases
        bench.finish()

    bench = Bench(elf)  # some other chip, whose access port 2 is not for erasing
    bench.host.connect()
    bench.dp[0].control_idr = 0x8477_0001
    assert cycle_power(bench, erase=True) == NOT_ERASED and not bench.dp[0].erases, f"wrote {bench.dp[0].erases} to an unknown access port"
    bench.finish()

    # The program has put the power controller to sleep, and the button wakes it long before it cuts.
    bench = Bench(elf, powered=())
    bench.host.connect()
    bench.power.asleep = True
    assert cycle_power(bench, erase=True) == DONE and "erase" in bench.dp[0].erases
    assert bench.power.cuts == 1, "let go of the button before the power controller restarted"
    bench.finish()
    return "erased, and tried again where that failed"


def check_erase_apart(elf: str) -> str:
    """An erase and the debuggers around it leave each other alone."""
    bench = Bench(elf)
    chip, host, dp = bench.chip, bench.host, bench.dp[0]
    host.connect()

    def reads() -> tuple[int, int]:
        """The clocks that ten reads take, and the cycles."""
        assert host.identify(0)[0] == 1
        edges, cycles = dp.edges, chip.cycle
        assert host.transfer(0, [(2, None)] * 10)[0] == 1
        return dp.edges - edges, chip.cycle - cycles

    assert host.attach(0, 10_000_000) == DPIDR[0]
    host.ask(0, b"\x04\x00\x10\x00\x00\x00")
    before = reads()
    assert cycle_power(bench, erase=True) == DONE
    chip.wait(6000)
    assert host.ask(0, b"\x02\x01") == [b"\x02\x01"]
    after = reads()
    assert after[0] == before[0] and abs(after[1] - before[1]) < before[1] / 10, f"ten reads took {before} clocks and cycles, and {after} after the erase"
    host.ask(0, b"\x13\x01")  # a turnaround of two clocks, which this target doesn't have
    dp.power_up_reads = 3
    dp.erases.clear()
    assert cycle_power(bench, erase=True) == DONE and dp.erases == ["erase", "hard reset", "release"], f"erased with a debugger's settings: {dp.erases}"
    bench.finish()

    # The computer goes in the middle of an erase. That is no lost power, and no reason for another cut.
    for gone in ("asleep", "reset"):
        bench = Bench(elf)
        chip, host, dp = bench.chip, bench.host, bench.dp[0]
        host.connect()
        assert host.control(0x40, 6, 1) == b""
        chip.run_until(lambda: dp.erases, "an erase")
        if gone == "asleep":
            chip.suspend()
            chip.wait(600_000)
            chip.resume()
        else:
            host.connect()
        chip.run(200)
        chip.run_until(lambda: host.control(0xC0, 6, 0, 0, 1)[0] >= DONE, "the end of the power cycle", 4000)
        assert bench.power.cuts == 1, f"{bench.power.cuts} cuts, with the computer {gone}"
        bench.finish()
    return "settings kept, and one cut"


def check_fault(elf: str) -> str:
    """A fault on core 0 lets go of everything for good, whatever core 1 still has to run."""
    bench = Bench(elf)
    chip, host = bench.chip, bench.host
    host.connect()
    assert host.attach(0, 1_000_000) == DPIDR[0]
    host.ask(0, b"\x03")
    chip.cores[1].running = False  # so that the command is still queued as core 0 faults
    assert host.give(1, b"\x02\x01")
    chip.run(10)
    chip.cores[0].enter(HARD_FAULT)
    chip.cores[1].running = True
    chip.run(100)
    assert not bench.drives(0) and not bench.drives(1), f"driven after a fault: GPIO{bench.drives(0) + bench.drives(1)}"
    bench.finish()
    return "nothing driven"


def check_busy(elf: str) -> str:
    """A target that answers WAIT in the middle of a command and then goes on. Every word gets there once, in
    order, and the probe clocks no data phase after a WAIT unless the host asked for one: an nRF54LM20 takes
    that for the write before."""
    bench = Bench(elf)
    host = bench.host
    host.connect()
    words = [0x1122_4488 ^ 0x0101_0101 * n for n in range(12)]
    busy = {0: 1, 5: 3, 6: 1, 11: 2, 12: 2}  # 12 is the check after the last one
    every = {"block write", "block read", "write", "read"}

    def run(target: int, what: str, retries: int, waits: dict[int, int]) -> tuple[int, int, list[int]]:
        """How many words the probe says it moved, the last acknowledge, and the words."""
        dp = bench.dp[target]
        assert host.ask(target, struct.pack("<BBHH", 4, 0, retries, 0)) == [b"\x04\x00"]
        assert host.transfer(target, [(0x5, 0x2000_0000)])[0] == 1
        dp.memory = {} if "write" in what else {0x2000_0000 + 4 * n: word for n, word in enumerate(words)}
        dp.written, dp.accesses, dp.busy = [], 0, dict(waits)
        if what == "block write":
            reply = host.ask(target, struct.pack("<BBHB12I", 6, 0, 12, 0xD, *words))[0]
            result = struct.unpack("<xHB", reply)
        elif what == "block read":
            reply = host.ask(target, struct.pack("<BBHB", 6, 0, 12, 0xF))[0]
            result = struct.unpack_from("<xHB", reply)
        else:
            ack, got, count = host.transfer(target, [(0xD, word) if what == "write" else (0xF, None) for word in words[:11]])
            return count, ack, got if what == "read" else [dp.memory[address] for address in sorted(dp.memory)]
        got = [dp.memory[address] for address in sorted(dp.memory)] if "write" in what else list(struct.unpack_from(f"<{len(reply) // 4 - 1}I", reply, 4))
        return *result, got

    for target, what in itertools.product(range(2), sorted(every)):
        dp = bench.dp[target]
        if dp.ctrl == 0:
            assert host.attach(target, 10_000_000) == DPIDR[target]
            host.power_up(target)
        count = 12 if "block" in what else 11
        waits = busy if "block" in what else {0: 1, 5: 3, 10: 2, 11: 1}
        assert run(target, what, 0xFFFF, waits) == (count, 1, words[:count]), f"{what} on target {target + 1}, with a busy target"
        assert not any(dp.busy.values()), "the target was never busy"
        if "write" in what:
            assert dp.written == words[:count], "a word sent twice"
        done, ack, got = run(target, what, 0, {5: 1})
        moved = 5 if "write" in what else 4  # an access port's word comes with the read after it
        assert (done, ack, got) == (moved if "block" in what else 5, 2, words[:moved]), f"{what} on target {target + 1} without retries: {done}, {ack}, {len(got)} words"

    # With a data phase asked for, the fault this is about shows.
    host.ask(0, b"\x13\x04")
    count, ack, got = run(0, "block write", 0xFFFF, {5: 3})
    assert (count, ack) == (12, 1) and got[4] == 0 and got[5:] == words[5:], "the data phase after a WAIT left no trace"
    bench.finish()
    return "each word once"


def check_abort(elf: str) -> str:
    """DAP_TransferAbort ends the transfer of its own target, and only that."""
    bench = Bench(elf)
    chip, host = bench.chip, bench.host
    host.connect()
    for target in range(2):
        assert host.attach(target, 10_000_000) == DPIDR[target]
        host.power_up(target)
    bench.dp[0].stuck = True
    host.ask(0, struct.pack("<BBHH", 4, 0, 0xFFFF, 0))
    assert host.give(1, bytes([5, 0, 1, 0xF]))
    chip.run(20)
    assert chip.run_until(lambda: host.give(2, b"\x07"), "an abort for target 2")
    chip.run(50)
    assert host.take(1) is None, "target 2's abort ended target 1's transfer"
    assert chip.run_until(lambda: host.give(1, b"\x07"), "an abort for target 1")
    reply = chip.run_until(lambda: host.take(1), "the aborted transfer's reply", turns=60)
    assert reply == bytes([5, 0, 2]), reply.hex()
    bench.dp[0].stuck = False
    assert host.transfer(0, [(0x2, None)])[1] == [DPIDR[0]]
    bench.finish()
    return "ended by its own"


def check_host_gone(elf: str) -> str:
    """A suspended or reset bus ends every session, and lets go of every wire."""
    bench = Bench(elf)
    chip, host = bench.chip, bench.host
    host.connect()
    for how in ("suspend", "reset"):
        for target in range(2):
            assert host.attach(target, 10_000_000) == DPIDR[target]
        if how == "suspend":
            host.give(1, bytes([0, 0xFF]))
            chip.run(20)
            chip.suspend()
            chip.run(10)
            assert not bench.drives(0) and not bench.drives(1), "wires driven while the computer sleeps"
            chip.resume()
            chip.run(5)
            assert host.take(1) == b"\x00\x02\x40\x00"
        else:
            # DAP_Delay still runs as the computer goes, and ends after the next one is there.
            assert host.give(1, struct.pack("<BH", 9, 5000))
            chip.run_until(lambda: host.give(1, b"\x00\xff"), "room for a command behind it")
            chip.run(20)
            ran = struct.unpack_from("<I", host.control(0xC0, 0x04, length=64))[0]  # commands done
            host.bus_reset()
            assert not bench.drives(0) and not bench.drives(1), "wires driven after a bus reset"
            host.connect()
            assert struct.unpack_from("<I", host.control(0xC0, 0x04, length=64))[0] == ran, "DAP_Delay ended too soon to show anything"
            assert host.ask(0, b"\x00\xfe")[0] == b"\x00\x01\x08", "a gone computer's reply came first"
        for target in range(2):
            assert host.transfer(target, [(0x2, None)]) == (0, [], 0), "a session outlived the computer's"
    bench.finish()
    return "suspend and bus reset"


def check_console(elf: str) -> str:
    bench = Bench(elf, powered=(0,))
    chip, host = bench.chip, bench.host
    host.connect()
    assert bench.drives(0) == [CONSOLE_TX[0]] and not bench.drives(1)
    for target in range(2):
        interface, endpoint = 2 + 2 * target, 5 + target
        assert host.control(0x21, 0x20, 0, interface, data=struct.pack("<IBBB", 1_000_000, 0, 0, 8)) == b"", "1 Mbaud refused"
        assert host.control(0x21, 0x20, 0, interface, data=struct.pack("<IBBB", 20_000_000, 0, 0, 8)) is None, "20 Mbaud accepted"
        assert host.control(0xA1, 0x21, 0, interface, 7) == struct.pack("<IBBB", 1_000_000, 0, 0, 8)
        assert host.control(0x21, 0x22, 3, interface) == b""
        text = bytes(range(256)) * 2
        sizes = itertools.cycle((64, 1, 63, 7, 2, 61, 30, 5))  # every alignment, in and out
        at = 0
        while at < len(text):
            size = next(sizes)
            chip.run_until(lambda: host.give(endpoint, text[at : at + size]), "room for the console's input")
            at += size
        chip.run_until(lambda: len(chip.sent[UART_OF[target]]) >= len(text), "the console's output")
        assert chip.sent[UART_OF[target]] == text, "other bytes sent than given"
        heard = b""
        at = 0
        while at < 3 * len(text):
            size = next(sizes)
            chip.receive(UART_OF[target], (3 * text)[at : at + size])
            at += size
            chip.run(5)
            heard += host.take(endpoint) or b""
        for _ in range(200):
            chip.run()
            heard += host.take(endpoint) or b""
        assert heard == 3 * text, f"{len(heard)} bytes of {3 * len(text)}"
    bench.finish()

    # The UART takes its time over a new rate. Core 0 must not: it has power and the computer to watch.
    for wait in (5, 20, 30, 45, 60):
        bench = Bench(elf)
        chip, host = bench.chip, bench.host
        host.connect()
        assert host.control(0x21, 0x20, 0, 2, data=struct.pack("<IBBB", 150, 0, 0, 8)) == b""
        chip.run(wait)
        chip.suspend()
        chip.run(40)
        chip.resume()
        bench.finish()
    chip.run_until(lambda: chip.bit_rate(UART_OF[0]) == 150, "the rate asked for")
    return "512 bytes out and 1536 in, each"


def check_restart(elf: str) -> str:
    """Into the bootloader, and back into the firmware, also with core 1 stopped."""
    done = []
    for value, stop in ((1, True), (0, False)):  # src/reboot.h
        bench = Bench(elf)
        chip, host = bench.chip, bench.host
        host.connect()
        assert host.attach(0, 1_000_000) == DPIDR[0]
        if stop:
            assert host.control(0x40, 0x05) == b""
            chip.run(20)
            status = host.control(0xC0, 0x04, length=64)
            assert struct.unpack_from("<I", status, 0)[0] is not None
            exceptions = [word for word in struct.unpack(f"<{len(status) // 4}I", status) if word == 2]
            assert exceptions, f"core 1 did not record its stop: {status.hex()}"
            assert host.give(1, b"\x00\xff")
            chip.run(20)
            assert host.take(1) is None, "core 1 still answers"
        assert host.control(0x40, 0x03, value) == b"", "refused"
        if not stop:  # a connect that only runs once the restart is under way
            chip.cores[1].running = False
            host.give(1, b"\x02\x01")
        done.append(chip.run_until(lambda: chip.restarted, "a restart"))
        chip.cores[1].running = True
        chip.run(100)
        assert not bench.drives(0) and not bench.drives(1), "wires driven into the restart"
        bench.finish()
    return f"{[tuple(map(hex, arguments)) for arguments in done]}"


CHECKS = {name[6:]: function for name, function in list(globals().items()) if name.startswith("check_")}


def run(name: str, elf: str) -> tuple[str, str | None, float]:
    began = time.monotonic()
    try:
        return CHECKS[name](elf), None, time.monotonic() - began
    except Exception as error:  # noqa: BLE001
        frames = [frame for frame in traceback.extract_tb(error.__traceback__) if frame.filename == __file__ and frame.name != "run"]
        places = " < ".join(f"{frame.name}:{frame.lineno}" for frame in reversed(frames))
        return "", f"{type(error).__name__}: {error} ({places})", time.monotonic() - began


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("elf")
    parser.add_argument("--only", choices=CHECKS)
    args = parser.parse_args()
    names = [args.only] if args.only else list(CHECKS)
    failed = 0
    with concurrent.futures.ProcessPoolExecutor() as pool:
        for name, (said, wrong, took) in zip(names, pool.map(run, names, [args.elf] * len(names))):
            failed += wrong is not None
            print(f"  {'ok  ' if wrong is None else 'FAIL'}  {name:12} {wrong or said}  ({took:.0f} s)")
    print(f"{args.elf}: {len(names)} checks, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
