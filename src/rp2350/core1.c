/** Core 1: runs the commands core 0 receives, one at a time, and publishes each reply. */
#include <string.h>

#include "hardware/exception.h"
#include "pico/multicore.h"
#include "hardware/structs/m33_eppb.h"
#include "hardware/structs/m33.h"
#include "hardware/structs/pads_bank0.h"
#include "hardware/structs/scb.h"
#include "hardware/structs/sio.h"
#include "hardware/sync.h"

#include "DAP_config.h"

#include "DAP.h"
#include "dap_core.h"
#include "dap_dispatch.h"
#include "led.h"
#include "power_cycle.h"
#include "probe.h"
#include "target.h"

struct probe probe;

/** Target `t`'s next command, as serve_one finds it: the slot at the head of its request ring, the slot
 *  at the tail of its reply ring, and whether the first holds a command and the second is free. */
struct turn {
    uint8_t head;
    uint8_t out;
    bool ready;
};

static struct turn turn_of(volatile dap_transport_t* transport) {
    uint8_t const head = transport->requests.head;
    uint8_t const out = transport->replies.tail;
    return (struct turn){head, out, dap_core_ready(transport->requests.len[head] != 0U, transport->replies.len[out] == 0U)};
}

static void wake_core0(void) {
    __dmb();
    multicore_doorbell_set_other_core(DOORBELL_WORK);
}

/** Runs the command that came first, of those ready. False if none is. A power cycle goes before them. */
static bool serve_one(void) {
    if (power_cycle_task()) {
        return true;
    }
    uint32_t t = TARGETS;
    struct turn next;
    uint32_t seq = 0U;
    for (uint32_t i = 0U; i < TARGETS; i++) {
        struct turn const turn = turn_of(&probe.dap[i]);
        __dmb();
        uint32_t const number = probe.dap[i].requests.seq[turn.head];
        if (turn.ready && ((t == TARGETS) || dap_usb_sequence_before(number, seq))) {
            t = i;
            next = turn;
            seq = number;
        }
    }
    if (t == TARGETS) {
        return false;
    }
    volatile dap_transport_t* const transport = &probe.dap[t];
    uint16_t const length = transport->requests.len[next.head];
    uint8_t const* const request = probe.request[t][transport->request_stage[next.head]];
    uint8_t* const response = probe.response[t][next.out];

    // The slot goes back to core 0, which can receive the next command while this one runs.
    __dmb();
    dap_queue_release(&transport->requests, next.head);
    wake_core0();

    target_select(t);
    // The last thing before running it, to leave the abort of a gone host's command the least room: a
    // transfer clears the flag as it starts, and then runs to its end.
    if (dap_usb_stale(seq, probe.first_live_seq)) {
        probe.core1.stale++;
        return true;
    }
    uint32_t command;
    memcpy(&command, request, sizeof command);
    probe.core1.command = command;
    led_activity();
    uint32_t const produced = DAP_ExecuteCommandSized(request, length, DAP_PACKET_SIZE, response) & 0xFFFFU;
    if (produced != 0U) {
        transport->replies.seq[next.out] = seq;
        __dmb();
        transport->replies.len[next.out] = (uint16_t)MIN(produced, DAP_PACKET_SIZE);
        transport->replies.tail = dap_usb_next_slot(next.out, REQUEST_SLOTS);
        wake_core0();
    }
    probe.core1.commands++;
    return true;
}

/** Records the exception core 1 is in, for core 0 to report, and stops. `frame` is what the exception
 *  stacked. */
[[noreturn]] __attribute__((used)) static void fault(uint32_t const* frame) {
    if (get_core_num() == 0U) {
        // The cores share one vector table. Nothing watches the power pins from here on, and core 1 drives
        // nothing once it has been let go of.
        for (uint32_t t = 0U; t < TARGETS; t++) {
            target_let_go(t);
        }
        for (;;) {
        }
    }
    // Nothing else would let go of what a power cycle holds, or end it.
    pads_bank0_hw->io[POWER_BUTTON_PIN] = PADS_BANK0_GPIO0_OD_BITS;
    pads_bank0_hw->io[target_wires[0].reset] = PADS_BANK0_GPIO0_OD_BITS;
    if (power_cycle_runs(probe.power_cycle)) {
        probe.power_cycle = POWER_CYCLE_STOPPED;
    }
    probe.core1.cfsr = m33_hw->cfsr;
    probe.core1.hfsr = m33_hw->hfsr;
    probe.core1.bfar = m33_hw->bfar;
    probe.core1.lr = frame[5];
    probe.core1.pc = frame[6];
    probe.core1.xpsr = frame[7];
    __dmb();
    probe.core1.exception = __get_current_exception();
    for (;;) {
    }
}

__attribute__((naked)) static void exception(void) {
    pico_default_asm_volatile("mrs r0, msp\n"
                              "b %c0\n"
                              :
                              : "i"(fault));
}

/** SIO's Non-secure doorbells have an interrupt of their own, so one can be core 1's NMI while the
 *  Secure ones stay its work signal. */
#define DOORBELL_SAMPLE 0U
#define SIO_NONSECURE ((sio_hw_t*)SIO_NONSEC_BASE)

void core1_sample(void) { SIO_NONSECURE->doorbell_out_set = 1U << DOORBELL_SAMPLE; }

[[noreturn]] void core1_main(void) {
    exception_set_exclusive_handler(HARDFAULT_EXCEPTION, exception);
    exception_set_exclusive_handler(NMI_EXCEPTION, exception);
    SIO_NONSECURE->doorbell_in_clr = UINT32_MAX;
    eppb_hw->nmi_mask[SIO_IRQ_BELL_NS / 32U] = 1UL << (SIO_IRQ_BELL_NS % 32U);

    // The timestamps' clock, and this core's own.
    m33_hw->demcr |= M33_DEMCR_TRCENA_BITS;
    m33_hw->dwt_cyccnt = 0U;
    m33_hw->dwt_ctrl |= M33_DWT_CTRL_CYCCNTENA_BITS;

    target_state_init();
    for (;;) {
        if (serve_one()) {
            continue;
        }
        multicore_doorbell_clear_current_core(DOORBELL_WORK);
        __dsb();
        if (!serve_one()) {
            while (!multicore_doorbell_is_set_current_core(DOORBELL_WORK)) {
            }
        }
    }
}

void core1_start(void) { multicore_launch_core1(core1_main); }
