"""How the image is laid out: both cores' images, stacks, RAM code and the boards it declares."""

import bisect
import os
import re
import struct
import subprocess
import tempfile

from cycles import Machine, Model, Target, load_address, sections, symbols
from image_support import BOARD_PRO, Checker, ROOT, shared_offsets, short_enums, symbols_with_size


USB_SRAM = (0x40100000, 0x00004000)
SRAM3 = (0x20030000, 0x00010000)


def shared_fields() -> list[str]:
    """Every member dap_shared.h declares in dap_shared_t, with a member whose type is another
    struct from the same header named field by field, as `outer.inner`."""
    text = open(os.path.join(ROOT, "src", "dap_shared.h")).read()
    text = re.sub(r"//[^\n]*|/\*.*?\*/", "", text, flags=re.S)
    structs = {name: body for body, name in re.findall(r"typedef struct \{(.*?)\} (\w+);", text, re.S)}

    def fields(body: str) -> list[str]:
        out = []
        for declaration in re.findall(r"([^;{}]+);", body):
            m = re.search(r"(\w+)\s*(?:\[[^;]*\])?\s*$", declaration.strip())
            if not m:
                continue
            kind = next((t for t in structs if re.search(rf"\b{t}\b", declaration)), None)
            out += [f"{m.group(1)}.{inner}" for inner in fields(structs[kind])] if kind else [m.group(1)]
        return out

    return fields(structs["dap_shared_t"])


def binary(elf: str, *sections: str) -> bytes:
    """What `objcopy -O binary` makes of the image, or of the sections named."""
    with tempfile.NamedTemporaryFile(suffix=".bin") as raw:
        only = [arg for name in sections for arg in ("-j", name)]
        subprocess.run(["arm-none-eabi-objcopy", "-O", "binary", *only, elf, raw.name], check=True)
        return open(raw.name, "rb").read()


def check_allocator_trap(c: Checker, elf: str) -> None:
    if os.environ.get("MCULINK_CHECK_ALLOCATIONS") != "1":
        return
    from cycles import AllocationAttempt
    probe = Machine(elf, Target([]), restart_at=set(), model=Model())
    if not probe.allocator_entries:
        c.note(f"{elf}: no allocator entry linked")
        return
    for address, name in probe.allocator_entries.items():
        try:
            probe.call(name, 0, 16, timeout_insns=100)
        except AllocationAttempt:
            continue
        c.check(False, f"allocator trap missed {name} at {address:#x}")
    c.note(f"{elf}: allocator trap falsified at {len(probe.allocator_entries)} linked entries; active for all image checks")


def written_before_branch(elf: str, function: str, register: str) -> int | None:
    """The value `function` moves into a special register with MSR before it first branches, or
    None if it branches first or loads the value some other way than a literal or immediate."""
    listing = subprocess.run(["arm-none-eabi-objdump", "-d", "--no-show-raw-insn", elf],
                             capture_output=True, text=True, check=True).stdout
    words, body, inside = {}, [], False
    for line in listing.splitlines():
        header = re.match(r"^[0-9a-f]+ <(.+)>:$", line)
        if header:
            inside = header.group(1) == function
            continue
        m = re.match(r"^\s*([0-9a-f]+):\s+(\S+)\s*([^@]*?)\s*(?:@ \(([0-9a-f]+) .*)?$", line)
        if not m:
            continue
        if m.group(2) == ".word":
            words[int(m.group(1), 16)] = int(m.group(3), 16)
        elif inside:
            body.append((m.group(2), [op.strip() for op in m.group(3).split(",")], m.group(4)))
    held: dict[str, int | None] = {}
    for mnemonic, operands, literal in body:
        base = mnemonic.split(".")[0]
        if base == "msr" and operands[0] == register:
            return held.get(operands[1])
        if re.match(r"^(b|bl|blx|bx|cbn?z)$", base) or re.match(r"^b(eq|ne|cs|cc|hs|lo|mi|pl|vs|vc|hi|ls|ge|lt|gt|le)$", base):
            return None
        if base.startswith(("str", "cmp", "cmn", "tst", "teq", "msr", "push", "it", "cps", "dsb", "isb", "dmb")):
            continue
        if base == "ldr" and literal is not None:
            held[operands[0]] = words.get(int(literal, 16))
        elif base in ("mov", "movs", "movw") and operands[1].startswith("#"):
            held[operands[0]] = int(operands[1][1:], 0)
        else:
            held[operands[0]] = None
    return None


