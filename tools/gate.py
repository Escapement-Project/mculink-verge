# /// script
# requires-python = ">=3.11"
# ///
"""The whole gate: host checks and both compilers' images through the emulator.

`ninja -C <build> check` holds one image to its baselines. The gate runs that for gcc and clang,
each in the default configuration and as the ARM reference, with GENERATED_WIRE off.
An optimisation that holds under one compiler has been seen not to under the other.

It runs in three stages, and the steps inside a stage run at once:

1. The host checks and the image builds. With gcc's default image come two more gcc images, one
   with CODE_LAB and one SWD_ONLY, and the image for Verge's own probe design (src/rp2350), which
   needs the Pico SDK. An MCU-Link build fails if it compiles or links anything with unaligned access
   allowed.
2. The checks on the built images:
   - each image's `ninja check`, and tools/image.py alone for the CODE_LAB image: its checks
     need the option, and nothing else in it differs;
   - the probe design's image, run against a simulated computer and two targets;
   - each generated image's cJTAG and JTAG clocks against targets that answer by time, at every
     period up to 40 cycles and three longer ones, and all of its clocks the same way built for
     energy capture's stall;
   - the reference images' cJTAG frames, against tools/jtagcheck.py's wire rules;
   - every one of tools/equiv.py's matrices, each generated image against the same compiler's ARM
     paths.
3. clang-tidy over the first-party C, on clang's default image.

In each of the first two stages the steps divide the CPUs between them, and each timing sweep
simulates its clock points in parallel. Builds go to build-gate/.

CI can run the host checks on their own, and the firmware part for one compiler or one image
configuration.

    uv run tools/gate.py
    uv run tools/gate.py --part host
    uv run tools/gate.py --part firmware --toolchain clang
    uv run tools/gate.py --part all --toolchain gcc
    uv run tools/gate.py --part firmware --toolchain gcc --codegen on
"""

import argparse
import concurrent.futures
import os
import re
import subprocess
import sys
import time
from host_resources import available_cpus

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
BUILD = os.path.join(ROOT, "build-gate")
GENERATOR_CHECK = "generators: sanitizers, both compilers, QEMU"

HOST_CHECKS = (
    ("Linked stack analysis fixtures", ["uv", "run", "tools/stack_usage_test.py"]),
    ("Schedule insertion: sanitizers, both compilers", ["uv", "run", "tools/gen_schedule_test.py"]),
    ("Block request/result lengths: sanitizers, both compilers", ["uv", "run", "tools/dap_block_test.py"]),
    ("JTAG command loop: sanitizers, both compilers", ["uv", "run", "tools/jtag_transfer_test.py"]),
    ("Console line coding: sanitizers, both compilers", ["uv", "run", "tools/vcom_line_test.py"]),
    ("Energy samples and accumulation: sanitizers, both compilers", ["uv", "run", "tools/energy_samples_test.py"]),
    ("Energy stream messages and timeline: sanitizers, both compilers", ["uv", "run", "tools/energy_stream_test.py"]),
    ("Energy converter vectors as committed: sanitizers, both compilers", ["uv", "run", "tools/energy_vectors.py"]),
    ("Little-endian reads and writes: sanitizers, both compilers", ["uv", "run", "tools/byte_io_test.py"]),
    ("DAP packet framing: sanitizers, both compilers", ["uv", "run", "tools/dap_packet_test.py"]),
    ("MS OS 2.0 descriptor sets: sanitizers, both compilers", ["uv", "run", "tools/ms_os_20_test.py"]),
    ("ARCHITECTURE.md's figures as drawn, every label in its room", ["uv", "run", "tools/figures.py"]),
    ("CPU quota detection for container worker budgets", ["uv", "run", "tools/host_resources_test.py"]),
    ("dap.py's reading of replies: vendor 0x82 at every format, unknown commands; cjtag's exit status",
     ["uv", "run", "tools/dap_test.py"]),
    ("Thumb-2 encoders against gas", ["uv", "run", "tools/thumb_test.py"]),
    ("memcpy at every length and offset", ["uv", "run", "tools/mem_test.py"]),
    ("CPU0-to-CPU1 DAP handoff simulator: sanitizers, both compilers", ["uv", "run", "tools/dap_usb_slots_test.py"]),
    ("SWO ring and baud arithmetic: sanitizers, both compilers", ["uv", "run", "tools/swo_ring_test.py"]),
    ("SWD latency measurement against the generator: sanitizers, both compilers",
     ["uv", "run", "tools/swd_latency_test.py"]),
    ("JTAG latency measurement against the generator, both wires: sanitizers, both compilers",
     ["uv", "run", "tools/jtag_latency_test.py"]),
    ("The RP2350's generated SWD against the LPC55S69's, on the timing engine", ["uv", "run", "tools/swd_port_test.py"]),
    (GENERATOR_CHECK, ["uv", "run", "tools/gen_host.py"]),
)
IMAGES = [(toolchain, codegen) for toolchain in ("gcc", "clang") for codegen in (False, True)]
# Built as gcc's default image with one option on, and the target that checks it.
VARIANTS = (("lab", ("-DCODE_LAB=ON",), "check_image"), ("swd", ("-DSWD_ONLY=ON",), "check"))
RP2350 = os.path.join(BUILD, "rp2350")
TIMED_WIRES = ("cjtag", "cjtag2", "cjtag5", "cjtag6", "jtag", "raw")


