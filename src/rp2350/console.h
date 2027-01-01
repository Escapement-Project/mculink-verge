/** A serial port for each target, between its UART and a USB CDC interface. Core 0's.
 *
 * Nothing here interrupts. DMA fills a ring from each receiver and sends what the host wrote, and the
 * loop moves bytes between those and TinyUSB. A host that doesn't read loses the oldest bytes.
 */
#ifndef CONSOLE_H
#define CONSOLE_H

#include <stdint.h>

void console_init(void);
/** Core 0's loop: moves target `t`'s bytes. */
void console_task(uint8_t t);

#endif
