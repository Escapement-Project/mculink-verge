/** What the SWD generator needs to know about a chip's GPIO: the instructions that move and read the
 * pins, as words, and the registers they use. src/swd_gen.c decides which cycle each goes on.
 *
 * Each costs one cycle, and a store reaches the pin a fixed time after it. Two chips so far:
 * src/swd_port_lpc55.h and src/swd_port_rp2350.h. Both define:
 *
 * - R_SWCLK and R_SWDIO, registers holding each pin's mask, and R_ZERO, holding 0. port_setup loads
 *   them and whatever else the port's instructions use, in each generated function's entry.
 * - SWDIO_PIN, SWDIO's position in a word written to the port. port_use says which pins a build is
 *   for, on a chip that has more than one pair.
 * - port_fall_with(bit): SWCLK falls and SWDIO takes its level from `bit`, a register holding
 *   SWDIO's mask or zero, in one store.
 * - port_fall, port_rise: SWCLK alone.
 * - port_high, port_low: SWDIO alone.
 * - port_sample(reg): reads SWDIO. port_first(rd, reg) moves the bit read into bit 0 of `rd` and
 *   clears the rest, and port_place(rd, reg, to) adds it at bit `to`, which has to be clear.
 * - port_release(i) and port_take(i), for i below PORT_DIRECTION_STORES: let go of SWDIO, and drive
 *   it again.
 * - port_mask: sets PRIMASK.
 * - port_claim: what the chip has to be told once the code is written, before it runs.
 */
#ifndef SWD_PORT_H
#define SWD_PORT_H

#ifdef PROBE_RP2350
#include "swd_port_rp2350.h"
#else
#include "swd_port_lpc55.h"
#endif

#endif
