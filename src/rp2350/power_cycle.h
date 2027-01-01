/** Core 1: cuts the targets' power for a moment, through the button of the board's power controller.
 *
 * Target 1's program can switch its own supply off, or break the chip's start, before a debugger gets
 * to it. This starts it again, and can erase it first. A computer asks for it over USB, core 0 notes
 * that, and core 1, which has the wires, does it between two commands. It takes more than 10 s, and
 * commands for both targets wait meanwhile.
 */
#ifndef POWER_CYCLE_H
#define POWER_CYCLE_H

#include <stdbool.h>

/** A vendor request to the device. OUT asks for it: wValue 0 starts target 1's program again, 1 erases
 *  the target first. Refused on a board with one target, which has no such button, and while one runs.
 *  IN reads one byte, an enum power_cycle. */
#define POWER_CYCLE_REQUEST 0x06U

/** probe.power_cycle. Core 0 writes it only while none runs, and core 1 only while one does. */
enum power_cycle {
    POWER_CYCLE_NONE,
    POWER_CYCLE_ASKED,
    POWER_CYCLE_ASKED_TO_ERASE,
    POWER_CYCLE_CUTTING, // core 0 keeps both targets let go
    POWER_CYCLE_ERASING,
    POWER_CYCLE_DONE,
    POWER_CYCLE_NOT_CUT,  // the power never went
    POWER_CYCLE_NOT_BACK, // it went, and stayed away
    POWER_CYCLE_NOT_ERASED,
    POWER_CYCLE_STOPPED, // core 1 has, and only a restart of the probe helps
};

static inline bool power_cycle_runs(enum power_cycle state) {
    return (state > POWER_CYCLE_NONE) && (state < POWER_CYCLE_DONE);
}

/** Runs what has been asked for. False if nothing has. */
bool power_cycle_task(void);

#endif
