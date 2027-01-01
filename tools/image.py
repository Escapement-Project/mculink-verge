# /// script
# requires-python = ">=3.11"
# dependencies = ["unicorn", "capstone"]
# ///
"""Check what a built image says about itself, without hardware.

It checks four things that otherwise show up only on hardware, where each looks like something
else.

A malformed descriptor: the device does not appear, nothing reports why, and the first guess is
the cable. The lengths are nested and hand-maintained. A configuration states a total that has to
match the bytes after it, an interface states how many endpoints follow, and the BOS states the
size of a descriptor stored elsewhere. Nothing in the build checks them against each other.

A clock that is not running: a Flexcomm with no clock reports no error. It never reaches a baud
rate, and the console and SWO both look like wiring faults.

A command that does not answer, or never returns. The command list in tools/command_checks.py
(DAP_COMMANDS) is a claim until something sends every command on it.

The serial number, which comes from a flash region this firmware has never touched.

The firmware is two images: CPU 0's, which owns USB, and CPU 1's, which executes the commands and
is embedded in CPU 0's. Each check runs against the image whose code it is about, and one more
checks that the two agree on everything they share.
"""

import argparse
import re
import subprocess
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])

from cycles import Machine, Model, Target  # noqa: E402
from command_checks import (  # noqa: E402
    check_bounded_commands,
    check_commands,
    check_identity,
    check_info,
    check_request_bounds,
    check_response_bounds,
    check_swd_only,
    check_timestamp,
)
from descriptor_checks import check_serial, check_straps  # noqa: E402
from energy_checks import check_energy_control, check_energy_descriptors, check_stream_storage  # noqa: E402
from image_support import BOARD_PRO, Checker, shared_offsets, short_enums, symbols_with_size  # noqa: E402
from layout_checks import (  # noqa: E402
    check_allocator_trap,
    check_core1_image,
    check_core1_placement,
    check_image_boards,
    check_sram_code,
    check_stacks,
)
from led_checks import check_led, check_led_inputs, check_pro_leds  # noqa: E402
from pin_checks import check_dio, check_nreset, check_target_power  # noqa: E402
from uart_checks import check_clocks, check_swo_baudrate  # noqa: E402
from usb_checks import check_hid_padding, check_usb_transport  # noqa: E402
from vcom_checks import check_console_recovery  # noqa: E402
from wire_checks import (  # noqa: E402
    check_board,
    check_connect_on_capture_board,
    check_generation_refusals,
    check_jtag_chain,
    check_sample_probe,
    check_stale_jtag_index,
    check_unconnected_block,
)


def config_value(config: str, name: str) -> int | None:
    m = re.search(rf"^#define\s+{name}\s+(\d+)U?", open(config).read(), re.M)
    return int(m.group(1)) if m else None


def vendor_boards(elf: str, request_slots: int) -> dict:
    """The plain board as a machine starts, and the Pro with its DIO pins set up."""
    board = shared_offsets(request_slots, "board", small_enums=short_enums(elf))["board"]

    def pro(probe) -> None:
        probe.uc.mem_write(probe.sym["dap_shared"] + board, bytes([BOARD_PRO]))
        probe.call("board_debug_pins_init")
        if "dio_init" in probe.sym:
            probe.call("dio_init")

    def plain(probe) -> None:
        probe.call("board_debug_pins_init")
        if "dio_init" in probe.sym:
            probe.call("dio_init")  # J8's four single-pin groups: 0x8E's longest reply

    return {"plain": plain, "Pro": pro}


