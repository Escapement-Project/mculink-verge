#include "console.h"

#include <stdalign.h>

#include "hardware/clocks.h"
#include "hardware/dma.h"
#include "hardware/timer.h"
#include "hardware/uart.h"
#include "tusb.h"

#include "led.h"
#include "target.h"

/** What a host can leave unread: at 3 Mbaud, 27 ms. The DMA wraps its address at a power of two. */
#define RING_BITS 13U
#define RING_BYTES (1U << RING_BITS)
/** Left alone ahead of the writer when the oldest bytes are dropped. */
#define RING_CLEAR 1024U
#define SEND_BYTES 64U
#define DEFAULT_BAUD 115200U

alignas(RING_BYTES) static uint8_t ring[TARGETS][RING_BYTES];

static struct console {
    uart_inst_t* uart;
    uint32_t receive_channel;
    uint32_t send_channel;
    uint32_t written; // bytes the receiver has put in the ring, and the host has been given, ever
    uint32_t read;
    uint8_t sending[SEND_BYTES];
    cdc_line_coding_t coding;
    enum { CODED, RECODE, QUIET } change; // to `coding`: wanted, then off for the character under way
    uint32_t quiet_since;
    uint32_t quiet_us;
} consoles[TARGETS];

/** The PL011's divisor, in 64ths, holds 1 to 65535. Near its top a bit rate comes out within 1%. */
static bool coding_possible(cdc_line_coding_t const* coding) {
    uint32_t const clock = clock_get_hz(clk_peri);
    return (coding->bit_rate >= (clock / 16U / 65535U) + 1U) && (coding->bit_rate <= clock / 16U) &&
           (coding->data_bits >= 5U) && (coding->data_bits <= 8U) && (coding->stop_bits != 1U) && (coding->stop_bits <= 2U) &&
           (coding->parity <= 2U);
}

/** SET_LINE_CODING stalls for a coding the UART cannot make, so the host's call fails and the last
 *  one it can read back stays the one in use. */
bool tud_cdc_line_coding_request_cb(uint8_t itf, cdc_line_coding_t const* coding) {
    return (itf < target_count()) && coding_possible(coding);
}

void tud_cdc_line_coding_cb(uint8_t itf, cdc_line_coding_t const* coding) {
    if ((itf < target_count()) && coding_possible(coding)) {
        consoles[itf].coding = *coding;
        if (consoles[itf].change == CODED) {
            consoles[itf].change = RECODE;
        }
    }
}

void console_init(void) {
    for (uint32_t t = 0U; t < target_count(); t++) {
        struct console* const c = &consoles[t];
        c->uart = uart_get_instance(target_wires[t].uart);
        uart_init(c->uart, DEFAULT_BAUD);

        c->receive_channel = (uint32_t)dma_claim_unused_channel(true);
        dma_channel_config config = dma_channel_get_default_config(c->receive_channel);
        channel_config_set_transfer_data_size(&config, DMA_SIZE_8);
        channel_config_set_read_increment(&config, false);
        channel_config_set_write_increment(&config, true);
        channel_config_set_ring(&config, true, RING_BITS);
        channel_config_set_dreq(&config, uart_get_dreq(c->uart, false));
        dma_channel_configure(c->receive_channel, &config, ring[t], &uart_get_hw(c->uart)->dr,
                              dma_encode_endless_transfer_count(), true);

        c->send_channel = (uint32_t)dma_claim_unused_channel(true);
        config = dma_channel_get_default_config(c->send_channel);
        channel_config_set_transfer_data_size(&config, DMA_SIZE_8);
        channel_config_set_dreq(&config, uart_get_dreq(c->uart, true));
        dma_channel_configure(c->send_channel, &config, &uart_get_hw(c->uart)->dr, c->sending, 0U, false);
    }
}

/** Gives the UART its new line coding once it has sent what it had. The UART has to be off for that, and
 *  for the 15 bits before, in which a character it is receiving ends. The SDK would wait those out in
 *  each of its two calls, a fifth of a second at the slowest rate. It doesn't for a UART that is off. */
static void change_coding(struct console* c) {
    uart_hw_t* const hw = uart_get_hw(c->uart);
    if (c->change == RECODE) {
        if ((hw->fr & UART_UARTFR_BUSY_BITS) != 0U) {
            return;
        }
        uint32_t const divisor = (64U * hw->ibrd) + hw->fbrd;
        c->quiet_us = (uint32_t)((15ULL * 1000000U * divisor) / (4U * (uint64_t)clock_get_hz(clk_peri))) + 1U;
        c->quiet_since = time_us_32();
        hw->cr = 0U;
        c->change = QUIET;
        return;
    }
    if ((time_us_32() - c->quiet_since) < c->quiet_us) {
        return;
    }
    static uart_parity_t const parity[] = {UART_PARITY_NONE, UART_PARITY_ODD, UART_PARITY_EVEN};
    (void)uart_set_baudrate(c->uart, c->coding.bit_rate);
    uart_set_format(c->uart, c->coding.data_bits, c->coding.stop_bits == 2U ? 2U : 1U, parity[c->coding.parity]);
    hw->cr = UART_UARTCR_UARTEN_BITS | UART_UARTCR_TXE_BITS | UART_UARTCR_RXE_BITS;
    c->change = CODED;
}

/** From the host to the target: one send at a time, and a new line coding between two. */
static void send(struct console* c, uint8_t itf) {
    if (dma_channel_is_busy(c->send_channel)) {
        return;
    }
    if (c->change != CODED) {
        change_coding(c);
        return;
    }
    uint32_t const count = tud_cdc_n_read(itf, c->sending, SEND_BYTES);
    if (count != 0U) {
        dma_channel_transfer_from_buffer_now(c->send_channel, c->sending, count);
        led_activity();
    }
}

/** From the target to the host. The ring can't wrap between two calls: nothing in the loop waits, so it
 *  comes round many times while a ring fills. */
static void receive(struct console* c, uint8_t itf, uint8_t const* bytes) {
    uint32_t const at = dma_hw->ch[c->receive_channel].write_addr - (uint32_t)bytes;
    c->written += (at - c->written) % RING_BYTES;
    if ((c->written - c->read) > RING_BYTES - RING_CLEAR) {
        c->read = c->written - (RING_BYTES - RING_CLEAR);
    }
    while (c->read != c->written) {
        uint32_t const offset = c->read % RING_BYTES;
        uint32_t const run = MIN(c->written - c->read, RING_BYTES - offset);
        uint32_t const taken = tud_cdc_n_write(itf, &bytes[offset], run);
        c->read += taken;
        if (taken != 0U) {
            led_activity();
        }
        if (taken != run) {
            break;
        }
    }
    (void)tud_cdc_n_write_flush(itf);
}

void console_task(uint8_t t) {
    if (t < target_count()) {
        send(&consoles[t], t);
        receive(&consoles[t], t, ring[t]);
    }
}
