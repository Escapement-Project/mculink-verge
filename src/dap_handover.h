/** What the two cores of a probe hand each other: a ring of commands and a ring of replies for each
 *  transport, and CPU 1's record of itself. Each chip keeps them in shared memory of its own
 *  (src/dap_shared.h, src/rp2350/probe.h).
 */
#ifndef DAP_HANDOVER_H
#define DAP_HANDOVER_H

#include <stdbool.h>
#include <stdint.h>

#include "dap_usb_slots.h"

// Each build sets it. This one is for the host checks.
#ifndef REQUEST_SLOTS
#define REQUEST_SLOTS 3U
#endif

/** USB control request (vendor, device to host) for dap_core1_status_t, or with wValue
 *  DAP_SHARED_QUEUE_STATUS for the queues' state. CPU 0 answers it, so it works whatever state
 *  CPU 1 is in. */
#define DAP_SHARED_CORE1_STATUS_REQUEST 0x04U
#define DAP_SHARED_QUEUE_STATUS 1U
/** USB control request (vendor, host to device): stop CPU 1 where it is and record it. CPU 0
 *  routes a mailbox interrupt to CPU 1's NMI and raises it, so CPU 1's fault record (above) gets
 *  the interrupted PC however CPU 1 was masked. CPU 1 stays stopped until the probe resets. */
#define DAP_SHARED_CORE1_SAMPLE_REQUEST 0x05U

/** CPU 1's progress and its last fault, for CPU 0 to report. */
typedef struct {
    uint32_t commands;   // replies published
    uint32_t command;    // the first four bytes of the command running, or of the last one
    uint32_t exception;  // IPSR of the fault CPU 1 stopped in; 0 while it runs. Written last.
    uint32_t cfsr;
    uint32_t hfsr;
    uint32_t bfar;
    uint32_t pc;  // from the fault's stacked frame
    uint32_t lr;
    uint32_t xpsr;
    uint32_t stale;  // commands from a host that had gone, dropped without running
} dap_core1_status_t;

/** A ring of REQUEST_SLOTS that one core fills at its tail and the other empties from its head. A
 *  slot holds something while its length is non-zero. The filler writes the length last, and the
 *  emptier writes zero once it no longer needs the slot's bytes. Each index has one writer: the
 *  tail the filler's, the head the emptier's. */
typedef struct {
    volatile uint16_t len[REQUEST_SLOTS];
    volatile uint8_t head;
    volatile uint8_t tail;
    volatile uint32_t seq[REQUEST_SLOTS]; // the command's number, from next_request_seq
} dap_queue_t;

/** One transport's two rings. CPU 0 fills `requests` and CPU 1 releases each slot as soon as it has
 *  taken the command. CPU 1 fills `replies` in the order it ran their commands, and CPU 0 sends
 *  from the head only, releasing each slot once USB has sent it or will not.
 *
 * A host keeps at most DAP_PACKET_COUNT commands outstanding, and that is REQUEST_SLOTS. So with
 * a reply slot per command, CPU 1 can run every command it has been sent without waiting for an
 * earlier reply to leave, and a conforming HID host never finds its ring full.
 *
 * Each transport has its own reply ring because a reply offered on an IN endpoint waits there until
 * a host reads it, and a host that has gone never will (Linux polls an HID endpoint only while its
 * node is open). In a shared ring that reply held the head, and the other interface's replies queued
 * behind it until no command could run.
 */
typedef struct {
    dap_queue_t requests;
    volatile uint8_t request_stage[REQUEST_SLOTS]; // the dap_stage buffer each request is in
    dap_queue_t replies;
} dap_transport_t;

/** Whether the queue's head slot holds something to take. */
static inline bool dap_queue_waiting(volatile dap_queue_t const* queue) { return queue->len[queue->head] != 0U; }

/** Whether the queue's tail slot is free to fill. */
static inline bool dap_queue_room(volatile dap_queue_t const* queue) { return queue->len[queue->tail] == 0U; }

/** Hand the head slot, `head`, back to the filler. The caller's barrier comes first, after its last
 *  read of the slot's bytes. */
static inline void dap_queue_release(volatile dap_queue_t* queue, uint8_t head) {
    queue->len[head] = 0U;
    queue->head = dap_usb_next_slot(head, REQUEST_SLOTS);
}

#endif
