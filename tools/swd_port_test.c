/** tools/swd_port_test.py's generator: one configuration a line on stdin, its code as hex on stdout.
 *
 * In:  SWCLK and SWDIO, which the LPC55S69 ignores, then period latency turnaround data_phase idle_cycles
 * Out: read entry, write entry, both as offsets into the code; masked; the code.
 */
#include <assert.h>
#include <stdio.h>
#include <sys/mman.h>

#include "DAP_config.h"

#include "DAP.h"
#include "swd_gen.h"

DAP_Data_t DAP_Data;

static void map(uint32_t address, uint32_t size) {
    void* const at = (void*)(uintptr_t)address;
    void* const got = mmap(at, size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE, -1, 0);
    assert(got == at);
}

int main(void) {
    map(SWD_GEN_BASE, SWD_GEN_SIZE);
#ifndef PROBE_RP2350
    map(GPIO_ADDR, 0x4000U);
#endif
    struct swd_gen_config config = {0};
    uint32_t swclk;
    uint32_t swdio;
    while (scanf("%u %u %u %u %u %u %u", &swclk, &swdio, &config.period, &config.latency, &config.turnaround,
                 &config.data_phase, &config.idle_cycles) == 7) {
#ifdef PROBE_RP2350
        config.swclk = swclk;
        config.swdio = swdio;
#endif
        swd_gen_fn read;
        swd_gen_fn write;
        assert(swd_gen_build(&config, &read, &write));
        // Entries carry the Thumb bit.
        printf("%u %u %d ", (uint32_t)((uintptr_t)read - 1U) - SWD_GEN_BASE, (uint32_t)((uintptr_t)write - 1U) - SWD_GEN_BASE,
               swd_gen_info.masked);
        for (uint32_t i = 0U; i < swd_gen_info.code_bytes; i++) {
            printf("%02x", ((const uint8_t*)(uintptr_t)SWD_GEN_BASE)[i]);
        }
        printf("\n");
    }
    return 0;
}
