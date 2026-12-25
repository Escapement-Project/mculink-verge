# Changelog

All notable changes to the firmware are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and the firmware follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html): before 1.0, a minor version can break
compatibility.

## [Unreleased]

### Added

- The Pro can record its analog input, J19 pin 12, beside the voltage and the current. It takes 0 to
  3.3 V. Vendor `0x90` mode 16 adds it to the next capture, whose stream then has format 6 with 7
  bytes a sample, and `0x82` sets extended capability bit 11. With it on, the voltage and the current
  average half as many conversions at some rates, 62,500 and 100,000 samples a second among them.
  Captures without it have not changed.

## [0.3.0] - 2026-12-22

### Changed

- cJTAG follows revision 0.4 of the interface proposed for CMSIS-DAP. `DAP_Connect(3)` connects
  cJTAG's pins, with TMSC let go until the first bit. Vendor `0x95` takes 1149.7's SCNFMT numbers, 9,
  10, 13 and 14, on any connection or none, and keeps the format across `DAP_Connect` and
  `DAP_Disconnect`; OScan1 is the default. A host that sends `0x95` with 0, 1, 2, 5 or 6, or connects
  with `DAP_Connect(2)` to frame, gets an error or plain JTAG. Vendor `0x82` reports format 10 and
  the formats `DAP_Connect(3)` frames.
- cJTAG in verge needs verge v0.2.0. verge v0.1.1 fails a cJTAG read on this release with "The probe
  cannot frame cJTAG in OScan1". Its SWD and JTAG reads and `verge update` still work.
- A reset escape, 8 edges or more on vendor `0x96`, lets go of TMSC before it starts and drives the
  level a TCKC period after the rise. A shorter escape holds the level half a period before the rise.
- Raw `DAP_SWJ_Sequence` on a JTAG connection moves TMS only while TCK is low.
- Builds take their compilers from the repository's Nix flake. `nix develop` provides the
  arm-none-eabi GCC and the clang that the checks' baselines come from, at the versions v0.2.1 was
  built with: GCC 16.2.0, binutils 2.47, newlib 4.6.0.20260123 and clang 23.1.5.

### Added

- Vendor `0x97` sets the level TCK and TCKC rest at between commands, and the level `DAP_Connect`
  sets them to: 1 at power-up and after every `DAP_Disconnect`.

## [0.2.1] - 2026-12-01

### Changed

- The probe only ever pulls the target's reset low. Connecting over SWD, JTAG or cJTAG leaves
  nRESET as the host set it, where v0.2.0 drove it high. A reset you hold with `DAP_SWJ_Pins`
  before you connect now stays held until you release it, and a target that holds its own reset is
  no longer fought by the probe. Released, the line is pulled high by the target.
- `DAP_SWJ_Pins` bit 7 reads the line itself whenever the probe isn't pulling it low. In v0.2.0 it
  read the probe's own drive after a connect. After a release, the line rises as fast as the
  target's pull-up and reset capacitor let it. Wait for bit 7 to read high before the first
  transfer.
- A tool that held reset before connecting and counted on the connect to end it must release it
  itself. probe-rs's chip auto-detection under reset (`--connect-under-reset` without `--chip`) now
  runs with the target held in reset, as its code intends; with v0.2.0 the connect released it. A
  chip whose debug port is off while it is held in reset can't be detected that way: pass `--chip`.

## [0.2.0] - 2026-12-01

### Added

- Vendor `0x8D`, the JTAG generation log, has one more flag: bit 4 (`0x10`) says a generation was
  built to sample through the energy capture's bus stall, which happens with JTAG while a capture
  runs.

### Changed

- The serial number starts with `EV`. After the update a probe reports `EV` where it reported
  `CJ`: CJ4D7B540E becomes EV4D7B540E. The eight hex digits after it stay the same. Anything that
  picks the probe by its serial number needs the new one: udev rules, probe-rs's `--probe`,
  scripts.
- Every stream header is format 4. Vendor `0x82` reports info format 9, so a host can tell the
  commands below are gone.
- `GENERATED_WIRE` replaces `SWD_CODEGEN` and `JTAG_CODEGEN`; CMake stops with a message naming it
  if either old option is set. `CODE_LAB` builds `0x87` and `0x88`.

### Removed

- These vendor commands, which the probe answers as unknown commands, with `[0xff]`:
  - `0x84`, the standalone MCU-Link's J8 command marker;
  - `0x8C`, which switched whether CPU 0 stages commands for CPU 1. It always stages them now;
  - `0x93`, the command path's timing counters;
  - `0x90` modes 5 and 6. Modes 9 and 10 start the same streams, with the capture's identity in
    the header.
- `0x87`, the SWD sample probe, from release images: it is built only into code-lab builds.
- verge-probe 0.2.0 drops the calls that sent the commands above: `start_energy_stream`,
  `stream_energy_capture`, `set_marker_pins` and `set_cpu_staging`. A program built on verge-probe
  0.1.0 still works with this release unless it uses one of those four. `sample_swd` stays, and
  gets an error from a release image.
- The `RAMFUNC`, `USB_RAM`, `CORE_150MHZ`, `DAP_TIMING_DIAGNOSTICS` and `MARKER` build options, and
  the `REQUEST_SLOTS` setting: the firmware always holds 3 commands.

## [0.1.0] - 2026-11-19

The first release.

[Unreleased]: https://github.com/Escapement-Project/mculink-verge/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/Escapement-Project/mculink-verge/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/Escapement-Project/mculink-verge/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Escapement-Project/mculink-verge/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Escapement-Project/mculink-verge/releases/tag/v0.1.0
