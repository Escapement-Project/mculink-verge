"""The wire protocols' commands that need no target: JTAG's chain, cJTAG's format and escapes,
generation, the board's limits and the DPIDR probe."""

import re

from cycles import Machine, Model, RETURN_MAGIC, Target, build, dap_setup, symbols, u16, u32
from unicorn.arm_const import UC_ARM_REG_PC
from image_support import BOARDS, Checker, IOCON, shared_offsets, short_enums, symbols_with_size


def check_connect_on_capture_board(c: Checker, elf: str, slots: int) -> None:
    """A host connecting at 25 MHz to a target that answers at 9, which the default latency's build
    reads right. Elsewhere nothing is measured. On a board that can capture, a capture starting
    later rebuilds for its stall a build that does not serve 9, so the connection has to measure.
    JTAG connections measure there anyway (tools/jtag_latency_test.c, test_stall_connect)."""
    if "swd_sweep_last" not in symbols(elf):
        return
    from cycles import ID_SWJ_SEQUENCE, ID_TRANSFER, ID_VENDOR_SWD_GEN, timed_dpidr_target
    from energy_checks import INTEGRATION_FIELDS, attach_integration

    offsets = shared_offsets(slots, "energy_available", "energy_integration", small_enums=short_enums(elf))
    layout = shared_offsets(slots, *INTEGRATION_FIELDS, small_enums=short_enums(elf),
                            struct_type="struct energy_integration")
    for available in (0, 1):
        probe = timed_dpidr_target(elf, Model(), 9, 25_000_000)
        probe.uc.mem_write(probe.sym["dap_shared"] + offsets["energy_available"], bytes([available]))
        # A capture that is not running, so the measurement's hold has nothing to stop.
        attach_integration(probe, offsets, layout)
        probe.begin()
        probe.command(bytes([ID_SWJ_SEQUENCE, 54]) + bytes([0xFF] * 6 + [0x07]))  # 51 high, 3 low
        reply = probe.command(bytes([ID_TRANSFER, 0, 1, 0x02]))
        probe.end()
        state = probe.command(bytes([ID_VENDOR_SWD_GEN, 0, 0]))
        measurements = int.from_bytes(state[42:46], "little")
        board = "a board that can capture" if available else "a board without capture"
        c.check(reply[1:3] == bytes([1, 1]) and measurements == available and state[2] == (9 if available else 7),
                f"connecting at 25 MHz to latency 9 on {board}: DPIDR read answered {reply[1:7].hex()}, "
                f"latency {state[2]} after {measurements} measurements")
    c.note("a connection on a board that can capture measures a target the default latency reads right")


def check_jtag_chain(c: Checker, elf: str) -> None:
    probe = build(elf, "jtag", True, Model())
    dap_setup(probe)
    probe.command(bytes([2, 2]))
    probe.command(bytes([0x11]) + u32(10_000_000))
    state = symbols_with_size(elf)["DAP_Data"]
    for valid in (bytes([0x15, 1, 4]), bytes([0x15, 8]) + bytes([255]) * 8):
        c.check(probe.command(valid) == bytes([0x15, 0]), "valid JTAG chain rejected")
        before = bytes(probe.uc.mem_read(*state))
        for malformed in (bytes([0x15, 1, 0]), bytes([0x15, 3, 4, 4, 0])):
            c.check(probe.command(malformed) == bytes([0x15, 0xff]), "zero-length IR accepted")
            c.check(bytes(probe.uc.mem_read(*state)) == before, "rejected chain changed prior TAP configuration")
        # This command selects IR; the former zero-length countdown prevented it from returning.
        reply = probe.command(bytes([5, 0, 1, 2]))
        c.check(probe.uc.reg_read(UC_ARM_REG_PC) == RETURN_MAGIC and reply[0] == 5,
                "transfer after rejected chain did not return")
    c.check(probe.command(bytes([0x15, 0])) == bytes([0x15, 0]), "empty chain reset rejected")
    c.note("zero-length JTAG IRs rejected without changing the prior chain, including long-IR chains")


