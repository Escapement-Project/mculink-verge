/** Verge's own probe design: an RP2354A with two targets, each on wires of its own.
 *
 *                 Target 1                       Target 2
 *     SWCLK       GPIO2                          GPIO10
 *     SWDIO       GPIO3                          GPIO11
 *     reset       GPIO1, low or let go           GPIO9, which also has to be high for a session
 *     power       GPIO6, high while it has any   GPIO14
 *     console     GPIO4 to it, GPIO5 from it     GPIO12, GPIO13
 *
 * GPIO25 is the LED, lit high. On a board with both targets, GPIO18 high presses the button of its power
 * controller. After 10 s that cuts every supply for about 100 ms, and anything shorter is a press like a
 * finger's, which target 1's program sees.
 *
 * Nothing but a series resistor sits in any wire, so no pin has a buffer
 * to turn. A target without power is fed by any wire the probe drives, so the probe lets go of all of
 * a target's wires while its power pin is low (src/rp2350/target.c).
 *
 * Target 2's reset, when high, also connects a second supply to it, which is too weak to run it. So the
 * probe raises it only while GPIO14 is high, and strongly, since the board's own controller may hold it
 * low. A high power pin is not proof of a supply: a session's own SWCLK and SWDIO, high between commands,
 * may hold target 1's up after the supply has gone. A board can leave target 2 out, with GPIO14 low and GPIO9 open. The same image runs on both.
 */
#ifndef BOARD_H
#define BOARD_H

#include <stdbool.h>
#include <stdint.h>

#define TARGETS 2U

struct target_wires {
    uint8_t swclk;
    uint8_t swdio;
    uint8_t reset;
    uint8_t power;
    uint8_t console_tx; // to the target
    uint8_t console_rx;
    uint8_t uart;
    bool reset_high; // driven high for a session, rather than low or let go
    uint16_t power_wait_ms; // how long a session waits for the target's power
};

static constexpr struct target_wires target_wires[TARGETS] = {
    {.swclk = 2, .swdio = 3, .reset = 1, .power = 6, .console_tx = 4, .console_rx = 5, .uart = 1, .reset_high = false, .power_wait_ms = 50},
    {.swclk = 10, .swdio = 11, .reset = 9, .power = 14, .console_tx = 12, .console_rx = 13, .uart = 0, .reset_high = true, .power_wait_ms = 500},
};

#define POWER_BUTTON_PIN 18U
#define LED_PIN 25U

#endif
