# Change the firmware

Verge is open source, so you can change what your probe does. This page builds the firmware, makes a
small change you can see, puts it on your probe, and gets you back to a release afterwards.

You can't lose the probe this way. If your build doesn't even start, [a jumper and one
command](#go-back) bring it back.

## Get the tools and the code

The easy way is [Nix](https://nixos.org/download/), with [flakes turned
on](https://wiki.nixos.org/wiki/Flakes#Setup). It gives you the same compilers we use:

```
git clone --recurse-submodules https://github.com/Escapement-Project/mculink-verge
cd mculink-verge
nix develop
```

The first `nix develop` builds the compiler from source, so give it a while.

Without Nix, install these yourself: git, CMake 3.24 or later, Ninja,
[uv](https://docs.astral.sh/uv/), and `arm-none-eabi-gcc` 14 or later with newlib. The version
matters. Ubuntu 24.04 packages GCC 13, which doesn't know the C standard we use, so get [Arm's own
build](https://developer.arm.com/downloads/-/arm-gnu-toolchain-downloads) there.

## Build it

The first command fetches NXP's files for the probe's chip. You only need it once.

```
uv run python external/tinyusb/tools/get_deps.py lpc55
cmake -B build -G Ninja -DBOARD=mcu_link -DTOOLCHAIN=gcc .
ninja -C build
```

You get `build/mculink_cjtag.elf`, which runs on both the small probe and the Pro. CMake and the
linker print a few warnings on the way, and you can ignore those.

## Make a change you can see

While no debugger is connected, the red light on the probe fades slowly in and out. To make it twice
as fast, change `LED_BREATH_SHIFT` in `src/led.c` from `11U` to `10U`:

```c
#define LED_BREATH_SHIFT 10U
```

Then run `ninja -C build` again.

## Put it on your probe

You need verge for this. If you don't have it yet, [Install
Verge](https://github.com/Escapement-Project/verge/blob/HEAD/docs/getting-started.md) says where to
get it.

```
verge update --file build/mculink_cjtag.elf
```

The light now fades twice as fast. `verge list` also shows which build the probe runs. It's the
output of `git describe`, and it ends in `-dirty` when you built it with changes you hadn't
committed.

## Go back

If your build runs, this installs the latest release over it:

```
verge update --force
```

If it doesn't run, or verge can't reach the probe any more, [update with the
jumper](https://github.com/Escapement-Project/verge/blob/HEAD/docs/help.md#update-with-the-jumper).
That works whatever is on the probe.

## Find your way around the code

[Architecture](../ARCHITECTURE.md) says what each of the chip's two cores does, and which file
serves which feature. One rule will surprise you: code that sets the timing of the debug wires is
generated or written in assembly, never left to the C compiler. [Contributing](../CONTRIBUTING.md)
says why.

If something odd happens, [When a build misbehaves](../TESTING.md#when-a-build-misbehaves) goes from
the symptom to what to look at first.

## Test it, and send it to us

```
uv run tools/gate.py
```

This builds the firmware with two compilers and runs it in an emulator, against a pretend chip. It
needs no probe, but it does need the Nix shell, because the results it compares with come from those
compilers. While you're still working, `ninja -C build check` checks only the build you just made.
[Testing](../TESTING.md) says what each check looks for.

If your change would help others, we'd like to see it. [Contributing](../CONTRIBUTING.md) says how
to send it.

## Change the command or the app

Those are in [verge's repository](https://github.com/Escapement-Project/verge), written in Rust. Its
README says how to build them.
