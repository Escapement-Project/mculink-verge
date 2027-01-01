/** Verge's own probe design, for the Pico SDK: an RP2354A, with 2 MB of flash in the package. The pins
 *  are src/rp2350/board.h's. */
#ifndef BOARDS_VERGE_RP2350_H
#define BOARDS_VERGE_RP2350_H

pico_board_cmake_set(PICO_PLATFORM, rp2350)

#define PICO_RP2350A 1
#define PICO_BOOT_STAGE2_CHOOSE_W25Q080 1

// A crystal can take longer to start than the SDK's 1 ms, and the chip would then run on a clock that
// isn't there yet. This is 64 ms, once, before USB.
#ifndef PICO_XOSC_STARTUP_DELAY_MULTIPLIER
#define PICO_XOSC_STARTUP_DELAY_MULTIPLIER 64
#endif

pico_board_cmake_set_default(PICO_FLASH_SIZE_BYTES, (2 * 1024 * 1024))
#ifndef PICO_FLASH_SIZE_BYTES
#define PICO_FLASH_SIZE_BYTES (2 * 1024 * 1024)
#endif

pico_board_cmake_set_default(PICO_RP2350_A2_SUPPORTED, 1)
#ifndef PICO_RP2350_A2_SUPPORTED
#define PICO_RP2350_A2_SUPPORTED 1
#endif

#endif
