# /// script
# requires-python = ">=3.11"
# dependencies = ["unicorn", "capstone"]
# ///
"""Hold the RP2350's generated SWD code to the LPC55S69's.

src/swd_gen.c places the same schedule for both chips, and src/swd_port.h gives it each chip's
instructions. This builds the generator for the LPC55S69 and for two pin pairs of the RP2350, runs
what each writes in tools/m33.py's timing engine against a target that answers by time, and requires:

- the same bits on the same rising edges, the same acknowledge and the same words, from every build,
  for reads and writes, every acknowledge, a read parity error, every turnaround and both data phases;
- every sample on the bit it was meant for, and no clock shorter than the period asked for;
- no store to any pin but the pair's, and PRIMASK clear at the end.

The LPC's own wire is held to ARM's by tools/equiv.py. Timing is the engine's, with each chip's buses.

    uv run tools/swd_port_test.py
    uv run tools/swd_port_test.py --swclk-input    with SWCLK's pad input left on, which has to fail
"""

import argparse
import concurrent.futures
import functools
import itertools
import os
import random
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from unicorn import UC_ARCH_ARM, UC_HOOK_CODE, UC_MODE_MCLASS, UC_MODE_THUMB, Uc  # noqa: E402
from unicorn import arm_const as arm  # noqa: E402

from cycles import TimedSwdTarget, decode_instruction  # noqa: E402
from host_resources import available_cpus  # noqa: E402
from m33 import Engine, rp2350_data_bus, rp2350_fetch_bus  # noqa: E402

SRC = os.path.join(HERE, "..", "src")
SOURCES = ("swd_gen.c", "swd_gen.h", "swd_port.h", "swd_port_lpc55.h", "swd_port_rp2350.h", "gen.c", "gen.h",
           "hot.h", "per_target.h", "thumb.h")
RAM, STACK = 0x2000_0000, 0x2000_8000
RETURN = 0x7F00  # from the start of the code
OK, WAIT, FAULT, ERROR, NO_ACK = 1, 2, 4, 8, 7
READ_PACKET, WRITE_PACKET = 0x87, 0xAB  # DP reads and writes of register 0x4, as swd_gen_packet makes them
TRANSFERS = 3


@dataclass(frozen=True)
class Lpc55:
    """Port 0's byte, masked and set/clear registers, for the pins of src/board_pins.h."""
    swclk: int = 0
    swdio: int = 2
    txen: int = 28
    base: int = 0x3818_0000
    code: int = 0x0400_0000  # SRAMX
    flags = ()

    def engine(self) -> Engine:
        return Engine()

    def store(self, wire: "Wire", offset: int, size: int, value: int) -> None:
        clk, dio = 1 << self.swclk, 1 << self.swdio
        if (offset, size) == (self.swdio, 1):
            wire.out(dio if value & 1 else 0, dio)
            return
        masked = offset == 0x2180  # MPIN takes a whole word, and MASK keeps it to the pair
        assert masked or not value & ~(clk | dio | 1 << self.txen), f"store of {value:#x} at {offset:#x}"
        match offset:
            case 0x2180: wire.out(value, clk | dio)
            case 0x2200: wire.out(value, value & (clk | dio))
            case 0x2280: wire.out(0, value & (clk | dio))
            case 0x2380: wire.drive(True)
            case 0x2400: wire.drive(False)
            case _: raise AssertionError(f"store at {offset:#x}")

    def load(self, wire: "Wire", offset: int, size: int) -> int:
        assert (offset, size) == (self.swdio, 1), f"load at {offset:#x}"
        return wire.sample()


@dataclass(frozen=True)
class Rp2350:
    """SIO's Non-secure view, with GPIO_NSMASK0 holding the pair."""
    swclk: int
    swdio: int
    swclk_input: bool = False
    base: int = 0xD002_0000
    code: int = 0x2004_0000  # SRAM4
    flags = ("-DPROBE_RP2350",)

    def engine(self) -> Engine:
        return Engine(fetch_bus=rp2350_fetch_bus, data_bus=rp2350_data_bus)

    def store(self, wire: "Wire", offset: int, size: int, value: int) -> None:
        pair = 1 << self.swclk | 1 << self.swdio
        assert size == 4 and not value & ~pair, f"store of {value:#x} at {offset:#x}"
        match offset:
            case 0x10: wire.out(value, pair)
            case 0x18: wire.out(value, value)
            case 0x20: wire.out(0, value)
            case 0x38: wire.drive(True)
            case 0x40: wire.drive(False)
            case _: raise AssertionError(f"store at {offset:#x}")

    def load(self, wire: "Wire", offset: int, size: int) -> int:
        assert (offset, size) == (4, 4), f"load at {offset:#x}"
        return wire.sample() << self.swdio | (wire.level & 1 << self.swclk if self.swclk_input else 0)


class Target(TimedSwdTarget):
    """Answers each transfer with the next of `patterns`."""

    def __init__(self, patterns: list[list[int]], latency: int, turnaround: int):
        super().__init__(patterns[0], latency, turnaround)
        self.patterns = iter(patterns)

    def restart(self) -> None:
        self.pattern = next(self.patterns)
        super().restart()


