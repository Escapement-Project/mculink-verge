cmake_minimum_required(VERSION 3.20)

# -O3, not the board support's -Os. What this firmware sells is the speed of a bit-banged clock,
# and the image is a small fraction of the part's flash. family_support.cmake forces MinSizeRel on
# an unset build type, so the choice has to be made before it is included.
if(NOT DEFINED CMAKE_BUILD_TYPE OR CMAKE_BUILD_TYPE STREQUAL "")
  set(CMAKE_BUILD_TYPE Release CACHE STRING "Build type" FORCE)
endif()

# The Nix shell's `clang` is nixpkgs' wrapper for host builds, which adds the host's C library and
# hardening flags. VERGE_CROSS_CLANG names the unwrapped clang the firmware builds with.
if(TOOLCHAIN STREQUAL "clang" AND NOT DEFINED CMAKE_C_COMPILER AND DEFINED ENV{VERGE_CROSS_CLANG})
  set(CMAKE_C_COMPILER $ENV{VERGE_CROSS_CLANG})
  get_filename_component(_cross_clang_dir $ENV{VERGE_CROSS_CLANG} DIRECTORY)
  set(CMAKE_CXX_COMPILER ${_cross_clang_dir}/clang++)
endif()

# TinyUSB's board support carries the toolchain file, startup code, linker script and clock setup
# for the MCU-Link, so the only board code here is the debug interface pin map.
include(${CMAKE_CURRENT_SOURCE_DIR}/external/tinyusb/hw/bsp/family_support.cmake)

# clang looks for the C library beside its own install, which holds only where a distribution puts
# both in /usr. Give it the arm-none-eabi GCC's sysroot, as the link takes that GCC's libraries.
if(TOOLCHAIN STREQUAL "clang" AND NOT CMAKE_SYSROOT)
  execute_process(COMMAND arm-none-eabi-gcc -print-sysroot
                  OUTPUT_VARIABLE CMAKE_SYSROOT OUTPUT_STRIP_TRAILING_WHITESPACE)
endif()

project(mculink_cjtag C CXX ASM)

# USB SRAM, which holds the packet buffers and dap_shared, is Device memory to both cores, and an
# unaligned access to it faults. So no compiler may emit one anywhere. In the flags rather than as
# a directory option: TinyUSB's board support replaces its library's compile options, and these
# also reach the link line, where LTO generates the code. The stream encoder's word store is the
# one exception, in assembly (src/energy_stream.h). tools/gate.py checks every compile and link.
string(APPEND CMAKE_C_FLAGS " -mno-unaligned-access")
string(APPEND CMAKE_CXX_FLAGS " -mno-unaligned-access")

# Link-time optimisation. family_support.cmake asks for it as well, but it gates on
# check_ipo_supported, which runs before project() has enabled a language and so always answers
# no. The probe cannot be repeated from here either: it builds a throwaway project against the
# same toolchain file, whose includes are relative paths out of the real one. So set it outright,
# behind a switch for bisecting a miscompilation.
option(LTO "Build with link-time optimisation" ON)
if(LTO)
  set(CMAKE_INTERPROCEDURAL_OPTIMIZATION TRUE)
endif()


# Generate the SWD and JTAG transfer paths at runtime into SRAMX, for the clock the host asks for
# (src/swd_gen.c, src/jtag_gen.c). A product image does, and carries no ARM transfer path. Off is
# the ARM reference, the wire tools/equiv.py holds the generated paths to: a test build, marked
# +armwire. It runs ARM's CMSIS-DAP as it ships, with cJTAG from external/cmsis-dap-cjtag.patch.
# Keep it simple: anything that needs to be fast belongs on the generated paths.
option(GENERATED_WIRE "Generate the SWD and JTAG transfer paths at runtime" ON)
# The two options GENERATED_WIRE replaced. Ignored, -DSWD_CODEGEN=OFF would build a product image.
if(DEFINED SWD_CODEGEN OR DEFINED JTAG_CODEGEN)
  message(FATAL_ERROR
    "SWD_CODEGEN and JTAG_CODEGEN are now one option, GENERATED_WIRE. Configure with "
    "-USWD_CODEGEN -UJTAG_CODEGEN, and -DGENERATED_WIRE=OFF for the ARM reference.")
endif()
# SWD and the consoles alone, for a probe whose board has nothing else: no JTAG or cJTAG, SWO, Verge
# Aux, DIO, target voltage or power, energy capture, SPI or I2C. Each of those answers as a command
# the probe doesn't have.
option(SWD_ONLY "Leave out everything but SWD and the consoles" OFF)
if(SWD_ONLY AND NOT GENERATED_WIRE)
  message(FATAL_ERROR "SWD_ONLY needs GENERATED_WIRE: the ARM reference is the whole firmware's")
endif()
if(SWD_ONLY AND CODE_LAB)
  message(FATAL_ERROR "CODE_LAB's instruments time every wire, so it cannot be built SWD_ONLY")
endif()
# Two bench instruments: vendor 0x88, which runs code the host sends, for the emulator's cost model
# (src/code_lab.c), and vendor 0x87, which places SWD's read sample (src/sample_probe.c).
option(CODE_LAB "Build the vendor 0x87 sample probe and 0x88 code lab" OFF)
# A test build that attaches at full speed, which needs no full-speed hub: `always` never chirps,
# as on a full-speed-only port; `first` skips the chirp on the first attach only, as a chirp that
# failed once. Never shipped; the version string carries it.
set(USB_FULL_SPEED_TEST "" CACHE STRING "Attach at full speed: always, first, or empty for neither")
set_property(CACHE USB_FULL_SPEED_TEST PROPERTY STRINGS "" always first)
if(NOT USB_FULL_SPEED_TEST MATCHES "^(always|first)?$")
  message(FATAL_ERROR "USB_FULL_SPEED_TEST is always, first, or empty, not ${USB_FULL_SPEED_TEST}")
