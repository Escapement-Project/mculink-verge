#include <assert.h>
#include <stdint.h>

#include "energy_pairs.h"
#include "energy_samples.h"

/** The reference energy_total_sum and energy_total_fold are held to: one sample's power, in
 *  picowatts (millivolts times nanoamps), added at once. */
static void energy_total_add(energy_total_t* total, uint64_t power_pw, uint64_t scale_q32) {
    energy_total_carry(total, power_pw, scale_q32);
    if (total->pairs != UINT64_MAX) {
        total->pairs++;
    }
}

static uint32_t word(uint32_t command, uint16_t code) {
    return 0x80070000U | (command << 24U) | code;
}

/** 30 nA a code on the low range and 6000 on the high, so a blended code read high shows. */
static uint32_t nanoamps(uint16_t code, bool low) {
    return (uint32_t)code * (low ? 30U : 6000U);
}

static void feed_pair(struct energy_integration* energy, energy_total_t* total, uint16_t voltage, uint16_t current,
                      bool low) {
    energy_consume_result(energy, word(1U, voltage), total);
    energy_consume_result(energy, word(1U, current), total);
    energy_consume_result(energy, word(2U, low ? 65535U : 0U), total);
}

static void expect_pair(energy_total_t* total, uint16_t voltage, uint32_t shunt_na) {
    uint32_t const mv = energy_voltage_mv(voltage, 3300U);
    energy_total_add(total, (uint64_t)mv * energy_target_na(shunt_na, mv), 4194304U);
}

/** src/energy_pairs.h: a pair whose range differs from the one before takes the next pair's
 *  current, unless that pair switched too; a pair still waiting at a pause keeps its own. */
static void test_range_switches(void) {
    static struct energy_integration energy;
    energy.low_range = (energy_calibration_t){
        .code = {0U, 65535U}, .current_na = {0U, 30U * 65535U}, .slope_na_per_code_q16 = {30U << 16U}, .count = 2U};
    energy.high_range = (energy_calibration_t){
        .code = {0U, 65535U}, .current_na = {0U, 6000U * 65535U}, .slope_na_per_code_q16 = {6000U << 16U}, .count = 2U};
    energy.scale_q32 = 4194304U;
    energy.full_scale_mv = 3300U;
    energy.rearm_below_na = UINT32_MAX;
    energy.calibrated = true;
    energy.previous_low = true; // as a start leaves it
    energy_total_t total = {0};
    energy_total_t expected = {0};

    feed_pair(&energy, &total, 30000U, 50000U, true);
    expect_pair(&expected, 30000U, nanoamps(50000U, true));
    // Up, with a blended code: it takes the next pair's current. A fold here, with the pair held
    // across it, changes nothing: folds come at every batch's end.
    feed_pair(&energy, &total, 31000U, 59000U, false);
    assert(total.pairs + total.pending_pairs == 1U);
    energy_total_fold(&total, energy.scale_q32);
    feed_pair(&energy, &total, 32000U, 300U, false);
    expect_pair(&expected, 31000U, nanoamps(300U, false));
    expect_pair(&expected, 32000U, nanoamps(300U, false));
    // Down, then straight back up: the first keeps its own, the second takes the one after.
    feed_pair(&energy, &total, 33000U, 40000U, true);
    energy_total_fold(&total, energy.scale_q32);
    feed_pair(&energy, &total, 34000U, 59000U, false);
    feed_pair(&energy, &total, 35000U, 300U, false);
    expect_pair(&expected, 33000U, nanoamps(40000U, true));
    expect_pair(&expected, 34000U, nanoamps(300U, false));
    expect_pair(&expected, 35000U, nanoamps(300U, false));
    // Down on the last pair before a pause: its own reading.
    feed_pair(&energy, &total, 36000U, 20000U, true);
    assert(total.pairs + total.pending_pairs == 6U);
    energy_flush_held(&energy, &total);
    expect_pair(&expected, 36000U, nanoamps(20000U, true));
    energy_total_fold(&total, energy.scale_q32);
    assert(total.pairs == 7U && total.pj == expected.pj && total.fraction_q32 == expected.fraction_q32);
    energy_flush_held(&energy, &total);
    assert(total.pairs == 7U);
}