def check_stale_jtag_index(c: Checker, elf: str) -> None:
    """A command that names a TAP past the chain is refused, and leaves its index behind: ARM's
    handlers store it before they check it. A sequence uses no TAP and a transfer block sets its
    own, so neither may depend on that index; both used to fail until a valid transfer reset it.
    Vendor 0x8A's measurement scans at the index left, so it is refused there and keeps the latency
    in use: it used to measure past the chain's arrays and set a latency that failed every read."""
    from cycles import JTAG_DR_OK, JtagTap
    word = 0x12345678
    product = "jtag_gen_clock_hz" in symbols_with_size(elf)
    for poison, refused in ((bytes([5, 40, 1, 0x02]), bytes([5, 0, 0])), (bytes([0x16, 40]), bytes([0x16, 0xFF]))):
        probe = Machine(elf, Target([]), restart_at=set(), model=Model(), timed=False)
        probe.tap = JtagTap(JTAG_DR_OK | (word << 3), 35)
        for setup in (bytes([2, 2]), bytes([0x11]) + u32(10_000_000), bytes([4, 0]) + u16(0) + u16(0),
                      bytes([0x15, 1, 4])):
            probe.command(setup)
        # The TAP model sees the wire only between begin() and end().
        probe.begin()
        what = f"after {poison.hex()}"
        c.check(probe.command(poison) == refused, f"{what}: the out-of-range index was not refused")
        if product:
            latency = probe.command(bytes([0x8A, 0, 0, 0]))[3]
            reply = probe.command(bytes([0x8A, 0, 0, 1]))
            c.check(reply[1] == 0xFF and reply[3] == latency,
                    f"{what}: a measurement at the index left answered {reply[1]:#04x}, latency {latency} -> {reply[3]}")
        c.check(probe.command(bytes([0x14, 1, 8, 0xFF])) == bytes([0x14, 0]), f"{what}: a JTAG sequence failed")
        reply = probe.command(bytes([6, 0]) + u16(1) + bytes([0x02]))
        c.check(reply == bytes([6, 1, 0, 1]) + u32(word), f"{what}: a block at index 0 answered {reply.hex()}")
        probe.end()
    c.note("a refused out-of-range TAP index leaves JTAG sequences and transfer blocks working, and is not measured at")


# ARM's transfer paths, which only the reference build (both generators off) may carry.
ARM_TRANSFER_PATHS = re.compile(r"(arm_SWD_Transfer|SWD_Transfer(Fast|Slow)|JTAG_Transfer(Fast|Slow|OScan)|OScan1?_Frame)")