def check_stacks(c: Checker, elf0: str, elf1: str) -> None:
    cpu0, cpu1 = symbols(elf0), symbols(elf1)
    c.check(cpu0["__StackTop"] == 0x20010000 and cpu0["__StackLimit"] == 0x2000f000,
            "CPU0 does not reserve its configured 4 KiB stack")
    c.check(cpu0["__HeapLimit"] == cpu0["__HeapBase"], "CPU0 unexpectedly reserves a heap")
    c.check(cpu0["__HeapLimit"] <= cpu0["__StackLimit"], "CPU0 data/heap overlaps its reserved stack")
    c.check(cpu1.get("__core1_stack_bottom") == 0x20010000 and cpu1["__core1_stack_top"] == 0x20014000,
            "CPU1 does not reserve its configured 16 KiB stack")
    c.note("linked stack reservations: CPU0 4 KiB, CPU1 16 KiB, no CPU0 data/heap overlap")
    # CPU 0's limit comes from NXP's startup file, which a TinyUSB update replaces.
    limits = ((elf0, "Reset_Handler", "MSPLIM", cpu0["__StackLimit"], "CPU0's reset"),
              (elf1, "core1_reset", "MSPLIM", cpu1["__core1_stack_bottom"], "CPU1's reset"),
              # After an overflow MSP sits at the limit, and a push in the handler locks the core up.
              (elf1, "core1_default_handler", "MSP", cpu1["__core1_stack_top"], "CPU1's fault handler"))
    found = [(what, register, want, written_before_branch(elf, function, register))
             for elf, function, register, want, what in limits]
    for what, register, want, got in found:
        c.check(got == want, f"{what} does not set {register} to {want:#x} before it branches"
                             f" ({'nothing found' if got is None else f'sets {got:#x}'})")
    if all(got == want for _, _, want, got in found):
        c.note("stack limits: CPU0 and CPU1 set MSPLIM to their stacks' bottoms at reset;"
               " CPU1's fault handler restarts its stack")


# The boards the image declares for verge (src/board_straps.c): the plain MCU-Link and the Pro.
IMAGE_BOARDS = (1 << 0) | (1 << BOARD_PRO)


def check_image_boards(c: Checker, elf: str) -> None:
    """The record verge reads to know which boards the image runs on: exactly
    one in the whole image, CPU 1's embedded one included, right after the vector table."""
    flash = binary(elf)
    base = load_address(elf)
    found = [m.start() for m in re.finditer(b"VERGEIMG", flash)]
    if not c.check(len(found) == 1, f"the image has {len(found)} VERGEIMG records, wanted one"):
        return
    at = found[0]
    vectors = sections(elf)[".interrupts"]
    c.check(at % 4 == 0 and base + at < 0x200, f"the record is at {base + at:#x}, not just after the vector table")
    fmt, length, zero, boards = struct.unpack_from("<BBHI", flash, at + 8)
    c.check((fmt, length, zero) == (1, 16, 0), f"the record reads format {fmt}, length {length}, {zero:#x}")
    c.check(boards == IMAGE_BOARDS, f"the image declares boards {boards:#x}, wanted {IMAGE_BOARDS:#x}")
    c.note(f"image: declares boards {boards:#x} for verge, at {base + at:#x} in {vectors[0]:#x} bytes of vectors")


def check_core1_placement(c: Checker, elf: str) -> None:
    """A product image keeps everything CPU 1 touches inside a wire window off SRAM3: its RAM code
    and all its data but `.cold_bss`, which only a wire or configuration switch reaches. The ARM
    reference is a test build and may spill."""
    sym = symbols_with_size(elf)
    if "swd_gen_clock_hz" not in sym:
        c.note("ARM reference: CPU 1 placement not held to SRAM1 and SRAM2")
        return
    # SRAM3 is port 5, where CPU 0 copies dap_stage while CPU 1's wire windows run (BUSES.md).
    linked = symbols(elf)
    start, end = linked["__data_start__"], linked["__cold_bss_start__"]
    c.check(end <= SRAM3[0], f"CPU 1's RAM code and data run to {end:#x}, into SRAM3 from {SRAM3[0]:#x}")
    if end <= SRAM3[0]:
        c.note(f"CPU 1's RAM code and hot data {start:#x}..{end:#x}, {SRAM3[0] - end} bytes below SRAM3")


