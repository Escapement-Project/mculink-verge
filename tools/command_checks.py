"""CMSIS-DAP commands as a host sends them: every command answers, within its bounds, and the
firmware says what it is."""

from cycles import Machine, Model, PIN_TCK, PIN_TDI, RETURN_MAGIC, SCRATCH, SRAM, Target, build, dap_setup, u16, u32
from unicorn.arm_const import UC_ARM_REG_PC
from image_support import Checker, DAP_ID_PRODUCT, DAP_ID_SER_NUM, shared_offsets, short_enums, symbols_with_size


# Every standard command the firmware answers, with operands chosen to be harmless: no pin waits, no
# resets that go anywhere. What is being checked is that the firmware answers at all.
#
# DAP_Delay is asked for zero on purpose. ARM's delay takes its argument as a count and decrements
# before testing, so zero counts down from 2^32: about ninety seconds at 144 MHz with the probe
# answering nothing. src/dap_dispatch.c answers it directly, and this is what checks that.
DAP_COMMANDS = {
    0x00: b"\xf0",  # Info, vendor name
    0x01: b"\x00\x00",  # HostStatus
    0x02: b"\x01",  # Connect, SWD
    0x03: b"",  # Disconnect
    0x04: b"\x00\x02\x00\x00\x00",  # TransferConfig
    0x05: b"\x00\x00",  # Transfer, no transfers
    0x06: b"\x00\x00\x00\x00",  # TransferBlock, no words
    0x08: b"\x00\x00\x00\x00\x00",  # WriteABORT
    0x09: b"\x00\x00",  # Delay, none
    0x0A: b"",  # ResetTarget
    0x10: b"\x00\x00\x00\x00\x00\x00",  # SWJ_Pins, no wait
    0x11: b"\x40\x42\x0f\x00",  # SWJ_Clock, 1 MHz
    0x12: b"\x08\xa5",  # SWJ_Sequence
    0x13: b"\x00",  # SWD_Configure
    0x14: b"\x01\x08\xa5",  # JTAG_Sequence
    0x15: b"\x01\x04",  # JTAG_Configure
    0x16: b"\x00",  # JTAG_IDCODE
    0x17: b"\x01",  # SWO_Transport
    0x18: b"\x01",  # SWO_Mode
    0x19: b"\x00\xc2\x01\x00",  # SWO_Baudrate
    0x1A: b"\x00",  # SWO_Control
    0x1B: b"",  # SWO_Status
    0x1C: b"\x00\x01",  # SWO_Data
    0x1D: b"\x01\x08\xa5",  # SWD_Sequence
    0x1E: b"\x00\x01",  # SWO_ExtendedStatus
    0x7F: b"\x01\x00\xf0",  # ExecuteCommands, one Info
    0x82: b"",  # our CJTAG_INFO
    0x95: b"\x00",  # our DAP_JTAG_Format, conventional JTAG, which with no connection clears a selection
    0x96: b"\x02\x01",  # our DAP_JTAG_Escape, refused with no JTAG connection
    # Our TARGET, reading the supply. The emulator's ADC never finishes calibrating, so this takes
    # the timeout path and answers DAP_ERROR: what is checked is that it answers at all, which is
    # the property that matters on hardware too.
    0x86: b"\x00\x00",
    0x8E: b"\x00\x00\x00",  # our DIO, only reading
}
ID_DAP_INVALID = 0xFF
SWO_COMMANDS = (0x17, 0x18, 0x19, 0x1A, 0x1B, 0x1C, 0x1E)
# Where the cycle counter and its two enables live, from the ARMv8-M core definitions.
DCB_DEMCR, DWT_CTRL, DWT_CYCCNT = 0xE000EDFC, 0xE0001000, 0xE0001004
DEMCR_TRCENA, DWT_CYCCNTENA, DWT_NOCYCCNT = 1 << 24, 1 << 0, 1 << 25


def check_timestamp(c: Checker, elf: str) -> None:
    """DWT is powered down until TRCENA, and the counter does not run until CYCCNTENA.

    Without both, TIMESTAMP_GET reads zero forever: DAP_SWJ_Pins with a wait spins on a deadline
    that never arrives, and a transfer asked for a timestamp reports nothing.
    """
    probe = Machine(elf, Target([]), restart_at=set(), model=Model())
    if "board_timestamp_init" not in probe.sym:
        c.note("board_timestamp_init was inlined away; the cycle counter not checked")
        return
    probe.call("board_timestamp_init")
    demcr = int.from_bytes(probe.uc.mem_read(DCB_DEMCR, 4), "little")
    ctrl = int.from_bytes(probe.uc.mem_read(DWT_CTRL, 4), "little")
    trcena = c.check(demcr & DEMCR_TRCENA, "TRCENA is clear, so DWT stays powered down")
    cyccnt = c.check(ctrl & DWT_CYCCNTENA, "CYCCNTENA is clear, so the cycle counter never runs")
    c.note(
        "cycle counter: TRCENA "
        + ("set" if trcena else "CLEAR")
        + ", CYCCNTENA "
        + ("set" if cyccnt else "CLEAR")
    )