/** The weighted stand-in at an up-switch: the next pair's current less the previous pair's share;
 *  with no pair before it, the next pair's. A down-switch between pairs keeps its own. */
static void test_weighted_switches(void) {
    static struct energy_integration energy;
    energy.low_range = (energy_calibration_t){
        .code = {0U, 65535U}, .current_na = {0U, 30U * 65535U}, .slope_na_per_code_q16 = {30U << 16U}, .count = 2U};
    energy.high_range = (energy_calibration_t){
        .code = {0U, 65535U}, .current_na = {0U, 6000U * 65535U}, .slope_na_per_code_q16 = {6000U << 16U}, .count = 2U};
    energy.scale_q32 = 4194304U;
    energy.full_scale_mv = 3300U;
    energy.rearm_below_na = UINT32_MAX;
    energy.calibrated = true;
    energy.previous_low = true;
    energy.switch_weight_q16 = 16384U; // a quarter
    energy.rearm_between_pairs = true;
    energy_total_t total = {0};
    energy_total_t expected = {0};

    // The first pair is high: nothing before it, so the next pair's current.
    feed_pair(&energy, &total, 30000U, 59000U, false);
    feed_pair(&energy, &total, 30100U, 400U, false);
    expect_pair(&expected, 30000U, nanoamps(400U, false));
    expect_pair(&expected, 30100U, nanoamps(400U, false));
    // Down between pairs: its own reading, at once.
    feed_pair(&energy, &total, 31000U, 7000U, true);
    assert(total.pairs + total.pending_pairs == 3U && !energy.held);
    expect_pair(&expected, 31000U, nanoamps(7000U, true));
    feed_pair(&energy, &total, 31500U, 40000U, true);
    expect_pair(&expected, 31500U, nanoamps(40000U, true));
    // Up: three quarters of the next pair's current and a quarter of the one before, rounded.
    feed_pair(&energy, &total, 32000U, 59000U, false);
    feed_pair(&energy, &total, 33000U, 300U, false);
    uint64_t const mixed = ((uint64_t)nanoamps(300U, false) * 49152U + (uint64_t)nanoamps(40000U, true) * 16384U + 32768U) >> 16U;
    expect_pair(&expected, 32000U, (uint32_t)mixed);
    expect_pair(&expected, 33000U, nanoamps(300U, false));
    // A pause forgets the pair before: the next up-switch takes the next pair's current.
    energy_flush_held(&energy, &total);
    energy.previous_low = true;
    energy.previous_known = false;
    feed_pair(&energy, &total, 34000U, 59000U, false);
    feed_pair(&energy, &total, 35000U, 500U, false);
    expect_pair(&expected, 34000U, nanoamps(500U, false));
    expect_pair(&expected, 35000U, nanoamps(500U, false));
    // Without room between pairs, a down-switch takes the next pair's current again.
    energy.rearm_between_pairs = false;
    feed_pair(&energy, &total, 36000U, 3000U, true);
    feed_pair(&energy, &total, 37000U, 20000U, true);
    expect_pair(&expected, 36000U, nanoamps(20000U, true));
    expect_pair(&expected, 37000U, nanoamps(20000U, true));
    energy_total_fold(&total, energy.scale_q32);
    assert(total.pairs == 10U && total.pj == expected.pj && total.fraction_q32 == expected.fraction_q32);
    assert(energy_stand_in_na(UINT32_MAX, UINT32_MAX, 32768U) == UINT32_MAX);
    assert(energy_stand_in_na(1000U, 0U, 0U) == 1000U);
}

/** One segment of `pairs` high-range pairs at `code` (6000 nA a code), the first of them at
 *  `first` instead; returns whether it asks for the low range back. */
static bool high_segment(struct energy_integration* energy, energy_total_t* total, uint16_t first, uint16_t code,
                         uint32_t pairs) {
    for (uint32_t i = 0U; i < pairs; i++) {
        feed_pair(energy, total, 36000U, (i == 0U) ? first : code, false);
    }
    return energy_segment_rearm(energy);
}

/** High-range segments at `code` until one asks for the low range back: how many that took, or 0
 *  if none within 64. */
