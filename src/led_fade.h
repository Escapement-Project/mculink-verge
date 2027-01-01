/** How an LED of Verge's fades and flickers, free of the timer that lights it (src/led.c,
 *  src/rp2350/led.c). Each runs these once a tick, and a tick is a PWM period, 2048 us.
 */
#ifndef LED_FADE_H
#define LED_FADE_H

#include <stdbool.h>
#include <stdint.h>

/** The PWM level that leaves an LED fully lit. Zero is dark. */
#define LED_FULL 2048U

/** Lightness runs 0 to this, in even steps of L*. */
#define LED_LIGHT 255U

/** One breath, as a shift of the tick: 2048 ticks, about four seconds. Twice the JTAG triangle,
 *  so the status LED's heartbeat is not mistaken for it. */
#define LED_BREATH_SHIFT 11U

/** How long a flicker inverts an LED, then how long it leaves it alone before activity can invert
 *  it again: 32 ticks, 65 ms each. Steady traffic flickers at 7.6 Hz. */
#define LED_FLICKER_TICKS 32U

typedef struct {
    uint8_t left;  // ticks of the flicker and the pause after it still to run
    bool again;    // activity during the pause, which starts the next flicker
} flicker_t;

/** CIE 1976 L*, 0 to 100 as lightness 0 to LED_LIGHT, to a PWM level. Luminance is
 *  ((L* + 16) / 116)^3, or L* / 903.3 at L* 8 and below. */
static inline uint32_t lightness_level(uint32_t lightness) {
    if (lightness * 100U <= 8U * LED_LIGHT) {
        uint32_t const scale = LED_LIGHT * 9033U;
        return ((lightness * 1000U * LED_FULL) + (scale / 2U)) / scale;
    }
    uint64_t const x = (lightness * 100U) + (16U * LED_LIGHT);
    uint64_t const scale = (uint64_t)116U * LED_LIGHT * 116U * LED_LIGHT * 116U * LED_LIGHT;
    return (uint32_t)(((x * x * x * LED_FULL) + (scale / 2U)) / scale);
}

/** Dark to light and back, starting dark: 2^shift ticks a round. */
static inline uint32_t triangle(uint32_t now, uint32_t shift) {
    uint32_t const half = 1U << (shift - 1U);
    uint32_t phase = now & ((half << 1) - 1U);
    if (phase >= half) {
        phase = (half << 1) - 1U - phase;
    }
    return phase >> (shift - 9U);
}

/** Take a flag another context sets. */
static inline bool take(volatile uint8_t* flag) {
    if (*flag == 0U) {
        return false;
    }
    *flag = 0U;
    return true;
}

/** `lightness`, inverted while a flicker runs. Activity starts one, unless one is already
 *  inverting: then it is the same burst. Activity in the pause after it starts the next once the
 *  pause is over, so a lone burst flickers once and steady traffic at an even rate. */
static inline uint32_t flicker(flicker_t* f, bool active, uint32_t lightness) {
    if (active && (f->left <= LED_FLICKER_TICKS)) {
        f->again = true;
    }
    if ((f->left == 0U) && f->again) {
        f->left = 2U * LED_FLICKER_TICKS;
        f->again = false;
    }
    bool const inverted = f->left > LED_FLICKER_TICKS;
    if (f->left != 0U) {
        f->left--;
    }
    if (!inverted) {
        return lightness;
    }
    return (lightness > (LED_LIGHT / 2U)) ? 0U : LED_LIGHT;
}

#endif
