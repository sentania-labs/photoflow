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

## Development

See [contributing](CONTRIBUTING.md), [configuration](config/README.md),
[product direction](docs/SPEC.md), and [release notes](docs/RELEASING.md).