endif()
# CPU 1's command code, the generators and the loops around the generated transfers run from SRAM
# (src/hot.h). At -O0 that code outgrows m_data, which also holds the stack, so refuse a Debug
# build here rather than leave the linker to report the overflow. LTO exists to bisect a
# miscompilation.
if(CMAKE_BUILD_TYPE STREQUAL "Debug")
  message(FATAL_ERROR
    "A Debug build does not fit: at -O0 CPU 1's code in SRAM outgrows m_data. Bisect a "
    "miscompilation with -DLTO=OFF instead.")
endif()

family_initialize_project(${PROJECT_NAME} ${CMAKE_CURRENT_LIST_DIR})

add_executable(${PROJECT_NAME})

# The build's identity, regenerated every build so it cannot go stale between a commit and a
# flash. Two units running different builds of ours are otherwise indistinguishable over USB.
# A build option that moves what goes on the wire away from the default is named in it too, or
# two images built from one commit answer alike.
set(FW_VERSION_HEADER ${CMAKE_CURRENT_BINARY_DIR}/generated/fw_version.h)
set(FW_VARIANT "")
if(NOT GENERATED_WIRE)
  string(APPEND FW_VARIANT "+armwire")
endif()
if(SWD_ONLY)
  string(APPEND FW_VARIANT "+swd")
endif()
if(CODE_LAB)
  string(APPEND FW_VARIANT "+lab")
endif()
if(NOT USB_FULL_SPEED_TEST STREQUAL "")
  string(APPEND FW_VARIANT "+fs-${USB_FULL_SPEED_TEST}")
endif()

add_custom_target(fw_version ALL
  BYPRODUCTS ${FW_VERSION_HEADER}
  COMMAND ${CMAKE_COMMAND}
    -DSOURCE_DIR=${CMAKE_CURRENT_SOURCE_DIR}
    -DOUTPUT=${FW_VERSION_HEADER}
    -DVARIANT=${FW_VARIANT}
    -P ${CMAKE_CURRENT_SOURCE_DIR}/cmake/fw_version.cmake
  COMMENT "Resolving the firmware version"
  VERBATIM
  )
add_dependencies(${PROJECT_NAME} fw_version)
target_include_directories(${PROJECT_NAME} PRIVATE ${CMAKE_CURRENT_BINARY_DIR}/generated)

