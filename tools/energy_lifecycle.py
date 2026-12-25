"""Longer linked-image capture sequences with an independent sample/energy oracle."""

import random

from cycles import RETURN_MAGIC
from energy_checks import capture_start
from unicorn.arm_const import UC_ARM_REG_PC


def check_sequences(c, setup, result, rate):
    # With the analog input (0x90 mode 16) a sample is four results rather than three.
    for seed, analog in ((19, 0), (811, 0), (19, 1), (811, 1)):
        rng = random.Random(seed)
        probe, dma, adc, put, get, local, written, feed, pause, total, hook = setup()
        results = 3 + analog
        words_a_sample = results + 6

        def new_session():
            local("next_inputs", analog)
            return capture_start(probe)

        if analog:
            c.check(new_session(), f"energy lifecycle seed={seed}: the start with the analog input failed")
        session_codes = []
        for turn in range(32):
            context = f"energy lifecycle seed={seed} analog={analog} turn={turn}"
            # Resume restarts the DMA position, while the IRQ completion counter remains global.
            if turn:
                c.check(probe.command(b"\x86\x01\x00")[1] == 0 and probe.energy.get("running", 1) == 1,
                        f"{context}: sense/resume failed")
            count = rng.randrange(1, 310)
            codes = [rng.randrange(1, 65536) for _ in range(count)]
            words = []
            for code in codes:
                words.extend((result(1, code), result(1, 1), result(2, 0), result(3, code ^ 0xFFFF))[:results] + (0,) * 6)
            partial = rng.randrange(results)
            next_code = rng.randrange(1, 65536)
            extra = [result(1, next_code), result(1, 1), result(2, 0), result(3, 1)][:results]
            words.extend(extra[:partial])
            pending = rng.choice((False, True))
            processed = 0
            # The size the last start picked for the rate, or the fixture's before the first.
            size = probe.energy.get("segment_words", 4)
            for segment in range(len(words) // size):
                feed(words[segment * size:(segment + 1) * size], segment * size)
                if pending and segment == len(words) // size - 1:
                    continue
                probe.integrate()
                processed += size
            tail = len(words) // size * size
            feed(words[tail:], tail)
            written(len(words), pending=pending and tail != 0)
            accounted = min(count, (processed + 6) // words_a_sample)
            total(session_codes + codes[:accounted])
            # Repeated observations must not consume the partial segment.
            for _ in range(rng.randrange(1, 4)):
                reply = probe.command(b"\x90\x01")
                c.check(reply[2] == 0, f"{context}: latest failed")
                total(session_codes + codes[:accounted])
            finish_fifo = partial and rng.choice((False, True))
            adc.fifo = extra[partial:] if finish_fifo else []
            expected = codes + ([next_code] if finish_fifo else [])
            pause()
            session_codes.extend(expected)
            total(session_codes)
            pause()
            total(session_codes)
            reply = probe.command(b"\x90\x03")
            c.check(reply[2] == 0 and int.from_bytes(reply[11:19], "little") == len(session_codes),
                    f"{context}: retained total reply differs")

            if turn % 7 == 6:
                # A fault freezes the old total across observations, stop and a rejected start.
                put("energy_dma_error", 1, 1)
                for payload in (b"\x90\x01", b"\x90\x03", b"\x90\x02"):
                    c.check(probe.command(payload)[2] == 7, f"{context}: sticky fault lost")
                    total(session_codes)
                c.check(probe.command(b"\x90\x00\x00\x00\x00\x00")[2] == 4,
                        f"{context}: bad-rate start accepted")
                total(session_codes)
                local("requested_rate_hz", rate)
                c.check(new_session(), f"{context}: recovery start failed")
                session_codes = []
                total(session_codes)
                written(0)
                pause()
            elif turn % 5 == 4:
                # A new session clears the totals only once CPU 0 has taken the state back.
                c.check(new_session(), f"{context}: new session failed")
                session_codes = []
                total(session_codes)
                written(0)
                pause()
            c.check(probe.uc.reg_read(UC_ARM_REG_PC) == RETURN_MAGIC, f"{context}: call did not return")
            c.check(probe.energy.get("analog", 1) == analog, f"{context}: the capture's inputs changed")
        probe.uc.hook_del(hook)
    c.note("energy lifecycle sequences: two seeds, with the analog input and without, 32 capture/pause/resume rounds, pending segments, FIFO tails and fault recovery")