# Instructions CPU 1 cannot execute: it has no FPU and no DSP extension (LPC55S6x data sheet,
# section 7.4). The DSP list is the Armv7E-M one; SMULL, SMLAL, SSAT and the like are base
# Mainline and stay allowed.
CONDITIONS = {"eq", "ne", "cs", "hs", "cc", "lo", "mi", "pl", "vs", "vc", "hi", "ls", "ge", "lt", "gt", "le", "al"}
COPROCESSOR = re.compile(r"^(mcrr?2?|mrrc2?|mrc2?|cdp2?|ldc2?l?|stc2?l?)$")
DSP = re.compile(
    r"^([su]add(8|16)|[su]sub(8|16)|[su]asx|[su]sax|q(add|sub)(8|16)?|qasx|qsax|qdadd|qdsub"
    r"|[su]h(add|sub)(8|16)|[su]h(asx|sax)|uq(add|sub)(8|16)|uq(asx|sax)|usada?8|sel|pkh(bt|tb)"
    r"|[su]sat16|[su]xta[bh]|[su]xtab16|[su]xtb16|smla(bb|bt|tb|tt|d|dx|wb|wt)|smlal(bb|bt|tb|tt|d|dx)"
    r"|smlsl?dx?|smml[as]r?|smmulr?|smuadx?|smul(bb|bt|tb|tt|wb|wt)|smusdx?)$"
)


def foreign_instructions(elf: str) -> list[str]:
    """Every FPU, coprocessor or DSP instruction in the image, by where it is.

    From objdump rather than capstone over each function's bytes: a function's size takes in its
    literal pool, and its constants decode as instructions. The ELF's mapping symbols say which
    bytes are data, and objdump reads them. It prints data as its bytes and their characters, so
    only a line with a mnemonic in the field after the bytes is an instruction: a table whose
    characters start with a v is not one.
    """
    found = []
    function = "?"
    listing = subprocess.run(["arm-none-eabi-objdump", "-d", elf],
                             capture_output=True, text=True, check=True).stdout
    for line in listing.splitlines():
        header = re.match(r"^[0-9a-f]+ <(.+)>:$", line)
        if header:
            function = header.group(1)
            continue
        m = re.match(r"^\s*([0-9a-f]+):\t[0-9a-f ]+\t([a-z][a-z0-9.]*)", line)
        if not m:
            continue
        name = m.group(2).split(".")[0]
        bare = name[:-2] if name[-2:] in CONDITIONS and len(name) > 3 else name
        if name.startswith("v") or COPROCESSOR.match(bare) or DSP.match(name) or DSP.match(bare):
            found.append(f"{m.group(2)} at {m.group(1)} in {function}")
    return found


# A branch in an objdump listing: address, mnemonic, target, and the symbol objdump names it by.
# objdump indents an address only when it has fewer than eight digits.
BRANCH = re.compile(r"^\s*([0-9a-f]+):\s+(bl|blx|b(?:eq|ne|cs|cc|hs|lo|mi|pl|vs|vc|hi|ls|ge|lt|gt|le)?(?:\.[nw])?)"
                    r"\s+([0-9a-f]+)(?=\s|$)(?: <(\S+)>)?")


def text_symbols(elf: str) -> list[tuple[int, int, str]]:
    """Every function with a size, as (address without the Thumb bit, size, name), by address."""
    out = []
    for line in subprocess.run(
        ["arm-none-eabi-nm", "-S", elf], capture_output=True, text=True, check=True
    ).stdout.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[2] in "tTwW":
            out.append((int(parts[0], 16) & ~1, int(parts[1], 16), parts[3]))
    return sorted(out)


