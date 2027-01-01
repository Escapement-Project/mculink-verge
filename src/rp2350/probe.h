/** What the two cores share. Core 0 has USB, the consoles and the power pins. Core 1 runs the commands.
 *
 * Both run one image from SRAM, which both see as Normal memory, so a barrier orders what one writes
 * for the other. Each wakes the other through a doorbell, polled as a level: the waiter clears it before
 * it looks for work, so a ring that comes after the look still ends the wait.
 */
#ifndef PROBE_H
#define PROBE_H

#include <stdalign.h>
#include <stdbool.h>
#include <stdint.h>

#include "board.h"
#include "dap_handover.h"

/** DAP_PACKET_SIZE, which src/rp2350/DAP_config.h takes from here. */
#define PROBE_PACKET_SIZE 64U

/** One more request buffer than slots: core 1 frees a command's slot as it takes the command, so that a
 *  DAP_TransferAbort can arrive while the host has every slot in use. Core 0 receives into the buffers
 *  in turn, so the one a running command is in comes round again only after it has ended. */
#define REQUEST_BUFFERS (REQUEST_SLOTS + 1U)

struct probe {
    /** One pair of rings for each target's interface. */
    dap_transport_t dap[TARGETS];
    volatile uint32_t next_request_seq;
    /** Where this USB configuration's numbering starts. Commands before it, and their replies, are a
     *  gone host's, and both cores drop them. */
    volatile uint32_t first_live_seq;
    /** DAP_TransferAbort, for each target: core 0 sets it, and a transfer clears it as it starts. */
    volatile uint8_t abort[TARGETS];
    /** The target has power, and there is a computer. Only core 0 writes it, and core 1 drives none of
     *  the target's wires without it. */
    volatile bool usable[TARGETS];
    /** Core 0 has let go of the target's wires since core 1 last looked, so its session is over. */
    volatile bool let_go[TARGETS];

    /** An enum power_cycle (src/rp2350/power_cycle.h). */
    volatile uint8_t power_cycle;

    /** For core 0's LED: a command has come, and for each target, its host says it is connected. */
    volatile uint8_t led_activity;
    volatile bool led_connected[TARGETS];

    volatile dap_core1_status_t core1;

    alignas(4) uint8_t request[TARGETS][REQUEST_BUFFERS][PROBE_PACKET_SIZE];
    alignas(4) uint8_t response[TARGETS][REQUEST_SLOTS][PROBE_PACKET_SIZE];
};

extern struct probe probe;

/** The doorbell each core hears the other's work by. */
#define DOORBELL_WORK 0U

/** Core 0: starts core 1 on its commands. */
void core1_start(void);
/** Core 0: stops core 1 where it is, which leaves the place in probe.core1. Only a reset starts it
 *  again. */
void core1_sample(void);

/** Core 0: asks core 1 for a power cycle. False if the board can't, or while one runs. */
bool power_cycle_ask(bool erase);

/** Core 0: restarts the probe from its loop, after leaving the bus. Modes as in src/reboot.h. */
void restart_request(uint8_t mode);

#endif
