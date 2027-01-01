# The image for Verge's own probe design, an RP2354A (src/rp2350/board.h). It shares the command code
# and the SWD generator with the MCU-Link's image, and nothing of its build: start-up, clocks and the
# link script are the Pico SDK's.
#
#     cmake -S src/rp2350 -B build-rp2350 -G Ninja && ninja -C build-rp2350
#
# PICO_SDK_PATH names the SDK, which the Nix shell sets. verge_rp2350.uf2 is the file to copy to the
# probe in its bootloader.
cmake_minimum_required(VERSION 3.20)

if(NOT DEFINED CMAKE_BUILD_TYPE OR CMAKE_BUILD_TYPE STREQUAL "")
  set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()
if(NOT DEFINED PICO_SDK_PATH AND NOT DEFINED ENV{PICO_SDK_PATH})
  message(FATAL_ERROR "Set PICO_SDK_PATH to the Pico SDK, 2.3 or later. The Nix shell does.")
endif()

set(VERGE ${CMAKE_CURRENT_SOURCE_DIR}/../..)
set(PICO_BOARD verge_rp2350)
# The one C library with an FPU that the Nix shell's toolchain has. Nothing here computes with it.
set(PICO_HARD_FLOAT_ABI 1 CACHE BOOL "" FORCE)
set(PICO_BOARD_HEADER_DIRS ${CMAKE_CURRENT_SOURCE_DIR}/boards)
if(DEFINED PICO_SDK_PATH)
  include(${PICO_SDK_PATH}/pico_sdk_init.cmake)
else()
  include($ENV{PICO_SDK_PATH}/pico_sdk_init.cmake)
endif()
project(verge_rp2350 C CXX ASM)
set(CMAKE_C_STANDARD 23)
pico_sdk_init()

add_executable(verge_rp2350)

set(FW_VERSION_HEADER ${CMAKE_CURRENT_BINARY_DIR}/generated/fw_version.h)
add_custom_target(fw_version ALL
  BYPRODUCTS ${FW_VERSION_HEADER}
  COMMAND ${CMAKE_COMMAND} -DSOURCE_DIR=${VERGE} -DOUTPUT=${FW_VERSION_HEADER} -P ${VERGE}/cmake/fw_version.cmake
  COMMENT "Resolving the firmware version"
  VERBATIM)
add_dependencies(verge_rp2350 fw_version)

set(DAP_SRC ${VERGE}/external/CMSIS-DAP/Firmware/Source)
set(TINYUSB ${VERGE}/external/tinyusb/src)
set(OURS
  main.c core1.c power_cycle.c target.c console.c led.c usb_descriptors.c
  ${VERGE}/src/dap_dispatch.c
  ${VERGE}/src/dap_vendor.c
  ${VERGE}/src/gen.c
  ${VERGE}/src/swd_dp.c
  ${VERGE}/src/swd_gen.c
  ${VERGE}/src/swd_sweep.c)
target_sources(verge_rp2350 PRIVATE
  ${OURS}
  ${DAP_SRC}/DAP.c
  ${DAP_SRC}/SW_DP.c
  ${TINYUSB}/tusb.c
  ${TINYUSB}/common/tusb_fifo.c
  ${TINYUSB}/device/usbd.c
  ${TINYUSB}/class/cdc/cdc_device.c
  ${TINYUSB}/class/vendor/vendor_device.c
  ${TINYUSB}/portable/raspberrypi/rp2040/dcd_rp2040.c
  ${TINYUSB}/portable/raspberrypi/rp2040/rp2040_usb.c)
target_include_directories(verge_rp2350 PRIVATE
  ${CMAKE_CURRENT_BINARY_DIR}/generated
  ${CMAKE_CURRENT_SOURCE_DIR}
  ${VERGE}/src
  ${VERGE}/external/CMSIS-DAP/Firmware/Include
  ${DAP_SRC}
  ${TINYUSB})

# Commands a host may have under way, one fewer than this. Eight is the most probe-rs takes, and over
# full speed's round trips each one counts.
set(REQUEST_SLOTS 8)
target_compile_definitions(verge_rp2350 PRIVATE
  PROBE_RP2350=1
  SWD_ONLY=1
  GENERATED_WIRE=1
  REQUEST_SLOTS=${REQUEST_SLOTS}U
  # Each core's stack has a 4 KB bank to itself.
  PICO_STACK_SIZE=0x1000
  PICO_CORE1_STACK_SIZE=0x1000
  # A failed assertion stops at a breakpoint, with no message to print.
  PICO_PANIC_FUNCTION=
  # Each target has a flag of its own, and the command code follows the selected one's.
  "DAP_TransferAbort=(*dap_transfer_abort_now)")

# As in the MCU-Link's build: src/dap_dispatch.c and src/swd_dp.c take these names over.
set_source_files_properties(${DAP_SRC}/SW_DP.c PROPERTIES COMPILE_DEFINITIONS "SWD_Transfer=arm_SWD_Transfer")
set_source_files_properties(${DAP_SRC}/DAP.c PROPERTIES COMPILE_DEFINITIONS
  "DAP_ProcessCommand=arm_DAP_ProcessCommand;DAP_ExecuteCommand=arm_DAP_ExecuteCommand")
set_source_files_properties(${OURS} PROPERTIES COMPILE_OPTIONS "-Wall;-Wextra;-Werror;-Wno-unused-parameter")

target_link_libraries(verge_rp2350 PRIVATE
  cmsis_core
  hardware_clocks
  hardware_dma
  hardware_exception
  hardware_gpio
  hardware_irq
  hardware_pwm
  hardware_resets
  hardware_timer
  hardware_uart
  pico_bootrom
  pico_multicore
  pico_runtime
  pico_standard_link
  pico_sync
  pico_unique_id)

# Everything runs from SRAM, so neither core ever waits for flash. The image gets SRAM0 to SRAM3. SRAM4
# to SRAM7 are the generated code's alone (src/swd_gen.h).
pico_set_binary_type(verge_rp2350 copy_to_ram)
target_link_options(verge_rp2350 PRIVATE "LINKER:--defsym=RAM_LENGTH=0x40000")
pico_add_uf2_output(verge_rp2350)
pico_add_bin_output(verge_rp2350)