def check_commands(c: Checker, elf: str, code_lab: bool, swo: bool) -> None:
    """Every command in COMMANDS has to answer. The claim is that none is a downgrade.

    One caveat worth keeping honest. CPU 0's clock setup never runs here, so the 96 MHz clock reads
    as 0 Hz, SWO_Baudrate makes its rate from the main clock instead, and capture never starts.
    The SWO commands answer, which is what is being checked, but nothing here says SWO works: that
    is tools/swo_ring_test.c for the arithmetic and the bench for the rest. A build without SWO has
    to refuse them.
    """
    probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())
    answered = 0
    commands = {cmd: ops for cmd, ops in DAP_COMMANDS.items() if swo or cmd not in SWO_COMMANDS}
    for cmd in SWO_COMMANDS if not swo else ():
        reply = probe.command(bytes([cmd]) + DAP_COMMANDS[cmd])
        if not reply or reply[0] != ID_DAP_INVALID:
            c.problems.append(f"command {cmd:#04x} should answer ID_DAP_Invalid in a build without SWO")
    for cmd, operands in commands.items():
        reply = probe.command(bytes([cmd]) + operands)
        if not reply:
            c.problems.append(f"command {cmd:#04x} returned nothing")
        elif reply[0] == ID_DAP_INVALID:
            c.problems.append(f"command {cmd:#04x} answered ID_DAP_Invalid")
        elif reply[0] != cmd:
            c.problems.append(f"command {cmd:#04x} echoed {reply[0]:#04x}")
        else:
            answered += 1
    # Anything we do not implement has to say so rather than echo itself back. 0x85 was a restart;
    # the EP0 request (src/reboot_usb.h) is the only one now, so a stray 0x85 must not reset.
    for cmd in (0x07, 0x85, 0x88, 0x9F):
        reply = probe.command(bytes([cmd, 0, 0, 0]))
        if cmd == 0x07:
            continue  # TransferAbort is handled out of band and answers nothing
        if cmd == 0x88 and code_lab:
            continue  # check_identity verifies the lab's info command
        if not reply or reply[0] != ID_DAP_INVALID:
            c.problems.append(f"command {cmd:#04x} should answer ID_DAP_Invalid")
    c.note(
        f"{answered} of {len(commands)} commands answered, unimplemented ids rejected"
        + (" (SWO answering, capture not started)" if swo else ", SWO not built")
    )


# Counts that would exceed a packet in ARM's unbounded command layer. Sized dispatch must reject
# or shorten them before a handler writes its reply.
OVERFLOW_CASES = [
    ("TransferBlock, 128 words", bytes([0x06, 0]) + u16(128) + bytes([0x0F])),
    ("TransferBlock, 4000 words", bytes([0x06, 0]) + u16(4000) + bytes([0x0F])),
    ("TransferBlock, 65535 words", bytes([0x06, 0]) + u16(65535) + bytes([0x0F])),
    ("Transfer, 255 reads", bytes([0x05, 0, 255]) + bytes([0x0F]) * 255),
    ("Transfer, 255 timestamped reads", bytes([0x05, 0, 255]) + bytes([0x8F]) * 255),
    ("ExecuteCommands, 255 x DAP_Info", bytes([0x7F, 255]) + bytes([0x00, 0xFF]) * 255),
    (
        "ExecuteCommands, 255 x Transfer",
        bytes([0x7F, 255]) + (bytes([0x05, 0, 255]) + bytes([0x0F]) * 255) * 2,
    ),
]


def check_response_bounds(c: Checker, elf: str, packet_size: int) -> None:
    """Fence the reply at the transport limit and check the linked private buffer's size."""
    sym = symbols_with_size(elf)
    if not c.check("response_copy" in sym, "private response buffer missing from bounds checks"):
        return
    size = sym["response_copy"][1]
    c.check(size == packet_size, f"private response buffer is {size} bytes, wanted {packet_size}")
    resp = SCRATCH + 0x400
    ceiling = SRAM[0] + SRAM[1] - 0x1000  # clear of the stack, which is at the top
    if resp + size >= ceiling:
        c.problems.append(f"the response buffer is {size} bytes, too large to fence in the harness")
        return

    worst = 0
    for label, payload in OVERFLOW_CASES:
        probe = build(elf, "swd", True, Model())
        dap_setup(probe)
        probe.command(bytes([0x02, 1]))  # Connect, SWD
        probe.command(bytes([0x11]) + u32(10_000_000))  # SWJ_Clock
        probe.command(bytes([0x04, 0]) + u16(100) + u16(0))  # TransferConfigure
        probe.command(bytes([0x13, 0x00]))  # SWD_Configure
        probe.uc.mem_write(SCRATCH, payload + bytes(0x400 - len(payload)))
        probe.uc.mem_write(resp, b"\xee" * (ceiling - resp))
        try:
            produced = probe.call("DAP_ExecuteCommandSized", SCRATCH, min(len(payload), packet_size), packet_size,
                                  resp) & 0xFFFF
        except SystemExit as exc:
            c.problems.append(f"{label} faulted: {exc}")
            continue
        tail = bytes(probe.uc.mem_read(resp + packet_size, ceiling - resp - packet_size))
        past = len(tail.rstrip(b"\xee"))
        if past:
            c.problems.append(f"{label} wrote {past} bytes past the {packet_size}-byte reply capacity")
        if produced > packet_size:
            c.problems.append(f"{label} returned {produced} bytes for a {packet_size}-byte reply capacity")
        worst = max(worst, produced)
    if not c.problems:
        c.note(
            f"the longest reply {len(OVERFLOW_CASES)} oversized requests could produce is {worst}"
            f" bytes, inside the {size}-byte buffer"
        )


