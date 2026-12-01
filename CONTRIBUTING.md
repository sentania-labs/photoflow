# Contributing to PhotoFlow

Use Python 3.12 or newer. Keep virtual environments outside the source tree.
Install development dependencies with `python -m pip install -e '.[dev,gui,faces]'`.
Run `QT_QPA_PLATFORM=offscreen python -X faulthandler -m pytest` and
`python tools/verify_vendor.py` before proposing a change. On Windows, set the
`QT_QPA_PLATFORM` environment variable to `offscreen` before running tests.

Windows is the target runtime. Use `pathlib` for paths and preserve repeat-run
idempotency, deterministic classification, and copy-verify-delete safety.
Tests must use synthetic media. Never commit credentials, iCloud sessions,
photos, catalogs, logs, or help reports. Interactive Apple two-factor sign-in
requires the account holder. Keep source folders read-only.

Submit changes through a pull request. Explain the behavior changed and how
you exercised it. See [releasing](docs/RELEASING.md) for the release process.