def check_sram_code(c: Checker, elf: str, what: str, names: tuple[str, ...], allow: tuple[str, ...] = (),
                    calls: bool = False) -> None:
    """Both cores wait for work from SRAM and run each command's own code from there: a core
    fetching from flash slows the other's command code (src/main.c), and CPU 1's wait polls a
    level instead of sleeping (src/core1_main.c). A dropped section attribute, or a call the
    compiler adds back into flash, would undo that and change nothing else checked here.

    `allow` names flash functions a branch may reach anyway, ones that run once rather than per
    command or per wait, matched without the suffix LTO adds to a local symbol's name. A call
    through a register has no static target and is not checked here. With `calls`, every function
    a branch reaches in SRAM is held to the same, so naming the entry covers what the compiler
    chose to keep out of line below it."""
    sym = symbols_with_size(elf)
    # A veneer's target can be a symbol with no size, as the C library's assembly helpers are.
    every = symbols(elf)
    functions = text_symbols(elf)
    starts = [f[0] for f in functions]
    sram = range(0x2000_0000, 0x3000_0000)
    before = len(c.problems)
    todo = list(names)
    seen: set[str] = set()
    while todo:
        name = todo.pop(0)
        if name in seen:
            continue
        seen.add(name)
        # A local function can carry the suffix LTO gives it.
        found = name if name in sym else next((k for k in sym if k.split(".")[0] == name), None)
        if not c.check(found is not None, f"{name} is not in the image ({what})"):
            continue
        at, size = sym[found]
        if not c.check(at in sram, f"{name} is at {at:#x}, not in SRAM"):
            continue
        listing = subprocess.run(
            ["arm-none-eabi-objdump", "-d", "--no-show-raw-insn", f"--start-address={at:#x}",
             f"--stop-address={at + size:#x}", elf], capture_output=True, text=True, check=True).stdout
        for line in listing.splitlines():
            m = BRANCH.match(line)
            if not m or (m.group(2) == "blx" and not m.group(3)):
                continue
            target = int(m.group(3), 16) if m.group(3) else None
            # A call out of range gets a linker veneer, placed next to the caller in SRAM. What
            # matters is where the veneer goes, so take the function it is named for.
            veneer = re.fullmatch(r"__(.+)_veneer", m.group(4) or "")
            if veneer and veneer.group(1) in every:
                target = every[veneer.group(1)] & ~1
            callee = veneer.group(1) if veneer else (m.group(4) or "")
            if callee.split(".")[0] in allow:
                continue
            if not c.check(target is not None and target in sram,
                           f"{name} branches out of SRAM at {m.group(1)}: {m.group(2)} {m.group(4) or m.group(3)}"):
                continue
            if calls and not (at & ~1) <= target < (at & ~1) + size:
                i = bisect.bisect_right(starts, target) - 1
                if i >= 0 and target < functions[i][0] + functions[i][1]:
                    todo.append(functions[i][2])
    if len(c.problems) == before:
        below = f", and the {len(seen) - len(names)} functions they call" if calls else ""
        c.note(f"{what} from SRAM: {' and '.join(names)}{below}, and every branch they take")