static uint32_t segments_to_rearm(struct energy_integration* energy, energy_total_t* total, uint16_t code) {
    for (uint32_t segments = 1U; segments <= 64U; segments++) {
        if (high_segment(energy, total, code, code, 8U)) {
            return segments;
        }
    }
    return 0U;
}

/** A re-arm, a low phase of `low` pairs, and the switch up with its recharge spike over the limit
 *  in the segment it ends; then segments_to_rearm. */
static uint32_t hunt_cycle(struct energy_integration* energy, energy_total_t* total, uint32_t low, uint16_t code) {
    for (uint32_t i = 0U; i < low; i++) {
        feed_pair(energy, total, 35000U, 60000U, true);
    }
    return high_segment(energy, total, 400U, code, 8U) ? 0U : segments_to_rearm(energy, total, code);
}

/** The backoff's state as a start leaves it, with the 350 mA setting's limit of 1.5 mA: 1.08 mA is
 *  in the band, 0.3 mA under it. The verdict on a short low phase is two pairs after the switch up. */
static void backoff_start(struct energy_integration* energy) {
    *energy = (struct energy_integration){0};
    energy->low_range = (energy_calibration_t){
        .code = {0U, 65535U}, .current_na = {0U, 30U * 65535U}, .slope_na_per_code_q16 = {30U << 16U}, .count = 2U};
    energy->high_range = (energy_calibration_t){
        .code = {0U, 65535U}, .current_na = {0U, 6000U * 65535U}, .slope_na_per_code_q16 = {6000U << 16U}, .count = 2U};
    energy->scale_q32 = 4194304U;
    energy->full_scale_mv = 3300U;
    energy->calibrated = true;
    energy->rearm_below_na = 1500000U;
    energy->band_from_na = 750000U;
    energy->short_low_pairs = 3U;
    energy->verdict_pairs = 2U;
    energy->hold_max_segments = 20U;
    energy->hold_segments = 1U;
}

/** The re-arm's backoff (src/energy_pairs.h): a low phase under three pairs after a re-arm from the
 *  band doubles the hold, to at most 20 segments, when the high range still reads the target in
 *  the band past the switch up's recharge; one of three resets it; under the band, one segment
 *  re-arms whatever the hold; a pair over the limit starts the count again. */
static void test_backoff(void) {
    static struct energy_integration energy;
    backoff_start(&energy);
    energy_total_t total = {0};
    uint16_t const band = 180U;  // 1.08 mA
    uint16_t const under = 50U;  // 0.3 mA
    uint16_t const over = 300U;  // 1.8 mA

    // A capture that starts in the band re-arms after one segment, as before the backoff.
    assert(high_segment(&energy, &total, band, band, 8U) && energy.rearmed_in_band);
    // Hunting: each low phase of one pair doubles the hold, up to its most.
    uint32_t const hunting[] = {2U, 4U, 8U, 16U, 20U, 20U};
    for (uint32_t i = 0U; i < sizeof(hunting) / sizeof(hunting[0]); i++) {
        assert(hunt_cycle(&energy, &total, 1U, band) == hunting[i]);
    }
    // Two pairs is still short; three holds, and the hold is 1 again at once.
    assert(hunt_cycle(&energy, &total, 2U, band) == 20U);
    assert(hunt_cycle(&energy, &total, 3U, band) == 1U && energy.hold_segments == 1U);
    assert(hunt_cycle(&energy, &total, 1U, band) == 2U);
    assert(hunt_cycle(&energy, &total, 1U, band) == 4U && energy.hold_segments == 4U);
    // Under the band, one segment re-arms whatever the hold (doubled to 8 by this low phase). A
    // short low phase after a re-arm from under the band doubles nothing.
    assert(hunt_cycle(&energy, &total, 1U, under) == 1U && !energy.rearmed_in_band && energy.hold_segments == 8U);
    assert(hunt_cycle(&energy, &total, 1U, under) == 1U && energy.hold_segments == 8U);
    // Back in the band after that, the hold is still 8.
    assert(hunt_cycle(&energy, &total, 1U, band) == 8U);
    // A pair over the limit partway starts the count again.
    assert(!high_segment(&energy, &total, band, band, 8U) && !high_segment(&energy, &total, band, band, 8U));
    assert(!high_segment(&energy, &total, over, band, 8U) && energy.clean_segments == 0U);
    assert(segments_to_rearm(&energy, &total, band) == 8U);
    // So does a segment that ends on the low range; the switch up after its one pair, a re-arm from
    // the band before it, doubles the hold.
    assert(!high_segment(&energy, &total, band, band, 8U) && !high_segment(&energy, &total, band, band, 8U));
    feed_pair(&energy, &total, 35000U, 60000U, true);
    assert(!energy_segment_rearm(&energy) && energy.clean_segments == 0U);
    assert(segments_to_rearm(&energy, &total, band) == 16U);
}