def reported_packet_count(core1: str) -> int:
    """The packet count CPU 1's image tells a host, DAP_Info 0xFE: the build's REQUEST_SLOTS, which
    sizes dap_shared. 0 if the image does not answer."""
    reply = Machine(core1, Target([0] * 64), restart_at=set(), model=Model()).command(bytes([0x00, 0xFE]))
    return reply[2] if len(reply) > 2 and reply[1] == 1 else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("elf", nargs="?", default="build/mculink_cjtag.elf", help="CPU 0's image")
    ap.add_argument("--core1", default="build/mculink_cjtag_core1.elf", help="CPU 1's image")
    ap.add_argument("--prefix", default="EV", help="what the serial should start with")
    ap.add_argument("--config", default="src/DAP_config.h")
    ap.add_argument("--packet-size", type=int, default=512)
    ap.add_argument("--packet-count", type=int,
                    help="the packet count the build asked for (REQUEST_SLOTS); the image's own when left out")
    ap.add_argument("--code-lab", action="store_true", help="check the optional vendor 0x88 code lab")
    ap.add_argument("--swd-only", action="store_true", help="the image is an SWD_ONLY build")
    ap.add_argument("--core-clock-mhz", type=int, default=150, help="the main clock, src/core_clock.h")
    ap.add_argument("--stack-report", help="record executed-call SP minima as JSON; not a worst-case bound")
    args = ap.parse_args()

    observer = None
    if args.stack_report:
        from stack_usage import StackObserver
        observer = StackObserver()
        observer.install()

    c = Checker()
    # REQUEST_SLOTS is what the host is told as the packet count, and it sizes dap_shared. Every
    # layout below is computed for it, and one computed for another count reads the wrong memory.
    slots = reported_packet_count(args.core1)
    if not slots or args.packet_count not in (None, slots):
        print(f"{args.elf} with {args.core1}")
        if not slots:
            print("  FAIL  DAP_Info 0xFE, the packet count, does not answer, so no layout can be checked")
        else:
            print(f"  FAIL  --packet-count is {args.packet_count}, and the image tells a host {slots} (DAP_Info 0xFE);"
                  " leave the flag out to check the image as it was built")
        return 1
    args.packet_count = slots
    if args.swd_only:
        check_swd_only_image(c, args)
    else:
        check_whole_image(c, args)

    print(f"{args.elf} with {args.core1}")
    for n in c.notes:
        print(f"  {n}")
    for p in c.problems:
        print(f"  FAIL  {p}")
    if not c.problems:
        print("  descriptors and serial are self-consistent")
    if observer is not None:
        observer.finish(args.stack_report, not c.problems)
    return 1 if c.problems else 0


def check_swd_only_image(c: Checker, args: argparse.Namespace) -> None:
    """An SWD_ONLY build: the checks of what it keeps, and that it refuses the rest."""
    slots = args.packet_count
    check_allocator_trap(c, args.elf)
    check_allocator_trap(c, args.core1)
    check_core1_image(c, args.elf, args.core1, slots)
    check_stacks(c, args.elf, args.core1)
    check_sram_code(c, args.elf, "CPU 0 waits for work", ("wait_for_work", "vcom_ready"))
    check_sram_code(c, args.elf, "CPU 0 runs a command's USB work",
                    ("serve", "tud_vendor_rx_cb", "tud_vendor_tx_cb", "memcpy"),
                    allow=("__NVIC_SystemReset", "vcom_configure"))
    check_sram_code(c, args.core1, "CPU 1 waits for work", ("wait_for_mailbox",))
    check_sram_code(c, args.core1, "CPU 1 runs a command's dispatch",
                    ("serve", "DAP_ExecuteCommandSized", "execute_one", "DAP_ProcessCommand", "SWD_TransferBlock",
                     "SWD_TransferCommand", "memcpy"),
                    allow=("arm_command", "arm_DAP_ProcessCommand", "regenerate", "swd_sweep_connect"))
    check_sram_code(c, args.core1, "CPU 1 generates SWD transfers", ("swd_gen_build",),
                    allow=("memset", "__aeabi_memclr4"), calls=True)
    check_clocks(c, args.elf, slots)
    check_led(c, args.elf, slots)
    check_response_bounds(c, args.core1, args.packet_size)
    check_request_bounds(c, args.core1, args.packet_size)
    check_hid_padding(c, args.core1, slots)
    check_unconnected_block(c, args.core1)
    check_core1_placement(c, args.core1)
    check_image_boards(c, args.elf)
    check_timestamp(c, args.core1)
    check_swd_only(c, args.core1)
    check_info(c, args.core1, args.packet_size, slots, swo=False, jtag=False)


