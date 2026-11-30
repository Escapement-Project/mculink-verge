"""USB descriptors and the serial, and the layout each board and jumper setting gives."""

import struct

from cycles import Machine, Model, ORDINARY_GPIO, REG_B0, SRAM, Target
from unicorn import UC_HOOK_CODE
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_PC, UC_ARM_REG_R0
from image_support import BOARDS, BOARD_PRO, Checker, DAP_ID_PRODUCT, shared_offsets, short_enums, symbols_with_size


UUID_ADDRESS = 0x0009FC70


def check_device(c: Checker, d: bytes, bos: bool = True) -> None:
    if not c.check(len(d) == 18, f"device descriptor is {len(d)} bytes, wanted 18"):
        return
    c.check(d[0] == 18, f"device descriptor bLength is {d[0]}, wanted 18")
    c.check(d[1] == 0x01, f"device descriptor bDescriptorType is {d[1]:#x}, wanted 0x01")
    (bcd_usb,) = struct.unpack_from("<H", d, 2)
    if bos:
        c.check(bcd_usb >= 0x0210, f"bcdUSB is {bcd_usb:#06x}; the BOS descriptor needs 0x0210 or more")
    else:
        c.check(bcd_usb < 0x0201, f"bcdUSB is {bcd_usb:#06x} with no BOS, which 2.01 and later must have")
    c.check(d[7] in (8, 16, 32, 64), f"bMaxPacketSize0 is {d[7]}, not a legal control size")
    vid, pid = struct.unpack_from("<HH", d, 8)
    c.check(d[17] == 1, f"bNumConfigurations is {d[17]}, wanted 1")
    for name, index in (("iManufacturer", d[14]), ("iProduct", d[15]), ("iSerialNumber", d[16])):
        c.check(index != 0, f"{name} is 0, so the host has no string to read")
    c.note(f"device {vid:#06x}:{pid:#06x}, USB {bcd_usb >> 8:x}.{(bcd_usb >> 4) & 0xF:x}, EP0 {d[7]}")


def at_high_speed(probe: Machine) -> None:
    """Make tud_speed_get answer high speed. TinyUSB says full until a bus reset says otherwise, and
    the configuration is built for the speed it says (usb_checks.py covers full speed)."""
    entry = probe.sym["tud_speed_get"]

    def answer(uc, at, size, data):
        uc.reg_write(UC_ARM_REG_R0, 2)
        uc.reg_write(UC_ARM_REG_PC, uc.reg_read(UC_ARM_REG_LR))

    probe.uc.hook_add(UC_HOOK_CODE, answer, begin=entry, end=entry)
    probe.uc.ctl_flush_tb()


def check_configuration(c: Checker, d: bytes) -> dict[int, str]:
    if not c.check(len(d) >= 9, f"configuration descriptor is {len(d)} bytes"):
        return {}
    c.check(d[0] == 9 and d[1] == 0x02, "configuration descriptor does not start with a 9-byte type 2")
    (total,) = struct.unpack_from("<H", d, 2)
    c.check(total == len(d), f"wTotalLength says {total}, the descriptor is {len(d)} bytes")

    interfaces, endpoints, strings = set(), {}, {}
    expect_endpoints = 0
    i = 0
    while i < len(d):
        length, kind = d[i], d[i + 1]
        if not c.check(length >= 2, f"a descriptor at offset {i} claims length {length}"):
            return strings
        if kind == 0x04:  # interface
            c.check(
                expect_endpoints == 0,
                f"interface {d[i + 2]} starts with {expect_endpoints} endpoints still owed",
            )
            interfaces.add(d[i + 2])
            expect_endpoints = d[i + 4]
            if d[i + 8]:
                strings[d[i + 8]] = f"interface {d[i + 2]}"
        elif kind == 0x05:  # endpoint
            addr, attr = d[i + 2], d[i + 3]
            (mps,) = struct.unpack_from("<H", d, i + 4)
            c.check(addr not in endpoints, f"endpoint {addr:#04x} is used twice")
            endpoints[addr] = (attr, mps)
            if attr & 3 == 2:  # bulk
                c.check(mps == 512, f"bulk endpoint {addr:#04x} is {mps} bytes; high speed wants 512")
            expect_endpoints -= 1
        i += length

    c.check(expect_endpoints == 0, f"the last interface is owed {expect_endpoints} more endpoints")
    c.check(
        d[4] == len(interfaces),
        f"bNumInterfaces says {d[4]}, {len(interfaces)} interface descriptors are present",
    )
    c.check(
        interfaces == set(range(len(interfaces))),
        f"interface numbers are {sorted(interfaces)}, which is not 0..n",
    )
    c.note(f"{len(interfaces)} interfaces, {len(endpoints)} endpoints, {total} bytes")
    return strings