class Wire:
    """Runs one call of generated code, and records the wire."""

    def __init__(self, chip: Lpc55 | Rp2350, code: bytes, target: Target):
        self.chip, self.target = chip, target
        self.level = 1 << chip.swclk | 1 << chip.swdio
        self.driving = True
        self.at = 0
        self.rises: list[tuple[int, int | None]] = []  # cycle, and SWDIO's level while the probe drives it
        self.falls: list[int] = []
        self.engine = chip.engine()
        self.next: int | None = None  # the address after the last instruction
        uc = self.uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(arm.UC_CPU_ARM_CORTEX_M33)
        uc.mem_map(chip.code, 0x8000)
        uc.mem_write(chip.code, code)
        uc.mem_map(RAM, 0x1_0000)
        uc.mmio_map(chip.base, 0x4000, self._load, None, self._store, None)
        uc.hook_add(UC_HOOK_CODE, self._issue, begin=chip.code, end=chip.code + 0x7FFF)

    def out(self, value: int, mask: int) -> None:
        level = self.level & ~mask | value & mask
        changed, self.level = level ^ self.level, level
        if changed & 1 << self.chip.swclk:
            if level & 1 << self.chip.swclk:
                self.rises.append((self.at, level >> self.chip.swdio & 1 if self.driving else None))
                self.target.rise(self.at)
            else:
                self.falls.append(self.at)

    def drive(self, on: bool) -> None:
        if on != self.driving:
            self.driving = on
            self.target.take_back() if on else self.target.restart()

    def sample(self) -> int:
        return self.target.read(self.at) & 1

    def _load(self, _uc, offset, size, _data) -> int:
        self.at = self.engine.access(self.chip.base + offset, False)
        return self.chip.load(self, offset, size)

    def _store(self, _uc, offset, size, value, _data) -> None:
        self.at = self.engine.access(self.chip.base + offset, True)
        self.chip.store(self, offset, size, value)

    def _issue(self, uc, address, size, _data) -> None:
        insn, _, access = decode_instruction(address, bytes(uc.mem_read(address, size)))
        jumped = self.next is not None and address != self.next
        self.engine.issue(insn, address if jumped else None)
        self.next = address + size
        if access is not None:
            # A GPIO access is charged when it happens, above. Every other one is to RAM.
            count, base, write = access
            pins = {"sb": 9, "r8": 8, "r9": 9}.get(base)
            if pins is None:
                for _ in range(count):
                    self.engine.access(RAM, write)

    def call(self, entry: int, packet: int, words: list[int]) -> tuple[int, int, list[int]]:
        uc = self.uc
        uc.mem_write(RAM, b"".join(word.to_bytes(4, "little") for word in words))
        for register, value in ((arm.UC_ARM_REG_SP, STACK), (arm.UC_ARM_REG_R0, packet), (arm.UC_ARM_REG_R1, RAM),
                                (arm.UC_ARM_REG_R2, TRANSFERS), (arm.UC_ARM_REG_LR, (self.chip.code + RETURN) | 1)):
            uc.reg_write(register, value)
        uc.emu_start((self.chip.code + entry) | 1, self.chip.code + RETURN, count=400_000)
        assert uc.reg_read(arm.UC_ARM_REG_PC) & ~1 == self.chip.code + RETURN, "did not return"
        assert uc.reg_read(arm.UC_ARM_REG_PRIMASK) & 1 == 0, "returned with interrupts masked"
        read = uc.mem_read(RAM, 4 * TRANSFERS)
        return (uc.reg_read(arm.UC_ARM_REG_R0), uc.reg_read(arm.UC_ARM_REG_R1),
                [int.from_bytes(read[4 * i : 4 * i + 4], "little") for i in range(TRANSFERS)])


def answer(ack: int, word: int | None = None, parity_error: bool = False) -> list[int]:
    """What the target drives: the acknowledge, and for a read the word and its parity."""
    bits = [ack >> i & 1 for i in range(3)]
    if word is not None:
        bits += [word >> i & 1 for i in range(32)] + [(word.bit_count() & 1) ^ parity_error]
    return bits


@dataclass(frozen=True)
class Case:
    read: bool
    ack: int = OK  # the second transfer's; the first and third are OK
    parity_error: bool = False

    def patterns(self, words: list[int]) -> list[list[int]]:
        if not self.read:
            return [answer(OK), answer(self.ack), answer(OK)]
        return [answer(OK, words[0]), answer(self.ack, words[1], self.parity_error), answer(OK, words[2])]

    def result(self, words: list[int]) -> tuple[int, int, list[int]]:
        """What the code has to return: the acknowledge, the transfers left, and the words."""
        if self.parity_error:
            return ERROR, 2, [words[0]]
        if self.ack != OK:
            return self.ack, 2, [words[0]]
        return OK, 0, words