set(DAP_TREE ${CMAKE_CURRENT_SOURCE_DIR}/external/CMSIS-DAP)
if(NOT GENERATED_WIRE)
  # The ARM reference build's cJTAG is the port proposed for ARM's CMSIS-DAP, applied to a staging
  # copy of the submodule's sources. Git must not find this repository from there: inside one, or
  # with GIT_DIR set, `git apply` takes its paths from elsewhere and patches nothing without a word,
  # so the result is checked too. A file then reaches the tree the build reads only when its content
  # changed: a reconfigure rebuilds nothing it need not, and a file the patch stops changing comes
  # back with a new time.
  find_package(Git REQUIRED)
  set(DAP_PATCH ${CMAKE_CURRENT_SOURCE_DIR}/external/cmsis-dap-cjtag.patch)
  set(DAP_STAGE ${CMAKE_CURRENT_BINARY_DIR}/cmsis-dap-cjtag-stage)
  set(DAP_PATCHED ${CMAKE_CURRENT_BINARY_DIR}/cmsis-dap-cjtag)
  file(GLOB DAP_FILES RELATIVE ${DAP_TREE} CONFIGURE_DEPENDS
       ${DAP_TREE}/Firmware/Include/* ${DAP_TREE}/Firmware/Source/*)
  file(REMOVE_RECURSE ${DAP_STAGE})
  file(COPY ${DAP_TREE}/Firmware/Include ${DAP_TREE}/Firmware/Source DESTINATION ${DAP_STAGE}/Firmware)
  execute_process(
    COMMAND ${CMAKE_COMMAND} -E env --unset=GIT_DIR --unset=GIT_WORK_TREE
            GIT_CEILING_DIRECTORIES=${CMAKE_CURRENT_BINARY_DIR}
            ${GIT_EXECUTABLE} apply --whitespace=nowarn ${DAP_PATCH}
    WORKING_DIRECTORY ${DAP_STAGE}
    RESULT_VARIABLE _applied
    ERROR_VARIABLE _apply_error)
  file(READ ${DAP_STAGE}/Firmware/Include/DAP.h _dap_h)
  if(NOT _applied EQUAL 0 OR NOT _dap_h MATCHES "ID_DAP_JTAG_Format")
    message(FATAL_ERROR "external/cmsis-dap-cjtag.patch does not apply to external/CMSIS-DAP:\n${_apply_error}")
  endif()
  foreach(_file ${DAP_FILES})
    configure_file(${DAP_STAGE}/${_file} ${DAP_PATCHED}/${_file} COPYONLY)
  endforeach()
  list(TRANSFORM DAP_FILES PREPEND ${DAP_TREE}/ OUTPUT_VARIABLE _dap_sources)
  set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS ${DAP_PATCH} ${_dap_sources})
  set(DAP_TREE ${DAP_PATCHED})
endif()
set(DAP_SRC ${DAP_TREE}/Firmware/Source)

# CPU 0's image: USB, the console and the way back to the bootloader. Every DAP command runs in
# CPU 1's image, which is built below and embedded here by src/core1_image.S.
if(SWD_ONLY)
  set(CORE0_BENCH_SOURCES "")
else()
  set(CORE0_BENCH_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/src/verge_aux.c
                          ${CMAKE_CURRENT_SOURCE_DIR}/src/dio_edges.c
                          ${CMAKE_CURRENT_SOURCE_DIR}/src/energy_stream.c
                          ${CMAKE_CURRENT_SOURCE_DIR}/src/energy_integration.c)
endif()
target_sources(${PROJECT_NAME} PRIVATE
  ${CMAKE_CURRENT_SOURCE_DIR}/src/main.c
  ${CORE0_BENCH_SOURCES}
  ${CMAKE_CURRENT_SOURCE_DIR}/src/dma0.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/core1_image.S
  ${CMAKE_CURRENT_SOURCE_DIR}/src/mem.S
  ${CMAKE_CURRENT_SOURCE_DIR}/src/usb_descriptors.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/ser_num.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/board_straps.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/board_clocks.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/reboot.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/usb_speed.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/led.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/vcom.c
  )

# CPU 1's image. CPU 1 has no FPU, no DSP extension and no MPU (LPC55S6x data sheet, section 7.4),
# so it is compiled for that core rather than CPU 0's.
set(CORE1 ${PROJECT_NAME}_core1)
add_executable(${CORE1})
add_dependencies(${CORE1} fw_version)
target_include_directories(${CORE1} PRIVATE ${CMAKE_CURRENT_BINARY_DIR}/generated)

if(CMAKE_C_COMPILER_ID STREQUAL "GNU")
  set(CORE1_CPU_FLAGS -mcpu=cortex-m33+nodsp+nofp -mfpu=auto -mfloat-abi=soft)
else()
  set(CORE1_CPU_FLAGS -mcpu=cortex-m33+nodsp+nofp -mfpu=none -mfloat-abi=soft)
endif()
# After the toolchain's CPU 0 flags on every command line, so these are the ones that count.
target_compile_options(${CORE1} PRIVATE ${CORE1_CPU_FLAGS} ${WARN_FLAGS_${CMAKE_C_COMPILER_ID}})
# An SPI master clocks its own transfers, so they always end: no budget, which the SDK would spend
# on the whole transfer and so cut a long slow one short. An I2C target can hold SCL low, so each
# of the SDK's waits keeps one, of at least 150 ms at 150 MHz.
target_compile_definitions(${CORE1} PRIVATE CPU_LPC55S69JBD64_cm33_core1 SPI_RETRY_TIMES=0U
                                             I2C_RETRY_TIMES=1000000U I2C_MASTER_TRANSMIT_IGNORE_LAST_NACK=0U)

set(MCUX_DRIVERS ${CMAKE_CURRENT_SOURCE_DIR}/external/tinyusb/hw/mcu/nxp/mcuxsdk-core/drivers)
if(NOT SWD_ONLY)
  target_sources(${CORE1} PRIVATE src/energy_identity.c)
endif()
set(LPC55_DEVICE ${CMAKE_CURRENT_SOURCE_DIR}/external/tinyusb/hw/mcu/nxp/mcux-devices-lpc/LPC5500)

# ARM's JTAG_DP.c, cJTAG included, is the ARM reference build's alone, behind Verge's vendor IDs
# (src/cjtag_arm_shim.c). Each keeps its place in the list: link order moves GCC's LTO output.
if(SWD_ONLY)
  set(SWD_DP_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/src/swd_dp.c)
  set(ARM_JTAG_SOURCES "")
  set(VERGE_CJTAG_SOURCES "")
elseif(GENERATED_WIRE)
  set(SWD_DP_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/src/swd_dp.c)
  set(ARM_JTAG_SOURCES "")
  set(VERGE_CJTAG_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/src/cjtag.c
                          ${CMAKE_CURRENT_SOURCE_DIR}/src/cjtag_dp.c)
else()
  set(SWD_DP_SOURCES "")
  set(ARM_JTAG_SOURCES ${DAP_SRC}/JTAG_DP.c)
  set(VERGE_CJTAG_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/src/cjtag_arm_shim.c)
  target_compile_definitions(${CORE1} PRIVATE ARM_CJTAG=1)
endif()
if(SWD_ONLY)
  set(CORE1_BENCH_SOURCES "")
  set(SWO_SOURCES "")
else()
  set(CORE1_BENCH_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/src/target_sense.c
                          ${CMAKE_CURRENT_SOURCE_DIR}/src/energy_monitor.c
                          ${CMAKE_CURRENT_SOURCE_DIR}/src/energy_stream.c
                          ${CMAKE_CURRENT_SOURCE_DIR}/src/target_power.c
                          ${CMAKE_CURRENT_SOURCE_DIR}/src/dio.c
                          ${CMAKE_CURRENT_SOURCE_DIR}/src/pro_bus.c
                          ${MCUX_DRIVERS}/lpadc/fsl_lpadc.c
                          ${MCUX_DRIVERS}/flexcomm/spi/fsl_spi.c
                          ${MCUX_DRIVERS}/flexcomm/fsl_flexcomm.c
                          ${MCUX_DRIVERS}/flexcomm/i2c/fsl_i2c.c)
  set(SWO_SOURCES ${CMAKE_CURRENT_SOURCE_DIR}/src/swo.c)
endif()
target_sources(${CORE1} PRIVATE
  ${CMAKE_CURRENT_SOURCE_DIR}/src/core1_start.S
  ${CMAKE_CURRENT_SOURCE_DIR}/src/core1_main.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/mem.S
  ${CMAKE_CURRENT_SOURCE_DIR}/src/board_pins.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/ser_num.c
  ${CORE1_BENCH_SOURCES}
  ${LPC55_DEVICE}/LPC55S69/drivers/fsl_clock.c
  ${LPC55_DEVICE}/LPC55S69/drivers/fsl_reset.c
  ${DAP_SRC}/DAP.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/dap_vendor.c
  ${VERGE_CJTAG_SOURCES}
  ${DAP_SRC}/SW_DP.c
  ${SWD_DP_SOURCES}
  ${CMAKE_CURRENT_SOURCE_DIR}/src/dap_dispatch.c
  ${ARM_JTAG_SOURCES}
  ${SWO_SOURCES}
  )

target_include_directories(${CORE1} PRIVATE
  ${MCUX_DRIVERS}/common
  ${MCUX_DRIVERS}/lpc_iocon
  ${MCUX_DRIVERS}/lpc_gpio
  ${MCUX_DRIVERS}/lpadc
  ${MCUX_DRIVERS}/flexcomm
  ${MCUX_DRIVERS}/flexcomm/spi
  ${MCUX_DRIVERS}/flexcomm/i2c
  ${LPC55_DEVICE}/LPC55S69
  ${LPC55_DEVICE}/LPC55S69/drivers
  ${LPC55_DEVICE}/periph
  ${CMAKE_CURRENT_SOURCE_DIR}/external/tinyusb/lib/CMSIS_6/CMSIS/Core/Include
  )

# Upstream sources compile as they ship. TinyUSB's example flags are far stricter than either ARM
# or NXP builds their code with, and carrying patches to make third-party files warning-clean would
# mean re-applying them at every version bump. Our own sources keep the full set.
set(UPSTREAM_RELAX
  -Wno-unused-variable
  -Wno-unused-but-set-variable
  -Wno-unused-parameter
  -Wno-missing-field-initializers
  -Wno-missing-braces
  -Wno-redundant-decls
  -Wno-sign-compare
  -Wno-cast-qual
  -Wno-cast-align
  )

set_source_files_properties(
  ${DAP_SRC}/DAP.c ${DAP_SRC}/SW_DP.c ${DAP_SRC}/JTAG_DP.c
  ${MCUX_DRIVERS}/flexcomm/spi/fsl_spi.c
  ${MCUX_DRIVERS}/flexcomm/fsl_flexcomm.c
  ${MCUX_DRIVERS}/flexcomm/i2c/fsl_i2c.c
  ${LPC55_DEVICE}/LPC55S69/drivers/fsl_clock.c
  ${LPC55_DEVICE}/LPC55S69/drivers/fsl_reset.c
  PROPERTIES COMPILE_OPTIONS "${UPSTREAM_RELAX}"
  )

# In a product image ARM's SWD_Transfer is renamed out of the way so src/swd_dp.c can own the
# name, for the generated route. The rest of SW_DP.c -- SWJ_Sequence and SWD_Sequence -- is still
# ARM's and still linked, so this is a replaced function rather than a replaced file.
if(GENERATED_WIRE)
  set_source_files_properties(${DAP_SRC}/SW_DP.c PROPERTIES COMPILE_DEFINITIONS
    "SWD_Transfer=arm_SWD_Transfer"
    )
endif()

# The two command entry points are renamed, so src/dap_dispatch.c can own them and, in a product
# image, send SWD transfers down the generated route in src/swd_dp.c. Everything else reaches ARM's
# processing unchanged.
set_source_files_properties(${DAP_SRC}/DAP.c PROPERTIES COMPILE_DEFINITIONS
  "DAP_ProcessCommand=arm_DAP_ProcessCommand;DAP_ExecuteCommand=arm_DAP_ExecuteCommand"
  )
set_source_files_properties(
  ${CMAKE_CURRENT_SOURCE_DIR}/src/swd_dp.c
  ${CMAKE_CURRENT_SOURCE_DIR}/src/dap_dispatch.c
  PROPERTIES COMPILE_OPTIONS "-funroll-loops"
  )

# Clang reaches for its own compiler-rt start files and runtime, which the distribution only
# builds for the host. This firmware brings its own reset handler and linker script, so there are
# no start files to want, and libgcc from the arm-none-eabi toolchain supplies the helpers.
if(CMAKE_C_COMPILER_ID MATCHES "Clang")
  # Clang's driver for a bare-metal arm target reaches for compiler-rt start files and libgloss,
  # neither of which the distribution builds for this triple. Everything needed is in the
  # arm-none-eabi gcc install instead, so take the libraries from there explicitly. gcc's
  # multilib for these flags is soft-float v8-m.main, which is what picks the directory.
  execute_process(COMMAND ${CMAKE_C_COMPILER} --target=arm-none-eabi -print-resource-dir
                  OUTPUT_VARIABLE _unused ERROR_QUIET)
  execute_process(COMMAND arm-none-eabi-gcc -mcpu=cortex-m33 -print-libgcc-file-name
                  OUTPUT_VARIABLE _libgcc OUTPUT_STRIP_TRAILING_WHITESPACE)
  get_filename_component(_libgcc_dir "${_libgcc}" DIRECTORY)
  execute_process(COMMAND arm-none-eabi-gcc -mcpu=cortex-m33 -print-file-name=libc_nano.a
                  OUTPUT_VARIABLE _libc OUTPUT_STRIP_TRAILING_WHITESPACE)
  if(NOT IS_ABSOLUTE "${_libc}")
    message(FATAL_ERROR "arm-none-eabi-gcc found no libc_nano.a for CPU 0's flags")
  endif()
  get_filename_component(_libc_dir "${_libc}" DIRECTORY)
  target_link_options(${PROJECT_NAME} PRIVATE
    -nostdlib -nostartfiles -L${_libgcc_dir} -L${_libc_dir})
  # As libraries rather than link options, so CMake puts them after the objects that need them.
  target_link_libraries(${PROJECT_NAME} PRIVATE -Wl,--start-group c_nano nosys gcc -Wl,--end-group)
endif()

# The toolchain's CPU 0 flags stay on CPU 1's command lines, ahead of CPU 1's own. They lose for
# code generation, but gcc still lets them steer its library choice, to the ARMv4T default. So
# CPU 1 names its libraries itself, under either compiler.
execute_process(COMMAND arm-none-eabi-gcc -mthumb -mcpu=cortex-m33+nodsp+nofp -mfloat-abi=soft
                        -print-libgcc-file-name
                OUTPUT_VARIABLE _core1_libgcc OUTPUT_STRIP_TRAILING_WHITESPACE)
execute_process(COMMAND arm-none-eabi-gcc -mthumb -mcpu=cortex-m33+nodsp+nofp -mfloat-abi=soft
                        -print-file-name=libc_nano.a
                OUTPUT_VARIABLE _core1_libc OUTPUT_STRIP_TRAILING_WHITESPACE)
get_filename_component(_core1_libgcc_dir "${_core1_libgcc}" DIRECTORY)
get_filename_component(_core1_libc_dir "${_core1_libc}" DIRECTORY)
# CPU 1 has no FPU and no DSP extension. A multilib toolchain keeps its libraries for that in
# thumb/v8-m.main/nofp and a single-library one keeps them at the top, so the check reads what each
# library was built for, not where it sits.
foreach(_lib IN ITEMS "${_core1_libgcc}" "${_core1_libc}")
  execute_process(COMMAND arm-none-eabi-readelf -A "${_lib}"
                  OUTPUT_VARIABLE _attrs RESULT_VARIABLE _readelf_failed ERROR_QUIET)
  string(REGEX MATCHALL "Tag_CPU_arch: [^\n]*" _archs "${_attrs}")
  list(REMOVE_DUPLICATES _archs)
  list(FILTER _archs EXCLUDE REGEX "^Tag_CPU_arch: (v6S?-M|v8-M\\.(baseline|mainline))$")
  if(_readelf_failed OR NOT _attrs MATCHES "Tag_CPU_arch: " OR _archs
     OR _attrs MATCHES "Tag_FP_arch|Tag_ABI_VFP_args: VFP registers|Tag_DSP_extension: Allowed")
    message(FATAL_ERROR "No v8-M Mainline libraries without FP or DSP for CPU 1: ${_lib} ${_archs}")
  endif()
endforeach()
target_link_options(${CORE1} PRIVATE -nostdlib -nostartfiles -L${_core1_libgcc_dir} -L${_core1_libc_dir})
target_link_libraries(${CORE1} PRIVATE -Wl,--start-group c_nano nosys gcc -Wl,--end-group)
if(NO_WARN_RWX_SEGMENTS_SUPPORTED)
  target_link_options(${CORE1} PRIVATE "LINKER:--no-warn-rwx-segments")
endif()

# How many host commands the firmware will hold. DAP_PACKET_COUNT in src/DAP_config.h has to
# match, because it is what the host is told.
# Three, because a host keeps its pipeline one packet short of what the probe says it holds.
# That spare buffer is for DAP_TransferAbort to arrive in, so a probe advertising two gets a
# pipeline of one and no overlap at all. Two commands in flight is what saturates the wire --
# measured 669 KiB/s at depths 2, 4 and 8 with the slots to match -- so three slots is what lets
# a conforming host reach it. Through probe-rs it is worth 4.5% on reads and 4.8% on writes.
set(REQUEST_SLOTS 3)
set(DAP_PACKET_COUNT ${REQUEST_SLOTS})

if(GENERATED_WIRE)
  target_sources(${CORE1} PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/src/gen.c
                                  ${CMAKE_CURRENT_SOURCE_DIR}/src/swd_gen.c
                                  ${CMAKE_CURRENT_SOURCE_DIR}/src/swd_sweep.c)
  if(NOT SWD_ONLY)
    target_sources(${CORE1} PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/src/jtag_gen.c
                                    ${CMAKE_CURRENT_SOURCE_DIR}/src/jtag_gen_dp.c
                                    ${CMAKE_CURRENT_SOURCE_DIR}/src/jtag_sweep.c)
  endif()
  target_compile_definitions(${CORE1} PRIVATE GENERATED_WIRE=1)
endif()

if(CODE_LAB)
  target_sources(${CORE1} PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/src/code_lab.c ${CMAKE_CURRENT_SOURCE_DIR}/src/sample_probe.c)
  target_compile_definitions(${CORE1} PRIVATE CODE_LAB=1)
  target_compile_definitions(${PROJECT_NAME} PRIVATE CODE_LAB=1)
endif()

if(USB_FULL_SPEED_TEST STREQUAL "always")
  target_compile_definitions(${PROJECT_NAME} PRIVATE USB_FULL_SPEED_TEST_ALWAYS=1)
elseif(USB_FULL_SPEED_TEST STREQUAL "first")
  target_compile_definitions(${PROJECT_NAME} PRIVATE USB_FULL_SPEED_TEST_FIRST=1)
endif()

set(CORE_CLOCK_MHZ 150)

# CPU0 owns SRAM0. CPU1's full 16 KiB stack occupies the bottom of SRAM1, followed by its
# data/code, which may run up to dap_stage's top 8 KiB of SRAM3 (a product image's hot part may not
# reach SRAM3: tools/image.py). Stream slots use SRAM4; CPU0 reaches
# no timed CPU1 port for them. USB SRAM holds TinyUSB and dap_shared.
set(CORE1_FLASH_ORIGIN 0x00040000)
set(CORE1_FLASH_END    0x0009D800)  # where the SDK's own reservation for CPU 1 ends
set(CORE0_RAM_LENGTH   0x00010000)
set(CORE0_STACK_LENGTH 0x00001000)
set(CORE1_RAM_ORIGIN   0x20014000)
set(CORE1_RAM_LENGTH   0x0002A000)
set(STREAM_SLOTS_ORIGIN 0x20040000)
set(STREAM_SLOTS_LENGTH 0x00002000)
set(DAP_STAGE_ORIGIN   0x2003E000)
set(DAP_STAGE_LENGTH   0x00002000)
set(CORE1_STACK_ORIGIN 0x20010000)
set(CORE1_STACK_LENGTH 0x00004000)
set(CORE0_USB_LENGTH   0x00001000)
set(DAP_SHARED_ORIGIN  0x40101000)
set(DAP_SHARED_LENGTH  0x00003000)
math(EXPR CORE1_FLASH_LENGTH "${CORE1_FLASH_END} - ${CORE1_FLASH_ORIGIN}" OUTPUT_FORMAT HEXADECIMAL)
math(EXPR CORE0_TEXT_LENGTH "${CORE1_FLASH_ORIGIN} - 0x200" OUTPUT_FORMAT HEXADECIMAL)

foreach(_target ${PROJECT_NAME} ${CORE1})
  target_compile_definitions(${_target} PRIVATE
    REQUEST_SLOTS=${REQUEST_SLOTS}U
    DAP_PACKET_COUNT_OVERRIDE=${REQUEST_SLOTS}U
    CORE1_RAM_ORIGIN=${CORE1_RAM_ORIGIN}U
    CORE1_RAM_LENGTH=${CORE1_RAM_LENGTH}U
    $<$<BOOL:${SWD_ONLY}>:SWD_ONLY=1>
    )
  target_include_directories(${_target} PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/src
    ${DAP_TREE}/Firmware/Include
    ${DAP_SRC}
    )
endforeach()

configure_file(${CMAKE_CURRENT_SOURCE_DIR}/src/core1.ld.in ${CMAKE_CURRENT_BINARY_DIR}/generated/core1.ld @ONLY)
target_link_options(${CORE1} PRIVATE
  ${CORE1_CPU_FLAGS}
  "LINKER:--script=${CMAKE_CURRENT_BINARY_DIR}/generated/core1.ld"
  "LINKER:-Map=$<TARGET_FILE:${CORE1}>.map"
  )
set_property(TARGET ${CORE1} APPEND PROPERTY LINK_DEPENDS ${CMAKE_CURRENT_BINARY_DIR}/generated/core1.ld)

# CPU 1's binary, which src/core1_image.S embeds in CPU 0's image.
set(CORE1_BIN ${CMAKE_CURRENT_BINARY_DIR}/${CORE1}.bin)
add_custom_command(OUTPUT ${CORE1_BIN}
  COMMAND ${CMAKE_OBJCOPY} -O binary $<TARGET_FILE:${CORE1}> ${CORE1_BIN}
  DEPENDS ${CORE1}
  COMMENT "Extracting CPU 1's image"
  VERBATIM
  )
add_custom_target(core1_bin DEPENDS ${CORE1_BIN})
add_dependencies(${PROJECT_NAME} core1_bin)
set_source_files_properties(${CMAKE_CURRENT_SOURCE_DIR}/src/core1_image.S PROPERTIES
  COMPILE_DEFINITIONS "CORE1_BIN=\"${CORE1_BIN}\""
  OBJECT_DEPENDS ${CORE1_BIN}
  )

# Unroll SW_DP.c's sequence commands in a product image, which runs them as every image has. The
# ARM reference build compiles SW_DP.c and JTAG_DP.c as ARM ships them.
if(GENERATED_WIRE)
  set_source_files_properties(
    ${DAP_SRC}/SW_DP.c
    PROPERTIES COMPILE_OPTIONS "${UPSTREAM_RELAX};-funroll-loops"
    )
endif()

target_include_directories(${PROJECT_NAME} PUBLIC
  ${CMAKE_CURRENT_SOURCE_DIR}/src
  ${DAP_TREE}/Firmware/Include
  ${DAP_SRC}
  )

# The ADC driver's calibration waits spin on a status bit for ever unless these are set. A probe
# that hangs because a host asked for the target's voltage is a worse failure than a reading that
# says it failed, so every wait is bounded. Counts of poll iterations: tens of milliseconds.
target_compile_definitions(${CORE1} PRIVATE
  CONFIG_LPADC_CONVERSION_COMPLETE_TIMEOUT=1000000U
  CONFIG_LPADC_CALIBRATION_READY_TIMEOUT=1000000U
  CONFIG_LPADC_GAIN_CAL_READY_TIMEOUT=1000000U
  )

# CPU 0's link script is the board support's, rewritten rather than copied, so a submodule bump
# carries its changes over. Each rewrite checks that it found what it replaces.
file(READ ${LD_FILE_GNU} _ld)
function(rewrite_ld pattern replacement what)
  string(REGEX MATCH "${pattern}" _found "${_ld}")
  if(NOT _found)
    message(FATAL_ERROR "${LD_FILE_GNU} no longer has ${what}")
  endif()
  string(REGEX REPLACE "${pattern}" "${replacement}" _ld "${_ld}")
  set(_ld "${_ld}" PARENT_SCOPE)
endfunction()
# A later --defsym does not override the size already selected by the script's DEFINED test.
rewrite_ld("HEAP_SIZE += [^\n]*;" "HEAP_SIZE = 0;" "the heap size assignment")
rewrite_ld("STACK_SIZE = [^\n]*;" "STACK_SIZE = ${CORE0_STACK_LENGTH};" "the stack size assignment")
rewrite_ld("(m_text +\\(RX\\) +: ORIGIN = 0x00000200, LENGTH = )0x[0-9A-Fa-f]+"
           "\\1${CORE0_TEXT_LENGTH}" "the m_text region")
rewrite_ld("(m_core1_image +\\(RX\\) +: )ORIGIN = 0x[0-9A-Fa-f]+, LENGTH = 0x[0-9A-Fa-f]+"
           "\\1ORIGIN = ${CORE1_FLASH_ORIGIN}, LENGTH = ${CORE1_FLASH_LENGTH}" "the m_core1_image region")
rewrite_ld("(m_data +\\(RW\\) +: ORIGIN = 0x20000000, LENGTH = )0x[0-9A-Fa-f]+ - RPMSG_SHMEM_SIZE"
           "\\1${CORE0_RAM_LENGTH}" "the m_data region")
rewrite_ld("(m_usb_sram +\\(RW\\) +: ORIGIN = 0x40100000, LENGTH = )0x[0-9A-Fa-f]+"
           "\\1${CORE0_USB_LENGTH}\n  m_dap_shared (RW) : ORIGIN = ${DAP_SHARED_ORIGIN}, LENGTH = ${DAP_SHARED_LENGTH}\n  m_dap_stage (RW) : ORIGIN = ${DAP_STAGE_ORIGIN}, LENGTH = ${DAP_STAGE_LENGTH}\n  m_stream_slots (RW) : ORIGIN = ${STREAM_SLOTS_ORIGIN}, LENGTH = ${STREAM_SLOTS_LENGTH}"
           "the m_usb_sram region")
# The boards this image runs on, for verge to read from the file (src/board_straps.c), right after
# the vector table.
rewrite_ld("(KEEP\\(\\*\\(\\.isr_vector\\)\\)[^\n]*\n)"
           "\\1    KEEP(*(.image_boards))\n" "the vector table's KEEP")
rewrite_ld("(\n  m_usb_global \\(NOLOAD\\) :)"
           "\n  .stream_slots (NOLOAD) :\n  {\n    KEEP(*(.stream_slots))\n  } > m_stream_slots\n  .dap_shared (NOLOAD) :\n  {\n    KEEP(*(.dap_shared))\n  } > m_dap_shared\n  .dap_stage (NOLOAD) :\n  {\n    KEEP(*(.dap_stage))\n  } > m_dap_stage\n\\1"
           "the m_usb_global section")

# memcpy goes into the RAM copy of .data, as on CPU 1: it stages every command. TinyUSB's code goes
# there too: flash runs at 11 wait states, and the stack's interrupt handler and task are branchy
# code the prefetcher cannot cover, paid once per command. The linker places input sections by
# file, which LTO erases, so those sources compile without it.
set(_ram_files "*mem.S.obj */tinyusb/src/*")
set(_ram_inputs "\n    *mem.S.obj(.text .text*)\n    */tinyusb/src/*(.text .text*)")
rewrite_ld("\\*\\(\\.text\\)" "*(EXCLUDE_FILE(${_ram_files}) .text)" "*(.text)")
rewrite_ld("\\*\\(\\.text\\*\\)" "*(EXCLUDE_FILE(${_ram_files}) .text*)" "*(.text*)")
rewrite_ld("\\*\\(\\.ramfunc\\*\\)" "*(.ramfunc*)${_ram_inputs}" "the .ramfunc line to place code in RAM after")
set(LD_FILE_GNU ${CMAKE_CURRENT_BINARY_DIR}/generated/core0.ld)
set(LD_FILE_Clang ${LD_FILE_GNU})
file(CONFIGURE OUTPUT ${LD_FILE_GNU} CONTENT "${_ld}" @ONLY)
set_property(TARGET ${PROJECT_NAME} APPEND PROPERTY LINK_DEPENDS ${LD_FILE_GNU})

family_configure_device_example(${PROJECT_NAME} noos)

# The firmware targets mix project C with upstream C. Apply C23 only to project-owned
# translation units so upstream sources keep the dialect selected by their own toolchain.
file(GLOB FIRST_PARTY_C_SOURCES CONFIGURE_DEPENDS "${CMAKE_CURRENT_SOURCE_DIR}/src/*.c")
set_property(SOURCE ${FIRST_PARTY_C_SOURCES} APPEND PROPERTY COMPILE_OPTIONS "-std=gnu23")

get_target_property(_sources ${PROJECT_NAME} SOURCES)
list(FILTER _sources INCLUDE REGEX "/tinyusb/src/")
set_property(SOURCE ${_sources} APPEND PROPERTY COMPILE_OPTIONS -fno-lto)

# TinyUSB's hw/bsp/board.c is stdio retargeting and weak board stubs, and this firmware uses
# none of it: the console is its own CDC interface and nothing here calls printf. It also assumes
# clang means picolibc and redefines FILE, stdin, stdout and stderr on that basis, which does not
# compile against the newlib that an arm-none-eabi clang finds here. Dropping the file is what
# makes the two toolchains build the same sources rather than one of them needing another libc.
#
# The board's peripherals.c goes too. Inside board_init it starts Flexcomm 0 as a log console on
# P0_29 and P0_30, and on the Pro P0_30 is an input from the energy measurement circuit, which the
# console's idle TXD would drive against until vcom_init took the pin back. src/vcom.c has the
# empty BOARD_InitBootPeripherals that board_init calls instead.
#
# Both arrive as PUBLIC, so they are on both properties and both have to lose them.
foreach(_property SOURCES INTERFACE_SOURCES)
  get_target_property(_sources ${PROJECT_NAME} ${_property})
  if(_sources)
    list(FILTER _sources EXCLUDE REGEX "/(board|peripherals)\\.c$")
    set_property(TARGET ${PROJECT_NAME} PROPERTY ${_property} ${_sources})
  endif()
endforeach()


# `ninja -C build check` runs the gate against what was just built. It needs uv, which fetches its
# own Python and the emulator, so it is a target rather than part of the build.
find_program(UV_EXECUTABLE uv)
if(UV_EXECUTABLE)
  set(CYCLES_CHECK_DEFAULT_JOBS 1)
  set(CYCLES_AVAILABLE_CPUS "")
  find_package(Python3 COMPONENTS Interpreter QUIET)
  if(Python3_Interpreter_FOUND)
    execute_process(
      COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tools/host_resources.py"
      OUTPUT_VARIABLE CYCLES_AVAILABLE_CPUS
      OUTPUT_STRIP_TRAILING_WHITESPACE
      RESULT_VARIABLE CPU_COUNT_RESULT
    )
    if(NOT CPU_COUNT_RESULT EQUAL 0 OR NOT CYCLES_AVAILABLE_CPUS MATCHES "^[0-9]+$")
      set(CYCLES_AVAILABLE_CPUS "")
    endif()
  endif()
  if(NOT CYCLES_AVAILABLE_CPUS)
    find_program(NPROC_EXECUTABLE nproc)
    if(NPROC_EXECUTABLE)
      execute_process(
        COMMAND ${NPROC_EXECUTABLE}
        OUTPUT_VARIABLE CYCLES_AVAILABLE_CPUS
        OUTPUT_STRIP_TRAILING_WHITESPACE
        RESULT_VARIABLE NPROC_RESULT
      )
      if(NOT NPROC_RESULT EQUAL 0 OR NOT CYCLES_AVAILABLE_CPUS MATCHES "^[0-9]+$")
        set(CYCLES_AVAILABLE_CPUS "")
      endif()
    endif()
  endif()
  if(CYCLES_AVAILABLE_CPUS GREATER 1)
    if(CYCLES_AVAILABLE_CPUS GREATER 4)
      set(CYCLES_CHECK_DEFAULT_JOBS 4)
    else()
      set(CYCLES_CHECK_DEFAULT_JOBS ${CYCLES_AVAILABLE_CPUS})
    endif()
  endif()
  set(CYCLES_CHECK_JOBS ${CYCLES_CHECK_DEFAULT_JOBS} CACHE STRING
      "Independent wire checks to run in parallel")
  set(IMAGE_CHECK_ARGS --packet-count ${DAP_PACKET_COUNT} --core-clock-mhz ${CORE_CLOCK_MHZ})
  if(CODE_LAB)
    list(APPEND IMAGE_CHECK_ARGS --code-lab)
  endif()
  set(WIRE_CHECK_ARGS "")
  if(SWD_ONLY)
    list(APPEND IMAGE_CHECK_ARGS --swd-only)
    set(WIRE_CHECK_ARGS --wire swd)
  endif()
  add_custom_target(check_wire
    COMMAND ${UV_EXECUTABLE} run ${CMAKE_CURRENT_SOURCE_DIR}/tools/cycles.py
            --check $<TARGET_FILE:${CORE1}>
            --jobs ${CYCLES_CHECK_JOBS}
            --cpu ${CORE_CLOCK_MHZ}
            --config ${CMAKE_CURRENT_SOURCE_DIR}/src/DAP_config.h
            ${WIRE_CHECK_ARGS}
    DEPENDS ${CORE1}
    WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
    COMMENT "Checking wire events against tools/baseline"
  )
  add_custom_target(check_image
    COMMAND ${UV_EXECUTABLE} run ${CMAKE_CURRENT_SOURCE_DIR}/tools/image.py
            $<TARGET_FILE:${PROJECT_NAME}> --core1 $<TARGET_FILE:${CORE1}> ${IMAGE_CHECK_ARGS}
    DEPENDS ${PROJECT_NAME}
    WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
    COMMENT "Checking image descriptors and internal layout"
  )
  add_custom_target(check
    DEPENDS check_wire check_image
    COMMENT "Checking the wire against tools/baseline, and the descriptors against themselves"
  )
endif()
