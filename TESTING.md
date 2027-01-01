# Testing

None of these checks needs hardware. An emulated Cortex-M33 runs the image's DAP command layer
against a modelled target. Hardware results are in `MEASUREMENTS.md`.

```text
# The gate: host checks and both compilers' images
uv run tools/gate.py
# One image's checks, against what was just built
ninja -C build check
# The wire half of it, by hand
uv run tools/cycles.py --check
# Throughput, wire period, where the time goes
uv run tools/cycles.py --clock 10 50
# Name the code in the longest gap between edges
uv run tools/cycles.py --explain
# Hold a rewrite to a reference build, case by case
uv run tools/equiv.py <ref.elf> <new.elf>
# The USB descriptors and the serial number
uv run tools/image.py
# KiB/s on each wire for every rate a host can ask for
uv run tools/cycles.py --table
# Disassemble the gap that repeats once a word
uv run tools/window.py
```

`ninja check` also runs `tools/image.py` to check:

- USB descriptor lengths and consistency;
- peripheral clocks after boot-time setup, using the register model and clock driver;
- cycle-counter setup for `TIMESTAMP_GET`;
- replies to every command in the parity table;
- response-buffer bounds, with a canary placed using the buffer size from the image;
- `DAP_Info` values used by probe-rs to size its buffers;
- achievable SWO and console baud rates, with a tighter tolerance than the driver accepts;
- serial numbers derived from programmed and unprogrammed unique IDs.

These checks cover failures observed on hardware: USB enumeration failures, silent consoles, long
response stalls and resets caused by requests larger than the probe can hold.

The wire gate requires six things of a build:

- every transfer answers with the right data;
- block replies carry the requested word count, at one word, a full packet and intermediate sizes;
- the wire event stream matches `tools/baseline/` at both clock paths;
- line-reset and TAP sequence commands preserve their wire events;
- the cJTAG path emits no unintended transition while the clock is high, which IEEE 1149.7
  interprets as an escape;
- no wire clocks faster than asked for, beyond what `tools/baseline/known-overshoot.txt` already
  records.

`uv run tools/cycles.py --check --bless` rewrites the baseline from the build it checks.

Also check Release and MinSizeRel with LTO on and off: inlining changes which warnings appear.

```
for t in Release MinSizeRel; do for l in ON OFF; do
  cmake -B build-$t-$l -G Ninja -DBOARD=mcu_link -DTOOLCHAIN=gcc \
    -DCMAKE_BUILD_TYPE=$t -DLTO=$l .
  ninja -C build-$t-$l && \
    uv run tools/cycles.py build-$t-$l/mculink_cjtag_core1.elf --check
done; done
```

## Outside the Nix shell

The gate also needs the host's gcc and clang, with lld, clang-tidy and LLVM's tools,
qemu-system-arm, picotool, and the Pico SDK, which `PICO_SDK_PATH` names. Another compiler's images
can miss the baselines without anything being wrong with your change.

## Building it another way

`-DTOOLCHAIN=clang` builds with clang: in the Nix shell, the one `VERGE_CROSS_CLANG` names, and
elsewhere the `clang` on your path. `-DLTO=OFF` and `-DCMAKE_BUILD_TYPE=MinSizeRel` help to find out
whether the compiler broke something. Beside the `.elf`, a build makes a `.hex` and a `.bin`.

`-DSWD_ONLY=ON` leaves out everything but SWD and the consoles: JTAG and cJTAG, SWO, Verge Aux, DIO,
the target's voltage and power, energy capture, SPI and I2C. It's for a probe whose board has none of
them. The build is marked `+swd`, and its SWD is the same code.

Two messages look worse than they are. CMake prints `IPO_SUPPORTED="NO"`, though link-time
optimisation is on. The link warns that `_dvmd_tls.o` and `sbrk.o`, from the toolchain's own
libraries, have no `.note.GNU-stack` section.

Build from a git checkout. The build string comes from `git describe`, and without git it's
`unknown`.

## The image for Verge's own probe design

`src/rp2350` is a second firmware image, for a probe of Verge's own design with an RP2354A and two
SWD targets. `src/rp2350/board.h` has its pins. It hasn't run on hardware yet. It shares the command
code and the SWD generator with the MCU-Link's image. Its build is a CMake project of its own, on
the Pico SDK:

```text
cmake -S src/rp2350 -B build-rp2350 -G Ninja && ninja -C build-rp2350
uv run tools/rp2350_image.py build-rp2350/verge_rp2350.elf
```

