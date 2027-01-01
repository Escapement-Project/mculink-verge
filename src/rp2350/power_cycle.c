#include "power_cycle.h"

#include <stdalign.h>
#include <stdint.h>
#include <string.h>

#include "hardware/timer.h"

#include "DAP_config.h"

#include "DAP.h"
#include "dap_dispatch.h"
#include "probe.h"
#include "swd_sweep.h"
#include "target.h"

/* Target 1 is one of Nordic's nRF54L. Its debug port is dead while its reset is low, so nothing can
 * erase it before its program starts. This does it in the first milliseconds after, through the chip's
 * control access port, as the nRF54LM20's datasheet describes ("Erase all"). */

#define CTRL_AP 0x02000000U // DP SELECT
#define CTRL_AP_IDR 0x32880000U

#define DP_WRITE_ABORT 0x00U
#define DP_READ_DPIDR DAP_TRANSFER_RnW
#define DP_WRITE_CTRL 0x04U
#define DP_READ_STAT (0x04U | DAP_TRANSFER_RnW)
#define DP_WRITE_SELECT 0x08U
#define AP_WRITE_RESET DAP_TRANSFER_APnDP
#define AP_WRITE_ERASEALL (0x04U | DAP_TRANSFER_APnDP)
#define AP_READ_ERASEALLSTATUS (0x08U | DAP_TRANSFER_APnDP | DAP_TRANSFER_RnW)
#define AP_READ_IDR (0x0CU | DAP_TRANSFER_APnDP | DAP_TRANSFER_RnW) // in bank 0xF

enum { RESET_RELEASE = 0, RESET_HARD = 2, RESET_PIN = 4 };
enum { ERASE_READY_TO_RESET = 1, ERASE_BUSY = 2 };

/** The debug port answers within 5 ms of the chip's reset. */
#define ANSWER_US 50000U
#define ERASE_US 10000000U
/** For a supply that is off to fall. */
#define FADE_US 20000U
#define ATTEMPTS 3U

/** Runs a command as if a computer had sent it. */
static void execute(uint8_t const* request, uint32_t length, uint8_t response[static DAP_PACKET_SIZE]) {
    (void)DAP_ExecuteCommandSized(request, length, DAP_PACKET_SIZE, response);
}

/** One DAP_Transfer, whose reply goes to `response`. */
static bool transfer(uint8_t const* command, uint32_t length, uint8_t response[static DAP_PACKET_SIZE]) {
    execute(command, length, response);
    return response[2] == DAP_TRANSFER_OK;
}

static bool write(uint8_t request, uint32_t word) {
    alignas(4) uint8_t command[4U + sizeof word] = {ID_DAP_Transfer, 0U, 1U, request};
    alignas(4) uint8_t response[DAP_PACKET_SIZE];
    memcpy(&command[4], &word, sizeof word);
    return transfer(command, sizeof command, response);
}

static bool read(uint8_t request, uint32_t* word) {
    alignas(4) uint8_t const command[] = {ID_DAP_Transfer, 0U, 1U, request};
    alignas(4) uint8_t response[DAP_PACKET_SIZE];
    bool const ok = transfer(command, sizeof command, response);
    memcpy(word, &response[3], sizeof *word);
    return ok;
}

/** The switch to SWD between two line resets, and the read that has to follow them. */
static bool identify(void) {
    alignas(4) static uint8_t const sequence[] = {ID_DAP_SWJ_Sequence, 136U, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x9E,
                                                  0xE7, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00};
    alignas(4) uint8_t response[DAP_PACKET_SIZE];
    uint32_t dpidr;
    execute(sequence, sizeof sequence, response);
    return read(DP_READ_DPIDR, &dpidr);
}

/** Turns the debug port on and selects the control access port. False if nothing answers yet, or if it
 *  finds some other port. */
