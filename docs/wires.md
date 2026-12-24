# Speeds and limits

How fast each connection runs, and what holds it back. If you only want to debug a chip, you can
skip this page: your debugger picks a clock and Verge does the rest.

## Limits

The fastest each connection runs, on Verge and on NXP's firmware V3.174:

| Connection | Verge | What can slow it | NXP's firmware |
| --- | --- | --- | --- |
| SWD writes | 50 MHz | measuring current on the Pro: a few clocks at 37.5 MHz | 10.7 MHz |
| SWD reads | 37.5 MHz | measuring current on the Pro: 30 MHz | 10.0 MHz |
| JTAG | 30 MHz | a chip that answers slowly, and measuring current on the Pro | 5.4 MHz when asked for 10 MHz; fails from 12.5 MHz |
| cJTAG | 50 MHz for each packet on the wire, which makes 7.9 MHz of JTAG clock in OScan1 and OScan2, and 9.4 MHz in OScan5 and OScan6 | a chip that answers slowly | none |
| Serial port | 30 Mbaud | nothing | 4 Mbaud |
| SWO | 30 Mbaud, in UART mode only | nothing | not measured |
| USB | high speed, 512-byte packets, 3 commands queued | a full-speed port, which has 64-byte packets | 512-byte packets, 8 commands reported |

