/** The LED. It breathes while no host is connected to a target, is lit while one is, and flickers as
 *  commands arrive, as an MCU-Link's status LED does (src/led.h). */
#ifndef RP2350_LED_H
#define RP2350_LED_H

#include <stdint.h>

#include "probe.h"
#include "target.h"

/** The wire in use. This board's LED doesn't show it. */
#define LED_WIRE_NONE 0U
#define LED_WIRE_SWD 1U
#define LED_WIRE_JTAG 2U
#define LED_WIRE_CJTAG 3U
static inline void led_wire(uint8_t wire) { (void)wire; }

/** Core 1: a command has arrived. */
static inline void led_activity(void) { probe.led_activity = 1U; }

/** Core 1: the host's opinion of whether it is connected, from DAP_HostStatus. */
static inline void led_connected(uint32_t on) { probe.led_connected[target_selected] = on != 0U; }

/** Core 0: the pin and its PWM. */
void led_init(void);
/** Core 0's loop. `usb` is off while the host is asleep or gone, and the LED with it. */
void led_task(bool usb);

#endif
