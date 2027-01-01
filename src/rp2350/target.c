#include "target.h"

#include <string.h>

#include "hardware/gpio.h"
#include "hardware/structs/accessctrl.h"
#include "hardware/sync.h"
#include "hardware/timer.h"

#include "DAP_config.h"

#include "DAP.h"
#include "board_straps.h"
#include "gen.h"
#include "led.h"
#include "per_target.h"
#include "probe.h"
#include "swd_gen.h"

uint8_t board_kind = BOARD_KIND_RP2350;

/* -- pads --------------------------------------------------------------------------------------- */

#define DRIVE_MA(field) ((uint32_t)PADS_BANK0_GPIO0_DRIVE_VALUE_##field << PADS_BANK0_GPIO0_DRIVE_LSB)

/** Nothing driven, read or pulled. */
#define PAD_LET_GO PADS_BANK0_GPIO0_OD_BITS
/** SWCLK's input stays off: the generated code reads GPIO_IN and takes what it finds for SWDIO
 *  (src/swd_port_rp2350.h). */
#define PAD_SWCLK DRIVE_MA(4MA)
/** Pulled up, so a target that doesn't answer reads as one that isn't there. */
#define PAD_SWDIO (DRIVE_MA(4MA) | PADS_BANK0_GPIO0_IE_BITS | PADS_BANK0_GPIO0_SCHMITT_BITS | PADS_BANK0_GPIO0_PUE_BITS)
#define PAD_RESET (DRIVE_MA(4MA) | PADS_BANK0_GPIO0_IE_BITS | PADS_BANK0_GPIO0_SCHMITT_BITS)
/** Against a controller that holds the wire low through its own resistor. */
#define PAD_RESET_HIGH (DRIVE_MA(12MA) | PADS_BANK0_GPIO0_IE_BITS | PADS_BANK0_GPIO0_SCHMITT_BITS)
/** No pull-down: the power pins read through 100 kOhm, and one could make a powered target read as
 *  off. */
#define PAD_POWER (PADS_BANK0_GPIO0_IE_BITS | PADS_BANK0_GPIO0_SCHMITT_BITS | PADS_BANK0_GPIO0_OD_BITS)
#define PAD_CONSOLE_TX DRIVE_MA(4MA)
#define PAD_CONSOLE_RX (PADS_BANK0_GPIO0_IE_BITS | PADS_BANK0_GPIO0_SCHMITT_BITS | PADS_BANK0_GPIO0_OD_BITS | PADS_BANK0_GPIO0_PUE_BITS)

/** From target 2's reset going high to its debug port answering. */
#define START_WAIT_US 5000U

static uint32_t fitted = 1U;

uint32_t target_count(void) { return fitted; }

/** Writes the whole pad, its isolation included, which a reset leaves on. The bank's VOLTAGE_SELECT stays
 *  as a reset leaves it, for 2.5 V and up: its other setting can damage a chip run at those. */
static void pad(uint32_t pin, uint32_t value) { pads_bank0_hw->io[pin] = value; }

static void function(uint32_t pin, gpio_function_t which) { io_bank0_hw->io[pin].ctrl = which << IO_BANK0_GPIO0_CTRL_FUNCSEL_LSB; }

bool target_powered(uint32_t t) { return (sio_hw->gpio_in & (1UL << target_wires[t].power)) != 0U; }

static void power_fell(void) {
    for (uint32_t t = 0U; t < fitted; t++) {
        uint32_t const pin = target_wires[t].power;
        if ((gpio_get_irq_event_mask(pin) & GPIO_IRQ_EDGE_FALL) != 0U) {
            gpio_acknowledge_irq(pin, GPIO_IRQ_EDGE_FALL);
            target_let_go(t);
        }
    }
}

/** Whether the board has target 2. Its power pin is high on one that has, if its supply is on.
 *  Otherwise its reset tells: pulled down there, and open on a board without it. The RP2350's own
 *  pull-up is too weak to raise it against that resistor. */
static bool has_target_2(void) {
    struct target_wires const* const w = &target_wires[1];
    if (target_powered(1U)) {
        return true;
    }
    pad(w->reset, PAD_POWER | PADS_BANK0_GPIO0_PUE_BITS);
    busy_wait_us_32(1000U);
    bool const open = (sio_hw->gpio_in & (1UL << w->reset)) != 0U;
    // The supply may have come on meanwhile, and raised the reset with it.
    bool const found = !open || target_powered(1U);
    pad(w->reset, PAD_LET_GO);
    return found;
}