def check_bos(c: Checker, d: bytes, ms_os_len: int) -> None:
    if not c.check(len(d) >= 5, f"BOS descriptor is {len(d)} bytes"):
        return
    c.check(d[0] == 5 and d[1] == 0x0F, "BOS descriptor does not start with a 5-byte type 15")
    (total,) = struct.unpack_from("<H", d, 2)
    c.check(total == len(d), f"BOS wTotalLength says {total}, the descriptor is {len(d)} bytes")
    i, found = 5, 0
    while i < len(d):
        if d[i + 1] == 0x10 and d[i + 2] == 0x05:  # platform capability
            (declared,) = struct.unpack_from("<H", d, i + 24)
            c.check(
                declared == ms_os_len,
                f"the BOS says the MS OS 2.0 descriptor is {declared} bytes, it is {ms_os_len}",
            )
            found += 1
        i += d[i]
    c.check(found == 1, f"{found} Microsoft platform capabilities in the BOS, wanted 1")


def check_serial(c: Checker, elf: str, uuid: bytes, expect_prefix: str, uniform: bool = False) -> None:
    """Run GetSerialNum against a programmed unique id and read back what it produced."""
    probe = Machine(elf, Target([]), restart_at=set(), model=Model())
    if "GetSerialNum" not in probe.sym:
        c.note("GetSerialNum was inlined away; serial not checked")
        return
    # The unique id lives in the protected flash region, which the image is already mapped over.
    probe.uc.mem_write(UUID_ADDRESS, uuid)
    probe.call("GetSerialNum")
    addr = probe.uc.reg_read(UC_ARM_REG_R0)
    c.check(addr != 0, "GetSerialNum returned NULL")
    if addr == 0:
        return
    c.check(SRAM[0] <= addr < SRAM[0] + SRAM[1], f"the serial lives at {addr:#x}, outside RAM")
    raw = bytes(probe.uc.mem_read(addr, 32))
    text = raw.split(b"\x00")[0].decode("ascii", "replace")
    c.check(text.startswith(expect_prefix), f"serial {text!r} does not start with {expect_prefix!r}")
    c.check(1 <= len(text) <= 30, f"serial {text!r} is {len(text)} characters")
    if uniform:
        # An unprogrammed or unreadable region reads back uniform, and hashing that would give
        # every unit the same serial. Saying so is the firmware's job.
        c.check("NOUUID" in text, f"a uniform unique id produced {text!r}, which looks like a hash")
    else:
        c.check("NOUUID" not in text, f"a programmed unique id produced {text!r}")
    c.note(f"{'uniform' if uniform else 'programmed'} unique id -> {text!r}")


# The straps CPU 0 reads (src/board_straps.c), as byte registers of the ordinary GPIO: each reads
# 1 with its pull-up, 0 when the board or a jumper pulls it low.
STRAPS = {"HW_VER_2": (1, 30), "HW_VER_3": (1, 4), "HW_VER_4": (1, 5), "HW_VER_6": (0, 18), "HW_VER_7": (0, 27)}
# The jumpers, by the strap each pulls low, and its BOARD_JUMPER_* bit.
JUMPERS = (("VCOM off", "HW_VER_6", 1), ("SWD off", "HW_VER_7", 2), ("USB-SIO off", "HW_VER_2", 4))


