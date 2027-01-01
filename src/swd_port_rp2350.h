/** The RP2350's port for the SWD generator (src/swd_port.h).
 *
 * The generated code goes through SIO's Non-secure view, which Secure code can reach at its own
 * address. There a store to GPIO_OUT changes only the pins ACCESSCTRL's GPIO_NSMASK0 names, and a
 * load of GPIO_IN has every other pin at zero. With the mask holding the target's SWCLK and SWDIO
 * alone that is the LPC55's masked port register: both pins in one store, and no other pin touched.
 * Whoever moves the probe to another target sets the mask, along with the pads.
 *
 * SWCLK's pad has its input off, so a load of GPIO_IN is SWDIO's bit alone, at SWDIO's position.
 */
#ifndef SWD_PORT_RP2350_H
#define SWD_PORT_RP2350_H

#include <stdint.h>

#include "gen.h"
#include "hot.h"
#include "swd_gen.h"
#include "thumb.h"

#define R_SWDIO 2U // also SWDIO high in a GPIO_OUT store
#define R_ONE 3U
#define R_SWCLK 5U
#define R_ZERO 6U
#define R_PORT 9U

/** SIO_NONSEC_BASE, and the offsets of the registers used. */
#define PORT_BASE 0xD0020000U
#define OFF_IN 0x04U
#define OFF_OUT 0x10U
#define OFF_OUT_SET 0x18U
#define OFF_OUT_CLR 0x20U
#define OFF_OE_SET 0x38U
#define OFF_OE_CLR 0x40U

/** The pins the build under way is for. */
static uint32_t swclk_pin;
static uint32_t swdio_pin;
#define SWDIO_PIN swdio_pin

static inline void port_use(const struct swd_gen_config* config) {
    swclk_pin = config->swclk;
    swdio_pin = config->swdio;
}

GEN_PATH static void port_setup(struct gen_emitter* e) {
    gen_load_const(e, R_PORT, PORT_BASE);
    gen_load_const(e, R_SWCLK, 1U << swclk_pin);
    gen_emit(e, t_mov_imm(R_ZERO, 0U));
    gen_load_const(e, R_SWDIO, 1U << swdio_pin);
    gen_emit(e, t_mov_imm(R_ONE, 1U));
}

static inline uint32_t port_fall_with(uint32_t bit) { return t_str(bit, R_PORT, OFF_OUT); }
static inline uint32_t port_fall(void) { return t_str(R_SWCLK, R_PORT, OFF_OUT_CLR); }
static inline uint32_t port_rise(void) { return t_str(R_SWCLK, R_PORT, OFF_OUT_SET); }
static inline uint32_t port_high(void) { return t_str(R_SWDIO, R_PORT, OFF_OUT_SET); }
static inline uint32_t port_low(void) { return t_str(R_SWDIO, R_PORT, OFF_OUT_CLR); }

static inline uint32_t port_sample(uint32_t reg) { return t_ldr(reg, R_PORT, OFF_IN); }
static inline uint32_t port_first(uint32_t rd, uint32_t reg) { return t_lsr(rd, reg, swdio_pin); }
static inline uint32_t port_place(uint32_t rd, uint32_t reg, uint32_t to) {
    // A shift of zero has to be LSL: LSR with a zero amount encodes LSR #32.
    return to >= swdio_pin ? t_orr(rd, rd, reg, T_LSL, to - swdio_pin) : t_orr(rd, rd, reg, T_LSR, swdio_pin - to);
}

/** SWDIO has no buffer here: its output enable is its direction. */
#define PORT_DIRECTION_STORES 1U
static inline uint32_t port_release(uint32_t i) { return (void)i, t_str(R_SWDIO, R_PORT, OFF_OE_CLR); }
static inline uint32_t port_take(uint32_t i) { return (void)i, t_str(R_SWDIO, R_PORT, OFF_OE_SET); }

static inline uint32_t port_mask(void) { return t_msr_primask(R_ONE); }

static inline void port_claim(void) {}

#endif
