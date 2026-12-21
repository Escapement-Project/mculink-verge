// DAP_config.h first: DAP.h reads the DAP_SWD and DAP_JTAG settings it defines, so a sorted
// include block that puts DAP.h ahead of it will not compile.
#include "DAP_config.h"

#include "DAP.h"
#include "cjtag.h"
#include "hot.h"
#include "jtag_dp.h"
#include "jtag_gen.h"

static bool active;      // connected on port 3
bool cjtag_raw_pending;
static uint8_t format = CJTAG_OSCAN1;
static uint8_t tap = CJTAG_TAP_IDLE;
static bool last_shift;  // the frame before the last one clocked was in a Shift state
static bool entered;     // the last frame clocked was a Shift state's first

bool cJTAG_Active(void) { return active; }

bool cJTAG_Connected(void) { return DAP_Data.debug_port == DAP_PORT_JTAG; }

uint32_t cJTAG_Format(void) { return format; }

uint32_t cJTAG_IdleClock(void) { return jtag_gen_idle_clock; }

COMMAND_PATH uint32_t cJTAG_Tap(void) { return tap; }

/** IEEE 1149.1's state diagram: the next state for TMS 0 and for TMS 1. */
static const uint8_t tap_next[CJTAG_TAP_STATES][2] = {
    [CJTAG_TAP_RESET] = {CJTAG_TAP_IDLE, CJTAG_TAP_RESET},
    [CJTAG_TAP_IDLE] = {CJTAG_TAP_IDLE, CJTAG_TAP_SELECT_DR},
    [CJTAG_TAP_SELECT_DR] = {CJTAG_TAP_CAPTURE_DR, CJTAG_TAP_SELECT_IR},
    [CJTAG_TAP_CAPTURE_DR] = {CJTAG_TAP_SHIFT_DR, CJTAG_TAP_EXIT1_DR},
    [CJTAG_TAP_SHIFT_DR] = {CJTAG_TAP_SHIFT_DR, CJTAG_TAP_EXIT1_DR},
    [CJTAG_TAP_EXIT1_DR] = {CJTAG_TAP_PAUSE_DR, CJTAG_TAP_UPDATE_DR},
    [CJTAG_TAP_PAUSE_DR] = {CJTAG_TAP_PAUSE_DR, CJTAG_TAP_EXIT2_DR},
    [CJTAG_TAP_EXIT2_DR] = {CJTAG_TAP_SHIFT_DR, CJTAG_TAP_UPDATE_DR},
    [CJTAG_TAP_UPDATE_DR] = {CJTAG_TAP_IDLE, CJTAG_TAP_SELECT_DR},
    [CJTAG_TAP_SELECT_IR] = {CJTAG_TAP_CAPTURE_IR, CJTAG_TAP_RESET},
    [CJTAG_TAP_CAPTURE_IR] = {CJTAG_TAP_SHIFT_IR, CJTAG_TAP_EXIT1_IR},
    [CJTAG_TAP_SHIFT_IR] = {CJTAG_TAP_SHIFT_IR, CJTAG_TAP_EXIT1_IR},
    [CJTAG_TAP_EXIT1_IR] = {CJTAG_TAP_PAUSE_IR, CJTAG_TAP_UPDATE_IR},
    [CJTAG_TAP_PAUSE_IR] = {CJTAG_TAP_PAUSE_IR, CJTAG_TAP_EXIT2_IR},
    [CJTAG_TAP_EXIT2_IR] = {CJTAG_TAP_SHIFT_IR, CJTAG_TAP_UPDATE_IR},
    [CJTAG_TAP_UPDATE_IR] = {CJTAG_TAP_IDLE, CJTAG_TAP_SELECT_DR},
};

COMMAND_PATH bool cJTAG_TapShift(void) { return (tap == CJTAG_TAP_SHIFT_DR) || (tap == CJTAG_TAP_SHIFT_IR); }

COMMAND_PATH bool cJTAG_TapClock(uint32_t tms) {
    const bool shift = cJTAG_TapShift();
    entered = shift && !last_shift;
    last_shift = shift;
    tap = tap_next[tap][tms & 1U];
    return shift;
}

COMMAND_PATH bool cJTAG_TapEntered(void) { return entered; }

/** One half-period of whatever clock the host asked for. */
#define CJTAG_DELAY() PIN_DELAY_SLOW(DAP_Data.clock_delay)
/** At least a quarter of it, never none: ARM's loop counts 0 as 2^32. The wait between a fall the
 * target samples a packet on and the next TMSC store, since a TAP.7 samples on the falling edge
 * until STC1 says otherwise (1149.7 23.4.1.4.4). After a TDO packet's fall nothing waits. Half the
 * clock delay comes short: Set_Clock_Delay takes the port write out of the half period, and ARM's
 * loop runs a cycle short on its last pass, so at 10 MHz it gave 2 cycles where a quarter is 4. */