static bool find_ctrl_ap(void) {
    uint32_t idr;
    uint32_t stat;
    return identify() && write(DP_WRITE_ABORT, 0x1EU) && write(DP_WRITE_CTRL, 0x50000000U) && read(DP_READ_STAT, &stat) &&
           ((stat >> 28U) == 0xFU) && write(DP_WRITE_SELECT, CTRL_AP | 0xF0U) && read(AP_READ_IDR, &idr) && (idr == CTRL_AP_IDR) &&
           write(DP_WRITE_SELECT, CTRL_AP);
}

static bool reach_ctrl_ap(void) {
    uint32_t const start = time_us_32();
    while (!find_ctrl_ap()) {
        if (probe.let_go[0] || ((time_us_32() - start) >= ANSWER_US)) {
            return false;
        }
    }
    return true;
}

static bool erase_all(void) {
    for (uint32_t attempt = 0U; attempt < ATTEMPTS; attempt++) {
        if (!reach_ctrl_ap() || !write(AP_WRITE_ERASEALL, 1U)) {
            return false;
        }
        uint32_t const start = time_us_32();
        uint32_t status;
        do {
            if (!read(AP_READ_ERASEALLSTATUS, &status) || ((time_us_32() - start) >= ERASE_US)) {
                return false;
            }
        } while (status == ERASE_BUSY);
        // An erase that failed wants a pin reset before the next.
        bool const erased = status == ERASE_READY_TO_RESET;
        if (!write(AP_WRITE_RESET, erased ? RESET_HARD : RESET_PIN)) {
            return false;
        }
        if (!write(AP_WRITE_RESET, RESET_RELEASE) && !(reach_ctrl_ap() && write(AP_WRITE_RESET, RESET_RELEASE))) {
            return false;
        }
        if (erased) {
            return true;
        }
    }
    return false;
}

/** erase_all in the probe's own session, at a clock that needs no measured latency. */
static bool erase_target_1(void) {
    alignas(4) static uint8_t const connect[] = {ID_DAP_Connect, DAP_PORT_SWD};
    alignas(4) static uint8_t const clock[] = {ID_DAP_SWJ_Clock, 0x40, 0x42, 0x0F, 0x00}; // 1 MHz
    alignas(4) static uint8_t const configure[] = {ID_DAP_TransferConfigure, 8U, 100U, 0U, 0U, 0U};
    alignas(4) static uint8_t const disconnect[] = {ID_DAP_Disconnect};
    alignas(4) uint8_t response[DAP_PACKET_SIZE];

    target_select_own();
    execute(connect, sizeof connect, response);
    if (response[1] != DAP_PORT_SWD) {
        return false;
    }
    execute(clock, sizeof clock, response);
    execute(configure, sizeof configure, response);
    swd_sweep_automatic = false; // it would measure at each read that a starting chip doesn't answer
    bool const erased = erase_all();
    execute(disconnect, sizeof disconnect, response);
    return erased;
}

static enum power_cycle run(bool erase) {
    for (uint32_t attempt = 0U; attempt < ATTEMPTS; attempt++) {
        probe.power_cycle = POWER_CYCLE_CUTTING;
        target_select(0U);
        enum power_cycle const outcome = target_cut_power();
        probe.power_cycle = POWER_CYCLE_ERASING;
        target_detach(); // and with that, of its reset
        if (!erase || (outcome != POWER_CYCLE_DONE)) {
            return outcome;
        }
        if (erase_target_1()) {
            return POWER_CYCLE_DONE;
        }
        // Was the program quicker, and is the power gone again? The session's own wires could have held the
        // power pin up, and they are let go now.
        busy_wait_us_32(FADE_US);
        if (target_powered(0U)) {
            break;
        }
    }
    return POWER_CYCLE_NOT_ERASED;
}

bool power_cycle_task(void) {
    uint8_t const asked = probe.power_cycle;
    if ((asked != POWER_CYCLE_ASKED) && (asked != POWER_CYCLE_ASKED_TO_ERASE)) {
        return false;
    }
    probe.power_cycle = run(asked == POWER_CYCLE_ASKED_TO_ERASE);
    return true;
}
