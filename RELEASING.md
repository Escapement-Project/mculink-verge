# Releasing

Before tagging, move the Unreleased entries in the [changelog](CHANGELOG.md) under a heading for the
new version and the day's date, and add the version's compare link to the list at its end. That
section is the release's notes.

Pushing a tag that starts with `v` runs `.github/workflows/release.yml`, which publishes a release.
It attaches three files in the layout verge, the update tool, reads: the image as an S-record, its
checksum, and a minisign signature whose trusted comment names the file and the tag. verge's [Where
releases come
from](https://github.com/Escapement-Project/verge/blob/HEAD/docs/command.md#where-releases-come-from)
says what it checks. An S-record is what `objcopy -O srec` writes. Sign with a current minisign, as
verge refuses its old signature format. The tag is also the version a probe reports, from
`git describe`. `LICENSE`, `THIRD-PARTY-NOTICES.md` and newlib's licence files go with them.

Build and signing run in separate jobs, so the secret key never sits on a machine that ran code the
build fetched:

- `build` makes the image and its checksum, and runs `ninja -C build check` on it. It has no secret.
  It builds the flake's toolchain from source, the compiler the gate's baselines were made with, and
  restores nothing from a cache. `flake.lock` and `nix/arm-none-eabi.nix` pin the compiler, so it
  changes only in a commit that moves one of them.
- `sign` first checks that the `release` environment has a required reviewer, and stops if it has
  none. Then it signs the image. It is the only job that sees the key.
- `publish` attaches the three files to the tag's release, creating the release if there is none. It
  has no signing key.

The image doesn't depend on where it is built. The check workflow builds it twice, from two source
directories, and fails if the bytes differ. To check a release, rebuild its tag in `nix develop`
with `uv run tools/release_image.py build mculink-verge-<tag>.s19` and compare the sha256 with the
release's.

To make the key pair:

```
minisign -G -W -p verge.pub -s verge.key
```

`-W` leaves the secret key without a password, which the workflow needs. Keep `verge.key` out of
every repository. The second line of `verge.pub` is verge's `RELEASE_KEY`.

The repository needs these settings before the first tag:

- **The `release` environment** (Settings, Environments). Give it at least one required reviewer,
  who approves each signing. Put the whole of `verge.key` in its environment secret
  `MINISIGN_SECRET_KEY`. Keep the key out of the repository's own secrets, where any job could read
  it. Without the secret, the workflow fails rather than publish an unsigned image. You can also set
  the variable `MINISIGN_PUBLIC_KEY` to the second line of `verge.pub`, and then the signature is
  checked before it leaves the signing job. Limit the environment's deployments to tags matching
  `v*`, so that no other ref reaches the key.
- **A tag ruleset** (Settings, Rules, Rulesets) on `refs/tags/v*`. Restrict creation, updates and
  deletion, with only the maintainers on the bypass list. A tag's own copy of the workflow decides
  what the signing job runs, so whoever can push a `v*` tag can change it. The reviewer is the last
  check: approve only a tag you know.

To make the files by hand instead:

```
uv run tools/release_image.py build mculink-verge-v0.3.0.s19
sha256sum mculink-verge-v0.3.0.s19 > mculink-verge-v0.3.0.s19.sha256
minisign -S -s verge.key -m mculink-verge-v0.3.0.s19 \
    -t "file:mculink-verge-v0.3.0.s19 tag:v0.3.0"
```

## The board declaration

An image declares the boards it runs on in a 16-byte record that starts with a magic value. The
firmware places it after CPU 0's vector table, and verge looks at every 4-byte-aligned address in
the image. Fields are little-endian:

| offset | size | field |
| --- | --- | --- |
| 0 | 8 | the ASCII bytes `VERGEIMG`, with no terminator |
| 8 | 1 | format, 1 |
| 9 | 1 | the record's length in bytes, 16 at format 1 |
| 10 | 2 | zero |
| 12 | 4 | boards: bit n set means the image runs on board n |

The board numbers are the ones Verge's identification reply uses: 0 for the standalone MCU-Link, 1
for the MCU-Link Pro and 2 for an on-board MCU-Link. verge ignores board bits it does not know.
Later formats add fields at the end, read only in the formats that define them. verge refuses two
declarations in one image, format 0, a length under 16, and a declaration that runs past its part of
the image. It also refuses a file with no declaration, unless told to flash it anyway, since nothing
else says that a file is Verge. `verge inspect IMAGE` shows the record.