def check_whole_image(c: Checker, args: argparse.Namespace) -> None:
    slots = args.packet_count
    check_allocator_trap(c, args.elf)
    check_allocator_trap(c, args.core1)
    swo = bool(config_value(args.config, "SWO_UART"))
    check_core1_image(c, args.elf, args.core1, slots)
    check_stacks(c, args.elf, args.core1)
    check_sram_code(c, args.elf, "CPU 0 waits for work", ("wait_for_work", "energy_control_task", "vcom_ready", "tud_cdc_n_available",
                                                         "tud_cdc_n_write_available", "tu_edpt_stream_write_available"))
    check_sram_code(c, args.elf, "CPU 0 integrates energy", ("DMA0_IRQHandler", "energy_integrate_segment"))
    check_sram_code(c, args.elf, "CPU 0 runs a command's USB work",
                    ("serve", "tud_vendor_rx_cb", "tud_vendor_tx_cb", "tud_hid_set_report_cb",
                     "tud_hid_report_complete_cb", "memcpy", "aux_task", "aux_has_work"),
                    # The end of a restart, which clang calls out of line, and a console taking a new line
                    # coding, which a host sends when it opens the port.
                    allow=("__NVIC_SystemReset", "vcom_configure"))
    check_sram_code(c, args.core1, "CPU 1 waits for work", ("wait_for_mailbox",))
    # Allowed: ARM's processing of every command not routed in src/dap_dispatch.c, raw output on port 2
    # or 3, which is as slow as ARM's on SWD, regenerating the transfers when an input changed, and the
    # first DAP_Transfer after a line reset or a DAP_JTAG_Configure, which may measure the read latency. The generated paths only where they
    # are built: the ARM reference build sends transfers to ARM's processing.
    generated = ("SWD_TransferBlock", "SWD_TransferCommand", "JTAG_TransferCommand", "jgen_TransferBlock",
                 "block_whole", "jgen_IR", "jtag_gen_ready", "jtag_gen_ready_transfers", "jtag_gen_learn",
                 "jgen_Transfer")
    if not any(name.split(".")[0] == "jtag_gen_ready" for name in symbols_with_size(args.core1)):
        generated = ()
    check_sram_code(c, args.core1, "CPU 1 runs a command's dispatch",
                    ("serve", "DAP_ExecuteCommandSized", "execute_one", "DAP_ProcessCommand", "transfer_block",
                     "memcpy") + generated,
                    allow=("arm_command", "arm_DAP_ProcessCommand", "cJTAG_Clock", "regenerate", "swd_sweep_connect",
                           "jtag_sweep_connect"))
    # The generators, where they are built: every connect-time latency search runs one many times
    # (src/hot.h, GEN_PATH). Allowed: what each compiler calls to zero a struct.
    # The JTAG generator's transfer emitter stays in flash: a search builds scans alone, and
    # transfers come back from the saved build when a configuration returns.
    for entry, what, flash in (("swd_gen_build", "SWD transfers", ()),
                               ("jtag_gen_build", "JTAG and cJTAG scans", ("emit_xfer",))):
        if any(name.split(".")[0] == entry for name in symbols_with_size(args.core1)):
            check_sram_code(c, args.core1, f"CPU 1 generates {what}", (entry,),
                            allow=("memset", "__aeabi_memclr4") + flash, calls=True)
    check_clocks(c, args.elf, slots)
    check_led(c, args.elf, slots)
    check_pro_leds(c, args.elf, slots)
    check_led_inputs(c, args.core1, slots)
    check_commands(c, args.core1, args.code_lab, swo)
    check_response_bounds(c, args.core1, args.packet_size)
    check_request_bounds(c, args.core1, args.packet_size)
    check_bounded_commands(c, args.core1, slots)
    from dispatch_fuzz import campaign, check_vendor_plans
    for seed in (23, 24301):
        for capacity in (64, 512):
            campaign(c, args.core1, symbols_with_size(args.core1), seed=seed, steps=128, capacity=capacity)
    check_vendor_plans(c, args.core1, symbols_with_size(args.core1), vendor_boards(args.core1, slots))
    check_jtag_chain(c, args.core1)
    check_stale_jtag_index(c, args.core1)
    check_energy_descriptors(c, args.core1, slots)
    check_stream_storage(c, args.elf, args.core1)
    check_energy_control(c, args.elf, args.core1, slots)
    from energy_identity_checks import check_rng
    check_rng(c, args.core1, symbols_with_size(args.core1), slots)
    check_console_recovery(c, args.elf, slots)
    check_hid_padding(c, args.core1, slots)
    check_usb_transport(c, args.elf, args.core1, slots, args.code_lab)
    check_identity(c, args.core1, args.code_lab)
    check_board(c, args.core1, slots)
    check_dio(c, args.core1, slots)
    check_target_power(c, args.core1, slots)
    check_nreset(c, args.core1)
    check_straps(c, args.elf, args.core1, slots)
    check_unconnected_block(c, args.core1)
    check_generation_refusals(c, args.core1)
    check_core1_placement(c, args.core1)
    check_image_boards(c, args.elf)
    if args.code_lab:
        check_sample_probe(c, args.core1)
    check_timestamp(c, args.core1)
    check_connect_on_capture_board(c, args.core1, slots)
    if swo:
        check_swo_baudrate(c, args.config, 96_000_000, args.core_clock_mhz * 1_000_000)
        from swo_checks import check_copy, check_restart
        offsets = shared_offsets(slots, "swo_ring", "swo_dma", "swo_segments", "swo_lost",
                                 small_enums=short_enums(args.core1))
        check_copy(c, args.core1, offsets["swo_ring"])
        check_restart(c, args.core1, offsets)
    check_info(c, args.core1, args.packet_size, args.packet_count, swo)
    for image in (args.elf, args.core1):
        check_serial(c, image, bytes(range(1, 17)), args.prefix)
        check_serial(c, image, b"\xff" * 16, args.prefix, uniform=True)