# A request can drive a write or a read past a buffer as well as a reply past one, and these are
# the commands where ARM's handler takes a count from the request and never compares it with
# anything. `DAP_ExecuteCommand` is handed a pointer and no length, so no handler can know how
# much of the packet actually arrived.
REQUEST_CASES = [
    # 255 devices into eight-element ir_length, ir_before and ir_after arrays.
    ("JTAG_Configure, 255 devices", bytes([0x15, 255]) + bytes([4]) * 255),
    # 255 sequences of 64 clocks: nine request bytes each, out of a 512-byte packet.
    ("SWD_Sequence, 255 x 64 clocks", bytes([0x1D, 255]) + bytes([0x00] + [0xAA] * 8) * 255),
    ("JTAG_Sequence, 255 x 64 clocks", bytes([0x14, 255]) + bytes([0x00] + [0xAA] * 8) * 255),
]


def check_request_bounds(c: Checker, elf: str, packet_size: int) -> None:
    """Nothing a host can send may write past DAP_Data or read past the request buffer.

    A different class from the reply check above: these counts drive a write into a fixed array,
    or a walk forward through the request. A JTAG chain of 255 devices is a write past three
    eight-element arrays, and a 255-sequence list walks about 2 KB forward through a 512-byte
    request buffer and clocks whatever is there onto the wire.

    **The refusal is what this check rests on, not the memory snapshot.** Unbuilt, the array write
    is undefined once the index reaches 8 and GCC uses that to bound the loop, so the snapshot
    stays clean even on an image with no guard at all. It is kept because another compiler, or
    another optimisation level, need not make the same choice.
    """
    sym = symbols_with_size(elf)
    if "DAP_Data" not in sym:
        c.note("DAP_Data was folded away; its bounds not checked")
        return
    base, size = sym["DAP_Data"]
    watch = 0x800

    for label, payload in REQUEST_CASES:
        probe = build(elf, "swd", True, Model())
        dap_setup(probe)
        probe.command(bytes([0x02, 1]))  # Connect, SWD
        probe.uc.mem_write(SCRATCH, payload[:0x400] + bytes(max(0, 0x400 - len(payload))))
        before = bytes(probe.uc.mem_read(base + size, watch))
        resp = SCRATCH + 0x400
        try:
            probe.call("DAP_ExecuteCommandSized", SCRATCH, min(len(payload), packet_size), packet_size, resp)
        except SystemExit as exc:
            c.problems.append(f"{label} faulted: {exc}")
            continue
        after = bytes(probe.uc.mem_read(base + size, watch))
        expected = bytearray(before)
        if payload[0] == 0x15 and "jtag_gen_command" in sym:
            # Rejected JTAG configurations still update the dispatch command marker.
            marker = sym["jtag_gen_command"][0] - base - size
            if 0 <= marker < watch:
                expected[marker] = payload[0]
        if expected != after:
            spoiled = sum(1 for x, y in zip(expected, after) if x != y)
            c.problems.append(f"{label} changed {spoiled} bytes past the {size}-byte DAP_Data")
        reply = bytes(probe.uc.mem_read(resp, 2))
        if reply[0] != ID_DAP_INVALID and (reply[0] != payload[0] or reply[1] != 0xFF):
            c.problems.append(f"{label} answered {reply.hex()}, wanted the command id then DAP_ERROR")
    if not c.problems:
        c.note(f"{len(REQUEST_CASES)} oversized requests refused; neighbouring writes limited to the command marker")