def board_states():
    """Every board with every combination of jumpers: its name, the strap levels, the board and
    the jumper bits CPU 0 should read from them."""
    for name, board_straps, board in BOARDS:
        for fitted in range(1 << len(JUMPERS)):
            levels = {strap: 1 for strap in STRAPS} | board_straps
            jumpers, labels = 0, []
            for i, (label, strap, bit) in enumerate(JUMPERS):
                if fitted & (1 << i):
                    levels[strap] = 0
                    jumpers |= bit
                    labels.append(label)
            yield f"{name}{', ' if labels else ''}{', '.join(labels)}", levels, board, jumpers


def set_straps(probe: Machine, levels: dict[str, int]) -> None:
    for strap, (port, pin) in STRAPS.items():
        probe.uc.mem_write(ORDINARY_GPIO + REG_B0 + 32 * port + pin, bytes([levels[strap]]))


def usb_string(probe: Machine, index: int) -> str:
    at = probe.call("tud_descriptor_string_cb", index, 0x0409)
    length = probe.uc.mem_read(at, 1)[0]
    return bytes(probe.uc.mem_read(at + 2, length - 2)).decode("utf-16-le")


def expected_layout(board: int, jumpers: int) -> tuple[int, set[int], int]:
    """Interfaces, endpoints and functions of the one layout, ARCHITECTURE.md's "The configuration".
    A function the board lacks or a jumper turns off is left out: the SWD jumper takes both CMSIS-DAP
    interfaces, as stock's does, and leaves Verge Aux. The functions are bcdDevice's low byte: 1
    debug, 2 VCOM, 4 VCOM2, 8 Verge Aux."""
    interfaces, endpoints, functions = 0, set(), 0
    if not jumpers & 2:
        interfaces += 2
        endpoints |= {0x01, 0x81, 0x03, 0x83}
        functions |= 1
    if not jumpers & 1:
        interfaces += 2
        endpoints |= {0x02, 0x82, 0x86}
        functions |= 2
    if board == BOARD_PRO:
        interfaces += 2
        endpoints |= {0x04, 0x84, 0x87}
        functions |= 4
    if board in (0, BOARD_PRO):
        interfaces += 1
        endpoints |= {0x05, 0x85}
        functions |= 8
    return interfaces, endpoints, functions


# The vendor interfaces Windows binds WinUSB to: bcdDevice's function bit, the interface string, the GUID.
WINUSB_FUNCTIONS = ((1, "CMSIS-DAP v2", "{CDB3B5AD-293B-4663-AA36-1AAE46463776}"),
                    (8, "Verge Aux", "{A297EA18-39D8-41BE-B2E8-884CEC8FE819}"))


def ms_os_bindings(c: Checker, d: bytes) -> list[tuple[int, str]]:
    """The MS OS 2.0 set's function subsets as (first interface, DeviceInterfaceGUID), with every
    nested length checked against where its bytes end."""
    if not c.check(len(d) >= 18 and d[2] == 0 and struct.unpack_from("<H", d, 8)[0] == len(d),
                   f"MS OS 2.0 set header does not give its own {len(d)}-byte length"):
        return []
    c.check(d[12] == 1 and struct.unpack_from("<H", d, 16)[0] == len(d) - 10,
            "MS OS 2.0 configuration subset does not cover the rest of the set")
    found, i = [], 18
    while i + 8 <= len(d):
        length, kind, first, subset = d[i], d[i + 2], d[i + 4], struct.unpack_from("<H", d, i + 6)[0]
        if not c.check(length == 8 and kind == 2 and 8 <= subset <= len(d) - i,
                       f"MS OS 2.0 function subset at {i} is malformed"):
            return found
        guid, j = None, i + 8
        while j + 4 <= i + subset:
            (feature, ftype) = struct.unpack_from("<HH", d, j)
            if not c.check(feature >= 4, f"MS OS 2.0 feature at {j} claims {feature} bytes"):
                return found
            if ftype == 3:
                c.check(d[j + 4 : j + 12] == b"WINUSB\0\0", "MS OS 2.0 compatible id is not WINUSB")
            if ftype == 4:
                name_len = struct.unpack_from("<H", d, j + 6)[0]
                data_len = struct.unpack_from("<H", d, j + 8 + name_len)[0]
                c.check(feature == 10 + name_len + data_len, "MS OS 2.0 registry property length disagrees")
                name = d[j + 8 : j + 8 + name_len].decode("utf-16-le").rstrip("\0")
                if name == "DeviceInterfaceGUIDs":
                    guid = d[j + 10 + name_len : j + 10 + name_len + data_len].decode("utf-16-le").rstrip("\0")
            j += feature
        c.check(j == i + subset, f"MS OS 2.0 function subset at {i} says {subset} bytes, its features take {j - i}")
        found.append((first, guid))
        i += subset
    c.check(i == len(d), f"MS OS 2.0 set has {len(d) - i} bytes after its last function subset")
    return found


