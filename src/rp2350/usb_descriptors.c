/** USB descriptors for Verge's own probe design: a CMSIS-DAP v2 interface and a console for each target.
 *
 * A debugger takes each CMSIS-DAP interface for a target of its own, so a board without target 2 leaves
 * out that interface and its console.
 */
#include <string.h>

#include "pico/unique_id.h"
#include "tusb.h"

#include "DAP_config.h"

#include "ms_os_20.h"
#include "probe.h"
#include "reboot_usb.h"
#include "target.h"

/** pid.codes' ID for private testing, until the design has one of its own. An image with it is not for
 *  anyone else's probe. */
#define USB_VID 0x1209
#define USB_PID 0x0001

enum {
    STRID_LANGUAGE,
    STRID_VENDOR,
    STRID_PRODUCT,
    STRID_SERIAL,
    STRID_DAP_1,
    STRID_DAP_2,
    STRID_CONSOLE_1,
    STRID_CONSOLE_2,
};

/** Windows keeps what it learnt about a device by VID, PID and bcdDevice, so a board with both targets
 *  has another than a board with one. */
uint8_t const* tud_descriptor_device_cb(void) {
    static tusb_desc_device_t device = {
        .bLength = sizeof(tusb_desc_device_t),
        .bDescriptorType = TUSB_DESC_DEVICE,
        // 2.1 makes the host ask for the BOS, which binds WinUSB to the CMSIS-DAP interfaces.
        .bcdUSB = 0x0210,
        .bDeviceClass = TUSB_CLASS_MISC,
        .bDeviceSubClass = MISC_SUBCLASS_COMMON,
        .bDeviceProtocol = MISC_PROTOCOL_IAD,
        .bMaxPacketSize0 = CFG_TUD_ENDPOINT0_SIZE,
        .idVendor = USB_VID,
        .idProduct = USB_PID,
        .iManufacturer = STRID_VENDOR,
        .iProduct = STRID_PRODUCT,
        .iSerialNumber = STRID_SERIAL,
        .bNumConfigurations = 1,
    };
    device.bcdDevice = (uint16_t)(0x0100U | target_count());
    return (uint8_t const*)&device;
}

/** The CMSIS-DAP interfaces come first, so their numbers are the targets': TinyUSB numbers its vendor
 *  instances in this order too. */
#define CONFIG_LEN (TUD_CONFIG_DESC_LEN + TARGETS * (TUD_VENDOR_DESC_LEN + TUD_CDC_DESC_LEN))
#define EP_IN(number) (uint8_t)(0x80U | (number))

uint8_t const* tud_descriptor_configuration_cb(uint8_t index) {
    (void)index;
    static uint8_t config[CONFIG_LEN];
    uint8_t const count = (uint8_t)target_count();
    uint8_t* out = config + TUD_CONFIG_DESC_LEN;
    for (uint8_t t = 0U; t < count; t++) {
        uint8_t const ep = (uint8_t)(1U + t);
        uint8_t const dap[] = {TUD_VENDOR_DESCRIPTOR(t, (uint8_t)(STRID_DAP_1 + t), ep, EP_IN(ep), DAP_PACKET_SIZE)};
        memcpy(out, dap, sizeof dap);
        out += sizeof dap;
    }
    for (uint8_t t = 0U; t < count; t++) {
        uint8_t const itf = (uint8_t)(count + (2U * t));
        uint8_t const notify = (uint8_t)(3U + t);
        uint8_t const data = (uint8_t)(5U + t);
        uint8_t const console[] = {
            TUD_CDC_DESCRIPTOR(itf, (uint8_t)(STRID_CONSOLE_1 + t), EP_IN(notify), 8, data, EP_IN(data), CFG_TUD_CDC_EP_BUFSIZE)};
        memcpy(out, console, sizeof console);
        out += sizeof console;
    }
    uint8_t const header[] = {TUD_CONFIG_DESCRIPTOR(1, (uint8_t)(3U * count), 0, (uint16_t)(out - config), 0x00, 100)};
    memcpy(config, header, sizeof header);
    return config;
}

/* -- strings -------------------------------------------------------------------------------------- */

const char* serial_number(void) {
    static char serial[2U + (2U * PICO_UNIQUE_BOARD_ID_SIZE_BYTES) + 1U];
    if (serial[0] == '\0') {
        pico_get_unique_board_id_string(serial + 2, sizeof serial - 2U);
        serial[1] = 'V';
        serial[0] = 'E';
    }
    return serial;
}

const char* product_name(void) { return target_count() == 1U ? "Verge CMSIS-DAP, one target" : "Verge CMSIS-DAP, two targets"; }

uint16_t const* tud_descriptor_string_cb(uint8_t index, uint16_t langid) {
    (void)langid;
    static uint16_t buffer[32];
    char const* text;
    switch (index) {
    case STRID_LANGUAGE:
        buffer[0] = (TUSB_DESC_STRING << 8U) | 4U;
        buffer[1] = 0x0409U;
        return buffer;
    case STRID_VENDOR: text = DAP_VENDOR_NAME; break;
    case STRID_PRODUCT: text = product_name(); break;
    case STRID_SERIAL: text = serial_number(); break;
    // Hosts find a CMSIS-DAP interface by this prefix.
    case STRID_DAP_1: text = "CMSIS-DAP v2 target 1"; break;
    case STRID_DAP_2: text = "CMSIS-DAP v2 target 2"; break;
    case STRID_CONSOLE_1: text = "Verge console 1"; break;
    case STRID_CONSOLE_2: text = "Verge console 2"; break;
    default: return NULL;
    }
    size_t const length = MIN(strlen(text), count_of(buffer) - 1U);
    for (size_t i = 0U; i < length; i++) {
        buffer[1U + i] = (uint8_t)text[i];
    }
    buffer[0] = (uint16_t)((TUSB_DESC_STRING << 8U) | (2U * length + 2U));
    return buffer;
}

