#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["libusb1", "pyusb"]
# ///
"""Restart Verge's own probe design (src/rp2350), or a target on it.

    uv run tools/rp2350_probe.py bootloader      the probe, as the drive that takes a new UF2
    uv run tools/rp2350_probe.py restart         the probe
    uv run tools/rp2350_probe.py reset           target 1, by its reset pin
    uv run tools/rp2350_probe.py power           the targets' power, off and on again
    uv run tools/rp2350_probe.py power --erase   the same, and erase target 1 before its program runs

After you flash target 1, reset it by its pin: on an nRF54LM20, a debugger's own reset can leave parts of
the chip as they were (Nordic's erratum 63). `power --erase` gets back a target 1 whose program cuts its
own supply or keeps debuggers out. It erases all of its memory, settings included.
"""

import argparse
import sys
import time

import usb.core

import dap

# pid.codes' test ID, which other devices use too, so the product's name has to match as well.
VID, PID, PRODUCT = 0x1209, 0x0001, "Verge CMSIS-DAP, "
POWER_CYCLE = 0x06
# src/rp2350/power_cycle.h
OUTCOMES = {
    5: None,
    6: "the power never went: the board's power controller didn't act on its button",
    7: "the power went and didn't come back",
    8: "the power came back, but target 1 couldn't be erased",
    9: "the probe stopped in the middle of it: restart it",
}


def power_cycle(device, erase: bool, pause: float = 0.5, limit: float = 90) -> str | None:
    """Asks for it and waits. What went wrong, or None."""
    try:
        device.ctrl_transfer(0x40, POWER_CYCLE, int(erase), 0, 0, timeout=1000)
    except usb.core.USBError as error:
        return f"refused: one is running already, or this board can't ({error})"
    end = time.monotonic() + limit
    while time.monotonic() < end:
        time.sleep(pause)
        state = device.ctrl_transfer(0xC0, POWER_CYCLE, 0, 0, 1, timeout=1000)[0]
        if state in OUTCOMES:
            return OUTCOMES[state]
    return f"no end to it after {limit:.0f} s"


def reset(target: dap.Probe) -> None:
    low, high = bytes([dap.DAP_SWJ_PINS, 0, 0x80, 0, 0, 0, 0]), bytes([dap.DAP_SWJ_PINS, 0x80, 0x80, 0, 0, 0, 0])
    target.drain()  # a debugger that stopped early can leave replies behind
    try:
        target.command(low)
        time.sleep(0.01)
    finally:
        target.command(high)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("what", choices=("bootloader", "restart", "reset", "power"))
    parser.add_argument("--erase", action="store_true", help="with power: erase target 1")
    parser.add_argument("--serial", help="which probe, if there are several")
    args = parser.parse_args()
    if args.erase and args.what != "power":
        parser.error("--erase goes with power")

    # Each target's interface is one entry, target 1's first.
    found = [probe for probe in dap.find(args.serial, VID, PID) if probe.product.startswith(PRODUCT)]
    serials = sorted({probe.serial for probe in found})
    if len(serials) != 1:
        print(f"Several probes, name one with --serial: {', '.join(serials)}" if serials else "No probe found.", file=sys.stderr)
        return 1
    probe = found[0]
    print(f"{probe.serial}  {probe.product}")
    problem = None
    try:
        if args.what == "power":
            print("This takes more than 10 s, and every debug session ends." + (" Target 1 is erased." if args.erase else ""))
            problem = power_cycle(probe.device, args.erase)
        elif args.what == "reset":
            reset(probe)
        else:
            probe.restart(bootloader=args.what == "bootloader")
    except usb.core.USBError as error:
        problem = f"The probe didn't answer. Is a debugger using it? ({error})"
    probe.release()
    print(problem or "Done.", file=sys.stderr if problem else sys.stdout)
    return 1 if problem else 0


if __name__ == "__main__":
    sys.exit(main())