void target_pins_init(void) {
    for (uint32_t t = 0U; t < TARGETS; t++) {
        struct target_wires const* const w = &target_wires[t];
        sio_hw->gpio_oe_clr = (1UL << w->swclk) | (1UL << w->swdio) | (1UL << w->reset) | (1UL << w->power);
        function(w->swclk, GPIO_FUNC_SIO);
        function(w->swdio, GPIO_FUNC_SIO);
        function(w->reset, GPIO_FUNC_SIO);
        function(w->power, GPIO_FUNC_SIO);
        function(w->console_tx, GPIO_FUNC_UART);
        function(w->console_rx, GPIO_FUNC_UART);
        pad(w->power, PAD_POWER);
        target_let_go(t); // after the functions, which would undo its hold on the console's input
    }
    busy_wait_us_32(100U); // for the power pins to settle through their resistors
    if (has_target_2()) {
        fitted = TARGETS;
    }
    for (uint32_t t = 0U; t < fitted; t++) {
        gpio_set_irq_enabled(target_wires[t].power, GPIO_IRQ_EDGE_FALL, true);
    }
    irq_set_exclusive_handler(IO_IRQ_BANK0, power_fell);
    irq_set_priority(IO_IRQ_BANK0, PICO_HIGHEST_IRQ_PRIORITY); // ahead of USB's, which copies packets
    irq_set_enabled(IO_IRQ_BANK0, true);
}

/** Core 1 turns pads on and then looks at `usable` again (still_usable), so whichever of the two comes
 *  second finds the other's write, and the pads end up off. */
void target_let_go(uint32_t t) {
    struct target_wires const* const w = &target_wires[t];
    probe.usable[t] = false;
    __dmb();
    pad(w->swclk, PAD_LET_GO);
    pad(w->swdio, PAD_LET_GO);
    pad(w->reset, PAD_LET_GO);
    pad(w->console_tx, PAD_LET_GO);
    // The receiver would take the dead wire for a break that never ends.
    gpio_set_inover(w->console_rx, GPIO_OVERRIDE_HIGH);
    pad(w->console_rx, PAD_LET_GO);
    __dmb();
    probe.let_go[t] = true;
}

void target_watch(bool usb) {
    for (uint32_t t = 0U; t < fitted; t++) {
        bool const usable = usb && target_powered(t);
        if (usable == probe.usable[t]) {
            continue;
        }
        if (!usable) {
            target_let_go(t);
            continue;
        }
        struct target_wires const* const w = &target_wires[t];
        probe.usable[t] = true;
        __dmb();
        pad(w->console_rx, PAD_CONSOLE_RX);
        gpio_set_inover(w->console_rx, GPIO_OVERRIDE_NORMAL);
        pad(w->console_tx, PAD_CONSOLE_TX);
        // Power that fell on the way has had its interrupt, before `usable` was set or after. If it is
        // back already, the next turn starts over.
        if (!probe.usable[t] || !target_powered(t)) {
            target_let_go(t);
        }
    }
}

/* -- the target the command code is on ------------------------------------------------------------ */

struct target_masks target_masks;

uint32_t target_selected;

static const struct per_target dap_per_target[] = {PER_TARGET(DAP_Data), PER_TARGET(gen_owner), PER_TARGET_END};
static const struct per_target* const tables[] = {dap_per_target, swd_gen_per_target, swd_sweep_per_target};

/** The sets of state, but for the one in use. */
#define OWN_STATE TARGETS
static uint8_t state[TARGETS + 1U][1024];
static uint32_t state_in_use;

/** Copies what the tables name to `to`, or from it. */
static void copy_state(uint8_t* saved, bool save) {
    uint8_t const* const end = saved + sizeof state[0];
    for (uint32_t i = 0U; i < count_of(tables); i++) {
        for (struct per_target const* entry = tables[i]; entry->at != NULL; entry++) {
            hard_assert(entry->size <= (size_t)(end - saved));
            memcpy(save ? saved : entry->at, save ? entry->at : saved, entry->size);
            saved += entry->size;
        }
    }
}

/** What the selection changes outside that state: the pins, for ARM's code and the generated code. */
static void take_wires(uint32_t t) {
    struct target_wires const* const w = &target_wires[t];
    target_masks = (struct target_masks){1UL << w->swclk, 1UL << w->swdio, 1UL << w->reset};
    dap_transfer_abort_now = &probe.abort[t];
    accessctrl_hw->gpio_nsmask[0] = target_masks.swclk | target_masks.swdio;
    __dsb();
    target_selected = t;
}

void target_state_init(void) {
    take_wires(0U);
    DAP_Setup();
    for (uint32_t i = 0U; i < count_of(state); i++) {
        struct target_wires const* const w = &target_wires[i == OWN_STATE ? 0U : i];
        swd_gen_swclk = w->swclk;
        swd_gen_swdio = w->swdio;
        swd_gen_base = SWD_GEN_ARENAS + (i * SWD_GEN_SIZE);
        copy_state(state[i], true);
    }
    copy_state(state[0], false);
}

static void use_state(uint32_t i, uint32_t t) {
    if (i != state_in_use) {
        copy_state(state[state_in_use], true);
        copy_state(state[i], false);
        state_in_use = i;
        take_wires(t);
    }
}