#define CJTAG_QUARTER() PIN_DELAY_SLOW((DAP_Data.clock_delay + 3U) / 2U)
/** At least a whole period of the clock the host set, however long: the count and the clock are the
 * host's, and with them how long TCKC stays high. A half period is up to three passes of ARM's loop a
 * clock delay and two more cycles (Set_Clock_Delay), and the loop's last pass is a cycle short: two
 * passes a clock delay came one to five cycles short with clang. */
#define CJTAG_PERIOD() PIN_DELAY_SLOW((2U * DAP_Data.clock_delay) + 2U)
/** At least half of that period. */
#define CJTAG_HALF() PIN_DELAY_SLOW(DAP_Data.clock_delay + 1U)

bool cJTAG_Select(uint32_t value) {
    if ((value >= 32U) || ((CJTAG_FORMATS & (1UL << value)) == 0U)) {
        return false;
    }
    format = (uint8_t)value;
    tap = CJTAG_TAP_IDLE;
    last_shift = false;
    entered = false;
    jgen_RestateTdi();
    return true;
}

bool cJTAG_SetIdleClock(uint32_t level) {
    if (level > 1U) {
        return false;
    }
    jtag_gen_idle_clock = level;
    return true;
}

/** TCK to the idle clock level: no edge where it rests there already. */
static void tck_idle(void) {
    if (jtag_gen_idle_clock != 0U) {
        PIN_SWCLK_TCK_SET();
    } else {
        PIN_SWCLK_TCK_CLR();
    }
}

COMMAND_PATH void cJTAG_FinishRaw(void) {
    cjtag_raw_pending = false;
    PIN_SWCLK_TCK_CLR();
}

void cJTAG_Connect(uint32_t port) {
    cjtag_raw_pending = false;
    const bool live = DAP_Data.debug_port == DAP_PORT_JTAG;
    if (port == CJTAG_PORT) {
        if (live && !active) {
            PORT_CJTAG_ENTER();
        } else if (!live) {
            // The output latch first, so the pin is driven straight at the idle level.
            tck_idle();
            PORT_CJTAG_SETUP();
        }
        active = true;
    } else {
        if (live && active) {
            PORT_CJTAG_EXIT();
        } else if (!live) {
            PORT_JTAG_SETUP_AT(jtag_gen_idle_clock);
        }
        active = false;
    }
    tck_idle();
    DAP_Data.debug_port = DAP_PORT_JTAG;
}

void cJTAG_Deactivate(void) {
    cjtag_raw_pending = false;
    active = false;
}

void cJTAG_Disconnect(void) {
    cjtag_raw_pending = false;
    active = false;
    jtag_gen_idle_clock = 1U;
}

/* Paced C: every constraint below is a least time, which ARM's delay loop only lengthens, and
 * tools/jtagcheck.py holds both compilers to them at every clock. */

void cJTAG_Escape(uint32_t edges, uint32_t tms) {
    uint32_t level = tms & 1U;
    if (edges >= 8U) {
        // A reset may cut into a packet the target drives: let go first, so it has let go too a
        // period after the rise.
        PIN_SWDIO_OUT_DISABLE();
        PIN_SWCLK_TCK_CLR();
        CJTAG_HALF();
        PIN_SWCLK_TCK_SET();
        CJTAG_PERIOD();
        PIN_SWDIO_OUT(level);
        PIN_SWDIO_OUT_ENABLE();
    } else {
        // The fall can be one the target samples on.
        PIN_SWCLK_TCK_CLR();
        CJTAG_QUARTER();
        PIN_SWDIO_OUT(level);
        PIN_SWDIO_OUT_ENABLE();
        CJTAG_HALF();
        PIN_SWCLK_TCK_SET();
    }
    for (uint32_t i = 0U; i < edges; i++) {
        CJTAG_PERIOD();
        level ^= 1U;
        PIN_SWDIO_OUT(level);
    }
    CJTAG_PERIOD();
    PIN_SWCLK_TCK_CLR();
    cjtag_raw_pending = false;
    CJTAG_QUARTER();
}

void cJTAG_Clock(uint32_t count, const uint8_t* bits) {
    if (active) {
        for (uint32_t i = 0U; i < count; i++) {
            PIN_SWCLK_TCK_CLR();
            CJTAG_QUARTER();
            PIN_SWDIO_OUT((uint32_t)(bits[i / 8U] >> (i % 8U)) & 1U);
            // Takes TMSC back where a TDO packet or DAP_Connect let it go.
            PIN_SWDIO_OUT_ENABLE();
            CJTAG_QUARTER();
            PIN_SWCLK_TCK_SET();
            CJTAG_DELAY();
        }
    } else {
        for (uint32_t i = 0U; i < count; i++) {
            PIN_SWCLK_TCK_CLR();
            PIN_SWDIO_OUT((uint32_t)(bits[i / 8U] >> (i % 8U)) & 1U);
            CJTAG_HALF();
            PIN_SWCLK_TCK_SET();
            CJTAG_DELAY();
        }
    }
    if (jtag_gen_idle_clock == 0U) {
        PIN_SWCLK_TCK_CLR();
        if (active) {
            CJTAG_QUARTER();
        }
    } else {
        cjtag_raw_pending = !active;
    }
}
