# Verge

Verge replaces the firmware NXP puts on two of its debug probes, the MCU-Link and the MCU-Link Pro.
Your debugger still sees the kind of probe it knows, a CMSIS-DAP one. But the probe reads and writes
your chip's memory [up to three times as
fast](https://escapement-project.github.io/verge/measurements/), and it can debug chips with cJTAG,
which is JTAG on two wires.

It's a project of its own: NXP doesn't make it or support it. If your MCU-Link is part of an
evaluation board, Verge won't run on it.

## Use it

You don't need anything from this repository for that. [Install
Verge](https://escapement-project.github.io/verge/docs/getting-started/) puts it on your probe with
[verge](https://github.com/Escapement-Project/verge), a small program for Windows, macOS and Linux.
If you change your mind, one command puts NXP's firmware back, once you've installed NXP's
LinkServer.

- [What you gain and lose](https://escapement-project.github.io/verge/), and what it works with
- [Load and debug a program](https://escapement-project.github.io/verge/docs/load-and-debug/)
- [Pins and jumpers](https://escapement-project.github.io/verge/docs/pins-and-jumpers/) on both
  probes
- [Something wrong? Get help](https://escapement-project.github.io/verge/docs/help/)

## Change it

With [Nix](https://nixos.org/download/) installed and flakes turned on:

```
git clone --recurse-submodules https://github.com/Escapement-Project/mculink-verge
cd mculink-verge
nix develop
uv run python external/tinyusb/tools/get_deps.py lpc55
cmake -B build -G Ninja -DBOARD=mcu_link -DTOOLCHAIN=gcc .
ninja -C build
verge update --file build/mculink_cjtag.elf
```

It builds without Nix too, with GCC 14 or later. [Change the firmware](docs/change-the-firmware.md)
goes through each step, and says how to get back to a release.

## Read more

To drive the probe from your own tool, [Host interface](docs/host-interface.md) has every command.
[Speeds and limits](docs/wires.md) says how fast each connection runs, and [cJTAG
targets](docs/cjtag-targets.md) how to bring one of TI's up.

How the firmware works, in the order to read it:

- `ARCHITECTURE.md`: what each core runs, and the path from each USB interface to its feature.
- `CONCURRENCY.md`: the state the cores, interrupts and DMA share, and what orders each access.
- `BUSES.md`: which code uses which bus port, and when.
- `TIMING.md`: the timing rules the SWD generator places instructions by.
- `CODEGEN.md`: generating the SWD, JTAG and cJTAG transfers at runtime.
- `CJTAG.md`: cJTAG as the firmware uses it.
- `BOARDS.md`: both boards' pins and straps, and the Pro's circuits.
- `STACK.md`: where each core's stack sits, and how an overflow is caught.

Working on it:

- `CONTRIBUTING.md`: how to send a change, and the rules particular to this firmware.
- `TESTING.md`: the checks, and what to suspect when a build misbehaves.
- `RELEASING.md`: how a release is made and signed.
- `MEASUREMENTS.md`: the measurement log, newest first.
- `BENCH.md`: the bench the firmware is checked on.

## Licence

Apache-2.0, in `LICENSE`. Files changed from Arm's CMSIS-DAP carry Arm's notice and say what was
changed. Two files adapted from NXP's SDK drivers, `src/vcom_line.h` and `src/energy_identity.c`,
carry NXP's notice and stay under its BSD-3-Clause licence. The image also contains TinyUSB (MIT),
NXP's SDK drivers (BSD-3-Clause) and newlib-nano: `THIRD-PARTY-NOTICES.md` has their notices.