void target_select_own(void) {
    target_select(0U); // ends a computer's session, if it is over
    use_state(OWN_STATE, 0U);
}

void target_select(uint32_t t) {
    use_state(t, t);
    if (probe.let_go[t]) {
        // Cleared before the session ends, so that wires let go of from here on end the next one.
        probe.let_go[t] = false;
        __dmb();
        target_detach();
        DAP_Data.debug_port = DAP_PORT_DISABLED;
        led_connected(0U);
    }
}

bool target_ready(void) {
    uint32_t const t = target_selected;
    uint32_t const start = time_us_32();
    while (!probe.usable[t] && !probe.let_go[t]) {
        if ((time_us_32() - start) >= (target_wires[t].power_wait_ms * 1000U)) {
            return false;
        }
    }
    // target_select had cleared it. Set again, the computer that asked has gone.
    return !probe.let_go[t];
}

void target_detach(void) {
    struct target_wires const* const w = &target_wires[target_selected];
    pad(w->swclk, PAD_LET_GO);
    pad(w->swdio, PAD_LET_GO);
    pad(w->reset, PAD_LET_GO);
    sio_hw->gpio_oe_clr = target_masks.swclk | target_masks.swdio | target_masks.reset;
}

/** Called after turning pads on: see target_let_go. */
static void still_usable(void) {
    __dmb();
    if (!probe.usable[target_selected]) {
        target_detach();
    }
}

void target_attach(void) {
    struct target_wires const* const w = &target_wires[target_selected];
    sio_hw->gpio_set = target_masks.swclk | target_masks.swdio;
    sio_hw->gpio_oe_set = target_masks.swclk | target_masks.swdio;
    pad(w->swclk, PAD_SWCLK);
    pad(w->swdio, PAD_SWDIO);
    if (w->reset_high) {
        bool const running = (sio_hw->gpio_oe & sio_hw->gpio_out & target_masks.reset) != 0U;
        sio_hw->gpio_set = target_masks.reset;
        sio_hw->gpio_oe_set = target_masks.reset;
        pad(w->reset, PAD_RESET_HIGH);
        still_usable();
        if (!running) {
            busy_wait_us_32(START_WAIT_US);
        }
        return;
    }
    pad(w->reset, PAD_RESET); // to read it. target_detach left it let go.
    still_usable();
}

void target_reset(uint32_t run) {
    struct target_wires const* const w = &target_wires[target_selected];
    if (w->reset_high) {
        // Outside a session the pad is off, and the wire the board's.
        if (run != 0U) {
            sio_hw->gpio_set = target_masks.reset;
        } else {
            sio_hw->gpio_clr = target_masks.reset;
        }
        return;
    }
    if (run != 0U) {
        sio_hw->gpio_oe_clr = target_masks.reset;
        return;
    }
    if (!probe.usable[target_selected]) {
        return;
    }
    sio_hw->gpio_clr = target_masks.reset;
    sio_hw->gpio_oe_set = target_masks.reset;
    pad(w->reset, PAD_RESET);
    still_usable();
}

/* -- the power button ----------------------------------------------------------------------------- */

/** The power controller acts after 10 s. A supply that is off well before then went by itself, and may
 *  come back by itself: the button also wakes a power controller that target 1's program sent to sleep. */
#define CUT_US 5000000U
#define BUTTON_US 15000000U
/** For a supply that stays off for as long as the button is down. */
#define BACK_US 1000000U

enum power_cycle target_cut_power(void) {
    // Core 0 lets go of everything first. A wire left high could feed its target through the cut.
    while (probe.usable[0] || probe.usable[1]) {
    }
    uint32_t const button = 1UL << POWER_BUTTON_PIN;
    sio_hw->gpio_clr = target_masks.reset;
    sio_hw->gpio_set = button;
    sio_hw->gpio_oe_set = target_masks.reset | button;
    function(POWER_BUTTON_PIN, GPIO_FUNC_SIO);
    pad(POWER_BUTTON_PIN, DRIVE_MA(4MA));

    uint32_t start = time_us_32();
    uint32_t down;
    bool cut = false;
    bool powered;
    do {
        // A low wire feeds nothing, so reset stays down without power. Core 0 lets go of it with the
        // others when the power falls.
        pad(target_wires[0].reset, PAD_RESET);
        busy_wait_us_32(1000U);
        powered = target_powered(0U);
        down = time_us_32() - start;
        cut = cut || (!powered && (down >= CUT_US));
    } while (!(cut && powered) && (down < BUTTON_US));
    pad(POWER_BUTTON_PIN, PAD_LET_GO); // the board pulls it down

    start = time_us_32();
    while (!powered && ((time_us_32() - start) < BACK_US)) {
        powered = target_powered(0U);
    }
    return !cut ? POWER_CYCLE_NOT_CUT : !powered ? POWER_CYCLE_NOT_BACK : POWER_CYCLE_DONE;
}
