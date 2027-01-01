/** IEEE 1149.7 (cJTAG) support, OScan1, OScan2, OScan5 and OScan6 formats.
 *
 * The interface is revision 0.4 of the cJTAG extension proposed for CMSIS-DAP (CMSIS-DAP#8):
 * DAP_Connect(3) for cJTAG's pins, and DAP_JTAG_Format, DAP_JTAG_Escape and DAP_JTAG_IdleClock at
 * vendor IDs until ARM assigns them. The host drives the target's activation itself: escapes, and raw
 * TMSC bits through DAP_SWJ_Sequence. A probe cannot tell from the wire whether a target speaks JTAG
 * or cJTAG, so nothing here guesses.
 */
#ifndef CJTAG_H
#define CJTAG_H

#include <stdbool.h>
#include <stdint.h>

/** Scan formats, numbered as the standard's SCNFMT register and its STFMT command number them. */
#define CJTAG_OSCAN1 9U
#define CJTAG_OSCAN2 10U
#define CJTAG_OSCAN5 13U
#define CJTAG_OSCAN6 14U
/** The formats this probe frames, bit n for SCNFMT n: the proposal's DAP_Info 0xF2. */
#define CJTAG_FORMATS \
    ((1UL << CJTAG_OSCAN1) | (1UL << CJTAG_OSCAN2) | (1UL << CJTAG_OSCAN5) | (1UL << CJTAG_OSCAN6))
/** DAP_Connect's port for cJTAG, as the proposal numbers it. */
#define CJTAG_PORT 3U

#ifdef SWD_ONLY
static inline bool cJTAG_Active(void) { return false; }
static inline bool cJTAG_Connected(void) { return false; }
#else
/** DAP_JTAG_Format: the format port 3 frames in, SCNFMT 9, 10, 13 or 14. Taken on any connection or
 * none, and kept across DAP_Connect and DAP_Disconnect; OScan1 at power-up. Moves no pin. Restates the
 * tracked TAP as Run-Test/Idle after a frame outside Shift, so a host sends it again after anything
 * that moved the target's TAP outside frames. On a live port-3 connection the next frame takes the
 * new format. False, and nothing changed, for any other value. */
bool cJTAG_Select(uint32_t format);
/** DAP_JTAG_IdleClock: the level TCK or TCKC rests at after the commands that clock JTAG or cJTAG, and
 * the level DAP_Connect sets it to. 1 at power-up and after every DAP_Disconnect. Moves no pin. False,
 * and nothing changed, for a level other than 0 or 1. */
bool cJTAG_SetIdleClock(uint32_t level);
/** The idle clock level, 0 or 1. */
uint32_t cJTAG_IdleClock(void);
/** DAP_Connect(2) or (3) in a product image: JTAG's pins, or cJTAG's with TMSC let go, TCK set
 * straight to the idle clock level. From one to the other on a live connection only the TMS and TDI
 * drivers change, and TCK goes to the idle level only if an escape left it elsewhere. */
void cJTAG_Connect(uint32_t port);
/** DAP_Disconnect: framing stops, and the idle clock level goes back to 1. */
void cJTAG_Disconnect(void);

/** DAP_JTAG_Escape, on port 2 or 3: `edges` TMSC transitions in one TCKC high phase. For 2 to 7 edges
 * TMSC goes to `level` a quarter period after the fall that starts the escape and a half period
 * before the rise. For 8 or more, a reset, the probe lets go of TMSC before that fall and drives
 * `level` a period after the rise, so a target driving it has let go. Each edge and the fall come
 * one TCKC period after the one before (1149.7 10.4.2 c), at whatever clock the host set, then a
 * quarter period's wait, since the target counts the period as a bit. Ends with TCKC low, whatever
 * the idle clock level; framing is untouched. */
void cJTAG_Escape(uint32_t edges, uint32_t level);
/** DAP_SWJ_Sequence on port 2 or 3: `count` raw TCK periods, TMS from `bits` least significant bit
 * first. Each starts with the fall, and TMS moves only while TCK is low: on port 3 a quarter period
 * after the fall, on port 2 right after it. Ends at the idle clock level. Moves no tracked state: the
 * target takes these as raw packets. */
void cJTAG_Clock(uint32_t count, const uint8_t* bits);
/** Port 2's last raw bit waits for its fall: raw output left TCK high, at idle clock level 1. A
 * target sampling on the falling edge takes the bit on that fall, and JTAG's first clock would move
 * TMS before it. Every command, SWD's included, tests this first, so it stays one load. */
extern bool cjtag_raw_pending;
/** Before a command clocks JTAG with cjtag_raw_pending set: makes the fall first. */
void cJTAG_FinishRaw(void);

/** TAP controller states, in 1149.1's order. */
enum cjtag_tap {
    CJTAG_TAP_RESET,
    CJTAG_TAP_IDLE,
    CJTAG_TAP_SELECT_DR,
    CJTAG_TAP_CAPTURE_DR,
    CJTAG_TAP_SHIFT_DR,
    CJTAG_TAP_EXIT1_DR,
    CJTAG_TAP_PAUSE_DR,
    CJTAG_TAP_EXIT2_DR,
    CJTAG_TAP_UPDATE_DR,
    CJTAG_TAP_SELECT_IR,
    CJTAG_TAP_CAPTURE_IR,
    CJTAG_TAP_SHIFT_IR,
    CJTAG_TAP_EXIT1_IR,
    CJTAG_TAP_PAUSE_IR,
    CJTAG_TAP_EXIT2_IR,
    CJTAG_TAP_UPDATE_IR,
    CJTAG_TAP_STATES
};

/** Whether the TAP is being driven over cJTAG rather than JTAG: connected on port 3. */
bool cJTAG_Active(void);
/** Whether DAP_Connect opened port 2 or 3. */
bool cJTAG_Connected(void);

/** The scan format port 3 frames in, CJTAG_OSCAN1, _OSCAN2, _OSCAN5 or _OSCAN6. */
uint32_t cJTAG_Format(void);

/** OScan2's, OScan5's and OScan6's frames depend on the TAP state the frame is clocked in, so the probe
 * follows the TAP from the TMS it sends. Every frame in those formats has to go through
 * cJTAG_TapClock, or the next frame takes the wrong shape and the target loses the frame
 * boundaries. A clock the probe does not frame -- DAP_SWD_Sequence, DAP_SWJ_Pins, raw
 * DAP_SWJ_Sequence, DAP_JTAG_Escape, anything on port 2 -- moves the target's TAP and not this one, so
 * a host that sends one restates Run-Test/Idle with DAP_JTAG_Format again. */
uint32_t cJTAG_Tap(void);
/** Moves the tracked TAP by one clock with TMS `tms`, returning whether that clock was in a Shift
 * state, which decides that frame's shape in OScan2, OScan5 and OScan6. */
bool cJTAG_TapClock(uint32_t tms);
/** Whether the clock cJTAG_TapClock last moved was the first in a Shift state after one outside it,
 * which in OScan6 carries a PAD packet between nTDI and TDO (1149.7 rule 25.4.2 g). */
bool cJTAG_TapEntered(void);
/** Whether the tracked TAP is in Shift-DR or Shift-IR, which decides the next frame's shape. */
bool cJTAG_TapShift(void);

/** DAP_Connect to port 1, which ends port 3's framing. Sends no TCKC period. */
void cJTAG_Deactivate(void);

#endif

#endif
