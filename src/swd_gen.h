/** The SWD transfer paths, generated at runtime for the clock the host asked for.
 *
 * src/swd_gen.c writes two functions into SRAMX, one for reads and one for writes, with every
 * store and every sample placed to the core cycle by the timing model in TIMING.md.
 */
#ifndef SWD_GEN_H
#define SWD_GEN_H

#include <stdbool.h>
#include <stdint.h>

/** Where the generated code lives. On the LPC55S69 the lower half of SRAMX, which src/jtag_gen.c's code
 * shares (see gen_owner) and src/code_lab.c does not. On the RP2350 the selected target's part of
 * SRAM4 to SRAM7, which hold nothing else: nobody's access then delays a fetch.
 * tools/gen_host builds the generator elsewhere and puts it at an address of its own. */
#define SWD_GEN_SIZE 0x4000U
#ifdef PROBE_RP2350
#define SWD_GEN_ARENAS 0x20040000U
extern uint32_t swd_gen_base;
#endif
#ifndef SWD_GEN_BASE
#ifdef PROBE_RP2350
#define SWD_GEN_BASE swd_gen_base
#else
#define SWD_GEN_BASE 0x04000000U
#endif
#endif

/** A write clock is three instructions: two edges and the next bit's extraction. */
#define SWD_GEN_PERIOD_MIN 3U
/** A read clock is four: two edges, a sample and the sample's use. Clocks the target drives run
 * at no less than this whatever the period. */
#define SWD_GEN_READ_PERIOD_MIN 4U
/** Longer periods leave the cycle counts of one transfer near 32 bits. DAP_SWJ_Clock refuses the
 * clocks that would need them (src/dap_dispatch.c). */
#define SWD_GEN_PERIOD_MAX (1U << 24)
/** Cycles from a rising-edge store to the first load that sees the bit it launched. On the LPC55S69
 * the bench measured 7 on two targets; TIMING.md says why it should be measured per target. No
 * RP2350 has been measured. Its pads and GPIO_IN's synchroniser should put it between 8 and 12. */
#ifdef PROBE_RP2350
#define SWD_GEN_LATENCY_DEFAULT 10U
#else
#define SWD_GEN_LATENCY_DEFAULT 7U
#endif
/** A read period at which every latency the generator takes, up to 64, generates unmasked,
 * sampling just before the next rising edge, and so a build for any of them reads right for all
 * (tools/swd_latency_test.c). */
#define SWD_GEN_SAFE_PERIOD 72U

struct swd_gen_config {
    uint32_t period;      // core cycles per SWCLK period, for the clocks the probe drives
    uint32_t latency;     // see SWD_GEN_LATENCY_DEFAULT
    uint32_t turnaround;  // 1 to 4 clocks
    uint32_t data_phase;  // clock a data phase after WAIT and FAULT
    uint32_t idle_cycles; // clocks after each transfer, with SWDIO low
    uint32_t stall;       // see gen_stall
#ifdef PROBE_RP2350
    uint32_t swclk; // the target's pins, as GPIO numbers: below 32, and SWDIO not 0
    uint32_t swdio;
#endif
};

/** The read period a build with `stall` runs at no less than: a sample after the next rising edge
 * keeps a cycle from either end of what the stall leaves of its window. */
#define SWD_GEN_STALL_READ_PERIOD_MIN(stall) ((stall) + 3U)

/** Runs `count` transfers of one request back to back, and stops at the first that does not
 * acknowledge OK. `words` is read into or written from, four bytes a transfer, unaligned allowed.
 *
 * Returns the acknowledge in the low word, DAP_TRANSFER_ERROR for a read whose parity failed, and
 * in the high word the transfers not completed, the one that stopped it included. */
typedef uint64_t (*swd_gen_fn)(uint32_t packet, uint8_t* words, uint32_t count);

/** The eight request bits as the generated code clocks them, bit n on clock n. */
static inline uint32_t swd_gen_packet(uint32_t request) {
    const uint32_t bits = request & 0x0FU;
    return 1U | (bits << 1) | ((uint32_t)__builtin_parity(bits) << 5) | (1U << 7);
}

/** Generates both functions for `config` into SRAMX. False if the configuration is out of range
 * or the code does not fit, in which case nothing generated earlier is usable either. */
bool swd_gen_build(const struct swd_gen_config* config, swd_gen_fn* read, swd_gen_fn* write);

/** The clock the host last asked for with DAP_SWJ_Clock, in Hz. */
extern uint32_t swd_gen_clock_hz;
/** The latency transfers are generated for. */
extern uint32_t swd_gen_latency;
#ifdef PROBE_RP2350
/** The pins transfers are generated for: those of the target the probe is on. */
extern uint32_t swd_gen_swclk;
extern uint32_t swd_gen_swdio;
#endif

extern swd_gen_fn swd_gen_read;
extern swd_gen_fn swd_gen_write;

/** How many configurations were generated, and how many could not be and refused the wire. */
extern uint32_t swd_gen_builds;
extern uint32_t swd_gen_failures;

/** Generates for the current clock, latency and DAP_Data settings if they changed since the
 * last call, which only swd_gen_changed tells it, or if JTAG's code took SRAMX. False when they
 * cannot be generated: there is no ARM path behind them, and transfers fail without touching the
 * wire. */
bool swd_gen_ready(void);

/** What swd_gen_ready generates for now: the clock, the latency, the stall and DAP_Data's
 * settings. */
struct swd_gen_config swd_gen_inputs(void);

/** Whatever writes an input of swd_gen_ready calls this afterwards: the clock, the latency, the
 * stall, the pins, or DAP_Data's turnaround, data phase or idle cycles. Until it does, transfers keep the
 * code generated for the old values. */
void swd_gen_changed(void);

/** What the last build produced, for a host to read back. */
struct swd_gen_info {
    uint32_t write_period; // cycles a clock the probe drives
    uint32_t read_period;  // cycles a clock the target drives
    uint32_t code_bytes;   // both functions, out of SWD_GEN_SIZE
    // The target latencies, TIMING.md's A, for which a read samples every bit right, and a
    // write its acknowledge, in cycles. A build for latency L serves at least L itself.
    int32_t read_first;
    int32_t read_last;
    int32_t write_first;
    int32_t write_last;
    // The lowest latency generated masked at this read period. Below it every latency samples
    // just before the next rising edge, and so generates the same code.
    uint32_t masked_from;
    bool masked; // transfers run with interrupts masked
    bool ok;     // the last configuration generated
};

extern struct swd_gen_info swd_gen_info;

#endif
