"""An RP2350 that runs Verge's image for it (src/rp2350), for tools/rp2350_image.py.

Both cores run the image from its entry point over one memory, a few hundred instructions at a time.
What they touch outside memory is modelled as far as the image uses it: the pins with their pads, SIO
with its Non-secure view, the doorbells, the USB controller, the UARTs through DMA, and the bootrom's
functions. Everything else reads back what was written, or says that it is ready.

Time is core 1's, in cycles. Generated code is timed by tools/m33.py, so a target answers it as late as a
real one would. Any other access to a pin counts ten cycles. TIMER0 moves on with each read of it.

What this can't show: whether the clocks, the oscillator or the analogue side of a pin work.
"""

import collections
import ctypes
import os
import struct
import sys
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from elftools.elf.elffile import ELFFile  # noqa: E402
from unicorn import UC_ARCH_ARM, UC_HOOK_CODE, UC_HOOK_INTR, UC_HOOK_MEM_READ, UC_HOOK_MEM_WRITE, UC_MODE_MCLASS, UC_MODE_THUMB, UC_PROT_ALL, Uc, UcError  # noqa: E402
from unicorn import arm_const as arm  # noqa: E402

from cycles import decode_instruction  # noqa: E402
from m33 import Engine, rp2350_data_bus, rp2350_fetch_bus  # noqa: E402

CPU_HZ = 150_000_000
SRAM, FLASH, DPRAM = 0x2000_0000, 0x1000_0000, 0x5010_0000
GENERATED = (0x2004_0000, 0x2007_FFFF)
SIO, SIO_NS = 0xD000_0000, 0xD002_0000
PPB = 0xE000_0000
DMA, USB = 0x5000_0000, 0x5011_0000
CLOCKS, RESETS, IO_BANK0, PADS = 0x4001_0000, 0x4002_0000, 0x4002_8000, 0x4003_8000
ACCESSCTRL, UART = 0x4006_0000, (0x4007_0000, 0x4007_8000)
TIMER0, BOOT_LOCKS = 0x400B_0000, 0x400E_080C
ROM_FUNCTIONS = 0x200
RETURN = 0xF00  # where a handler returns to

IRQ_GPIO, IRQ_USB, IRQ_BELL_NS, NMI, HARD_FAULT = 16 + 21, 16 + 14, 16 + 28, 2, 3
FUNCSEL_UART, FUNCSEL_SIO = 2, 5


def rom_code(name: str) -> int:
    return ord(name[0]) | ord(name[1]) << 8