def check_bounded_commands(c: Checker, elf: str, slots: int) -> None:
    sym = symbols_with_size(elf)
    stage = shared_offsets(slots, "response", "response[1]", small_enums=short_enums(elf),
                           struct_type="dap_stage_t")
    stride = stage["response[1]"] - stage["response"]
    buffers = [sym["response_copy"][0]] + [sym["dap_stage"][0] + stage["response"] + stride * i
                                         for i in range(slots)]
    for capacity, response in ((capacity, buffer) for capacity in (64, 512) for buffer in buffers):
        probe = build(elf, "swd", True, Model())
        dap_setup(probe)
        probe.command(bytes([2, 1]))
        probe.command(bytes([0x11]) + u32(10_000_000))
        state, state_size = sym["DAP_Data"]

        def execute(payload: bytes, received: int | None = None, *, legacy: bool = False) -> bytes:
            probe.uc.mem_write(SCRATCH, payload + bytes(1024 - len(payload)))
            probe.uc.mem_write(response, bytes([0xee]) * capacity)
            guard = bytes(probe.uc.mem_read(response + capacity, 32))
            if legacy:
                result = probe.call("DAP_ExecuteCommand", SCRATCH, response)
            else:
                result = probe.call("DAP_ExecuteCommandSized", SCRATCH,
                                    len(payload) if received is None else received, capacity, response)
            c.check(probe.uc.reg_read(UC_ARM_REG_PC) == RETURN_MAGIC, "bounded command did not return")
            produced = result & 0xffff
            c.check(produced <= capacity, "bounded command exceeded transport capacity")
            c.check(bytes(probe.uc.mem_read(response + capacity, 32)) == guard,
                    "bounded command changed reply guard")
            return bytes(probe.uc.mem_read(response, min(produced, capacity)))

        for stale_hz in (1_000_000, 5_000_000):
            before = bytes(probe.uc.mem_read(state, state_size))
            c.check(execute(bytes([0x11]) + u32(stale_hz), 1) == b"\xff", "short clock was accepted")
            c.check(bytes(probe.uc.mem_read(state, state_size)) == before, "short clock changed DAP state")
            for symbol in ("swd_gen_clock_hz", "jtag_gen_clock_hz"):
                if symbol in probe.sym:
                    c.check(bytes(probe.uc.mem_read(probe.sym[symbol], 4)) == u32(10_000_000),
                            "short clock changed generator clock")
        for payload in (bytes([6, 0, 1, 0, 0]), bytes([0x1d, 1, 8])):
            before = bytes(probe.uc.mem_read(state, state_size))
            c.check(execute(payload) == b"\xff", "truncated transfer/sequence accepted")
            c.check(bytes(probe.uc.mem_read(state, state_size)) == before, "truncated command changed state")
        reply = execute(bytes([6, 0, 0xff, 0xff, 2]))
        c.check(len(reply) == capacity and int.from_bytes(reply[1:3], "little") == (capacity - 4) // 4,
                "block read did not match transport ceiling")
        if capacity == 512 and "DAP_ExecuteCommand" in probe.sym:
            c.check(execute(bytes([6, 0, 0xff, 0xff, 2]), legacy=True) == reply,
                    "legacy entry point bypassed the packet ceiling")
        if capacity == 64:
            c.check(execute(bytes([0x1d, 8]) + bytes([0x80]) * 8) == b"\xff",
                    "oversized input sequence accepted")
        for prefix in (b"", bytes([2, 1]), bytes([2, 1, 2, 1])):
            payload = bytes([0x7f, len(prefix) // 2 + 2]) + prefix + bytes([0x11, 2, 2])
            reply = execute(payload)
            c.check(reply == bytes([0x7f, len(prefix) // 2]) + bytes([2, 1]) * (len(prefix) // 2),
                    "malformed batch lost prior replies or counted rejected command")
            c.check(bytes(probe.uc.mem_read(state, 1)) == b"\x01", "rejected batch tail changed port")
            c.check(execute(bytes([2, 1])) == bytes([2, 1]), "command after malformed batch failed")
        # Modes 10 and 15 are Verge Aux's alone, but their DIO mask is part of the request in a batch.
        for mode in (10, 15):
            reply = execute(bytes([0x7f, 2, 0x90, mode, 0x0f, 0, 0xff]))
            c.check(reply == bytes([0x7f, 2, 0x90, 0xff, 0, 2]) + u16(capacity),
                    f"0x90 mode {mode} in a batch: {reply.hex()}")
        if capacity == 64:
            payload = bytes([0x7f, 17]) + bytes([0, 0xff]) * 14 + bytes([0, 0xfe, 2, 1, 2, 2])
            reply = execute(payload)
            c.check(len(reply) == 63 and reply[:2] == bytes([0x7f, 16]), "full batch reply framing")
            c.check(bytes(probe.uc.mem_read(state, 1)) == b"\x01", "overflowing Connect executed")
        c.check(execute(bytes([0x7f, 1])) == bytes([0x7f, 0]), "empty batch payload accepted")
        disconnects = (capacity - 6) // 2
        payload = bytes([0x7f, disconnects + 2]) + bytes([3]) * disconnects + bytes([0, 0xff, 2, 1])
        reply = execute(payload)
        c.check(reply == bytes([0x7f, disconnects + 1]) + bytes([3, 0]) * disconnects + bytes([0, 2]) + u16(capacity),
                "exact-capacity batch reply or executed count changed")
        c.check(bytes(probe.uc.mem_read(state, 1)) == b"\x00", "command after full batch reply executed")
        c.check(execute(bytes([2, 1])) == bytes([2, 1]), "short reply after full batch failed")
    c.note("HID/bulk boundaries, malformed commands and full batches in private and every staged reply buffer")
    if "DAP_ExecuteCommand" not in sym:
        c.note("legacy DAP_ExecuteCommand is unlinked; its wrapper is not exercised")


def check_cjtag_commands(c: Checker, probe: Machine) -> None:
    """DAP_JTAG_Format (vendor 0x95) and DAP_JTAG_Escape (0x96) without a target: Format of the
    values offered, refused over SWD; while disconnected it selects the format the next DAP_Connect(2)
    starts in and moves no pin, on a JTAG connection it changes the format at once; into an OScan
    format TCKC low and TDI let go, back to 0 TDI driven high; every connection the probe accepts
    using the selection up, DAP_Connect(2) into one framing with TCKC low, TDI let go and no TCKC rise,
    a live format not carrying into a connect, DAP_Disconnect ending framing and clearing the
    selection; a refused command moving no pin and changing nothing; no TCKC period from Format, DAP_Connect or DAP_Disconnect on leaving OScan2 or OScan6,
    whichever idle state framed clocks left the TAP in; Escape only on a JTAG connection, of 2
    edges or more from level 0 or 1; raw DAP_SWJ_Sequence while framing. Framing on or off is what
    vendor 0x82's flag bit 1 reports."""
    def framing() -> bool:
        reply = probe.command(bytes([0x82]))
        return bool(reply[7] & 0x02)

    def quiet(name: str, request: bytes) -> None:
        """`request` sends no TCKC period: the trailing frame in OScan2 and OScan6 is the host's. Arm's
        pin set-up may still raise TCKC once, or let the pins go."""
        probe.pin_events = []
        probe.command(request)
        events, probe.pin_events = probe.pin_events, None
        levels = [0] + [clock for _, clock, _ in events]
        falls = sum(1 for a, b in zip(levels, levels[1:]) if (a, b) == (1, 0))
        checks.append((f"{name} sent {falls} TCKC periods", falls == 0))

    ok = {0x95: bytes([0x95, 0]), 0x96: bytes([0x96, 0])}
    err = {0x95: bytes([0x95, 0xFF]), 0x96: bytes([0x96, 0xFF])}
    # Escapes pace from the clock delay DAP_Setup or DAP_SWJ_Clock sets, and link-time optimisation
    # folds DAP_Setup into main.
    probe.command(bytes([0x11]) + (1_000_000).to_bytes(4, "little"))
    checks: list[tuple[str, bool]] = []

    refusals = (err[0x95], err[0x96], bytes([0x02, 0]))

    def answer(name: str, request: bytes, want: bytes) -> None:
        """A refusal also has to leave every pin alone: no write that moves TCKC or TMSC on the way,
        and port 0's levels and directions as they were."""
        refusal = want in refusals
        before = (probe.level, probe.dir)
        if refusal:
            probe.pin_events = []
        got = probe.command(request)
        events, probe.pin_events = probe.pin_events, None
        checks.append((f"{name} answered {got.hex()}, wanted {want.hex()}", got == want))
        if refusal:
            after = (probe.level, probe.dir)
            checks.append((f"{name}, refused, moved pins: level {before[0]:#x} to {after[0]:#x}, direction "
                           f"{before[1]:#x} to {after[1]:#x}, {len(events)} TCKC or TMSC changes on the way",
                           after == before and not events))

    def tdi() -> str:
        """TDI as the probe leaves it: driven high, driven low or let go."""
        if not (probe.dir >> PIN_TDI) & 1:
            return "let go"
        return "high" if (probe.level >> PIN_TDI) & 1 else "low"

    def still(name: str, request: bytes, want: bytes) -> None:
        """An accepted command that must leave every pin as it was: no TCKC or TMSC change on the way,
        and port 0's levels and directions unchanged."""
        before = (probe.level, probe.dir)
        probe.pin_events = []
        got = probe.command(request)
        events, probe.pin_events = probe.pin_events, None
        after = (probe.level, probe.dir)
        checks.append((f"{name} answered {got.hex()}, wanted {want.hex()}", got == want))
        checks.append((f"{name} moved pins: level {before[0]:#x} to {after[0]:#x}, direction {before[1]:#x} to "
                       f"{after[1]:#x}, {len(events)} TCKC or TMSC changes", after == before and not events))

    def connect_into(name: str, request: bytes) -> None:
        """DAP_Connect(2) into a selected format: framing, TCKC low, TDI let go, and no TCKC rise on
        the way, which conventional JTAG's set-up would make."""
        probe.pin_events = []
        got = probe.command(request)
        events, probe.pin_events = probe.pin_events, None
        levels = [0] + [clock for _, clock, _ in events]
        rises = sum(1 for a, b in zip(levels, levels[1:]) if (a, b) == (0, 1))
        clock = (probe.level >> PIN_TCK) & 1
        checks.append((f"{name} answered {got.hex()}, wanted 0202", got == bytes([0x02, 2])))
        checks.append((f"{name}: framing {framing()}, TCKC {clock}, TDI {tdi()}, {rises} TCKC rises; wanted "
                       "framing, TCKC low, TDI let go, none", framing() and clock == 0 and tdi() == "let go" and rises == 0))

    # Disconnected, Format selects the next JTAG connection's format and moves nothing.
    answer("Escape with nothing connected", bytes([0x96, 10, 1]), err[0x96])
    for value in (0, 1, 2, 3, 5, 6, 0xFF):
        if value in (0, 1, 2, 5, 6):
            still(f"Format {value} while disconnected", bytes([0x95, value]), ok[0x95])
        else:
            answer(f"Format {value} while disconnected", bytes([0x95, value]), err[0x95])
        checks.append((f"framing while disconnected after Format {value}", not framing()))
    answer("DAP_Connect(1), which uses the selection up", bytes([0x02, 1]), bytes([0x02, 1]))
    for value in (0, 1, 2):
        answer(f"Format {value} over SWD", bytes([0x95, value]), err[0x95])
    answer("Escape over SWD", bytes([0x96, 10, 1]), err[0x96])
    answer("DAP_Connect(2) after SWD used the selection up", bytes([0x02, 2]), bytes([0x02, 2]))
    checks.append(("framing after DAP_Connect(2) with nothing selected", not framing()))
    answer("Format 0 on a conventional JTAG connection", bytes([0x95, 0]), ok[0x95])
    checks.append((f"framing, or TDI {tdi()}, after Format 0 on a conventional JTAG connection",
                   not framing() and tdi() == "high"))

    for value in (3, 4, 7, 8, 9, 0xFF):
        answer(f"Format {value}", bytes([0x95, value]), err[0x95])
    checks.append(("framing after a refused Format", not framing()))
    answer("Format 1", bytes([0x95, 1]), ok[0x95])
    checks.append(("no framing after Format 1", framing()))
    clock = (probe.level >> PIN_TCK) & 1
    checks.append((f"TDI {tdi()} and TCKC at {clock} after Format 1, wanted TDI let go and TCKC low",
                   tdi() == "let go" and clock == 0))
    answer("Format 3 while framing", bytes([0x95, 3]), err[0x95])
    checks.append(("framing stopped by a refused Format", framing()))
    answer("raw DAP_SWJ_Sequence while framing", bytes([0x12, 8, 0xA5]), bytes([0x12, 0]))
    answer("Escape of 0 edges", bytes([0x96, 0, 1]), err[0x96])
    answer("Escape of 1 edge", bytes([0x96, 1, 1]), err[0x96])
    answer("Escape from level 2", bytes([0x96, 10, 2]), err[0x96])
    answer("Escape of 10 edges while framing", bytes([0x96, 10, 1]), ok[0x96])
    checks.append(("framing stopped by an escape", framing()))
    answer("Format 0", bytes([0x95, 0]), ok[0x95])
    checks.append(("framing still on after Format 0", not framing()))
    checks.append((f"TDI {tdi()} after Format 0 from OScan1, wanted high", tdi() == "high"))
    answer("Escape of 7 edges in conventional JTAG", bytes([0x96, 7, 0]), ok[0x96])
    answer("Format 2", bytes([0x95, 2]), ok[0x95])
    answer("DAP_Connect(3), which DAP_Connect refuses", bytes([0x02, 3]), bytes([0x02, 0]))
    checks.append(("framing stopped by a refused DAP_Connect", framing()))
    answer("Format 6, from OScan2", bytes([0x95, 6]), ok[0x95])
    checks.append(("no framing after Format 6 from OScan2", framing()))
    answer("DAP_Connect(2) while framing", bytes([0x02, 2]), bytes([0x02, 2]))
    checks.append(("framing after a DAP_Connect(2) while framing, which starts conventional", not framing()))
    answer("Format 6", bytes([0x95, 6]), ok[0x95])
    answer("DAP_Disconnect while framing", bytes([0x03]), bytes([0x03, 0]))
    checks.append(("framing on after DAP_Disconnect", not framing()))
    answer("Format 6 after DAP_Disconnect", bytes([0x95, 6]), ok[0x95])
    connect_into("DAP_Connect(2) into OScan6", bytes([0x02, 2]))
    answer("DAP_Connect(2) on a live OScan6 connection", bytes([0x02, 2]), bytes([0x02, 2]))
    checks.append(("framing after DAP_Connect(2) on a live connection, which carries nothing over", not framing()))
    probe.command(bytes([0x03]))
    answer("Format 1 while disconnected, then Format 0", bytes([0x95, 1]), ok[0x95])
    answer("Format 0 while disconnected", bytes([0x95, 0]), ok[0x95])
    answer("DAP_Connect(2) after Format 0 cleared the selection", bytes([0x02, 2]), bytes([0x02, 2]))
    checks.append(("framing after Format 0 cleared the selection", not framing()))
    probe.command(bytes([0x03]))
    answer("Format 1 while disconnected, then DAP_Disconnect", bytes([0x95, 1]), ok[0x95])
    answer("DAP_Disconnect while disconnected", bytes([0x03]), bytes([0x03, 0]))
    answer("DAP_Connect(2) after DAP_Disconnect cleared the selection", bytes([0x02, 2]), bytes([0x02, 2]))
    checks.append(("framing after DAP_Disconnect cleared the selection", not framing()))
    probe.command(bytes([0x03]))
    answer("Format 5 while disconnected, then a refused DAP_Connect", bytes([0x95, 5]), ok[0x95])
    answer("DAP_Connect(3) while disconnected", bytes([0x02, 3]), bytes([0x02, 0]))
    connect_into("DAP_Connect(2) after a refused DAP_Connect kept the selection", bytes([0x02, 2]))
    probe.command(bytes([0x03]))
    answer("Format 2 while disconnected, for the tracker", bytes([0x95, 2]), ok[0x95])
    connect_into("DAP_Connect(2) into OScan2", bytes([0x02, 2]))
    probe.pin_events = []
    probe.command(bytes([0x14, 1, 0x01, 0x00]))
    events, probe.pin_events = probe.pin_events, None
    levels = [0] + [clock for _, clock, _ in events]
    n = sum(1 for a, b in zip(levels, levels[1:]) if (a, b) == (0, 1))
    checks.append((f"OScan2 TMS 0 after connecting into it took {n} TCKC periods, wanted 1 (Run-Test/Idle)", n == 1))
    probe.command(bytes([0x03]))
    answer("Format 1 while disconnected, then DAP_Connect(0)", bytes([0x95, 1]), ok[0x95])
    answer("DAP_Connect(0) to SWD uses the selection up", bytes([0x02, 0]), bytes([0x02, 1]))
    probe.command(bytes([0x03]))
    answer("DAP_Connect(2) after DAP_Connect(0)", bytes([0x02, 2]), bytes([0x02, 2]))
    checks.append(("framing after the default port used the selection up", not framing()))
    answer("Format 2, then DAP_Connect(1)", bytes([0x95, 2]), ok[0x95])
    answer("DAP_Connect(1) while framing", bytes([0x02, 1]), bytes([0x02, 1]))
    checks.append(("framing on over SWD", not framing()))
    answer("DAP_Connect(2) after a connection over SWD", bytes([0x02, 2]), bytes([0x02, 2]))
    checks.append(("framing after DAP_Connect(1) and DAP_Connect(2)", not framing()))
    answer("Format 5, then DAP_Connect(0)", bytes([0x95, 5]), ok[0x95])
    answer("DAP_Connect(0), the default port", bytes([0x02, 0]), bytes([0x02, 1]))
    checks.append(("framing after DAP_Connect(0)", not framing()))
    answer("DAP_Connect(2) after DAP_Connect(0)", bytes([0x02, 2]), bytes([0x02, 2]))

    # Leaving OScan2 or OScan6 sends no TCKC period from any state a host idles the TAP in after
    # framed clocks: Run-Test/Idle, Test-Logic-Reset, and Pause-DR, which loops on TMS 0 too.
    idle = (("Run-Test/Idle", (0,)), ("Test-Logic-Reset", (1, 1, 1)), ("Pause-DR", (1, 0, 1, 0)))
    leaving = (("Format 0", bytes([0x95, 0])), ("DAP_Connect(2)", bytes([0x02, 2])), ("DAP_Disconnect", bytes([0x03])))
    for value in (2, 6):
        for state, tms in idle:
            walk = bytes([0x14, len(tms)]) + b"".join(bytes([0x41 if bit else 0x01, 0x01]) for bit in tms)
            for name, request in leaving:
                probe.command(bytes([0x02, 2]))
                answer(f"Format {value} before {name}", bytes([0x95, value]), ok[0x95])
                answer(f"framed TMS {tms} in OScan{value}", walk, bytes([0x14, 0]))
                quiet(f"{name} from OScan{value} in {state}", request)
    probe.command(bytes([0x03]))
    for text, passed in checks:
        c.check(passed, f"cJTAG commands: {text}")
    c.note("cJTAG commands: DAP_JTAG_Format of the values offered, selecting while disconnected and "
           "changing a live JTAG connection at once, each accepted connection using the selection up and "
           "DAP_Connect(2) into one with no TCKC rise, a refused DAP_Connect changing nothing, no TCKC period on "
           "leaving OScan2 or OScan6 from Run-Test/Idle, Test-Logic-Reset or Pause-DR, DAP_JTAG_Escape's "
           "refusals, raw DAP_SWJ_Sequence while framing")


def check_identity(c: Checker, elf: str, code_lab: bool) -> None:
    """A host has to be able to recognise this firmware and tell two builds of it apart.

    Three things carry it, and they have to agree. The vendor command answers a magic, a
    capability bitmap and the build string, for a host that knows us. DAP_Info's product firmware
    version answers the same build string, for one that does not -- pyOCD and OpenOCD can read it
    without knowing anything about this image. And the protocol version stays ARM's, because it
    describes CMSIS-DAP rather than us.
    """
    probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())

    reply = probe.command(bytes([0x82]))
    if len(reply) < 9 or reply[0] != 0x82:
        c.problems.append(f"vendor 0x82 answered {reply.hex()}, which is not an identity")
        return
    magic, version, flags, length = reply[1:6], reply[6], reply[7], reply[8]
    build = reply[9 : 9 + length].decode("ascii", "replace")
    if magic != b"CJTAG":
        c.problems.append(f"vendor 0x82 magic is {magic!r}, wanted b'CJTAG'")
    if version != 9:
        c.problems.append(f"vendor 0x82 format version is {version}, wanted 9")
    # The plain board, format 4 to 6's formats cleared, then the extended capabilities. A host finds
    # the cJTAG formats by trying them with DAP_JTAG_Format.
    tail = reply[9 + length :]
    want = bytes([0]) + bytes(4) + bytes(4)
    if tail != want:
        c.problems.append(f"vendor 0x82 ends {tail.hex()!r}, wanted the plain board's {want.hex()}")
    # Bits 0 and 4 are what hosts that know only vendor 0x83 frame by.
    if flags & 0x11:
        c.problems.append(f"vendor 0x82 flags {flags:#04x} claim the old cJTAG control")
    if flags & 0x02:
        c.problems.append("vendor 0x82 says framing is on before anything turned it on")
    if not build:
        c.problems.append("vendor 0x82 carries no build string, so two builds look identical")
    check_cjtag_commands(c, probe)

    # DAP_Info 0x09, the product firmware version. ARM leaves it a stub returning nothing.
    info = probe.command(bytes([0x00, 0x09]))
    reported = info[2 : 2 + info[1]].rstrip(b"\x00").decode("ascii", "replace") if len(info) > 1 else ""
    if not reported:
        c.problems.append("DAP_Info 0x09 is empty, so a host that does not know us cannot tell builds apart")
    elif reported != build:
        c.problems.append(f"DAP_Info 0x09 says {reported!r} and vendor 0x82 says {build!r}")

    # The protocol version is ARM's and must not be repurposed as ours.
    proto = probe.command(bytes([0x00, 0x04]))
    proto_str = proto[2 : 2 + proto[1]].rstrip(b"\x00").decode("ascii", "replace") if len(proto) > 1 else ""
    if proto_str == build:
        c.problems.append("DAP_Info 0x04 carries the build string; it is the CMSIS-DAP version")

    def info_str(sub: int) -> str:
        reply = probe.command(bytes([0x00, sub]))
        if len(reply) < 2:
            return ""
        return reply[2 : 2 + reply[1]].rstrip(b"\x00").decode("ascii", "replace")

    vendor, product = info_str(0x01), info_str(0x02)
    # The specification stipulates that the product string contain "CMSIS-DAP", and for a v1 HID
    # probe it is the only thing OpenOCD matches on -- see cmsis_dap_usb_hid.c, which quotes the
    # spec. probe-rs matches the interface string instead, so a rename would break other tools
    # first and look like a host bug.
    if "CMSIS-DAP" not in product:
        c.problems.append(f"product string {product!r} has no 'CMSIS-DAP'; the spec requires it")
    # NXP built the hardware, not this firmware. The USB vendor id stays theirs because hosts bind
    # on it; the string must not.
    if "NXP" in vendor:
        c.problems.append(f"vendor string {vendor!r} claims NXP, who did not write this")
    if not vendor:
        c.problems.append("vendor string is empty")
    c.note(f"strings: vendor {vendor!r}, product {product!r}")

    lab = probe.command(bytes([0x88, 0]))
    if code_lab:
        if len(lab) != 19 or lab[0] != 0x88 or lab[1] != 0 or lab[2] != 2:
            c.problems.append(f"vendor 0x88 lab info answered {lab.hex()}, wanted two arenas")
        else:
            c.note("vendor 0x88 code lab: two arenas reported")
    elif not lab or lab[0] != ID_DAP_INVALID:
        c.problems.append("vendor 0x88 should answer ID_DAP_Invalid until something implements it")
    # The sample probe is the lab build's too; check_sample_probe runs it there.
    sample = probe.command(bytes([0x87]))
    if not code_lab and (not sample or sample[0] != ID_DAP_INVALID):
        c.problems.append(f"vendor 0x87 answered {sample.hex()} outside the lab build")

    c.note(f"identity: vendor 0x82 magic CJTAG v{version} flags {flags:#04x}, build {build!r}")


# What DAP_Info tells a host about the probe. probe-rs sizes its buffers from the packet size and
# decides what it may ask for from the capabilities, so a wrong answer here breaks every transfer
# rather than one.
CAPABILITY_BITS = {
    0: "SWD",
    1: "JTAG",
    2: "SWO UART",
    3: "SWO Manchester",
    4: "atomic commands",
    5: "timestamps",
    6: "SWO streaming",
    7: "UART port",
}


def check_info(c: Checker, elf: str, packet_size: int, packet_count: int, swo: bool) -> None:
    probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())

    def info(sub: int) -> bytes:
        reply = probe.command(bytes([0x00, sub]))
        return reply[2 : 2 + reply[1]] if len(reply) > 1 else b""

    size = int.from_bytes(info(0xFF), "little")
    count = int.from_bytes(info(0xFE), "little")
    c.check(size == packet_size, f"DAP_Info reports a {size}-byte packet, wanted {packet_size}")
    c.check(count == packet_count, f"DAP_Info reports {count} packets, wanted {packet_count}")

    caps = info(0xF0)
    bits = caps[0] if caps else 0
    named = [n for b, n in CAPABILITY_BITS.items() if bits & (1 << b)]
    for wanted in ("SWD", "JTAG", "atomic commands", "timestamps") + (("SWO UART",) if swo else ()):
        c.check(wanted in named, f"DAP_Info does not claim {wanted}, which COMMANDS relies on")
    for unwanted in ("UART port",) + (() if swo else ("SWO UART",)):
        c.check(unwanted not in named, f"DAP_Info claims {unwanted}, which is not implemented")

    product = info(DAP_ID_PRODUCT).rstrip(b"\x00").decode("ascii", "replace")
    serial = info(DAP_ID_SER_NUM).rstrip(b"\x00").decode("ascii", "replace")
    c.check(bool(serial), "DAP_Info has no serial number, so two probes cannot be told apart")
    c.check(bool(product), "DAP_Info has no product name, so a host cannot say what it found")
    c.note(f"DAP_Info: {size}-byte packets x{count}, {', '.join(named)}")
    c.note(f"DAP_Info: product {product!r}, serial {serial!r}")
