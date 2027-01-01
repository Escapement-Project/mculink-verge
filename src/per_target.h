/** State that belongs to one target, on a probe with more than one.
 *
 * The command code keeps one set, as on a probe with one target. Each file that has such state lists
 * it in a table, and src/rp2350/target.c swaps what the tables name when the probe moves to the other
 * target.
 */
#ifndef PER_TARGET_H
#define PER_TARGET_H

#include <stddef.h>

struct per_target {
    void* at;
    size_t size;
};

#define PER_TARGET(object) {&(object), sizeof(object)}
/** Ends a table. */
#define PER_TARGET_END {NULL, 0U}

/** src/swd_gen.c and src/swd_sweep.c. */
extern const struct per_target swd_gen_per_target[];
extern const struct per_target swd_sweep_per_target[];

#endif