EVERY_CASE = [Case(read, ack) for read in (True, False) for ack in (OK, WAIT, FAULT, NO_ACK)] + [Case(True, parity_error=True)]


def run(chip: Lpc55 | Rp2350, built: str, config: tuple[int, ...], case: Case, words: list[int]):
    period, latency, turnaround, _, _ = config
    read_at, write_at, _, code = built.split()
    target = Target(case.patterns(words), latency, turnaround)
    wire = Wire(chip, bytes.fromhex(code), target)
    ack, left, got = wire.call(int(read_at if case.read else write_at), READ_PACKET if case.read else WRITE_PACKET, words)
    want_ack, want_left, want_words = case.result(words)
    problems = []
    if (ack, left) != (want_ack, want_left):
        problems.append(f"acknowledge {ack:#x} with {left} left, wanted {want_ack:#x} with {want_left}")
    if case.read and got[: len(want_words)] != want_words:
        problems.append(f"read {[hex(word) for word in got]}, wanted {[hex(word) for word in want_words]}")
    margin = min(read.margin for read in target.reads if read.margin is not None)
    if margin < 0:
        problems.append(f"a sample {-margin} cycles outside its bit")
    rises = [cycle for cycle, _ in wire.rises]
    shortest = min(min(b - a for a, b in itertools.pairwise(edges)) for edges in (rises, wire.falls))
    if shortest < period:
        problems.append(f"a clock of {shortest} cycles, wanted {period}")
    return [level for _, level in wire.rises], problems


def check(chips: list, built: dict, job: tuple[int, tuple[int, ...]]) -> tuple[int, list[str]]:
    index, config = job
    words = random.Random(index).sample([0, 0xFFFF_FFFF, 0x8000_0001, 0x0000_0001, 0xA5A5_5A5A, 0x1234_5678], TRANSFERS)
    cases = EVERY_CASE if index % 3 == 0 else [Case(True), Case(False)]
    runs, problems = 0, []
    for case in cases:
        reference = None
        for chip in chips:
            bits, wrong = run(chip, built[chip][index], config, case, words)
            runs += 1
            if reference is None:
                reference = bits
            elif bits != reference:
                wrong = [*wrong, "other bits on the wire than the LPC55S69's"]
            problems += [f"{chip}, {config}, {case}: {what}" for what in wrong]
    return runs, problems


def generate(chip: Lpc55 | Rp2350, configs: list[tuple[int, ...]], work: str) -> list[str]:
    """What a build for `chip` writes for its pins. Both of the RP2350's pairs come from one build."""
    exe = os.path.join(work, f"generate-{type(chip).__name__}")
    if not os.path.exists(exe):
        subprocess.run(["clang", "-std=gnu23", "-g", "-O2", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        "-Wno-int-to-pointer-cast", "-Wno-pointer-to-int-cast", "-DSWD_GEN_BASE=0x38100000U", "-I.", *chip.flags, "swd_gen.c", "gen.c",
                        "swd_port_test.c", "-o", exe], cwd=work, check=True)
    lines = "".join(" ".join(map(str, (chip.swclk, chip.swdio, *config))) + "\n" for config in configs)
    done = subprocess.run([exe], input=lines, capture_output=True, text=True,
                          env=os.environ | {"ASAN_OPTIONS": "detect_leaks=0"})
    if done.returncode != 0:
        raise SystemExit(done.stderr)
    return done.stdout.splitlines()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--swclk-input", action="store_true", help="leave the RP2350's SWCLK pad input on")
    ap.add_argument("--jobs", type=int, default=available_cpus())
    args = ap.parse_args()
    # Periods either side of every change of shape; latencies below, at and above a period; then
    # turnaround, data phase and idle clocks, inline and in a loop.
    configs = list(itertools.product((3, 4, 5, 6, 8, 9, 15, 75), (5, 7, 10, 16), (1, 2, 4), (0, 1), (0, 2, 8)))
    chips = [Lpc55(), *(Rp2350(swclk, swdio, args.swclk_input) for swclk, swdio in ((2, 3), (10, 11)))]
    with tempfile.TemporaryDirectory() as work:
        for name in SOURCES:
            shutil.copy(os.path.join(SRC, name), work)
        shutil.copy(os.path.join(HERE, "swd_port_test.c"), work)
        for name in ("DAP.h", "DAP_config.h"):
            shutil.copy(os.path.join(HERE, "gen_host", name), work)
        built = {chip: generate(chip, configs, work) for chip in chips}
    with concurrent.futures.ProcessPoolExecutor(max_workers=args.jobs) as pool:
        results = list(pool.map(functools.partial(check, chips, built), enumerate(configs), chunksize=4))
    problems = [problem for _, found in results for problem in found]
    for problem in problems[:20]:
        print(f"  FAIL  {problem}")
    runs = sum(count for count, _ in results)
    print(f"  {runs} runs over {len(configs)} configurations: " +
          (f"{len(problems)} problems" if problems else "the RP2350's wire is the LPC55S69's, on both pin pairs"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