class SwDp:
    """A target's SW-DP with one MEM-AP, answering `latency` cycles after each rising edge. Access port 2
    is the control access port of Nordic's nRF54L."""

    def __init__(self, dpidr: int, latency: int):
        self.dpidr, self.latency = dpidr, latency
        self.memory: dict[int, int] = {}
        self.stuck = False  # every AP access answers WAIT
        self.dead = False  # without power, or in reset
        self.busy: dict[int, int] = {}  # how many WAITs come before it takes access n, of those to an AP or RDBUFF
        self.accesses = 0
        self.written: list[int] = []  # the words that reached memory, in order
        self._since_wait: list[int] | None = None  # the bits on the wire since a WAIT
        self.power_up_reads = 0  # how many reads of CTRL/STAT come before the power-up's acknowledge
        self._asked = 0
        self.erasing = 0  # how many more reads of ERASEALLSTATUS find it busy
        self.erase_fails = 0  # how many erases end in an error
        self.erase_status = 0
        self.control_idr = 0x3288_0000
        self.erases: list[str] = []  # what CTRL-AP was told
        # The latest (cycle, level); None lets go. At fast clocks several are on their way at once.
        self.launched: collections.deque = collections.deque([(0, None)], maxlen=32)
        self.transfers = self.edges = 0
        self.problems: list[str] = []
        self._ones = 0
        self._reset()
        self.state = "lost"

    def _reset(self) -> None:
        self.ctrl = self.select = self.tar = self.posted = 0
        self.csw = 0
        self._line_reset()

    def _line_reset(self) -> None:
        """Leaves the registers, as ADIv5 has it."""
        self.state = "idle"
        self.bits: list[int] = []

    def level(self, now: int) -> int | None:
        for cycle, level in reversed(self.launched):
            if now >= cycle + self.latency:
                return level
        return None

    def rise(self, now: int, wire: int, driven: bool) -> None:
        """A rising edge. `wire` is SWDIO's level, `driven` whether the probe drives it."""
        self.edges += 1
        if self.dead:
            self._reset()
            self.state = "lost"
            self._ones = 0
            self.launched.append((now, None))
            return
        self._ones = self._ones + 1 if driven and wire else 0
        if self._ones >= 50:  # a line reset, until the line goes low
            self._line_reset()
            out = None
        else:
            out = getattr(self, "_" + self.state)(wire, driven)
        self.launched.append((now, out))

    def _lost(self, _wire: int, _driven: bool) -> None:
        pass

    def _idle(self, wire: int, driven: bool) -> None:
        if self._since_wait is not None:
            if driven and wire:
                self._swallow()
            elif driven:
                self._since_wait.append(wire)
        if driven and (wire or self.bits):
            self.bits.append(wire)
        if len(self.bits) == 8:
            request = sum(bit << i for i, bit in enumerate(self.bits))
            self.bits = []
            if request >> 1 & 0xF and (request >> 1 & 0xF).bit_count() % 2 != request >> 5 & 1 or request >> 6 != 2:
                self.state = "lost"
                return
            self.ap, self.read, self.address = bool(request & 2), bool(request & 4), (request >> 1) & 0xC
            self.transfers += 1
            if self.ap and self.stuck or self._busy_now():
                self.out = [0, 1, 0]
                self.then = "turn"
                self._since_wait = []
            else:
                self.out = [1, 0, 0]
                self.then = "turn"
                if self.read:
                    word = self._read()
                    self.out += [word >> i & 1 for i in range(32)] + [word.bit_count() & 1]
                else:
                    self.then = "take"
            self.state = "answer"

    def _busy_now(self) -> bool:
        if not self.ap and not (self.read and self.address == 0xC):
            return False
        if self.busy.get(self.accesses, 0):
            self.busy[self.accesses] -= 1
            return True
        self.accesses += 1
        return False

    def _swallow(self) -> None:
        """What the nRF54LM20 does with a data phase after a WAIT: it takes the bits for the write before,
        which it had already answered OK. Without one, nothing."""
        bits, self._since_wait = self._since_wait, None
        if len(bits) >= 32 and self.written:
            self.memory[self._last] = sum(bit << i for i, bit in enumerate(bits[:32]))

    def _answer(self, _wire: int, driven: bool) -> int | None:
        if driven:
            self.problems.append("the probe drives SWDIO while the target answers")
        if self.out:
            return self.out.pop(0)
        self.state = {"turn": "idle", "take": "take"}[self.then]
        return None

    def _take(self, wire: int, driven: bool) -> None:
        if not driven:
            return
        self.bits.append(wire)
        if len(self.bits) == 33:
            word = sum(bit << i for i, bit in enumerate(self.bits[:32]))
            if word.bit_count() & 1 != self.bits[32]:
                self.problems.append(f"bad parity on a write of {word:#x}")
            self.bits = []
            self.state = "idle"
            self._write(word)

    def _read(self) -> int:
        if not self.ap:
            if self.address == 0x4:
                self._asked += 1
                return self.ctrl | ((self.ctrl & 0x5000_0000) << 1 if self._asked > self.power_up_reads else 0)
            return {0x0: self.dpidr, 0x8: 0, 0xC: self.posted}[self.address]
        before = self.posted
        register = self.select & 0xF0 | self.address
        if self.select >> 24 == 2:
            self.posted = {0x08: self._erase_state, 0xFC: lambda: self.control_idr}.get(register, lambda: 0)()
            return before
        if register == 0x0C:
            self.posted = self.memory.get(self.tar, 0)
            self._step()
        else:
            self.posted = {0x00: self.csw, 0x04: self.tar, 0xFC: 0x8477_0001}.get(register, 0)
        return before

    def _write(self, word: int) -> None:
        if not self.ap:
            if self.address == 0x4:
                if not self.ctrl & 0x5000_0000:
                    self._asked = 0
                self.ctrl = word
            elif self.address == 0x8:
                self.select = word
        elif self.select >> 24 == 2:
            self._control(self.select & 0xF0 | self.address, word)
        elif self.address == 0x0:
            self.csw = word
        elif self.address == 0x4:
            self.tar = word
        elif self.address == 0xC:
            self.memory[self.tar] = word
            self._last = self.tar
            self.written.append(word)
            self._step()

    def _erase_state(self) -> int:
        if self.erasing:
            self.erasing -= 1
            if not self.erasing:
                self.erase_status = 3 if self.erase_fails else 1
                self.erase_fails = max(0, self.erase_fails - 1)
            return 2
        return self.erase_status

    def _control(self, register: int, word: int) -> None:
        """A write to CTRL-AP. An erase takes effect with the hard reset after it."""
        if register == 0x04 and word == 1:
            self.erasing = 20
            self.erases.append("erase")
        elif register == 0x00 and word in (0, 2, 4):
            if self.erasing:
                self.problems.append("a reset in the middle of an erase")
            if word == 2 and self.erase_status == 1:
                self.memory.clear()
            self.erase_status = 0
            self.erases.append({0: "release", 2: "hard reset", 4: "pin reset"}[word])
        else:
            self.problems.append(f"CTRL-AP {register:#x} = {word:#x}")

    def _step(self) -> None:
        if self.csw & 0x30 == 0x10:
            self.tar += 4