/** A re-arm from the band, a low phase of `low` pairs, then the switch up into `burst` pairs at
 *  `burst_code` before the target is back in the band; returns the segments the next re-arm took.
 *  The switch-up pair is the burst's first. */
static uint32_t burst_cycle(struct energy_integration* energy, energy_total_t* total, uint32_t low, uint32_t burst,
                            uint16_t burst_code, uint16_t band) {
    for (uint32_t i = 0U; i < low; i++) {
        feed_pair(energy, total, 35000U, 60000U, true);
    }
    for (uint32_t i = 0U; i < burst; i++) {
        feed_pair(energy, total, 36000U, burst_code, false);
    }
    (void)energy_segment_rearm(energy);
    return segments_to_rearm(energy, total, band);
}

/** A target that bursts over the limit right after each short low phase, as a slow rate's re-arm
 *  leaves one: the verdict reads the burst, so the hold stays at one segment. A burst that has
 *  ended by the verdict reads as the low range giving way, and so does a switch back down before
 *  the verdict. */
static void test_backoff_burst(void) {
    static struct energy_integration energy;
    backoff_start(&energy);
    energy_total_t total = {0};
    uint16_t const band = 180U;   // 1.08 mA
    uint16_t const burst = 1100U; // 6.6 mA
    assert(high_segment(&energy, &total, band, band, 8U) && energy.rearmed_in_band);
    for (uint32_t i = 0U; i < 6U; i++) {
        assert(burst_cycle(&energy, &total, 1U, 8U, burst, band) == 1U && energy.hold_segments == 1U);
    }
    // The verdict is the second high pair after the switch-up pair: a burst of two has ended there.
    assert(burst_cycle(&energy, &total, 1U, 3U, burst, band) == 1U && energy.hold_segments == 1U);
    assert(burst_cycle(&energy, &total, 1U, 2U, burst, band) == 2U && energy.hold_segments == 2U);
    // Back on the low range a pair after the switch up, before the verdict.
    feed_pair(&energy, &total, 35000U, 60000U, true);
    feed_pair(&energy, &total, 36000U, burst, false);
    assert(energy.verdict_in == 2U && energy.hold_segments == 2U);
    feed_pair(&energy, &total, 35000U, 60000U, true);
    assert(energy.verdict_in == 0U && energy.hold_segments == 4U);
    // A burst at a hold above one leaves the hold where it is.
    assert(!energy_segment_rearm(&energy));
    assert(segments_to_rearm(&energy, &total, band) == 4U && energy.rearmed_in_band);
    assert(burst_cycle(&energy, &total, 1U, 8U, burst, band) == 4U && energy.hold_segments == 4U);
}

/** At hold 1 a segment can end on a switch-up pair under the limit, before the verdict: it waits for
 *  the verdict, which doubles the hold before any re-arm is counted against it. */
static void test_backoff_verdict_across_segments(void) {
    static struct energy_integration energy;
    backoff_start(&energy);
    energy_total_t total = {0};
    uint16_t const band = 180U; // 1.08 mA
    assert(high_segment(&energy, &total, band, band, 8U) && energy.rearmed_in_band);
    feed_pair(&energy, &total, 35000U, 60000U, true);
    feed_pair(&energy, &total, 36000U, band, false);
    assert(!energy_segment_rearm(&energy) && energy.verdict_in == 2U && energy.hold_segments == 1U);
    assert(!high_segment(&energy, &total, band, band, 8U) && energy.hold_segments == 2U);
    assert(high_segment(&energy, &total, band, band, 8U));
}