def check_generation_refusals(c: Checker, elf: str) -> None:
    """A product image runs every transfer on generated code, with no ARM path behind it. A clock
    the generators cannot serve is refused and the clock kept; and where nothing could be
    generated anyway, a command fails without a pin moving, rather than answering OK over a wire
    it never drove."""
    sym = symbols_with_size(elf)
    if "swd_gen_clock_hz" not in sym:
        arm = sorted(n for n in sym if ARM_TRANSFER_PATHS.fullmatch(n.split(".")[0]))
        c.check(bool(arm), "the ARM reference carries no ARM transfer path")
        c.note("ARM reference: carries ARM's transfer paths, and is not held to the generation refusals")
        # Its port answers DAP_JTAG_Format, DAP_JTAG_Escape and DAP_JTAG_IdleClock at 0x24, 0x25 and
        # 0x26 too, so a batch that holds one has to find the command after it.
        probe = build(elf, "jtag", True, Model())
        dap_setup(probe)
        probe.command(bytes([2, 2]))
        info = probe.command(bytes([0x00, 0x01]))
        for payload in (bytes([0x24, 9]), bytes([0x25, 3, 1]), bytes([0x26, 1])):
            reply = probe.command(bytes([0x7F, 2]) + payload + bytes([0x00, 0x01]))
            c.check(reply == bytes([0x7F, 2, payload[0], 0]) + info,
                    f"a batch with 0x{payload[0]:02x} answered {reply.hex()}")
        c.note("ARM reference: 0x24, 0x25 and 0x26 sized in a batch")
        return
    arm = sorted(n for n in sym if ARM_TRANSFER_PATHS.fullmatch(n.split(".")[0]))
    c.check(not arm, f"a product image carries ARM transfer paths: {', '.join(arm[:6])}")
    for wire, port, clock in (("swd", 1, "swd_gen_clock_hz"), ("jtag", 2, "jtag_gen_clock_hz")):
        probe = build(elf, wire, True, Model())
        dap_setup(probe)
        probe.command(bytes([2, port]))
        probe.command(bytes([0x11]) + u32(1_000_000))
        if wire == "jtag":
            probe.command(bytes([0x15, 1, 4]))
        at = probe.sym[clock]

        def quiet(request: bytes, expect: bytes, what: str) -> None:
            still = (probe.level, probe.dir)
            probe.begin()
            reply = probe.command(request)
            counts = probe.end()
            c.check(reply == expect, f"{wire} {what}: answered {reply.hex()}, expected {expect.hex()}")
            c.check(counts.gpio_store == 0 and counts.tck_rise == 0 and (probe.level, probe.dir) == still,
                    f"{wire} {what}: moved the wire ({counts.gpio_store} pin stores, {counts.tck_rise} clocks)")

        # 8 Hz is the fastest clock whose period no generator takes; 9 Hz the slowest that has code.
        quiet(bytes([0x11]) + u32(8), bytes([0x11, 0xff]), "an 8 Hz clock")
        c.check(bytes(probe.uc.mem_read(at, 4)) == u32(1_000_000), f"{wire}: a refused clock changed the clock")
        builds, failures = (probe.sym[f"{wire}_gen_{name}"] for name in ("builds", "failures"))
        before = [bytes(probe.uc.mem_read(a, 4)) for a in (builds, failures)]
        c.check(probe.command(bytes([0x11]) + u32(9)) == bytes([0x11, 0]), f"{wire}: a 9 Hz clock was refused")
        after = [bytes(probe.uc.mem_read(a, 4)) for a in (builds, failures)]
        c.check(after[0] != before[0] and after[1] == before[1], f"{wire}: a 9 Hz clock generated no code")
        c.check(probe.command(bytes([0x11]) + u32(1_000_000)) == bytes([0x11, 0]), f"{wire}: 1 MHz refused")
        # No request reaches a clock without code now, so set one behind the command's back; a
        # DAP_TransferConfigure, as ARM's defaults, makes the generators look at their inputs again.
        probe.uc.mem_write(at, u32(1))
        c.check(probe.command(bytes([4, 0, 100, 0, 0, 0])) == bytes([4, 0]), f"{wire}: TransferConfigure failed")
        if wire == "swd":
            quiet(bytes([5, 0, 1, 0x02]), bytes([5, 0, 8]), "transfer with nothing generated")
            # After a line reset a DPIDR read goes through the connect sweep, which reads a failed
            # first read as a reason to reset the line again.
            probe.command(bytes([0x12, 64]) + b"\xff" * 7 + b"\x00")
            quiet(bytes([5, 0, 1, 0x02]), bytes([5, 0, 8]), "DPIDR read after a line reset with nothing generated")
            quiet(bytes([6, 0, 1, 0, 0x02]), bytes([6, 0, 0, 8]), "block with nothing generated")
            quiet(bytes([8, 0]) + u32(0x1E), bytes([8, 0xff]), "WriteABORT with nothing generated")
        else:
            quiet(bytes([0x14, 1, 0x88, 0xff]), bytes([0x14, 0xff]), "sequence with nothing generated")
            quiet(bytes([0x16, 0]), bytes([0x16, 0xff]), "IDCODE with nothing generated")
            quiet(bytes([5, 0, 1, 0x02]), bytes([5, 0, 8]), "transfer with nothing generated")
            quiet(bytes([6, 0, 1, 0, 0x02]), bytes([6, 0, 0, 8]), "block with nothing generated")
            quiet(bytes([8, 0]) + u32(0x1E), bytes([8, 0xff]), "WriteABORT with nothing generated")
        probe.command(bytes([0x11]) + u32(1_000_000))
        probe.begin()
        reply = probe.command(bytes([5, 0, 1, 0x02]))
        counts = probe.end()
        # This harness's TAP model cannot answer a generated JTAG read in time, so the JTAG side
        # shows only that the wire runs again.
        recovered = reply[:3] == bytes([5, 1, 1]) if wire == "swd" else counts.tck_rise > 0
        c.check(recovered, f"{wire}: a transfer after a refusal did not run: {reply[:8].hex()}")
    c.note("product image: no ARM transfer path; 8 Hz refused and 9 Hz served; with nothing generated,"
           " SWD and JTAG transfers, blocks, WriteABORT, JTAG sequences and IDCODE fail with no pin moved")


