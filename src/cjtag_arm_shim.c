/** The ARM reference build's cJTAG: Verge's vendor IDs on the port's DAP_JTAG_Format, DAP_JTAG_Escape
 * and DAP_JTAG_IdleClock from external/cmsis-dap-cjtag.patch, so the host tools, the emulator checks
 * and Verge's vendor IDs drive the cJTAG proposed for ARM's CMSIS-DAP. The port's DAP_Connect,
 * DAP_Disconnect and DAP_SWJ_Sequence handle port 3 themselves, and its JTAG_DP.c frames every JTAG
 * command; this only translates the requests. */
// DAP_config.h first: DAP.h reads the DAP_SWD and DAP_JTAG settings it defines, so a sorted
// include block that puts DAP.h ahead of it will not compile.
#include "DAP_config.h"

#include "DAP.h"
#include "cjtag.h"

extern uint32_t arm_DAP_ProcessCommand(const uint8_t* request, uint8_t* response);

static_assert(DAP_CJTAG != 0, "the ARM reference build turns ARM's cJTAG on (src/DAP_config.h)");
static_assert(DAP_PORT_CJTAG == CJTAG_PORT, "the port and Verge number cJTAG's DAP_Connect port alike");

bool cJTAG_Active(void) { return DAP_Data.debug_port == DAP_PORT_CJTAG; }

bool cJTAG_Connected(void) { return (DAP_Data.debug_port == DAP_PORT_JTAG) || cJTAG_Active(); }

uint32_t cJTAG_Format(void) { return DAP_Data.jtag_format; }

uint32_t cJTAG_IdleClock(void) { return DAP_Data.jtag_idle; }

/** The port's answer to `request`: DAP_OK or DAP_ERROR. */
static bool port_command(const uint8_t* request) {
    uint8_t response[2] = {0U};
    (void)arm_DAP_ProcessCommand(request, response);
    return response[1] == DAP_OK;
}

bool cJTAG_Select(uint32_t format) {
    uint8_t const request[] = {ID_DAP_JTAG_Format, (uint8_t)format};
    return port_command(request);
}

bool cJTAG_SetIdleClock(uint32_t level) {
    uint8_t const request[] = {ID_DAP_JTAG_IdleClock, (uint8_t)level};
    return port_command(request);
}

void cJTAG_Escape(uint32_t edges, uint32_t level) {
    uint8_t const request[] = {ID_DAP_JTAG_Escape, (uint8_t)edges, (uint8_t)level};
    (void)port_command(request);
}