def name(toolchain: str, codegen: bool) -> str:
    return f"{toolchain}-{'default' if codegen else 'armwire'}"


def run(args: list[str]) -> tuple[bool, str, float]:
    started = time.monotonic()
    try:
        done = subprocess.run(args, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    except FileNotFoundError:
        return False, f"{args[0]} is not on the PATH\n", 0.0
    return done.returncode == 0, done.stdout, time.monotonic() - started


def report(label: str, ok: bool, output: str, seconds: float, failures: list[str]) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {label} ({seconds:.0f} s)", flush=True)
    if not ok:
        failures.append(label)
        print("\n".join("     " + line for line in output.rstrip().splitlines()[-25:]), flush=True)


def unaligned_access_allowed(directory: str) -> list[str]:
    """What compiles C or links an image with unaligned access left on (CMakeLists.txt says why
    nothing may). TinyUSB's board support has replaced a library's options before."""
    ok, listing, _ = run(["ninja", "-C", directory, "-t", "commands", "mculink_cjtag.elf"])
    if not ok:
        return ["ninja could not list the build's commands"]
    found = []
    for command in listing.splitlines():
        compiled = re.search(r"\s-c\s+(\S+\.c)(\s|$)", command)
        linked = re.search(r"\s-o\s+(\S*mculink_cjtag(?:_core1)?\.elf)(\s|$)", command)
        what = compiled or linked
        if what and command.rfind("-mno-unaligned-access") <= command.rfind("-munaligned-access"):
            found.append(os.path.relpath(what.group(1), ROOT) if compiled else what.group(1))
    return found


def build_image(
    toolchain: str, codegen: bool, jobs: int, cycles_jobs: int, variant: tuple[str, tuple[str, ...], str] | None = None
) -> tuple[str, bool, str, float, str | None, str, bool, tuple[str, tuple[str, ...], str] | None]:
    called = f"{toolchain}-{variant[0]}" if variant else name(toolchain, codegen)
    directory = os.path.join(BUILD, called)
    flag = "ON" if codegen else "OFF"
    check_jobs = cycles_jobs if codegen else min(2, cycles_jobs)
    started = time.monotonic()
    # Fresh: a reconfigure keeps the compilers the directory was first configured with, so a run
    # in another environment (the Nix shell or not) would check the other's compilers.
    configure = ["cmake", "--fresh", "-B", directory, "-G", "Ninja", "-DBOARD=mcu_link",
                 f"-DTOOLCHAIN={toolchain}", f"-DGENERATED_WIRE={flag}",
                 f"-DCYCLES_CHECK_JOBS={check_jobs}", *(variant[1] if variant else ())]
    if toolchain == "clang" and not codegen:
        configure.append("-DCMAKE_EXPORT_COMPILE_COMMANDS=ON")
    configure.append(".")
    ok, output, _ = run(configure)
    if ok:
        ok, more, _ = run(["ninja", "-C", directory, "-j", str(jobs)])
        output += more
    if ok:
        allowed = unaligned_access_allowed(directory)
        if allowed:
            ok = False
            output += "built with unaligned access allowed: " + ", ".join(allowed) + "\n"
    return (f"build {called}", ok, output, time.monotonic() - started,
            directory if ok else None, toolchain, codegen, variant)


def build_rp2350(jobs: int) -> tuple[bool, str, float]:
    started = time.monotonic()
    ok, output, _ = run(["cmake", "--fresh", "-S", "src/rp2350", "-B", RP2350, "-G", "Ninja"])
    if ok:
        ok, more, _ = run(["ninja", "-C", RP2350, "-j", str(jobs)])
        output += more
    return ok, output, time.monotonic() - started


def main() -> int:
    summary, _, rest = __doc__.partition("\n")
    parser = argparse.ArgumentParser(description=summary, epilog=rest.strip("\n"),
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--part", choices=("all", "host", "firmware"), default="all",
                        help="the host checks, the images, or both")
    parser.add_argument("--toolchain", choices=("gcc", "clang"),
                        help="limit the firmware part to one compiler")
    parser.add_argument("--codegen", choices=("on", "off"),
                        help="limit the firmware part to one code-generation configuration")
    args = parser.parse_args()
    if args.toolchain and args.part == "host":
        parser.error("--toolchain cannot be used with --part host")
    if args.codegen and args.part == "host":
        parser.error("--codegen cannot be used with --part host")

    os.environ["MCULINK_CHECK_ALLOCATIONS"] = "1"
    started = time.monotonic()
    failures: list[str] = []
    built = []
    initial = {}
    cpu_count = available_cpus()
    run_host = args.part in ("all", "host")
    images = [image for image in IMAGES
              if (not args.toolchain or image[0] == args.toolchain)
              and (not args.codegen or image[1] == (args.codegen == "on"))]
    if args.part == "host":
        images = []
    variants = list(VARIANTS) if ("gcc", True) in images else []
    rp2350 = bool(variants)
    generated_images = sum(codegen for _, codegen in images)
    generator_jobs = 1
    if run_host and cpu_count >= 4:
        generator_jobs = 2
    if run_host and cpu_count >= 8:
        generator_jobs = 4
    host_check_count = len(HOST_CHECKS) if run_host else 0
    build_jobs = max(1, (cpu_count - min(host_check_count, cpu_count) - (generator_jobs - 1))
                     // max(1, len(images) + len(variants) + rp2350))
    # Wide runners share one clock pool; small runners reuse outer task slots per wire.
    pool_all_wires = cpu_count >= 16
    if pool_all_wires and generated_images:
        cycles_jobs = min(6, max(1, cpu_count // 5))
    elif generated_images:
        cycles_jobs = min(6, max(1, cpu_count // max(1, generated_images * len(TIMED_WIRES))))
    else:
        cycles_jobs = 1
    reserved_generator_workers = generator_jobs - 1
    host_checks = []
    if run_host:
        host_checks = [
            (label, [*check_args, "--jobs", str(generator_jobs)]
             if label == GENERATOR_CHECK else check_args)
            for label, check_args in HOST_CHECKS
        ]
    initial_workers = min(len(host_checks) + len(images) + len(variants) + rp2350,
                          max(1, cpu_count - reserved_generator_workers))
    with concurrent.futures.ThreadPoolExecutor(max_workers=initial_workers) as pool:
        initial.update({pool.submit(run, args): label for label, args in host_checks})
        initial.update({pool.submit(build_image, toolchain, codegen, build_jobs, cycles_jobs): None
                        for toolchain, codegen in images})
        initial.update({pool.submit(build_image, "gcc", True, build_jobs, cycles_jobs, variant): None
                        for variant in variants})
        if rp2350:
            initial[pool.submit(build_rp2350, build_jobs)] = "build rp2350"
        built_variants = []
        for future in concurrent.futures.as_completed(initial):
            label = initial[future]
            result = future.result()
            if label is None:
                label, ok, output, seconds, directory, toolchain, codegen, variant = result
                if directory is not None and variant is not None:
                    built_variants.append((f"{toolchain}-{variant[0]}", directory, variant[2]))
                elif directory is not None:
                    built.append((toolchain, codegen, directory))
            else:
                ok, output, seconds = result
                rp2350 = rp2350 and (ok or label != "build rp2350")
            report(label, ok, output, seconds, failures)

    image_checks = [(f"emulator gate {name(toolchain, codegen)}", ["ninja", "-C", directory, "check"])
                    for toolchain, codegen, directory in built]
    image_checks += [(f"image checks {called}", ["ninja", "-C", directory, target])
                     for called, directory, target in built_variants]
    if rp2350:
        image_checks.append(("image checks rp2350", ["uv", "run", "tools/rp2350_image.py", os.path.join(RP2350, "verge_rp2350.elf")]))
    timed_images = [(toolchain, directory) for toolchain, codegen, directory in built if codegen]
    timed_checks = []
    if pool_all_wires and timed_images:
        timed_checks.append((
            "timed clocks generated images",
            ["uv", "run", "tools/jtagcheck.py",
             *(os.path.join(directory, "mculink_cjtag_core1.elf") for _, directory in timed_images),
             "--wire", *TIMED_WIRES],
        ))
    elif timed_images:
        timed_checks.extend(
            (f"timed {wire} clocks {name(toolchain, True)}",
             ["uv", "run", "tools/jtagcheck.py", os.path.join(directory, "mculink_cjtag_core1.elf"),
              "--wire", wire])
            for toolchain, directory in timed_images
            for wire in TIMED_WIRES
        )
    # Built for a stall, as energy capture runs them; nothing else here does. cJTAG builds ignore
    # the stall, so their check is that no sample comes after the fall that ends its window.
    timed_checks.extend(
        check
        for toolchain, directory in timed_images
        for check in (
            (f"timed SWD clocks with a stall {name(toolchain, True)}",
             ["uv", "run", "tools/gencheck.py", os.path.join(directory, "mculink_cjtag_core1.elf"), "--stall", "2"]),
            (f"timed JTAG clocks with a stall {name(toolchain, True)}",
             ["uv", "run", "tools/jtagcheck.py", os.path.join(directory, "mculink_cjtag_core1.elf"), "--wire",
              *TIMED_WIRES, "--stall", "2"]),
        )
    )
    # The reference images' cJTAG frames, held to the wire rules alone: their ARM paths run phases
    # shorter than asked (TESTING.md), and equiv compares levels, which a late release passes.
    # 1, 5 and 6 MHz are three of ARM's paced settings, each sampling a modelled target's TDO with
    # room. The fastest, 7 to 8.8 MHz, samples OScan5 and OScan6 at the window's edge under GCC, and
    # from 9.375 MHz ARM's paths, JTAG and cJTAG alike, sample it early.
    reference_images = [directory for _, codegen, directory in built if not codegen]
    if reference_images:
        timed_checks.append((
            "cJTAG wire rules reference images",
            ["uv", "run", "tools/jtagcheck.py",
             *(os.path.join(directory, "mculink_cjtag_core1.elf") for directory in reference_images),
             "--wire", "cjtag", "cjtag2", "cjtag5", "cjtag6", "--mhz", "1", "5", "6", "--no-clock-rules"],
        ))
    image_jobs = sum(cycles_jobs if codegen else min(2, cycles_jobs) for _, codegen, _ in built)
    jobs_per_timed_check = max(
        1,
        (cpu_count - image_jobs) // max(1, len(timed_checks)),
    )
    if pool_all_wires:
        # At 16 CPUs, balancing the two pools around ten workers shortened the full gate.
        jobs_per_timed_check = max(10, jobs_per_timed_check)
    timed_checks = [(label, [*args, "--jobs", str(jobs_per_timed_check)])
                    for label, args in timed_checks]
    directories = {(toolchain, codegen): directory for toolchain, codegen, directory in built}
    equiv_checks = [
        (f"equivalence {toolchain}, every matrix",
         ["uv", "run", "tools/equiv.py", os.path.join(directories[(toolchain, False)], "mculink_cjtag_core1.elf"),
          os.path.join(directories[(toolchain, True)], "mculink_cjtag_core1.elf"),
          "--wire", "all", "--ignore-samples", "--jobs", str(max(1, cpu_count // 2))])
        for toolchain in ("gcc", "clang") if (toolchain, False) in directories and (toolchain, True) in directories
    ]
    tasks = image_checks + timed_checks + equiv_checks
    if tasks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(tasks), cpu_count)) as pool:
            checks = {pool.submit(run, command): label for label, command in tasks}
            for future in concurrent.futures.as_completed(checks):
                report(checks[future], *future.result(), failures)

    for toolchain, codegen, directory in built:
        if toolchain == "clang" and codegen:
            report("clang-tidy first-party C", *run([sys.executable, "tools/clang_tidy.py", directory]), failures)

    if failures:
        print(f"\n{len(failures)} failed: {', '.join(failures)} ({time.monotonic() - started:.1f} s)")
        return 1
    print(f"\nall clear ({time.monotonic() - started:.1f} s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
