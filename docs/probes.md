# Pins and jumpers

Verge runs on NXP's MCU-Link and MCU-Link Pro, the two probes sold on their own. An MCU-Link that's
part of an evaluation board isn't supported.

## What each probe has

| | MCU-Link | MCU-Link Pro |
| --- | --- | --- |
| SWD, JTAG and cJTAG | yes | yes |
| SWO | yes | yes |
| Serial ports | one | two, the second at 3.3 V only |
| Power for your board | no | 3.3 or 1.8 V, up to 400 mA |
| Current and energy measurement | no | up to 350 mA |
| [Analog input](#the-pros-analog-input) | no | one, 0 to 3.3 V (not tried on hardware yet) |
| [DIO pins](https://github.com/Escapement-Project/verge/blob/HEAD/docs/command.md#dio) | four, 3.3 V only | four, at your board's voltage (not tried on hardware yet) |
| [SPI and I2C bridges](host-interface.md#pro-spi-0x91) | no | for your own program: verge has no command for them (not tried on hardware yet) |

## Jumpers

The probe reads its jumpers once, as it starts. So unplug it before you fit or remove one.

| What it does | MCU-Link | MCU-Link Pro |
| --- | --- | --- |
| Starts the probe ready for [new firmware](https://github.com/Escapement-Project/verge/blob/HEAD/docs/help.md#update-with-the-jumper), whatever it holds | J3 | J4 |
| Turns the serial port off. The Pro's second one, on J26, stays | J4 | J14 |
| Turns debugging off, so another debugger can use the wires | J5 | J13 |
| Turns the DIO pins and the SPI and I2C bridges off. The pins stay inputs | | J15 |
| Sets the voltage of the power for your board: 3.3 V without it, 1.8 V with it | | J5 |
| Connects that power to your board | | J6 |
| Set the range for measuring current: 350 mA on pins 1 and 2, 50 mA on 2 and 3. Move all three together | | J16, J17 and J18 |

They work as they do with NXP's firmware. A function that's turned off disappears from the probe's
USB interfaces, and the ones after it move down a number. The selector `probe-rs list` prints keeps
working, because CMSIS-DAP v2 always comes first. One that names CMSIS-DAP v1 by its number, such as
`1fc9:0143-3:<serial>`, stops matching when the serial port is turned off.

## The standalone MCU-Link's DIO pins

J8 is four empty holes beside the chip, DIO0 to DIO3 from left to right with the USB connector on
the left. They go straight to the probe's chip, with nothing in between to protect it. 5 V can
damage the probe, and a 3.3 V output can damage a board that runs at less. J8 has no ground pin, so
take ground from the debug connector.

## The Pro's analog input

J19 pin 12 measures a voltage from 0 to 3.3 V, and the probe records it beside your board's current.
It follows signals up to about 6 kHz. It loads whatever you connect with 100 kΩ, which takes 33 µA
from 3.3 V. With nothing connected it reads 0 V, the same as a grounded pin. It isn't calibrated, and
it hasn't been tried on hardware yet.

## How the probe shows up

Your computer sees `Escapement Project Verge CMSIS-DAP`, or `Verge Pro CMSIS-DAP` for a Pro. The USB
vendor and product IDs stay the ones NXP's firmware uses, `0x1FC9:0x0143`. The serial number is `EV`
and eight hex digits worked out from the chip's own ID, so it stays the same from one Verge release
to the next. [Host interface](host-interface.md#how-the-probe-identifies-itself) has every field.

## The Pro's LEDs

| LED | Shows |
| --- | --- |
| LED1 | the computer has set the probe up |
| LED2 | SWO data is arriving |
| LED3, the red one | lit while a debugger is connected, and flickering as it works. It fades slowly in and out while the probe waits for one |
| LED4 | data is moving on the serial port |
| LED5 | which wire is in use, by how it fades: dark to light for SWD, light to dark for cJTAG, up and down for JTAG. It stays lit with J13 fitted, and dark while no debugger is connected |
| LED6 | a DIO pin is being driven, or SPI is running |
| LED7 | nothing: it stays dark |
