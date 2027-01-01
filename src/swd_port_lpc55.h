/** The LPC55S69's port for the SWD generator (src/swd_port.h).
 *
 * The masked port register MPIN0 takes both pins in one store, and its offsets reach SET0, CLR0,
 * DIRSET0 and DIRCLR0. SWDIO has a buffer, whose direction pin is TXEN. A byte pin register reads
 * and writes SWDIO alone, as 0 or 1.
 */
#ifndef SWD_PORT_LPC55_H
#define SWD_PORT_LPC55_H

#include <stddef.h>
#include <stdint.h>

#include "DAP_config.h"
#include "gen.h"
#include "hot.h"
#include "swd_gen.h"
#include "thumb.h"

#define R_SWDIO 2U // also SWDIO high in a masked-port store
#define R_TXEN 3U  // the SWDIO buffer's direction pin
#define R_SWCLK 5U // also the 1 a byte-register store takes
#define R_ZERO 6U
#define R_GPIO 8U // the byte pin registers
#define R_PORT 9U

#define SWCLK (1U << DBGIF_TCK_SWCLK_PIN)
#define SWDIO_PIN DBGIF_TMS_SWDIO_PIN
#define SWDIO (1U << SWDIO_PIN)
#define TXEN (1U << DBGIF_TMS_SWDIO_TXEN_PIN)

static_assert((DBGIF_TCK_SWCLK_PORT == 0U) && (DBGIF_TMS_SWDIO_PORT == 0U) && (DBGIF_TMS_SWDIO_TXEN_PORT == 0U),
               "the generated code reaches port 0 only");
static_assert(SWCLK == 1U, "R_SWCLK is the clock mask and also the 1 a byte-register store takes");
static_assert(SWDIO < 256U, "R_SWDIO is loaded as an 8-bit immediate");

#define PORT_BASE ((uint32_t)&DBGIF_GPIO->MPIN[0])
#define PORT_OFFSET(field) ((uint32_t)(offsetof(GPIO_Type, field) - offsetof(GPIO_Type, MPIN)))
#define OFF_MPIN 0U
#define OFF_SET PORT_OFFSET(SET)
#define OFF_CLR PORT_OFFSET(CLR)
#define OFF_DIRSET PORT_OFFSET(DIRSET)
#define OFF_DIRCLR PORT_OFFSET(DIRCLR)
#define OFF_B_SWDIO ((uint32_t)offsetof(GPIO_Type, B[0][SWDIO_PIN]))

static inline void port_use(const struct swd_gen_config* config) { (void)config; }

GEN_PATH static void port_setup(struct gen_emitter* e) {
    gen_load_const(e, R_GPIO, (uint32_t)DBGIF_GPIO);
    gen_load_const(e, R_PORT, PORT_BASE);
    gen_emit(e, t_mov_imm(R_SWCLK, SWCLK));
    gen_emit(e, t_mov_imm(R_ZERO, 0U));
    gen_emit(e, t_mov_imm(R_SWDIO, SWDIO));
    gen_load_const(e, R_TXEN, TXEN);
}

static inline uint32_t port_fall_with(uint32_t bit) { return t_str(bit, R_PORT, OFF_MPIN); }
static inline uint32_t port_fall(void) { return t_str(R_SWCLK, R_PORT, OFF_CLR); }
static inline uint32_t port_rise(void) { return t_str(R_SWCLK, R_PORT, OFF_SET); }
static inline uint32_t port_high(void) { return t_strb(R_SWCLK, R_GPIO, OFF_B_SWDIO); }
static inline uint32_t port_low(void) { return t_strb(R_ZERO, R_GPIO, OFF_B_SWDIO); }

static inline uint32_t port_sample(uint32_t reg) { return t_ldrb(reg, R_GPIO, OFF_B_SWDIO); }
static inline uint32_t port_first(uint32_t rd, uint32_t reg) { return t_mov(rd, reg); }
static inline uint32_t port_place(uint32_t rd, uint32_t reg, uint32_t to) { return t_orr(rd, rd, reg, T_LSL, to); }

/** The buffer turns before the pin lets go, and after it drives, so the two never fight. */
#define PORT_DIRECTION_STORES 2U
static inline uint32_t port_release(uint32_t i) {
    return i == 0U ? t_str(R_TXEN, R_PORT, OFF_CLR) : t_str(R_SWDIO, R_PORT, OFF_DIRCLR);
}
static inline uint32_t port_take(uint32_t i) {
    return i == 0U ? t_str(R_SWDIO, R_PORT, OFF_DIRSET) : t_str(R_TXEN, R_PORT, OFF_SET);
}

static inline uint32_t port_mask(void) { return t_msr_primask(R_SWCLK); }

/** Only SWCLK and SWDIO answer a masked-port store. Nothing else in the image uses MPIN. */
static inline void port_claim(void) { DBGIF_GPIO->MASK[0] = ~(SWCLK | SWDIO); }

#endif