def check_unconnected_block(c: Checker, elf: str) -> None:
    """A transfer block with no port connected moves no pin and answers no transfers, as ARM's
    does. An oversized read used to be clamped and run on the JTAG path whatever the port; with a
    chain configured, which needs no port, that clocked it."""
    probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())
    probe.call("board_debug_pins_init")
    probe.command(bytes([0x11]) + (1_000_000).to_bytes(4, "little"))  # DAP_SWJ_Clock, so delays end
    probe.command(bytes([0x15, 1, 4]))  # DAP_JTAG_Configure: one device, a 4-bit IR
    still = (probe.level, probe.dir)
    reply = probe.command(bytes([0x06, 0, 200, 0, 0x02]))  # a 200-word read of DP register 0
    c.check(reply[:4] == bytes([0x06, 0, 0, 0]), f"a block with no port connected answered {reply[:8].hex()}")
    c.check((probe.level, probe.dir) == still,
            f"a block with no port connected moved the debug port: levels {probe.level:#x}, directions {probe.dir:#x}")
    c.note("a transfer block with no port connected answers none and moves no pin")


# P0_14 drives the target's ISP pin, debug connector pin 7, through an open-drain buffer.
ISP_CTRL_PIN = 14


def check_board(c: Checker, elf: str, request_slots: int) -> None:
    """An on-board MCU-Link keeps cJTAG off (BOARDS.md). CPU 1 takes the board from dap_shared, as
    CPU 0 read it.

    The plain board and the Pro release the target's ISP pin: P0_14 driven high, as P0_13's I2C
    cell is set up to drive, since a low one boots an attached NXP part into its bootloader.
    """
    offset = shared_offsets(request_slots, "board", small_enums=short_enums(elf))["board"]
    for name, _, board in BOARDS:
        probe = Machine(elf, Target([0] * 64), restart_at=set(), model=Model())
        if "board_debug_pins_init" not in probe.sym:
            c.problems.append("no board_debug_pins_init symbol, so the board's pin setup cannot be run")
            return
        probe.uc.mem_write(probe.sym["dap_shared"] + offset, bytes([board]))
        probe.call("board_debug_pins_init")
        isp = ((probe.level >> ISP_CTRL_PIN) & 1, (probe.dir >> ISP_CTRL_PIN) & 1)
        iocon = [int.from_bytes(probe.uc.mem_read(IOCON + 4 * pin, 4), "little") for pin in (13, ISP_CTRL_PIN)]
        if board == 2:
            c.check(isp == (0, 0) and iocon[1] == 0, f"{name} board: P0_14, whose net is unknown there, was set up")
        else:
            c.check(isp == (1, 1) and iocon[1] == iocon[0],
                    f"{name} board: the target's ISP pin is not released: P0_14 level {isp[0]}, output {isp[1]}, "
                    f"IOCON {iocon[1]:#x} against P0_13's {iocon[0]:#x}")
        # IOCON MODE, bits 5:4: 1 pull-down, 2 pull-up. A pin the firmware releases still drives the
        # Pro's connector through a fixed-direction buffer, so its pull is the level the target sees.
        modes = [(int.from_bytes(probe.uc.mem_read(IOCON + 4 * pin, 4), "little") >> 4) & 3 for pin in (0, 1)]
        c.check(modes == [1, 2], f"{name} board: released TCK and TDI pulled {modes}, wanted TCK down (1) and TDI up (2)")
        reply = probe.command(bytes([0x82]))
        flags, length = reply[7], reply[8]
        reported = reply[9 + length] if len(reply) > 9 + length else None
        tail = reply[9 + length + 9 : 9 + length + 13]
        formats = int.from_bytes(tail, "little") if len(tail) == 4 else None
        select = probe.command(bytes([0x95, 9]))
        connect = probe.command(bytes([0x02, 3]))
        probe.command(bytes([0x03]))
        idle = probe.command(bytes([0x97, 0]))
        two_pin = board != 2
        if reported != board:
            c.problems.append(f"{name} board: vendor 0x82 reports board {reported}, wanted {board}")
        if flags & 0x11:
            c.problems.append(f"{name} board: vendor 0x82 flags {flags:#04x} claim the old cJTAG control")
        if formats != (0x6600 if two_pin else 0):
            c.problems.append(f"{name} board: vendor 0x82's port-3 scan formats are {formats}, wanted "
                              f"{0x6600 if two_pin else 0:#x}")
        if (select[1] == 0) != two_pin:
            c.problems.append(f"{name} board: vendor 0x95 OScan1 answered {select.hex()}")
        if connect != bytes([0x02, 3 if two_pin else 0]):
            c.problems.append(f"{name} board: DAP_Connect(3) answered {connect.hex()}")
        if idle != bytes([0x97, 0]):
            c.problems.append(f"{name} board: vendor 0x97 0, which every board takes, answered {idle.hex()}")
    c.note("board: CPU 1 reports each board as CPU 0 read it; cJTAG on the plain one and the Pro, "
           "the target's ISP pin released on both")