@dataclass
class Pins:
    """The pins as the board sees them, from SIO's registers and the pads."""
    out: int = 0
    oe: int = 0
    outside: dict[int, int] = field(default_factory=dict)  # what the board drives, by pin
    pulls: dict[int, int] = field(default_factory=dict)  # and where its resistors pull
    pads: list[int] = field(default_factory=lambda: [0x116] * 48)
    funcsel: list[int] = field(default_factory=lambda: [0x1F] * 48)
    override: list[int] = field(default_factory=lambda: [0] * 48)
    edges: int = 0  # falls latched for the interrupt, by pin

    def drives(self, pin: int) -> int | None:
        """The level the probe drives the pin to, or None."""
        pad = self.pads[pin]
        if pad & 0x180:  # isolated, or output disabled
            return None
        if self.funcsel[pin] == FUNCSEL_SIO:
            return self.out >> pin & 1 if self.oe >> pin & 1 else None
        return 1 if self.funcsel[pin] == FUNCSEL_UART else None

    def strong(self, pin: int) -> bool:
        return self.pads[pin] >> 4 & 3 == 3


class Core:
    def __init__(self, chip: "Chip", number: int):
        self.chip, self.number = chip, number
        self.pc = self.sp = 0
        self.running = False
        self.handling: list[int] = []
        self.stacked: list[tuple] = []
        self.enabled = 0
        self.vtor = 0
        self.nmi_mask = [0, 0]
        self.priorities = bytearray(64)  # of each interrupt
        uc = self.uc = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(arm.UC_CPU_ARM_CORTEX_M33)
        for base, memory in chip.memories:
            uc.mem_map_ptr(base, len(memory), UC_PROT_ALL, memory)
        for base, size in ((0x4000_0000, 0x20_0000), (DMA, 0x1_0000), (USB, 0x1_0000), (SIO, 0x4_0000), (PPB, 0x10_0000)):
            uc.mmio_map(base, size, self._load, base, self._store, base)
        uc.hook_add(UC_HOOK_CODE, self._rom, begin=ROM_FUNCTIONS, end=RETURN - 1)
        uc.hook_add(UC_HOOK_INTR, self._fault)
        uc.hook_add(UC_HOOK_MEM_READ | UC_HOOK_MEM_WRITE, self._usb_memory, begin=DPRAM, end=DPRAM + 0xFFF)
        uc.hook_add(UC_HOOK_CODE, chip.issue, begin=GENERATED[0], end=GENERATED[1])
        self.error: Exception | None = None

    def start(self, pc: int, sp: int, vtor: int) -> None:
        self.pc, self.vtor, self.running = pc, vtor, True
        self.uc.reg_write(arm.UC_ARM_REG_SP, sp)

    def _load(self, _uc, offset, size, base) -> int:
        return self._guard(self.chip.load, base + offset, size) or 0

    def _store(self, _uc, offset, size, value, base) -> None:
        self._guard(self.chip.store, base + offset, size, value)

    def _usb_memory(self, uc, _access, address, size, _value, _data) -> None:
        """USB memory is Device memory, where the core faults on an unaligned access. Unicorn doesn't, and
        it splits one to an MMIO page. Only this range is hooked: AGENTS.md says what such hooks break."""
        if address % size:
            self.error = self.error or AssertionError(f"core {self.number}: {size} bytes at {address:#x}, unaligned, in USB memory")
            uc.emu_stop()

    def _rom(self, uc, address, _size, _data) -> None:
        self._guard(self.chip.rom, address, uc)

    def _guard(self, function, *arguments):
        """Calls into the model, and carries what it raises out of the emulator."""
        try:
            return function(self, *arguments)
        except Exception as error:  # noqa: BLE001
            self.error = self.error or error
            self.uc.emu_stop()
            return 0

    def _fault(self, uc, number, _data) -> None:
        pc = uc.reg_read(arm.UC_ARM_REG_PC)
        if number == 17 and uc.mem_read(pc + 1, 1)[0] == 0xEE and uc.mem_read(pc + 3, 1)[0] & 0xF < 8:
            uc.reg_write(arm.UC_ARM_REG_PC, pc + 4 | 1)  # one of Raspberry Pi's own coprocessors: only their start-up
            return
        self.error = self.error or AssertionError(f"core {self.number}: exception {number} at {uc.reg_read(arm.UC_ARM_REG_PC):#x}")
        uc.emu_stop()

    def run(self, instructions: int) -> None:
        """That many, and sooner back to an interrupt that waits for the code to unmask it."""
        while self.running and instructions > 0:
            step = 40 if self._interrupts() else instructions
            self._step(step)
            instructions -= step

    def _step(self, instructions: int) -> None:
        try:
            self.uc.emu_start(self.pc | 1, RETURN, count=instructions)
        except UcError as error:
            self.error = self.error or AssertionError(f"core {self.number}: {error} at {self.uc.reg_read(arm.UC_ARM_REG_PC):#x}")
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        self.pc = self.uc.reg_read(arm.UC_ARM_REG_PC)
        if self.pc & ~1 == RETURN:
            self._leave()

    def _interrupts(self) -> bool:
        """Enters the first interrupt it can. Whether one still waits."""
        masked = self.uc.reg_read(arm.UC_ARM_REG_PRIMASK) & 1
        running = min((self._priority(number) for number in self.handling), default=256)
        wanted = [n for n in sorted(self.chip.level_interrupts(self), key=lambda n: (self._priority(n), n))
                  if n not in self.handling and (n == NMI or self.enabled >> (n - 16) & 1)]
        for number in wanted:
            if self._priority(number) < running and (number == NMI or not masked):
                self.enter(number)
                return False
        return bool(wanted)

    def _priority(self, number: int) -> int:
        return {NMI: -2, HARD_FAULT: -1}.get(number, self.priorities[number - 16])

    def enter(self, number: int) -> None:
        """Takes an exception: an interrupt, or a fault that a check wants."""
        uc = self.uc
        names = (arm.UC_ARM_REG_R0, arm.UC_ARM_REG_R1, arm.UC_ARM_REG_R2, arm.UC_ARM_REG_R3, arm.UC_ARM_REG_R12, arm.UC_ARM_REG_LR)
        sp = uc.reg_read(arm.UC_ARM_REG_SP)
        frame = (sp - 32) & ~7
        uc.mem_write(frame, struct.pack("<8I", *(uc.reg_read(name) for name in names), self.pc, uc.reg_read(arm.UC_ARM_REG_XPSR)))
        self.handling.append(number)
        self.stacked.append((uc.context_save(), self.pc))
        uc.reg_write(arm.UC_ARM_REG_SP, frame)
        uc.reg_write(arm.UC_ARM_REG_LR, RETURN | 1)
        uc.reg_write(arm.UC_ARM_REG_XPSR, uc.reg_read(arm.UC_ARM_REG_XPSR) & ~0x1FF | number)
        assert uc.reg_read(arm.UC_ARM_REG_IPSR) == number, "the emulator has no exception number"
        self.pc = struct.unpack("<I", uc.mem_read(self.vtor + 4 * number, 4))[0] & ~1

    def _leave(self) -> None:
        self.handling.pop()
        context, self.pc = self.stacked.pop()
        self.uc.context_restore(context)


