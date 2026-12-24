# Contributing to Verge

The Escapement Project's [contribution guide](https://github.com/Escapement-Project/.github/blob/main/CONTRIBUTING.md)
applies here: issues, pull requests, commit messages, vendor firmware and the use of LLMs. This
file adds three rules particular to the firmware. Before a pull request, run
[the gate](TESTING.md) inside `nix develop`: its baselines come from the compilers the flake pins.

## Timing-critical code is assembly or generated

Anything that sets the phase or the length of a wire cycle is written in assembly, inline or in a
`.S` file, or generated at runtime by `src/swd_gen.c` and `src/jtag_gen.c` through `src/thumb.h`.
It is never C left to a compiler. A compiler is free to reorder, reallocate and reschedule, and
does so differently from one version or vendor to the next, so the timing of C belongs to one
compiler build, not to the source. MEASUREMENTS.md, "A register change cost a cycle on every data
bit", is the case in point.

The ARM reference build, with both generators off, sets wire timing in C on purpose. Its SWD, JTAG
and cJTAG paths are ARM's as they ship, with cJTAG from `external/cmsis-dap-cjtag.patch`, and they
are the wire `tools/equiv.py` holds the generated paths to. The rest of the C that still sets wire
timing comes from before the rule, and is the list of what to replace:

- The sequence commands `DAP_SWJ_Sequence` and `DAP_SWD_Sequence`, which every build runs on ARM's
  C. `DAP_JTAG_Sequence` runs on the generated scans.
- `cJTAG_Escape` and `cJTAG_Clock` in `src/cjtag.c`, C paced by `DAP_Data.clock_delay`. They send
  vendor command `0x96`'s escapes, and a raw `DAP_SWJ_Sequence` on a JTAG or cJTAG connection, in
  product images. The ARM reference build sends the port's. Every constraint on them
  is a least time, and `tools/jtagcheck.py --wire raw` holds both compilers to them.

## Keep the Limits table current

The [Limits](docs/wires.md#limits) table records the fastest each transport runs, Verge's figures
beside those of NXP's firmware. A change that moves one of Verge's limits, faster or slower,
updates the table in the same commit. It also says where the new figure comes from, in
[Where the Limits figures come from](MEASUREMENTS.md#where-the-limits-figures-come-from). An entry
for NXP's firmware marked "not measured yet" is filled only by a bench run that measures it, never
by an estimate.

## Keep the changelog current

A change that a user, or a tool that drives the probe, would notice adds an entry under Unreleased
in [CHANGELOG.md](CHANGELOG.md), in the same commit. The entry goes under Added, Changed,
Deprecated, Removed, Fixed or Security, as
[Keep a Changelog](https://keepachangelog.com/en/1.0.0/) sorts them. It says what changed for them;
the commit says how.

## Not done yet

- On the Pro: the analog trace input and the LPC804 (BOARDS.md).
- SWO over a streaming endpoint, from the ring already in USB SRAM.
- A cheaper read-latency measurement when a host connects. On a CC1312R1 it costs a JTAG connection
  3.4 to 5.8 ms, and a cJTAG one 2.9 to 4.5 ms.
- The generated scan engine as a loop rather than 32 near-identical copies, which would shrink the
  generated code at slow clocks.