def check_sample_probe(c: Checker, elf: str) -> None:
    """Vendor 0x87 frames a DPIDR read the way a target expects, in both shapes and every position.

    The emulator's target hands out bits in order and has no wire delay, so both sample positions
    read the same word. What this checks is the framing and the counting, and that the command
    refuses operands it cannot honour rather than running with them.
    """
    word = 0x0BE12477
    parity = bin(word).count("1") & 1
    probe = Machine(elf, Target([1, 0, 0] + [(word >> i) & 1 for i in range(32)] + [parity]),
                    restart_at=set(), model=Model())
    probe.resync_on_release = True

    def run(low: int, fill: int, at: int, count: int, expected: int) -> bytes:
        return probe.command(bytes([0x87, low, fill, at]) + u16(count) + u32(expected))

    refused = run(0, 4, 0xFF, 1, word)
    if len(refused) < 2 or refused[1] == 0x00:
        c.problems.append(f"vendor 0x87 ran with no SWD port connected: {refused.hex()}")

    probe.command(bytes([0x02, 0x01]))  # Connect, SWD
    for at in (0xFF, 0, 4, 0x80, 0x84):
        reply = run(0, 4, at, 3, word)
        good, bad_ack, bad_word = (int.from_bytes(reply[i:i + 2], "little") for i in (2, 4, 6))
        if len(reply) != 17 or reply[:2] != b"\x87\x00" or (good, bad_ack, bad_word) != (3, 0, 0):
            c.problems.append(f"vendor 0x87 at {at:#04x} answered {reply.hex()}, wanted three good reads")
    wrong = run(0, 4, 0xFF, 2, word ^ 1)
    if int.from_bytes(wrong[6:8], "little") != 2 or int.from_bytes(wrong[9:13], "little") != word:
        c.problems.append(f"vendor 0x87 did not report a mismatched word: {wrong.hex()}")
    for fill, at in ((33, 0), (4, 5), (4, 0x85)):
        reply = run(0, fill, at, 1, word)
        if len(reply) < 2 or reply[1] == 0x00:
            c.problems.append(f"vendor 0x87 accepted fill {fill} with the sample at {at}")
    c.note("sample probe: DPIDR framed and counted on both sides of the edge, bad operands refused")
