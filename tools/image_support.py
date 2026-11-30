"""Helpers the image checks share: symbols, dap_shared's layout, the checker."""

import os
import struct
import subprocess
import tempfile

from cycles import Machine


ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def base_name(symbol: str) -> str:
    """The name as written, with whatever the compiler appended when it privatised it.

    GCC's link-time optimiser renames a static it has made local to `name.lto_priv.0`, and clang's
    renames one to `name.llvm.<hash>`. Both are the same symbol a person wrote, and a tool that
    looks one up by name finds nothing in one toolchain's build and everything in the other's.
    """
    for marker in (".lto_priv.", ".llvm.", ".constprop.", ".isra."):
        cut = symbol.find(marker)
        if cut > 0:
            return symbol[:cut]
    return symbol


def symbols_with_size(elf: str) -> dict[str, tuple[int, int]]:
    out = {}
    for line in subprocess.run(
        ["arm-none-eabi-nm", "-S", elf], capture_output=True, text=True, check=True
    ).stdout.splitlines():
        parts = line.split()
        if len(parts) == 4:
            entry = (int(parts[0], 16), int(parts[1], 16))
            out[parts[3]] = entry
            out.setdefault(base_name(parts[3]), entry)
    return out


def short_enums(elf: str) -> bool:
    """Whether the image was built with enums as small as their values, as arm-none-eabi-gcc
    builds them, rather than an int, as clang does."""
    attributes = subprocess.run(["arm-none-eabi-readelf", "-A", elf], capture_output=True, text=True,
                                check=True).stdout
    return "Tag_ABI_enum_size: small" in attributes


def shared_offsets(request_slots: int, *fields: str, small_enums: bool = True,
                   struct_type: str = "dap_shared_t") -> dict[str, int]:
    """Member offsets of dap_shared_t, and its size as "size", as the firmware's compiler lays it
    out. A host compiler would not: its pointers are a different size. An image's enum size is
    its compiler's choice, so pass the image's own."""
    entries = [f"offsetof({struct_type}, {f})" for f in fields] + [f"sizeof({struct_type})"]
    source = '#include <stddef.h>\n#include "dap_shared.h"\n'
    source += f"const unsigned layout[] = {{{', '.join(entries)}}};\n"
    with tempfile.TemporaryDirectory() as tmp:
        c_file, obj, raw = (os.path.join(tmp, n) for n in ("layout.c", "layout.o", "layout.bin"))
        open(c_file, "w").write(source)
        subprocess.run(["arm-none-eabi-gcc", "-std=gnu23", "-mthumb", "-mcpu=cortex-m33", f"-DREQUEST_SLOTS={request_slots}U",
                        "-fshort-enums" if small_enums else "-fno-short-enums",
                        f"-I{os.path.join(ROOT, 'src')}", "-c", c_file, "-o", obj], check=True)
        subprocess.run(["arm-none-eabi-objcopy", "-O", "binary", "-j", ".rodata", obj, raw], check=True)
        values = struct.unpack(f"<{len(entries)}I", open(raw, "rb").read()[: 4 * len(entries)])
    return dict(zip([*fields, "size"], values))


class Checker:
    def __init__(self) -> None:
        self.problems: list[str] = []
        self.notes: list[str] = []

    def check(self, ok: object, message: str) -> bool:
        """Record a problem when the condition fails, and hand the result back so a note can
        describe what was actually found rather than what was hoped for."""
        if not ok:
            self.problems.append(message)
        return bool(ok)

    def note(self, message: str) -> None:
        self.notes.append(message)


# What each board's straps read, and its BOARD_KIND_*: high and high on the plain board, whose
# package leaves both unbonded; HW_VER_3 high and HW_VER_4 low on a Pro; both low on an MCU-Link
# built into an evaluation board.
BOARDS = (("plain", {}, 0), ("Pro", {"HW_VER_4": 0}, 1), ("on-board", {"HW_VER_3": 0, "HW_VER_4": 0}, 2))
BOARD_PRO = 1
DAP_ID_PRODUCT, DAP_ID_SER_NUM = 2, 3
IOCON = 0x40001000
SYSCON = 0x40000000
# SYSCON's SET and CLR registers change the register they name, PRESETCTRLn at 0x100 and
# AHBCLKCTRLn at 0x200, rather than hold what was written (UM11126 chapter 4). A driver that resets
# a peripheral waits for PRESETCTRL to show it, so in plain memory it waits for ever.
SET_CLEAR = {0x120 + 4 * n: 0x100 + 4 * n for n in range(3)} | {0x220 + 4 * n: 0x200 + 4 * n for n in range(3)}


def model_syscon(probe: Machine) -> None:
    """Give SYSCON's page SET and CLR behaviour, for code that resets or clocks a peripheral."""
    page = bytearray(probe.uc.mem_read(SYSCON, 0x1000))
    probe.uc.mem_unmap(SYSCON, 0x1000)

    def read(uc, offset, size, data):
        return int.from_bytes(page[offset : offset + size], "little")

    def write(uc, offset, size, value, data):
        for set_at, target in SET_CLEAR.items():
            if offset in (set_at, set_at + 0x20):
                word = int.from_bytes(page[target : target + 4], "little")
                word = word | value if offset == set_at else word & ~value
                page[target : target + 4] = word.to_bytes(4, "little")
                return
        page[offset : offset + size] = value.to_bytes(size, "little")

    probe.uc.mmio_map(SYSCON, 0x1000, read, None, write, None)