To flash it, hold the probe's boot button while you plug it in, and copy `verge_rp2350.uf2` to the drive
that appears. Once it runs this firmware, `uv run tools/rp2350_probe.py bootloader` does the same without
the button.

`tools/rp2350_probe.py` can also restart the probe, reset target 1 by its pin, and switch the targets'
power off and on. With `--erase` the probe erases target 1, an nRF54LM20, as it starts. That gets back a
chip whose program cuts its own supply. On Linux, the script needs write access to the USB device,
`1209:0001`.

`tools/rp2350_image.py` runs the whole image, both cores, in the emulator. A simulated computer
enumerates it and debugs two targets through it, and takes their power, or itself, away in the middle of
a command. It fails if the probe drives a wire of a target that has no power. `tools/rp2350_sim.py`
models the chip: pads, SIO, USB, DMA and the bootrom's functions. It can't show whether the clocks, the
oscillator or the analogue side of a pin work.

`tools/swd_port_test.py` holds this chip's generated SWD to the LPC55S69's, in `tools/m33.py`'s timing
engine, which knows both chips' buses.

## The ARM reference build

The transfer paths are generated at runtime, and a product image carries no other transfer path.
`-DGENERATED_WIRE=OFF` builds ARM's paths alone, as the reference the generated ones are held to.
That build is marked `+armwire`. It runs ARM's code as it ships, with cJTAG from the port proposed
for ARM's CMSIS-DAP, `external/cmsis-dap-cjtag.patch`, which CMake applies to a copy of the
submodule's sources. The reference is kept simple: anything where speed matters belongs on the
generated paths. The check holds that build to `tools/baseline-armwire/` instead. Built with GCC,
ARM's paths clock SWD, JTAG and cJTAG faster than asked for at 10 and 20 MHz, and JTAG at 50 MHz
too; built with clang, only JTAG, at 10 and 50 MHz. That directory's `known-overshoot.txt` records
them. ARM's code computes one delay for every wire from a cost model of an SWD bit. A JTAG clock
makes one store fewer, and runs fast, most of all at 50 MHz. SWD and the cJTAG frame land within a
cycle of the request. The gate holds that build's cJTAG frames to `tools/jtagcheck.py`'s wire rules
with `--no-clock-rules`, at 1, 5 and 6 MHz. `tools/equiv.py` compares levels, and a frame that
drives TMSC into the target's TDO packet still has the right ones. From 9.375 MHz up, ARM's JTAG and
cJTAG sample a modelled target's TDO too early.

## Comparing two builds

Use `tools/equiv.py` to compare a replacement implementation with a reference build. It drives two
builds over 536 SWD block cases, 188 JTAG cases, 128 cJTAG cases in each format and, with
`--command transfer`, 360 single-register cases. They cover every target acknowledgement, every
turnaround length and chain layout, with and without the data phase and idle cycles, all sixteen
address patterns, block sizes from one word to a full packet, and the match values, match masks and
timestamps only `DAP_Transfer` reaches. It requires identical wire events and identical replies from
both. In cJTAG it takes the port's earlier release of TMSC ([CJTAG.md](CJTAG.md), "ARM's paths") as
the same wire as Verge's. `--wire all` runs every matrix for every wire, and the gate runs that for
each compiler.

## When a build misbehaves

| symptom | first suspect |
| --- | --- |
| comes up as `1fc9:0021`, not as a probe | the ISP jumper is still fitted. Check this first |
| device does not enumerate at all | the unique-id read at `0x0009_FC70` in `src/ser_num.c`. If that region faults it faults inside `GetSerialNum`, before USB comes up |
| enumerates, console silent | `FRO_HF` or its divider not running. `board_clocks_init` starts both; a Flexcomm with no clock reports no error and never reaches a baud rate |
| enumerates, SWO silent | same clock, and NXP's driver also waits on a status bit |
| probe stops answering for about ninety seconds | `DAP_Delay(0)`, ARM's pacing loop counting down from 2³². Guarded in `src/dap_dispatch.c`, so seeing this means the guard is not in the image you flashed |
| every command times out after one | a stalled bulk endpoint from `DAP_TransferAbort`. `usb.core.Device.reset()` |
| attaches but the target behaves oddly at a high clock | the probe may be clocking faster than asked. A product image never does, since the gate refuses it; a `+armwire` build can ("The ARM reference build", above) |