class Chip:
    def __init__(self, elf: str, targets: dict[int, SwDp], board: dict[int, int], pulls: dict[int, int]):
        """`targets` by their SWCLK pin, each with SWDIO on the next one. `board`: the level of each pin
        something on the board drives, and `pulls`, of each it only pulls."""

        def memory(size: int):
            return (ctypes.c_uint8 * size)()

        self.sram, self.flash, self.rom_bytes, self.dpram = memory(0x8_2000), memory(0x2_0000), memory(0x1000), memory(0x1000)
        self.memories = ((SRAM, self.sram), (FLASH, self.flash), (0, self.rom_bytes), (DPRAM, self.dpram))
        with open(elf, "rb") as handle:
            image = ELFFile(handle)
            for segment in image.iter_segments("PT_LOAD"):
                data = segment.data()
                if data:
                    at = segment["p_paddr"] - FLASH
                    self.flash[at : at + len(data)] = data
            self.symbols = {symbol.name: symbol["st_value"] for symbol in image.get_section_by_name(".symtab").iter_symbols()}
        self.rom_bytes[0x16:0x18] = struct.pack("<H", ROM_FUNCTIONS | 1)
        for at in range(ROM_FUNCTIONS, RETURN, 2):
            self.rom_bytes[at : at + 2] = b"\x70\x47"  # bx lr
        self.rom_codes: list[int] = []
        self.restarted: tuple[int, ...] | None = None  # what the image asked the bootrom's reboot() for

        self.targets = targets
        self.pins = Pins(outside=dict(board), pulls=pulls)
        self.on_pins = lambda: None  # called after anything that can move a pin
        self.on_turn = lambda: None  # called after both cores have run a little
        self.registers: dict[int, int] = {}
        self.cycle = 0
        self.turns = 0  # of `run`
        self.fell: dict[int, int] = {}  # the turn each of the board's pins last fell in
        self.microseconds = 0
        self.timer_step = 1  # by how much a look at the timer moves it on, to get through a long wait
        self.engine = Engine(fetch_bus=rp2350_fetch_bus, data_bus=rp2350_data_bus)
        self.engine_from: int | None = None
        self.next: int | None = None
        self.doorbells = [0, 0]
        self.doorbells_ns = [0, 0]
        self.launch: list[int] = []
        self.fifo: list[int] = []
        self.nsmask = 0
        self.levels = {swclk: 1 for swclk in targets}
        self.usb: dict[int, int] = {}
        self.buffer_status = 0
        self._asleep = False
        self.rings: dict[int, int] = {}  # the channel that receives for each UART
        self.sent: dict[int, bytearray] = {0: bytearray(), 1: bytearray()}  # what each UART has sent
        self.cores = [Core(self, 0), Core(self, 1)]
        sp, entry = struct.unpack("<2I", bytes(self.flash[:8]))
        self.cores[0].start(entry & ~1, sp, FLASH)

    # -- running ----------------------------------------------------------------------------------
    def run(self, turns: int = 1) -> None:
        for _ in range(turns):
            self.turns += 1
            self.microseconds += 5
            for core in self.cores:
                core.run(400)
            self.on_turn()

    def wait(self, microseconds: int) -> None:
        """Runs for about this long by the chip's timer, moving it on faster than the cores run."""
        end = self.microseconds + microseconds
        while self.microseconds < end:
            self.microseconds += min(100, microseconds // 50)
            self.run()

    def run_until(self, condition, what: str, turns: int = 40_000):
        for _ in range(turns):
            value = condition()
            if value:
                return value
            self.run()
        places = ", ".join(f"core {core.number} at {core.pc:#x}" for core in self.cores)
        raise AssertionError(f"never happened: {what} ({places})")

    def read(self, address: int, size: int) -> bytes:
        return bytes(self.cores[0].uc.mem_read(address, size))

    # -- generated code's time ----------------------------------------------------------------------
    def issue(self, uc, address, size, _data) -> None:
        if self.engine_from is None:
            self.engine.reset()
            self.engine_from = self.cycle
            self.next = None
        insn, _, access = decode_instruction(address, bytes(uc.mem_read(address, size)))
        jumped = self.next is not None and address != self.next
        self.engine.issue(insn, address if jumped else None)
        self.next = address + size
        if access is not None:
            count, base, write = access
            if {"sb": 9, "r8": 8, "r9": 9}.get(base) is None:
                for _ in range(count):
                    self.engine.access(SRAM, write)

    def _pin_access(self, core: Core, generated: bool, write: bool) -> None:
        if core.number == 0:
            return  # it takes none of core 1's time
        if generated:
            self.cycle = self.engine_from + self.engine.access(SIO_NS, write)
        else:
            self.engine_from = None
            self.cycle += 10

    # -- the bootrom --------------------------------------------------------------------------------
    def rom(self, core: Core, address: int, uc) -> None:
        arguments = [uc.reg_read(r) for r in (arm.UC_ARM_REG_R0, arm.UC_ARM_REG_R1, arm.UC_ARM_REG_R2, arm.UC_ARM_REG_R3)]
        if address == ROM_FUNCTIONS:
            code = arguments[0]
            if code not in self.rom_codes:
                self.rom_codes.append(code)
            uc.reg_write(arm.UC_ARM_REG_R0, ROM_FUNCTIONS + 4 * (1 + self.rom_codes.index(code)) | 1)
            return
        code = self.rom_codes[(address - ROM_FUNCTIONS) // 4 - 1]
        if code == rom_code("RB"):  # the restart comes a while after the call, and the image doesn't run on
            self.restarted = tuple(arguments)
            self.cores[core.number].running = False
            uc.emu_stop()
            return
        if code == rom_code("GS"):  # get_sys_info
            uc.mem_write(arguments[0], struct.pack("<4I", arguments[2], 1, 0x8765_4321, 0xA1B2_C3D4))
            uc.reg_write(arm.UC_ARM_REG_R0, 4)
            return
        uc.reg_write(arm.UC_ARM_REG_R0, 0)

    # -- registers ----------------------------------------------------------------------------------
    def load(self, core: Core, address: int, size: int) -> int:
        word = self._load_word(core, address & ~3)
        return word >> 8 * (address & 3) & (1 << 8 * size) - 1

    def store(self, core: Core, address: int, size: int, value: int) -> None:
        value &= (1 << 8 * size) - 1
        if 0x4000_0000 <= address < 0x5000_0000 or DMA <= address < DMA + 0x1_0000 or USB <= address < USB + 0x1_0000:
            if size < 4:  # the bus repeats a narrow write over the word
                value *= {1: 0x0101_0101, 2: 0x0001_0001}[size]
            at, how = address & ~0x3003, address >> 12 & 3
            self._store_register(at, how, value)
        elif address >= PPB:
            self._store_ppb(core, address, size, value)
        else:
            assert size == 4, f"store of {size} bytes at {address:#x}"
            self._store_sio(core, address, value)

    def _load_word(self, core: Core, address: int) -> int:
        if address >= PPB:
            return self._load_ppb(core, address)
        if address >= SIO:
            return self._load_sio(core, address)
        address &= ~0x3000
        block, offset = address & ~0x3FFF, address & 0x3FFF
        if block in (TIMER0, TIMER0 & ~0x3FFF):
            if offset in (0x0C, 0x28):
                self.microseconds += self.timer_step
                return self.microseconds & 0xFFFF_FFFF
            if offset in (0x08, 0x24):
                return self.microseconds >> 32
        if block == RESETS and offset == 8:
            return ~self.registers.get(RESETS, 0) & 0x1FFF_FFFF
        if block == IO_BANK0 and 0x230 <= offset < 0x248:  # INTR
            return self._edge_word(offset - 0x230 >> 2)
        if block == IO_BANK0 and 0x278 <= offset < 0x290:  # core 0's INTS
            return self._raised_edges(offset - 0x278 >> 2)
        if block == USB:
            return self._load_usb(offset)
        if block in UART and offset == 0x18:
            return 0x90  # nothing to send, nothing received
        if block == DMA and offset < 0x400:
            return self._load_dma(offset)
        if block == CLOCKS and offset % 12 == 8 and offset < 0x78:
            return self._selected(address)
        if BOOT_LOCKS <= address < BOOT_LOCKS + 32:
            return 1  # free, and now the reader's
        value = self.registers.get(address, 0)
        ready = {0x4004_8004: 0x8000_1000, 0x4005_0000: 0x8000_0000, 0x4005_8000: 0x8000_0000}  # XOSC and the PLLs
        if 0x4010_8000 <= address < 0x4010_8060 and value & 1:
            value |= 2  # a tick generator, running
        return value | ready.get(address, 0)

    def _selected(self, address: int) -> int:
        """A clock generator's SELECTED: the glitchless ones show their source, the rest read 1."""
        index = (address - CLOCKS) // 12
        control = self.registers.get(CLOCKS + 12 * index, 0)
        return 1 << (control & (3 if index == 4 else 1)) if index in (4, 5) else 1

    def _raised_edges(self, word: int) -> int:
        return self._edge_word(word) & self.registers.get(IO_BANK0 + 0x248 + 4 * word, 0)

    def _edge_word(self, word: int) -> int:
        return sum(1 << 4 * i + 2 for i in range(8) if self.pins.edges >> (8 * word + i) & 1)

    def _store_register(self, address: int, how: int, value: int) -> None:
        block, offset = address & ~0x3FFF, address & 0x3FFF
        before = self.registers.get(address, 0)
        if block == USB:
            self._store_usb(offset, how, value)
            return
        if block == IO_BANK0 and 0x230 <= offset < 0x248:  # acknowledge an edge
            word = (offset - 0x230) // 4
            for i in range(8):
                if value >> (4 * i + 2) & 1:
                    self.pins.edges &= ~(1 << 8 * word + i)
            return
        if block == PADS and offset == 0 and value & 1:
            raise AssertionError("the pads set to 1.8 V inputs, on a board that runs them at 2.8 V or more")
        if block == PADS and 4 <= offset < 4 + 4 * 48:
            before = self.pins.pads[offset // 4 - 1]
        after = (value, before ^ value, before | value, before & ~value)[how]
        self.registers[address] = after
        if block == PADS and 4 <= offset < 4 + 4 * 48:
            self.pins.pads[offset // 4 - 1] = after
            self._pins_moved()
        elif block == IO_BANK0 and offset < 8 * 48 and offset % 8 == 4:
            self.pins.funcsel[offset // 8] = after & 0x1F
            self.pins.override[offset // 8] = after >> 16 & 3
            self._pins_moved()
        elif block == ACCESSCTRL and offset == 0x0C:
            self.nsmask = after
        elif block == DMA and offset < 0x400:
            self._store_dma(offset)

    # -- SIO ------------------------------------------------------------------------------------------
    def _gpio_in(self, now: int) -> int:
        word = 0
        for pin in range(32):
            pad = self.pins.pads[pin]
            if pad & 0x140 == 0x40:  # input on, not isolated
                word |= self.level(pin, now) << pin
        return word

    def level(self, pin: int, now: int) -> int:
        """What the pin's wire is at: the board's own, or the target's, or the probe's, or a pull's."""
        if pin in self.pins.outside:
            return self.pins.outside[pin]
        driven = self.pins.drives(pin)
        target = self.targets.get(pin - 1)
        if target is not None and driven is None:
            driven = target.level(now)
        if driven is not None:
            return driven
        return self.pins.pulls.get(pin, self.pins.pads[pin] >> 3 & 1)

    def _load_sio(self, core: Core, address: int) -> int:
        nonsecure, offset = address >= SIO_NS, address & 0xFFFF
        other = 1 - core.number
        match offset:
            case 0x00:
                return core.number
            case 0x04:
                self._pin_access(core, nonsecure, False)
                return self._gpio_in(self.cycle) & (self.nsmask if nonsecure else 0xFFFF_FFFF)
            case 0x10:
                return self.pins.out
            case 0x30:
                return self.pins.oe
            case 0x50:
                return 2 | bool(self.fifo) if core.number == 0 else 2
            case 0x58:
                return self.fifo.pop(0) if core.number == 0 and self.fifo else 0
            case 0x180 | 0x184:
                return (self.doorbells_ns if nonsecure else self.doorbells)[other]
            case 0x188 | 0x18C:
                rung = (self.doorbells_ns if nonsecure else self.doorbells)[core.number]
                if not rung:
                    core.uc.emu_stop()  # it only waits, so the other core may as well run
                return rung
        return 0

    def _store_sio(self, core: Core, address: int, value: int) -> None:
        nonsecure, offset = address >= SIO_NS, address & 0xFFFF
        other = 1 - core.number
        pins = self.pins
        if 0x10 <= offset <= 0x48:
            self._pin_access(core, nonsecure, True)
            mask = self.nsmask if nonsecure else 0xFFFF_FFFF
            name, how = ("out", offset - 0x10 >> 3) if offset < 0x30 else ("oe", offset - 0x30 >> 3)
            before = getattr(pins, name)
            after = (value, before | value, before & ~value, before ^ value)[how]
            setattr(pins, name, before & ~mask | after & mask)
            self._pins_moved()
            return
        bells = self.doorbells_ns if nonsecure else self.doorbells
        match offset:
            case 0x180: bells[other] |= value
            case 0x184: bells[other] &= ~value
            case 0x188: bells[core.number] |= value
            case 0x18C: bells[core.number] &= ~value
            case 0x54: self._launch(core, value)

    def _launch(self, core: Core, value: int) -> None:
        """The bootrom's side of starting core 1: it echoes each word, and starts on the last."""
        if core.number != 0:
            return
        self.fifo.append(value)
        self.launch = [*self.launch, value][-6:]
        if self.launch[:3] == [0, 0, 1] and len(self.launch) == 6:
            vtor, sp, entry = self.launch[3:]
            self.cores[1].start(entry & ~1, sp, vtor)

    def _pins_moved(self) -> None:
        self.on_pins()
        for swclk, target in self.targets.items():
            level = self.level(swclk, self.cycle)
            if level and not self.levels[swclk]:
                driven = self.pins.drives(swclk + 1)
                target.rise(self.cycle, self.level(swclk + 1, self.cycle), driven is not None)
            self.levels[swclk] = level

    def board(self, pin: int, level: int) -> None:
        """Something on the board moves a pin."""
        if self.pins.outside.get(pin) == 1 and level == 0:
            self.pins.edges |= 1 << pin
            self.fell[pin] = self.turns
        self.pins.outside[pin] = level

    # -- the cores' own registers ---------------------------------------------------------------------
    def level_interrupts(self, core: Core) -> set[int]:
        wanted = set()
        if core.number == 0:
            if self._load_usb(0x98):
                wanted.add(IRQ_USB)
            if any(self._raised_edges(word) for word in range(6)):
                wanted.add(IRQ_GPIO)
        if self.doorbells_ns[core.number] and core.nmi_mask[0] >> (IRQ_BELL_NS - 16) & 1:
            wanted.add(NMI)
        return wanted

    def _load_ppb(self, core: Core, address: int) -> int:
        offset = address - PPB
        if 0xE400 <= offset < 0xE440:
            return int.from_bytes(core.priorities[offset - 0xE400 : offset - 0xE400 + 4], "little")
        match offset:
            case 0x1004: return self.cycle & 0xFFFF_FFFF
            case 0xED08: return core.vtor
            case 0xE100: return core.enabled & 0xFFFF_FFFF
            case 0xE104: return core.enabled >> 32
        return self.registers.get(address + (core.number << 32), 0)

    def _store_ppb(self, core: Core, address: int, size: int, value: int) -> None:
        offset = address - PPB
        if 0xE400 <= offset < 0xE440:
            core.priorities[offset - 0xE400 : offset - 0xE400 + size] = value.to_bytes(size, "little")
            return
        self.registers[address + (core.number << 32)] = value
        match offset:
            case 0xED08: core.vtor = value
            case 0xE100: core.enabled |= value
            case 0xE104: core.enabled |= value << 32
            case 0xE180: core.enabled &= ~value
            case 0xE184: core.enabled &= ~(value << 32)
            case 0x80000: core.nmi_mask[0] = value
            case 0x80004: core.nmi_mask[1] = value

    # -- USB --------------------------------------------------------------------------------------------
    # The controller's registers, by offset: what the driver in TinyUSB uses.
    ADDRESS, SIE_CTRL, SIE_STATUS, BUFF_STATUS, INTR, INTE, INTF, INTS = 0x00, 0x4C, 0x50, 0x58, 0x8C, 0x90, 0x94, 0x98
    ABORT, ABORT_DONE = 0x60, 0x64
    BUS_RESET, SETUP_REC = 1 << 19, 1 << 17
    SUSPENDED, RESUME = 1 << 4, 1 << 11

    def suspend(self) -> None:
        self.usb["suspend"] = 1
        self.usb[self.SIE_STATUS] = self.usb.get(self.SIE_STATUS, 0) | self.SUSPENDED
        self._asleep = True

    def resume(self) -> None:
        self.usb["resume"] = 1
        self._asleep = False

    def awake(self) -> bool:
        """Whether the computer has given the probe an address, which a bus reset takes back, and isn't
        asleep."""
        return not self._asleep and self.usb.get(self.ADDRESS, 0) & 0x7F != 0

    def bit_rate(self, uart: int) -> int:
        """What a UART is set to, to the nearest the divisor allows, or 0 while it is off."""
        divisor = 64 * self.registers.get(UART[uart] + 0x24, 0) + self.registers.get(UART[uart] + 0x28, 0)
        rate = 4 * CPU_HZ / divisor if divisor and self.registers.get(UART[uart] + 0x30, 0) & 1 else 0
        return next((near for near in (150, 115_200, 1_000_000) if abs(rate - near) < near / 100), round(rate))

    def _load_usb(self, offset: int) -> int:
        status = self.usb.get(self.SIE_STATUS, 0)
        if offset == self.BUFF_STATUS:
            return self.buffer_status
        if offset in (self.INTR, self.INTS):
            raised = (bool(self.buffer_status) << 4 | bool(status & self.BUS_RESET) << 12 | bool(status & self.SETUP_REC) << 16
                      | (self.usb.get("suspend", 0)) << 14 | (self.usb.get("resume", 0)) << 15)
            return raised if offset == self.INTR else raised & self.usb.get(self.INTE, 0)
        if offset == self.ABORT_DONE:
            return self.usb.get(self.ABORT, 0)
        return self.usb.get(offset, 0)

    def _store_usb(self, offset: int, how: int, value: int) -> None:
        if offset == self.BUFF_STATUS:
            self.buffer_status &= ~value
            return
        if offset == self.SIE_STATUS:
            self.usb[offset] = self.usb.get(offset, 0) & ~value
            if value & self.SUSPENDED:
                self.usb["suspend"] = 0
            if value & self.RESUME:
                self.usb["resume"] = 0
            return
        before = self.usb.get(offset, 0)
        self.usb[offset] = (value, before ^ value, before | value, before & ~value)[how]

    # -- DMA, as the consoles use it ----------------------------------------------------------------------
    def _load_dma(self, offset: int) -> int:
        channel, register = offset // 0x40, offset % 0x40
        name = {0x00: 0, 0x04: 1, 0x08: 2, 0x0C: 3, 0x10: 3}.get(register)
        return self.registers.get(DMA + 0x40 * channel + 4 * name, 0) if name is not None else 0

    def _store_dma(self, offset: int) -> None:
        """Gathers a channel's registers under their first names, and runs a send at once."""
        channel, register = offset // 0x40, offset % 0x40
        names = [(0, 1, 2, 3), (3, 0, 1, 2), (3, 2, 0, 1), (3, 1, 2, 0)][register // 0x10]
        name = names[register % 0x10 // 4]
        base = DMA + 0x40 * channel
        self.registers[base + 4 * name] = self.registers[DMA + offset]
        if register % 0x10 == 0xC:  # the last register of each set starts the channel
            source, sink, count = (self.registers.get(base + 4 * i, 0) for i in range(3))
            for index, uart in enumerate(UART):
                if sink == uart and count >> 28 == 0:
                    self.sent[index] += self.read(source, count)
                elif source == uart:
                    self.rings[index] = base

    def receive(self, uart: int, data: bytes) -> None:
        """Bytes arrive on a UART, and its channel puts them in the ring."""
        base = self.rings[uart]
        bits = self.registers[base + 12] >> 8 & 0xF  # RING_SIZE
        for byte in data:
            at = self.registers[base + 4]
            self.cores[0].uc.mem_write(at, bytes([byte]))
            self.registers[base + 4] = at & ~((1 << bits) - 1) | (at + 1) & (1 << bits) - 1