def check_straps(c: Checker, elf: str, core1: str, request_slots: int) -> None:
    """CPU 0 reads the board and the jumpers, and everything that follows from them: the USB
    configuration, and the product string USB and DAP_Info both give.

    Each board's straps with every combination of jumpers. The configuration has to be well formed,
    give every function its own endpoints in the one layout, and keep the notification endpoints at
    numbers the controller does not have, declared and never opened, polled every 2^15 microframes.
    """
    probe = Machine(elf, Target([]), restart_at=set(), model=Model())
    at_high_speed(probe)
    ms_os_size = next((size for name, (_, size) in symbols_with_size(elf).items() if name.split(".")[0] == "desc_ms_os_20"), 0)
    for name in ("board_read_straps", "tud_descriptor_configuration_cb", "tud_descriptor_string_cb"):
        if name not in probe.sym:
            c.problems.append(f"no {name} symbol, so the board's USB cannot be run")
            return
    shared0 = shared_offsets(request_slots, "board", "jumpers", small_enums=short_enums(elf))
    shared1 = shared_offsets(request_slots, "board", "jumpers", small_enums=short_enums(core1))
    at = probe.sym["dap_shared"]
    products = {}
    layouts = set()
    for state, levels, board, jumpers in board_states():
        set_straps(probe, levels)
        probe.call("board_read_straps")
        read = probe.uc.mem_read(at + shared0["board"], 1)[0], probe.uc.mem_read(at + shared0["jumpers"], 1)[0]
        if not c.check(read == (board, jumpers), f"{state}: CPU 0 read board {read[0]}, jumpers {read[1]:#x}"):
            continue

        interfaces, endpoints, functions = expected_layout(board, jumpers)
        device = bytes(probe.uc.mem_read(probe.call("tud_descriptor_device_cb"), 18))
        inner = Checker()
        winusb = [f for f in WINUSB_FUNCTIONS if functions & f[0]]
        check_device(inner, device, bos=bool(winusb))
        c.problems += [f"{state}: {p}" for p in inner.problems]
        (bcd_device,) = struct.unpack_from("<H", device, 12)
        c.check(bcd_device == 0x0100 | functions, f"{state}: bcdDevice {bcd_device:#06x}, wanted {0x0100 | functions:#06x}")
        probe.call("ms_os_20_init")
        bos = probe.call("tud_descriptor_bos_cb")
        c.check((bos != 0) == bool(winusb), f"{state}: the BOS is {'there' if bos else 'missing'}")
        # The whole buffer, so a set whose header claims more than it holds shows.
        ms_os = bytes(probe.uc.mem_read(probe.sym["desc_ms_os_20"], ms_os_size))
        ms_os = ms_os[: min(len(ms_os), struct.unpack_from("<H", ms_os, 8)[0])]
        if bos:
            inner = Checker()
            check_bos(inner, bytes(probe.uc.mem_read(bos, struct.unpack("<H", probe.uc.mem_read(bos + 2, 2))[0])), len(ms_os))
            c.problems += [f"{state}: {p}" for p in inner.problems]
        inner = Checker()
        bindings = ms_os_bindings(inner, ms_os)
        c.problems += [f"{state}: {p}" for p in inner.problems]

        config = probe.call("tud_descriptor_configuration_cb", 0)
        (total,) = struct.unpack("<H", probe.uc.mem_read(config + 2, 2))
        d = bytes(probe.uc.mem_read(config, total))
        inner = Checker()
        check_configuration(inner, d)
        c.problems += [f"{state}: {p}" for p in inner.problems]
        found, notifications = set(), {}
        i = 0
        while i + 1 < len(d) and d[i] >= 2:
            if d[i + 1] == 0x05:
                found.add(d[i + 2])
                if d[i + 3] & 3 == 3:
                    notifications[d[i + 2]] = d[i + 6]
            i += d[i]
        c.check(d[4] == interfaces, f"{state}: {d[4]} interfaces, the layout has {interfaces}")
        c.check(found == endpoints, f"{state}: endpoints {sorted(map(hex, found))}, the layout has {sorted(map(hex, endpoints))}")
        real = {e & 0x7F for e in found} - {e & 0x7F for e in notifications if e in (0x86, 0x87)}
        c.check(max(real, default=0) <= 5, f"{state}: endpoint {max(real, default=0)} carries data, and USB1 stops at EP5")
        # Each MS OS 2.0 binding names a vendor interface by number, and that number has to be the one
        # carrying the function's string, whatever the jumpers left before it.
        vendor, i = {}, 0
        while i + 1 < len(d) and d[i] >= 2:
            if d[i + 1] == 0x04 and d[i + 5] == 0xFF and d[i + 8]:
                vendor[d[i + 2]] = usb_string(probe, d[i + 8])
            i += d[i]
        c.check(len(bindings) == len(winusb), f"{state}: MS OS 2.0 binds {len(bindings)} interfaces, wanted {len(winusb)}")
        for (first, guid), (_, name, want) in zip(bindings, winusb):
            c.check(vendor.get(first) == name and guid == want,
                    f"{state}: MS OS 2.0 binds {guid} to interface {first} ({vendor.get(first)!r}), wanted {want} on {name!r}")
        if functions & 1:
            c.check(vendor.get(0) == "CMSIS-DAP v2", f"{state}: interface 0 is not CMSIS-DAP v2")
        for address, interval in notifications.items():
            if address in (0x86, 0x87):
                c.check(interval == 16, f"{state}: notification {address:#04x} is polled at interval {interval}")
        layouts.add((d[4], len(d), bcd_device))
        products.setdefault(board, usb_string(probe, 2))

    for name, _, board in BOARDS:
        cpu1 = Machine(core1, Target([0] * 64), restart_at=set(), model=Model())
        cpu1.uc.mem_write(cpu1.sym["dap_shared"] + shared1["board"], bytes([board]))
        cpu1.call("board_debug_pins_init")
        reply = cpu1.command(bytes([0x00, DAP_ID_PRODUCT]))
        info = bytes(reply[2 : 2 + reply[1]]).rstrip(b"\x00").decode("ascii", "replace")
        c.check(info == products.get(board), f"{name} board: DAP_Info names {info!r}, USB names {products.get(board)!r}")
        c.check("CMSIS-DAP" in info, f"{name} board: the product {info!r} lacks CMSIS-DAP, which v1 hosts match on")
    c.check("Pro" in products.get(BOARD_PRO, ""), f"the Pro's product {products.get(BOARD_PRO)!r} does not name it")
    c.note(f"board: {len(list(board_states()))} strap states read; configurations of "
           f"{', '.join(f'{n} interfaces in {b} bytes (bcdDevice {v:#06x})' for n, b, v in sorted(layouts))}")
    c.note(f"board: products {', '.join(repr(p) for _, p in sorted(products.items()))}, the same on USB and DAP_Info")