/* -- WinUSB --------------------------------------------------------------------------------------- */

#define REQUEST_MICROSOFT 2U
/** CMSIS-DAP v2's DeviceInterfaceGUID, the same for both interfaces. */
static char const guid_cmsis_dap[] = "{CDB3B5AD-293B-4663-AA36-1AAE46463776}";
static_assert(sizeof guid_cmsis_dap - 1U == MS_OS_20_GUID_CHARS);

static uint8_t ms_os_20[MS_OS_20_SET_HEADER_LEN + MS_OS_20_CONFIGURATION_LEN + TARGETS * MS_OS_20_FUNCTION_LEN];

static uint16_t ms_os_20_build(void) {
    ms_os_20_binding_t bindings[TARGETS];
    for (uint8_t t = 0U; t < target_count(); t++) {
        bindings[t] = (ms_os_20_binding_t){t, guid_cmsis_dap};
    }
    return ms_os_20_set(ms_os_20, bindings, target_count());
}

uint8_t const* tud_descriptor_bos_cb(void) {
    static uint8_t bos[TUD_BOS_DESC_LEN + TUD_BOS_MICROSOFT_OS_DESC_LEN];
    uint8_t const filled[] = {
        TUD_BOS_DESCRIPTOR(sizeof bos, 1),
        TUD_BOS_MS_OS_20_DESCRIPTOR(ms_os_20_build(), REQUEST_MICROSOFT),
    };
    static_assert(sizeof filled == sizeof bos);
    memcpy(bos, filled, sizeof bos);
    return bos;
}

/* -- requests to the probe ------------------------------------------------------------------------ */

/** Core 1's record, as src/usb_descriptors.c answers it for the MCU-Link. The queues' view isn't here. */
static bool status_request(uint8_t rhport, uint8_t stage, tusb_control_request_t const* request) {
    if ((request->bmRequestType != 0xC0U) || (request->wValue != 0U) || (request->wIndex != 0U)) {
        return false;
    }
    if (stage != CONTROL_STAGE_SETUP) {
        return true;
    }
    // Core 1 writes `exception` last: with it set, what is read after it is complete.
    static dap_core1_status_t status;
    uint32_t const exception = probe.core1.exception;
    __dmb();
    status = probe.core1;
    status.exception = exception;
    return tud_control_xfer(rhport, request, &status, MIN((uint16_t)sizeof status, request->wLength));
}

static bool sample_request(uint8_t rhport, uint8_t stage, tusb_control_request_t const* request) {
    if ((request->bmRequestType != 0x40U) || (request->wValue != 0U) || (request->wIndex != 0U) || (request->wLength != 0U)) {
        return false;
    }
    if (stage == CONTROL_STAGE_SETUP) {
        return tud_control_status(rhport, request);
    }
    if (stage == CONTROL_STAGE_ACK) {
        core1_sample();
    }
    return true;
}

static bool restart(uint8_t rhport, uint8_t stage, tusb_control_request_t const* request) {
    if (!reboot_usb_control_request_valid(request->bmRequestType, request->bRequest, request->wValue, request->wIndex,
                                          request->wLength)) {
        return false;
    }
    if (stage == CONTROL_STAGE_SETUP) {
        return tud_control_status(rhport, request);
    }
    if (stage == CONTROL_STAGE_ACK) {
        restart_request((uint8_t)request->wValue);
    }
    return true;
}

static bool power_cycle_request(uint8_t rhport, uint8_t stage, tusb_control_request_t const* request) {
    if (request->wIndex != 0U) {
        return false;
    }
    if ((request->bmRequestType == 0xC0U) && (request->wValue == 0U) && (request->wLength >= 1U)) {
        static uint8_t state;
        state = probe.power_cycle;
        return (stage != CONTROL_STAGE_SETUP) || tud_control_xfer(rhport, request, &state, sizeof state);
    }
    if ((request->bmRequestType != 0x40U) || (request->wValue > 1U) || (request->wLength != 0U)) {
        return false;
    }
    // Asked for here and not once the request is over, so that the computer learns of a refusal.
    return (stage != CONTROL_STAGE_SETUP) || (power_cycle_ask(request->wValue == 1U) && tud_control_status(rhport, request));
}

bool tud_vendor_control_xfer_cb(uint8_t rhport, uint8_t stage, tusb_control_request_t const* request) {
    switch (request->bRequest) {
    case DAP_SHARED_CORE1_STATUS_REQUEST:
        return status_request(rhport, stage, request);
    case DAP_SHARED_CORE1_SAMPLE_REQUEST:
        return sample_request(rhport, stage, request);
    case POWER_CYCLE_REQUEST:
        return power_cycle_request(rhport, stage, request);
    case REBOOT_USB_VENDOR_REQUEST:
        return restart(rhport, stage, request);
    case REQUEST_MICROSOFT:
        if (stage != CONTROL_STAGE_SETUP) {
            return true;
        }
        return (request->wIndex == 7U) && tud_control_xfer(rhport, request, ms_os_20, ms_os_20_build());
    default:
        return stage != CONTROL_STAGE_SETUP;
    }
}