/** Sample `i`'s results as a capture with the analog input leaves them. */
static uint32_t analog_word(uint32_t i, uint32_t position) {
    uint32_t const command = position < 2U ? 1U : position;
    return word(command, (uint16_t)(1000U * (position + 1U) + i));
}

/** With the analog input a sample ends at its result, and keeps the range before it. */
static void test_analog_samples(void) {
    energy_sample_decoder_t decoder = {0};
    for (uint32_t i = 0U; i < 3U; i++) {
        for (uint32_t position = 0U; position < 4U; position++) {
            assert(!energy_sample_feed_analog(&decoder, 0U));
            // The loop count (bits 23:20) and the reserved bits 30:28 say nothing about the order.
            uint32_t const other = i == 1U ? 0x70F00000U : 0U;
            assert(energy_sample_feed_analog(&decoder, analog_word(i, position) | other) == (position == 3U));
        }
        assert(decoder.sequence == i + 1U && decoder.have_sample);
        assert(decoder.last_voltage == 1000U + i && decoder.last_current == 2000U + i);
        assert(decoder.last_range == 3000U + i && decoder.last_analog == 4000U + i);
    }
}

/** One to three results in a row lost, from every position: the samples they belong to are dropped
 *  and no sample mixes two. The next whole one counts, except after a lost current, range and analog
 *  result: its voltage arrives where that current was due. */
static void test_analog_lost_results(void) {
    enum { SAMPLES = 6U, WORDS = 4U * SAMPLES };
    for (uint32_t lost = 1U; lost <= 3U; lost++) {
        for (uint32_t from = 0U; from + lost <= WORDS - 4U; from++) {
            energy_sample_decoder_t decoder = {0};
            uint32_t seen = 0U;
            for (uint32_t i = 0U; i < WORDS; i++) {
                if (i >= from && i < from + lost) {
                    continue;
                }
                if (energy_sample_feed_analog(&decoder, analog_word(i / 4U, i % 4U))) {
                    assert(decoder.last_voltage == 1000U + i / 4U && decoder.last_current == 2000U + i / 4U);
                    assert(decoder.last_range == 3000U + i / 4U && decoder.last_analog == 4000U + i / 4U);
                    seen |= 1UL << (i / 4U);
                }
            }
            uint32_t hit = 0U;
            for (uint32_t i = from; i < from + lost; i++) {
                hit |= 1UL << (i / 4U);
            }
            if (lost == 3U && from % 4U == 1U) {
                hit |= 1UL << (from / 4U + 1U);
            }
            assert(seen == (((1UL << SAMPLES) - 1U) & ~hit));
        }
    }
}

/** The analog input changes nothing in the energy: the same pairs with it and without it. */
static void test_analog_total(void) {
    static struct energy_integration with;
    static struct energy_integration without;
    energy_total_t totals[2] = {0};
    for (uint32_t on = 0U; on < 2U; on++) {
        struct energy_integration* const energy = on != 0U ? &with : &without;
        energy->low_range = (energy_calibration_t){
            .code = {0U, 65535U}, .current_na = {0U, 30U * 65535U}, .slope_na_per_code_q16 = {30U << 16U}, .count = 2U};
        energy->high_range = (energy_calibration_t){.code = {0U, 65535U},
                                                    .current_na = {0U, 6000U * 65535U},
                                                    .slope_na_per_code_q16 = {6000U << 16U},
                                                    .count = 2U};
        energy->scale_q32 = 4194304U;
        energy->full_scale_mv = 3300U;
        energy->rearm_below_na = UINT32_MAX;
        energy->calibrated = true;
        energy->previous_low = true;
        energy->analog = on != 0U;
        for (uint32_t i = 0U; i < 200U; i++) {
            feed_pair(energy, &totals[on], (uint16_t)(30000U + i), (uint16_t)(500U + 7U * i), (i / 5U) % 2U == 0U);
            if (on != 0U) {
                energy_consume_result(energy, word(3U, (uint16_t)(i * 321U)), &totals[on]);
                assert(energy->decoder.last_analog == (uint16_t)(i * 321U));
            }
            assert(energy->decoder.sequence == i + 1U);
        }
        energy_flush_held(energy, &totals[on]);
        energy_total_fold(&totals[on], energy->scale_q32);
    }
    assert(totals[0].pairs == 200U && totals[0].pairs == totals[1].pairs && totals[0].pj != 0U);
    assert(totals[0].pj == totals[1].pj && totals[0].fraction_q32 == totals[1].fraction_q32);
}