def check_core1_image(c: Checker, elf: str, core1: str, request_slots: int) -> None:
    """CPU 0 starts CPU 1 from the image it embeds, and both reach the same shared struct.

    Built separately, the two images agree on nothing a linker can check. So this checks what each
    needs of the other: the embedded bytes are the CPU 1 image, the vector table CPU 0 points at
    starts CPU 1 on its own stack, and dap_shared has one address and one layout in both.
    """
    sym0, sym1 = symbols_with_size(elf), symbols_with_size(core1)
    # The linker script defines the stack top, and a linker symbol has no size.
    top = symbols(core1).get("__core1_stack_top")
    missing = [f"{name} (CPU 0)" for name in ("core1_image", "dap_shared", "dap_stage") if name not in sym0]
    missing += [f"{name} (CPU 1)" for name in ("core1_vectors", "core1_reset", "dap_shared", "dap_stage")
                if name not in sym1]
    missing += [] if top is not None else ["__core1_stack_top (CPU 1)"]
    if missing:
        c.problems.append(f"the two images are missing {', '.join(missing)}")
        return

    image_at, vectors = sym0["core1_image"][0], sym1["core1_vectors"][0]
    c.check(image_at == vectors, f"CPU 0 embeds CPU 1's image at {image_at:#x}; CPU 1 is linked at {vectors:#x}")
    c.check(vectors % 512 == 0, f"CPU 1's vector table at {vectors:#x} is not 512-byte aligned")
    linked = binary(core1)
    c.check(binary(elf, ".core1_code")[: len(linked)] == linked,
            "the image CPU 0 embeds is not the CPU 1 image built alongside it")

    table = struct.unpack("<87I", linked[: 87 * 4])
    c.check(table[0] == top, f"CPU 1 starts with its stack at {table[0]:#x}, wanted {top:#x}")
    c.check(table[1] == sym1["core1_reset"][0] | 1, "CPU 1's reset vector does not point at core1_reset")
    c.check(len(set(table[2:])) == 1, "CPU 1's vector table names a handler; nothing should interrupt it")

    (at0, size0), (at1, size1) = sym0["dap_shared"], sym1["dap_shared"]
    c.check((at0, size0) == (at1, size1),
            f"dap_shared is {size0} bytes at {at0:#x} on CPU 0 and {size1} bytes at {at1:#x} on CPU 1")
    # Equal sizes can hide moved members, so compare where each image's compiler puts every one.
    fields = shared_fields()
    layout0 = shared_offsets(request_slots, *fields, small_enums=short_enums(elf))
    layout1 = shared_offsets(request_slots, *fields, small_enums=short_enums(core1))
    moved = [f for f in fields if layout0[f] != layout1[f]]
    c.check(not moved, f"CPU 0 and CPU 1 lay dap_shared out differently: {', '.join(moved)}")
    c.check(size0 == layout0["size"], f"dap_shared is {size0} bytes in the images and {layout0['size']} in dap_shared.h")
    c.check(USB_SRAM[0] <= at0 and at0 + size0 <= USB_SRAM[0] + USB_SRAM[1],
            f"dap_shared at {at0:#x} is outside USB SRAM, the only memory the USB DMA reaches")

    (stage0, stage_size0), (stage1, stage_size1) = sym0["dap_stage"], sym1["dap_stage"]
    c.check((stage0, stage_size0) == (stage1, stage_size1),
            f"dap_stage is {stage_size0} bytes at {stage0:#x} on CPU 0 and {stage_size1} bytes at {stage1:#x} on CPU 1")
    stage_fields = ("request", "hid_request", "response", "response[1]", "hid_response", "hid_response[1]")
    stages = [shared_offsets(request_slots, *stage_fields, small_enums=short_enums(image),
                             struct_type="dap_stage_t")
              for image in (elf, core1)]
    c.check(stages[0] == stages[1] and stages[0]["size"] == stage_size0,
            "staged buffer layouts differ between cores or from dap_shared.h")
    c.check(stages[0]["response[1]"] - stages[0]["response"] == 512,
            "staged reply slots are not packet-sized")
    c.check(stages[0]["hid_response[1]"] - stages[0]["hid_response"] == 64, "HID reply rows are not report-sized")
    c.check(stage0 == SRAM3[0] + SRAM3[1] - 8192, "dap_stage does not start in SRAM3's top 8 KiB")
    # The top of SRAM3, where dap_shared.h and BUSES.md put it, past CPU 1's data.
    bss_end = symbols(core1).get("__bss_end__", top)
    c.check(SRAM3[0] <= stage0 and stage0 + stage_size0 <= SRAM3[0] + SRAM3[1],
            f"dap_stage at {stage0:#x} is outside SRAM3")
    c.check(stage0 >= bss_end, f"dap_stage at {stage0:#x} overlaps CPU 1's data, which ends at {bss_end:#x}")

    c.check("DAP_ExecuteCommand" not in sym0, "CPU 0's image carries the DAP command layer")
    c.check(not any(name.startswith("tud_") for name in sym1), "CPU 1's image carries TinyUSB")
    foreign = foreign_instructions(core1)
    c.check(not foreign, f"CPU 1 has no FPU or DSP extension, and its image uses them: {'; '.join(foreign[:5])}")
    c.note(f"CPU 1's image is embedded at {vectors:#x}, {len(linked)} bytes, and uses no FPU or DSP"
           f" instruction; dap_shared is {size0} bytes at {at0:#x} in both, dap_stage {stage_size0} at {stage0:#x}")
