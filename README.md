# PhotoFlow

PhotoFlow is licensed under the [MIT License](LICENSE); third-party notices are
in [NOTICE.md](NOTICE.md). PhotoFlow is an independent project. It is not
affiliated with, endorsed by, or sponsored by Apple, Microsoft or Shutterfly;
Apple, iCloud, OneDrive and Shutterfly are names of their respective owners and
are used here only to describe what PhotoFlow works with. PhotoFlow reaches
iCloud through the same unofficial web interface the open source icloudpd
project uses, which is not an API Apple supports and can change or stop working
without notice.

## Install on Windows

Download `PhotoFlow-Setup-<version>.exe` from the latest GitHub release and
run it. The per-user installer puts PhotoFlow in
`%LOCALAPPDATA%\Programs\PhotoFlow`, adds a Start menu shortcut, and registers
an uninstaller in Apps and features. Run a newer installer to upgrade in place;
your settings and app data remain intact. Close PhotoFlow before upgrading if
setup asks you to. Uninstalling does not remove your app data or photo library.

Release installers are Authenticode-signed. A newly signed publisher can still see a SmartScreen reputation prompt
for a while. The
release also offers `PhotoFlow.exe` as a portable option. On first launch the
onefile app takes a moment to unpack. See [first run](docs/FIRST-RUN.md) for
setup and folder details.

## Capture dates and GPS

When a new photo or video has GPS but no recorded civil time-zone offset,
PhotoFlow looks up its IANA zone offline and applies the rules for its capture
date, including daylight saving. No coordinates leave the PC. Recorded offsets
and files without GPS keep their existing behavior. QuickTime's UTC `mvhd`
clock identifies an instant, so GPS supplies its local civil date. The inferred
zone is recorded in the decision note; original timestamp candidates remain
available for review. Filing, date-based names and day grouping use that local
wall clock.

The bundled tzfpy 2.1.1 database is based on 2026e boundaries. Its simplified
polygons can be imprecise near borders; historical changes to borders are not
reconstructed. Ocean positions use the dataset's nautical zones. At the exact
poles there is no unique civil zone, so the configured fallback remains.
Licence and database source details are in [NOTICE.md](NOTICE.md).

The Windows x64 extension adds 4,520,960 unpacked bytes, or 2,834,079 bytes
with the executable's zlib compression. Retained licence files add about
105 KB compressed. Explicitly collecting the existing tzdata dependency costs
at most another 241 KB compressed if it was absent from a previous build.
Allow roughly 3.2 MB added installer download; this is a
measured component budget, not an end-to-end Windows installer delta (the
installer's solid LZMA compression and existing tzdata collection affect it).

Already filed photos and existing date decisions are not reprocessed. A normal
`photoflow dates` pass only reads undecided files. Re-reading an old GPS video
near midnight could choose a different day or month; this release does not
provide a bulk re-look command. The owner can inspect its original timestamps
and use `photoflow review set <file-id> <local-date-time>` to correct an
individual date through the existing correction and move journal.

## Development

See [contributing](CONTRIBUTING.md), [configuration](config/README.md),
[product direction](docs/SPEC.md), and [release notes](docs/RELEASING.md).