The figures come from runs between 2026-11-04 and 2026-11-14, and Verge's hold for the current
firmware. The cJTAG row was measured on a CC1312R1. The [measurement
log](../MEASUREMENTS.md#where-the-limits-figures-come-from) says how each was taken, and the
[measurements page](https://escapement-project.github.io/verge/measurements/) compares how fast
programs load and memory reads, with NXP's firmware and a SEGGER J-Link Ultra beside Verge.

NXP's SWD clocks stop rising at a request of 25 MHz, and there its reads weren't always right:
probe-rs read 64 KiB of flash correctly 8 times in 10 at 25 MHz, and 9 in 10 at 50 MHz. At 10 and 20
MHz every read was right. Queued commands failed at 50 MHz.

## The clock you get

Every clock is a whole number of the probe's 150 MHz core cycles, so the probe rounds what you ask
for down to the next step it can make. 30 MHz is 5 cycles, and 18.75 MHz is 8. Ask for more than the
fastest and you get the fastest. Below 9 Hz the probe answers with an error and keeps the clock it
had.

## When the probe measures the target

A chip takes a moment to answer, and at a fast clock the probe has to know how long. So it measures
that delay on the wire before it trusts a reading: when a debugger connects at a fast clock, when a
connection's first read fails, and when the clock changes. On a Pro that can measure current, it
also does so at any clock where a capture starting or stopping would change which delays it can
handle. A measurement that contradicts itself runs again.

Verge's own tools can ask for a measurement, or set the delay by hand, which the probe then never
measures ([Host interface](host-interface.md#commands-verges-own-tools-use), `0x89` and `0x8A`).

## SWD

A write clock takes 3 core cycles and a read clock 4. Ask for 50 MHz, and requests and written data
run at 50 MHz while data read back runs at 37.5 MHz. How slowly the chip answers changes neither.

While the Pro measures current, a read clock takes at least 5 cycles (30 MHz), or 6 for some chips,
and a few write clocks take 4 instead of 3. The measuring shares the probe's memory bus, and can
hold up an access by two cycles.

When a chip answers with an error, the probe still clocks the transfer's data phase, as Arm's own
firmware does: always after a protocol error, and after WAIT or FAULT if the debugger turned that on
(`DAP_SWD_Configure`). Those clocks run at 25 MHz at most. While the probe [measures a chip's
delay](#when-the-probe-measures-the-target) it can miss an answer, so a recording of a connection at
50 MHz can show a few reads at 25 MHz too.

## JTAG

The chip's delay before it drives TDO sets the clock:

| Delay, in core cycles | The clock |
| --- | --- |
| up to 8 (53 ns) | 30 MHz |
| 9 or 10 | 25 MHz |
| 11 | 21.4 MHz |
| 12 | 18.75 MHz |
| 13 | 16.7 MHz |
| 14 | 13.6 MHz |
| 15 or 16 | 12.5 MHz |

Past 16, each cycle of delay makes the clock one core cycle longer. A CC1312R1 measures 7 after a
pin reset, and 10 right after a system reset.

Measuring current on the Pro can make these clocks up to two cycles longer. At a delay of 7,
`DAP_Transfer` and `DAP_TransferBlock` keep 30 MHz with a few clocks at 25 MHz, and
`DAP_JTAG_Sequence` runs at 25 MHz. At 6 both run at 25 MHz, at 8 at 21.4 MHz, and at 9 or 10 at
18.75 MHz.

## cJTAG

[Debug over cJTAG](https://github.com/Escapement-Project/verge/blob/HEAD/docs/debug-over-cjtag.md)
shows how to use it.

cJTAG sends JTAG in packets over two wires, at up to 50 MHz. In OScan1, the plainest format, three
packets make one JTAG clock. The probe samples one cycle past the delay it measures, and each cycle
of delay makes that clock one core cycle longer. A CC1312R1 measures 7 in every format, so its
OScan1 clock takes 19 core cycles, or 7.9 MHz.

The other formats use fewer packets for some clocks:

| Format | What it sends | Reading a CC1312R1, against OScan1 |
| --- | --- | --- |
| OScan2 | a clock outside Shift-DR and Shift-IR as one packet | 6% faster at 12.5 MHz, 4% at 25 MHz, level at 50 MHz |
| OScan5 | a clock in Shift-DR and Shift-IR as two packets, the last one leaving with an escape. That takes 16 core cycles, or 9.4 MHz | 27% faster at 12.5 MHz, 18% at 25 MHz, 5% at 50 MHz, where USB starts to set the pace |
| OScan6 | both of these | 10% faster than OScan5 at 12.5 MHz, level with it from 25 MHz |

These figures come from `tools/dap.py`, which drives the probe directly. verge connects in OScan1
unless you ask for another with `verge read --cjtag-format`.

Ask only for a format your chip has. Neither verge nor probe-rs checks, and we haven't tried a chip
without the one asked for. The chip's manual or its CNFG0 register says which it has, and [cJTAG
targets](cjtag-targets.md#other-formats) shows how to read that on TI's parts. [cJTAG](../CJTAG.md)
has the wire in detail.

## The serial ports

The ports take rates up to 30 Mbaud, and the Pro's two run at 30 Mbaud at once. NXP's firmware
V3.174 runs both of the Pro's ports at once without loss up to 4 Mbaud.

Up to 19.2 Mbaud, a port runs from a 96 MHz clock if that comes within 3% of the rate. For any other
rate, such as 10 Mbaud, it runs from the 150 MHz one.

A port takes 7 or 8 data bits, 1 or 2 stop bits, and no, odd or even parity. The probe refuses
anything else, and any rate neither clock can make, and keeps the settings it had. Linux doesn't
pass the refusal on, so there the program believes it worked.

The Pro's second port is on J26, at 3.3 V only.

## SWO

The probe reads SWO in UART mode, also called NRZ, at up to 30 Mbaud or 3 MB/s. Ask for more and you
get 30 Mbaud. It can't read Manchester.

It keeps up to 7 KiB until the debugger asks for it with `DAP_SWO_Data`. There is no streaming
endpoint.

The small probe has captured 30 Mbaud without a break. The Pro's fastest run was 24 Mbaud, with both
its serial ports at 19.2 Mbaud. On the Pro, SWO and the I2C bridge use the same hardware, so only
one of them works at a time.

### Past NXP's limits

Some of these rates are past what NXP specifies for the probe's chip. All but the last ran clean in
our tests, but the choice is yours: the probe only uses a rate when you ask for it.

| Feature | NXP's limit | What ran clean past it |
| --- | --- | --- |
| Serial port | 10 Mbit/s for the UART (LPC55S6x data sheet, 7.26.3.4) | 12, 16, 19.2, 21.4, 25 and 30 Mbaud |
| Serial port, at a rate the 96 MHz clock can't make within 3% | 100 MHz for the UART's clock divider (UM11126, 4.5.49) | 10, 21.4, 25 and 30 Mbaud, with the divider at 150 MHz |
| SWO | 10 Mbit/s for the same UART | 12, 16, 24 and 30 Mbaud |
| SWO, above 20.1 Mbaud | 100 MHz for its clock divider | 21.4, 24, 25 and 30 Mbaud, with the divider at 107 to 150 MHz |
| I2C bridge | Fast-mode Plus only on PIO0_13 and PIO0_14, which the Pro doesn't use for it (UM11126, 32.2 and 15.2) | not tried: the bridge takes up to 1 MHz |