def _read_at(elf: str, addr: int, size: int, section: str = ".text") -> bytes:
    """The bytes a symbol occupies, read out of the image.

    Three things to get right. `objdump -s` dumps every section that covers the range and the
    debug sections overlap, so take only the one the descriptors live in. Each line ends with an
    ASCII rendering that can itself look like hex, so cap the groups per line at four. And a line
    starts at a sixteen-byte boundary whatever address was asked for, so place the bytes by the
    address they are printed with rather than by where they land in the output.
    """
    out = subprocess.run(
        [
            "arm-none-eabi-objdump",
            "-s",
            "-j",
            section,
            # Widened to whole dump lines: objdump truncates the last one at the stop address,
            # and the bytes are placed by address afterwards anyway.
            f"--start-address={addr & ~0xF}",
            f"--stop-address={(addr + size + 0xF) & ~0xF}",
            elf,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    at: dict[int, int] = {}
    for line in out.splitlines():
        m = re.match(r"^\s*([0-9a-f]+) ((?:[0-9a-f]{2,8} ?){1,4})", line)
        if not m:
            continue
        where = int(m.group(1), 16)
        for group in m.group(2).split():
            if len(group) % 2:
                continue
            for byte in bytes.fromhex(group):
                at[where] = byte
                where += 1
    return bytes(at[a] for a in range(addr, addr + size) if a in at)


if __name__ == "__main__":
    sys.exit(main())
