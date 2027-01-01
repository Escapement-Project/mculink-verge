/** The targets: their wires, whether they have power, and which one the command code is on.
 *
 * Core 1 drives SWCLK, SWDIO and reset, and only for a target with a session. Core 0 watches the power
 * pins and the USB connection, and lets go of a target's wires, its console's included, the moment
 * either goes. It does that in the pads, which hold whatever the pins' output registers say: the
 * generated code turns SWDIO around by itself in the middle of a transfer.
 */
#ifndef TARGET_H
#define TARGET_H

#include <stdbool.h>
#include <stdint.h>

#include "board.h"
#include "power_cycle.h"

/** Core 0, before USB and core 1 start: the pins, and which targets the board has. */
void target_pins_init(void);
/** How many targets the board has: target 1, or both. */
uint32_t target_count(void);

/** Whether target `t` has power now. */
bool target_powered(uint32_t t);

/** Core 0: lets go of all of target `t`'s wires and ends its session. Core 1 can't drive them again until
 *  target_watch has found the target usable. Safe from an interrupt or a fault. */
void target_let_go(uint32_t t);
/** Core 0's loop: lets go of a target that has lost its power, and of both once `usb` is no longer
 *  configured and awake, and gives a target that has both its console back. */
void target_watch(bool usb);

/** Core 1, before the first command: the sets of state, as the command code starts with. Each target has
 *  one, and the probe's own session on target 1 another. */
void target_state_init(void);
/** Core 1: the command code works on target `t` from here on. Ends the session first if core 0 has let
 *  go of its wires since. */
void target_select(uint32_t t);
extern uint32_t target_selected;
/** Core 1: the same for target 1, but with the probe's own set of state, so that neither its settings nor
 *  a computer's reach the other. */
void target_select_own(void);

/** Core 1, for the target selected, called through src/rp2350/DAP_config.h and src/dap_dispatch.c. */

/** Whether a session can start. Waits a moment for the target's power: target 1's program turns on target
 *  2's supply, and takes its time. */
bool target_ready(void);
/** Drives SWCLK and SWDIO high, and target 2's reset. */
void target_attach(void);
/** Lets go of SWCLK, SWDIO and reset. */
void target_detach(void);
/** DAP_SWJ_Pins' nRESET: 0 holds the target in reset, 1 lets it run. */
void target_reset(uint32_t run);

/** For power_cycle.c, with target 1 selected and probe.power_cycle at POWER_CYCLE_CUTTING. Holds target 1
 *  in reset and presses the power button until the power has gone and come back. Leaves target 1 in
 *  reset, for target_detach to let go of. */
enum power_cycle target_cut_power(void);

/** The selected target's SWCLK, SWDIO and reset, as GPIO masks. */
struct target_masks {
    uint32_t swclk;
    uint32_t swdio;
    uint32_t reset;
};
extern struct target_masks target_masks;

#endif