int main(void) {
    test_analog_samples();
    test_analog_lost_results();
    test_analog_total();
    test_range_switches();
    test_weighted_switches();
    test_backoff();
    test_backoff_burst();
    test_backoff_verdict_across_segments();
    energy_sample_decoder_t decoder = {0};
    for (uint32_t i = 0U; i < 4096U; i++) {
        assert(!energy_sample_feed(&decoder, 0U));
        assert(!energy_sample_feed(&decoder, 0x81000001U));
    }
    // A range with no pair before it, and a command the capture does not use, are not a sample.
    assert(!energy_sample_feed(&decoder, word(2U, 10U)));
    assert(!energy_sample_feed(&decoder, word(3U, 20U)));
    // Command 1's two results: the voltage, then the current.
    assert(!energy_sample_feed(&decoder, word(1U, 32768U)));
    assert(!energy_sample_feed(&decoder, 0U));
    assert(!energy_sample_feed(&decoder, word(1U, 123U)));
    assert(!energy_sample_feed(&decoder, word(3U, 7U)));
    assert(energy_sample_feed(&decoder, word(2U, 32768U)));
    assert(decoder.sequence == 1U && decoder.have_sample);
    assert(decoder.last_voltage == 32768U && decoder.last_current == 123U && decoder.last_range == 32768U);
    decoder.sequence = UINT32_MAX;
    assert(!energy_sample_feed(&decoder, word(1U, 1U)));
    decoder.phase = ENERGY_EXPECT_VOLTAGE;
    assert(!energy_sample_feed(&decoder, word(2U, 2U)));
    assert(!energy_sample_feed(&decoder, word(1U, 4U)));
    assert(!energy_sample_feed(&decoder, word(1U, 5U)));
    assert(energy_sample_feed(&decoder, word(2U, 6U)));
    assert(decoder.sequence == 0U && decoder.have_sample && decoder.last_voltage == 4U && decoder.last_current == 5U);
    // The end of a pair this decoder joined late: its current and range, then a whole pair.
    assert(!energy_sample_feed(&decoder, word(1U, 100U)));
    assert(!energy_sample_feed(&decoder, word(2U, 101U)));
    assert(!energy_sample_feed(&decoder, word(1U, 102U)));
    assert(!energy_sample_feed(&decoder, word(1U, 103U)));
    assert(energy_sample_feed(&decoder, word(2U, 104U)));
    assert(decoder.last_voltage == 102U && decoder.last_current == 103U && decoder.last_range == 104U);
    // A pair whose range was not seen: its successor's voltage starts afresh.
    assert(!energy_sample_feed(&decoder, word(1U, 7U)));
    assert(!energy_sample_feed(&decoder, word(1U, 8U)));
    assert(!energy_sample_feed(&decoder, word(1U, 9U)));
    assert(!energy_sample_feed(&decoder, word(1U, 10U)));
    assert(energy_sample_feed(&decoder, word(2U, 11U)));
    assert(decoder.last_voltage == 9U && decoder.last_current == 10U);

    energy_total_t total = {0};
    energy_total_add(&total, 3300U * 1000U, 4194304U);
    assert(total.pj == 3222U && total.fraction_q32 == 0xa8000000U && total.pairs == 1U);
    for (uint32_t i = 1U; i < 32U; i++) { energy_total_add(&total, 3300U * 1000U, 4194304U); }
    assert(total.pj == 103125U && total.fraction_q32 == 0U && total.pairs == 32U);
    total = (energy_total_t){0};
    energy_total_add(&total, 3300U * 1000U, 4294967U);
    assert(total.pj == 3299U && total.fraction_q32 == 0xfff11860U);
    uint64_t const prior = total.pj;
    energy_total_add(&total, 0U, 4294967U);
    assert(total.pj == prior && total.pairs == 2U);
    total = (energy_total_t){0};
    energy_total_add(&total, (uint64_t)UINT32_MAX * UINT32_MAX, UINT64_C(1) << 32U);
    assert(total.pj == (uint64_t)UINT32_MAX * UINT32_MAX && total.fraction_q32 == 0U);
    total = (energy_total_t){.pj = UINT64_MAX - 1U, .pairs = UINT64_MAX, .fraction_q32 = UINT32_MAX};
    energy_total_add(&total, 3300U * 1000U, 4194304U);
    assert(total.pj == UINT64_MAX && total.pairs == UINT64_MAX);

    energy_calibration_t const calibration = {
        .code = {10U, 20U, 30U}, .current_na = {0U, 1000U, 3000U},
        .slope_na_per_code_q16 = {100U * 65536U, 200U * 65536U}, .count = 3U,
    };
    assert(energy_shunt_na(0U, &calibration) == 0U);
    assert(energy_shunt_na(15U, &calibration) == 500U);
    assert(energy_shunt_na(20U, &calibration) == 1000U);
    assert(energy_shunt_na(25U, &calibration) == 2000U);
    assert(energy_shunt_na(35U, &calibration) == 4000U);
    energy_calibration_t const fractional = {
        .code = {10U, 20U}, .current_na = {1000U, 1005U},
        .slope_na_per_code_q16 = {32768U}, .count = 2U,
    };
    assert(energy_shunt_na(9U, &fractional) == 1000U);
    energy_calibration_t const large = {
        .code = {0U, 65535U}, .current_na = {UINT32_MAX - 1000U}, .slope_na_per_code_q16 = {UINT32_MAX},
        .count = 2U,
    };
    assert(energy_shunt_na(65535U, &large) == UINT32_MAX);
    // A count past the four points a table holds, as a faulting CPU 1 could leave in CPU 0's copy,
    // reads as four: the sanitizers fail an index past the arrays.
    energy_calibration_t full = {
        .code = {10U, 20U, 30U, 40U}, .current_na = {0U, 1000U, 3000U, 6000U},
        .slope_na_per_code_q16 = {100U * 65536U, 200U * 65536U, 300U * 65536U}, .count = 4U,
    };
    uint32_t const four = energy_shunt_na(65535U, &full);
    full.count = 255U;
    assert(energy_shunt_na(65535U, &full) == four);

    // The divider's current to within a nanoamp of mV * 1e6 / 660000, and never past the shunt's.
    for (uint32_t mv = 0U; mv <= 6600U; mv++) {
        uint64_t const exact_x660000 = (uint64_t)mv * 1000000U;
        uint32_t const divider = 2000000U - energy_target_na(2000000U, mv);
        assert((uint64_t)divider * 660000U <= exact_x660000 + 660000U &&
               exact_x660000 <= ((uint64_t)divider + 1U) * 660000U);
    }
    assert(energy_target_na(5000U, 3300U) == 0U);
    assert(energy_target_na(0U, 3300U) == 0U);
    assert(energy_target_na(1000000U, 1800U) == 997273U);

    uint32_t const rates[] = {1U, 10U, 1000U, 1024U, 100000U};
    uint32_t seed = 19U;
    for (uint32_t rate = 0U; rate < sizeof(rates) / sizeof(rates[0]); rate++) {
        total = (energy_total_t){0};
        __uint128_t exact = 0U;
        uint64_t const scale = (UINT64_C(1) << 32U) / rates[rate];
        for (uint32_t i = 0U; i < 200U; i++) {
            seed = seed * 1664525U + 1013904223U;
            uint32_t const voltage = seed;
            seed = seed * 1664525U + 1013904223U;
            uint32_t const current = seed;
            exact += (__uint128_t)voltage * current * scale;
            energy_total_add(&total, (uint64_t)voltage * current, scale);
            uint64_t const expected = exact >> 32U > UINT64_MAX ? UINT64_MAX : (uint64_t)(exact >> 32U);
            assert(total.pj == expected && total.fraction_q32 == (uint32_t)exact && total.pairs == i + 1U);
        }
    }
}
