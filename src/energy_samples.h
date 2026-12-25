#ifndef ENERGY_SAMPLES_H
#define ENERGY_SAMPLES_H

#include <stdbool.h>
#include <stdint.h>

/** Current-channel codes against the current through the shunt, in increasing order. */
typedef struct {
    uint16_t code[4];
    uint32_t current_na[4];
    uint32_t slope_na_per_code_q16[3];
    uint8_t count;
} energy_calibration_t;

/** R73 and R75, the voltage channel's divider, sit on the target side of the shunts (BOARDS.md), so
 *  their current is in every current reading: 5 uA at 3.3 V. */
#define ENERGY_DIVIDER_OHMS 660000U

typedef enum : uint8_t {
    ENERGY_EXPECT_VOLTAGE,
    ENERGY_EXPECT_CURRENT,
    ENERGY_EXPECT_RANGE,
    ENERGY_EXPECT_ANALOG,
} energy_sample_phase_t;

typedef struct {
    energy_sample_phase_t phase;
    uint16_t voltage;
    uint16_t current;
    uint16_t last_voltage;
    uint16_t last_current;
    uint16_t last_range;
    uint32_t sequence;
    bool have_sample;
    /** With the analog input: the range of a sample still waiting for it, and the last sample's code. */
    uint16_t range;
    uint16_t last_analog;
} energy_sample_decoder_t;

typedef struct {
    uint64_t pj;
    uint64_t pairs;
    uint32_t fraction_q32;
    /** Power summed since the last energy_total_fold, in picowatts. Under 2^54 for a batch: a
     *  ring of pairs, each under 2^45. */
    uint64_t pending_pw;
    /** Pairs summed since the last energy_total_fold, which adds them to `pairs`. */
    uint32_t pending_pairs;
} energy_total_t;

static inline bool energy_sample_feed(energy_sample_decoder_t* decoder, uint32_t result) {
    if ((result & 0x80000000U) == 0U || ((result >> 16U) & 15U) != 7U) {
        return false;
    }
    uint32_t const command = (result >> 24U) & 15U;
    // Command 1 converts the voltage and the current at once and leaves the voltage's result first
    // (src/target_sense.c, configure_pair_command); command 2, the range state, ends the pair. Only
    // the order tells the two command 1 results apart, so a range that ends a pair not seen whole
    // drops it, and the next one starts afresh.
    if (command == 1U && decoder->phase == ENERGY_EXPECT_CURRENT) {
        decoder->current = (uint16_t)result;
        decoder->phase = ENERGY_EXPECT_RANGE;
    } else if (command == 1U) {
        decoder->voltage = (uint16_t)result;
        decoder->phase = ENERGY_EXPECT_CURRENT;
    } else if (command == 2U && decoder->phase == ENERGY_EXPECT_RANGE) {
        decoder->last_voltage = decoder->voltage;
        decoder->last_current = decoder->current;
        decoder->last_range = (uint16_t)result;
        decoder->sequence++;
        decoder->have_sample = true;
        decoder->phase = ENERGY_EXPECT_VOLTAGE;
        return true;
    } else if (command == 2U) {
        decoder->phase = ENERGY_EXPECT_VOLTAGE;
    }
    return false;
}

/** energy_sample_feed for a capture with the analog input, whose result, command 3's, comes after the
 *  range and ends the sample. One that comes out of turn drops the sample, as a range does. */
static inline bool energy_sample_feed_analog(energy_sample_decoder_t* decoder, uint32_t result) {
    uint32_t const source = (result >> 16U) & 0x8F0FU; // valid, the command and the trigger
    if (source == 0x8207U && decoder->phase == ENERGY_EXPECT_RANGE) {
        decoder->range = (uint16_t)result;
        decoder->phase = ENERGY_EXPECT_ANALOG;
        return false;
    }
    if (source == 0x8307U && decoder->phase == ENERGY_EXPECT_ANALOG) {
        decoder->last_analog = (uint16_t)result;
        decoder->phase = ENERGY_EXPECT_RANGE;
        return energy_sample_feed(decoder, 0x82070000U | decoder->range);
    }
    if (source == 0x8307U) {
        decoder->phase = ENERGY_EXPECT_VOLTAGE;
        return false;
    }
    return energy_sample_feed(decoder, result);
}

static inline uint32_t energy_shunt_na(uint16_t code, const energy_calibration_t* calibration) {
    // At most the four points a table holds, whatever count says: CPU 0's interrupt runs this on a
    // copy CPU 1 wrote.
    uint32_t const count = calibration->count < 4U ? calibration->count : 4U;
    uint32_t segment = 0U;
    while ((segment + 2U) < count && code >= calibration->code[segment + 1U]) {
        segment++;
    }
    int64_t const code_delta = (int32_t)code - calibration->code[segment];
    int64_t const correction = code_delta * calibration->slope_na_per_code_q16[segment] / 65536;
    int64_t const current = calibration->current_na[segment] + correction;
    return current <= 0 ? 0U : current > UINT32_MAX ? UINT32_MAX : (uint32_t)current;
}

/** Nanoamps per millivolt through the divider, Q16. A multiply, because this runs per sample. */
#define ENERGY_DIVIDER_NA_PER_MV_Q16 ((uint32_t)((UINT64_C(65536000000) + ENERGY_DIVIDER_OHMS / 2U) / ENERGY_DIVIDER_OHMS))

/** The target's current: the shunt's, less the divider's. */
static inline uint32_t energy_target_na(uint32_t shunt_na, uint32_t voltage_mv) {
    uint32_t const divider_na = (uint32_t)(((uint64_t)voltage_mv * ENERGY_DIVIDER_NA_PER_MV_Q16) >> 16U);
    return shunt_na <= divider_na ? 0U : shunt_na - divider_na;
}

/** Adds power_pw times scale_q32 / 2^32 picojoules, carrying the fraction exactly. scale_q32 is
 *  floor(2^32 / sample_rate), with a rate of at least one sample/s. */
static inline void energy_total_carry(energy_total_t* total, uint64_t power_pw, uint64_t scale_q32) {
    uint64_t const low = (uint64_t)(uint32_t)power_pw * scale_q32;
    uint64_t increment = (power_pw >> 32U) * scale_q32 + (low >> 32U);
    uint32_t const previous = total->fraction_q32;
    total->fraction_q32 += (uint32_t)low;
    increment += total->fraction_q32 < previous;
    total->pj = UINT64_MAX - total->pj < increment ? UINT64_MAX : total->pj + increment;
}

/** Adds one sample's power to the batch's sum; energy_total_fold turns the sum into energy and
 *  counts the batch's pairs. The carry is exact, so the total comes out as adding each sample's
 *  power at once gives it (tools/energy_samples_test.c), with one multiply a batch rather than a
 *  sample. */
static inline void energy_total_sum(energy_total_t* total, uint64_t power_pw) {
    total->pending_pw += power_pw;
    total->pending_pairs++;
}

static inline void energy_total_fold(energy_total_t* total, uint64_t scale_q32) {
    energy_total_carry(total, total->pending_pw, scale_q32);
    total->pairs = UINT64_MAX - total->pairs < total->pending_pairs ? UINT64_MAX : total->pairs + total->pending_pairs;
    total->pending_pw = 0U;
    total->pending_pairs = 0U;
}

#endif
