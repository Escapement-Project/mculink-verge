#include "led.h"

#include "hardware/gpio.h"
#include "hardware/pwm.h"
#include "hardware/timer.h"

#include "led_fade.h"

#define TICK_US 2048U

void led_init(void) {
    gpio_set_function(LED_PIN, GPIO_FUNC_PWM);
    pwm_config config = pwm_get_default_config();
    pwm_config_set_wrap(&config, LED_FULL - 1U);
    pwm_config_set_clkdiv_int(&config, 64U); // about 1 kHz, clear of visible flicker
    pwm_init(pwm_gpio_to_slice_num(LED_PIN), &config, true);
}

void led_task(bool usb) {
    static uint32_t last;
    static uint32_t tick;
    static flicker_t activity;
    uint32_t const now = time_us_32();
    if ((now - last) < TICK_US) {
        return;
    }
    last = now;
    tick++;
    bool connected = false;
    for (uint32_t t = 0U; t < TARGETS; t++) {
        connected = connected || probe.led_connected[t];
    }
    uint32_t lightness = connected ? LED_LIGHT : triangle(tick, LED_BREATH_SHIFT);
    lightness = flicker(&activity, take(&probe.led_activity), lightness);
    pwm_set_gpio_level(LED_PIN, usb ? lightness_level(lightness) : 0U);
}
