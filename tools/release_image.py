"""Build the image a release ships: the default GCC configuration, as an S-record.

usage: release_image.py <build-directory> <image.s19>

release.yml makes its image with this. check.yml makes it twice, from two source directories, and
requires the same bytes, so a rebuild of the same commit with the flake's toolchain gives the file
a release carries.
"""

import subprocess
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent


def run(command: list, cwd: Path | None = None) -> None:
    subprocess.run([str(part) for part in command], cwd=cwd, check=True)


def main() -> None:
    if len(sys.argv) != 3:
        print("usage: release_image.py <build-directory> <image.s19>", file=sys.stderr)
        sys.exit(2)
    build = Path(sys.argv[1]).resolve()
    image = Path(sys.argv[2]).resolve()
    run(["cmake", "--fresh", "-S", SOURCE, "-B", build, "-G", "Ninja", "-DBOARD=mcu_link",
         "-DTOOLCHAIN=gcc"])
    run(["ninja", "-C", build])
    image.parent.mkdir(parents=True, exist_ok=True)
    # objcopy writes the output path it is given into the S0 header record. Given the bare name,
    # the header is the same wherever the image is written.
    run(["arm-none-eabi-objcopy", "-O", "srec", build / "mculink_cjtag.elf", image.name],
        cwd=image.parent)


if __name__ == "__main__":
    main()
