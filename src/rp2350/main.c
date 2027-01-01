/** CMSIS-DAP firmware for Verge's own probe design: core 0.
 *
 * Core 0 has USB, the consoles and the targets' power pins. It hands each command to core 1 and sends
 * the reply back (src/rp2350/probe.h). Nothing here waits for core 1, so a probe whose core 1 has
 * stopped can still be sent to the bootloader over USB.
 */
#include "hardware/structs/busctrl.h"
#include "hardware/sync.h"
#include "hardware/timer.h"
#include "boot/picoboot_constants.h"
#include "pico/bootrom.h"
#include "pico/multicore.h"
#include "tusb.h"

#include "DAP_config.h"

#include "DAP.h"
#include "console.h"
#include "led.h"
#include "power_cycle.h"
#include "probe.h"
#include "reboot.h"
#include "target.h"

/** The request buffer each target's next command goes in, which its OUT endpoint is armed with. */
static uint8_t buffer_next[TARGETS];
/** The head of each target's reply ring is on its way to the host. */
static volatile bool in_flight[TARGETS];

static void ring_core1(void) {
    __dmb();
    multicore_doorbell_set_other_core(DOORBELL_WORK);
}

/** Each target's OUT endpoint is not armed, and the loop has to do it: a computer has just configured the
 *  probe, no slot was free for the next command, or the last packet took none. */
static bool unarmed[TARGETS];

static void arm(uint8_t t) {
    unarmed[t] = !dap_queue_room(&probe.dap[t].requests) ||
                 !tud_vendor_n_read_xfer_buf(t, probe.request[t][buffer_next[t]]);
}

/** One received packet, which is one command. */
void tud_vendor_rx_cb(uint8_t t, uint8_t const* packet, uint32_t length) {
    unarmed[t] = true;
    if ((length == 0U) || (length > DAP_PACKET_SIZE)) {
        return;
    }
    if (packet[0] == ID_DAP_TransferAbort) {
        // Past the queue, to the transfer running now. The buffer stays this endpoint's next.
        probe.abort[t] = 1U;
        ring_core1();
        return;
    }
    volatile dap_transport_t* const transport = &probe.dap[t];
    uint8_t const tail = transport->requests.tail;
    transport->request_stage[tail] = buffer_next[t];
    transport->requests.seq[tail] = probe.next_request_seq++;
    __dmb();
    transport->requests.len[tail] = (uint16_t)length;
    transport->requests.tail = dap_usb_next_slot(tail, REQUEST_SLOTS);
    buffer_next[t] = dap_usb_next_slot(buffer_next[t], REQUEST_BUFFERS);
    ring_core1();
    arm(t);
}

static void reply_sent(uint8_t t) {
    volatile dap_queue_t* const replies = &probe.dap[t].replies;
    __dmb();
    dap_queue_release(replies, replies->head);
    in_flight[t] = false;
    ring_core1();
}

static bool start_reply(void* buffers, uint8_t slot, uint16_t length) {
    uint8_t (*const packets)[DAP_PACKET_SIZE] = buffers;
    uint8_t const t = packets == probe.response[0] ? 0U : 1U;
    return tud_vendor_n_write_xfer(t, packets[slot], length) == length;
}

/** Sends target `t`'s next reply, if core 1 has published one and none is on its way. */
static void send(uint8_t t) {
    volatile dap_queue_t* const replies = &probe.dap[t].replies;
    uint8_t const head = replies->head;
    uint16_t const length = replies->len[head];
    if (length == 0U) {
        return;
    }
    __dmb();
    if (!tud_mounted() || dap_usb_stale(replies->seq[head], probe.first_live_seq)) {
        reply_sent(t); // nobody is there to take it
        return;
    }
    (void)dap_usb_start_tx(&in_flight[t], head, length, start_reply, probe.response[t]);
}

void tud_vendor_tx_cb(uint8_t t, uint32_t sent) {
    (void)sent;
    if (in_flight[t]) {
        reply_sent(t);
        send(t);
    }
}

/** Each configuration the host sets follows a bus reset, which ended every transfer without a word.
 *  Commands and replies from before it are a gone host's, and so are the sessions. */
void tud_mount_cb(void) {
    probe.first_live_seq = probe.next_request_seq;
    for (uint32_t t = 0U; t < TARGETS; t++) {
        in_flight[t] = false;
        unarmed[t] = t < target_count();
        target_let_go(t);
        probe.abort[t] = 1U;
    }
    ring_core1();
}

bool power_cycle_ask(bool erase) {
    if ((target_count() < TARGETS) || power_cycle_runs(probe.power_cycle)) {
        return false;
    }
    probe.power_cycle = erase ? POWER_CYCLE_ASKED_TO_ERASE : POWER_CYCLE_ASKED;
    ring_core1();
    return true;
}

/* -- restart ---------------------------------------------------------------------------------------- */

/** Long enough off the bus for the host to see it. */
#define RESTART_DELAY_US 20000U

static uint8_t restart_mode = REBOOT_NONE;
static uint32_t restart_since;

void restart_request(uint8_t mode) {
    restart_mode = mode;
    restart_since = time_us_32();
    tud_disconnect();
}

static void restart_task(void) {
    if ((restart_mode == REBOOT_NONE) || ((time_us_32() - restart_since) < RESTART_DELAY_US)) {
        return;
    }
    // target_watch let go of both targets when the restart was asked for.
    if (restart_mode == REBOOT_BOOTLOADER) {
        rom_reset_usb_boot_extra((int)LED_PIN, 0U, false);
    }
    // Erratum RP2350-E30: a delay of 0 ms doesn't restart.
    (void)rom_reboot(REBOOT2_FLAG_REBOOT_TYPE_NORMAL | REBOOT2_FLAG_NO_RETURN_ON_SUCCESS, 1U, 0U, 0U);
}

int main(void) {
    target_pins_init();
    led_init();
    console_init();
    // Where both cores want one SRAM bank at once, core 1 goes first: a wait would stretch a clock.
    busctrl_hw->priority = BUSCTRL_BUS_PRIORITY_PROC1_BITS;
    core1_start();
    tusb_rhport_init_t const device = {.role = TUSB_ROLE_DEVICE, .speed = TUSB_SPEED_FULL};
    tusb_init(0U, &device);
    for (uint32_t turn = 0U;; turn++) {
        if (tud_task_event_ready()) {
            tud_task();
        }
        bool const usb = tud_mounted() && !tud_suspended();
        target_watch(usb && (restart_mode == REBOOT_NONE) && (probe.power_cycle != POWER_CYCLE_CUTTING));
        for (uint8_t t = 0U; t < target_count(); t++) {
            if (unarmed[t]) {
                arm(t);
            }
            send(t);
        }
        // One of the slower jobs a turn, so that a reply waits for at most one of them.
        uint8_t const job = (uint8_t)(turn % (TARGETS + 1U));
        if (job < TARGETS) {
            console_task(job);
        } else {
            led_task(usb);
            restart_task();
        }
    }
}
