"""First launch with no config: the template, and where it goes. No Qt.

The round-3 external review found that a clean release extraction could not
be configured at all. `_run_gui` exited when `config/config.toml` was absent,
so the first thing a new user saw was an error dialog and then nothing, with
no packaged template and no way to make one. That defeats the download-and-
double-click flow the round exists to deliver.

The fix is that photoflow carries its own starter config as a string in this
module rather than depending on a data file being packaged next to it: the
app needs **nothing** shipped alongside it to become configurable. A
PyInstaller spec that forgets a `datas` entry cannot therefore reintroduce
this bug.

The template is synthetic in exactly the way `config/config.example.toml` is,
and for the same constitutional reason. The Apple IDs are on `.invalid`,
which RFC 2606 reserves and which can never resolve, so nothing here is or
resembles a credential. There is no password key and no two-factor key,
because neither may ever live in a file: a password comes from the
environment, and a two-factor code is typed by a human, once, and stored
nowhere.

Every path is absolute and outside any repository, because session state and
downloaded media must never land in the source tree. PhotoFlow's own files
default to its working folder under local application data; the library and
the export are the owner's and default to Pictures.
"""

from __future__ import annotations

import json
from pathlib import Path

from photoflow.runtime import (
    default_config_path as runtime_default_config_path,
)
from photoflow.runtime import (
    default_photo_books_folder,
    default_photos_folder,
    working_folder,
)

__all__ = ["render_config_template", "default_config_path", "write_starter_config"]


#: The starter config with its three folders left to fill in. Kept loadable by
#: `cli.load_config` once rendered (a test asserts this) so the failure a new
#: user meets is "these accounts are not yours yet", not a parse error on line 30.
_TEMPLATE = '''\
# photoflow config. Created by photoflow on first launch.
#
# The two Apple IDs below are placeholders on a domain that does not exist.
# Edit them, save, and restart photoflow. The folders are real: PhotoFlow's
# own files go in its working folder under local application data, and your
# photos and photo books go under Pictures.
#
# Nothing secret belongs in this file, ever. There is no password key and no
# two-factor key, by design:
#
#   * A password, when one is needed at all, comes from the environment
#     variable PHOTOFLOW_PASSWORD_<ACCOUNT NAME IN CAPS>. A trusted session
#     usually means no password is needed.
#   * A two-factor code is only ever typed by you, into photoflow, once. No
#     file, config key, or environment variable can supply it.

[paths]
# Where downloaded originals land, per account. Must not be inside a source
# repository.
staging_root = {staging_root}

# Your photo library: the folder PhotoFlow files photos into by year and
# month. These are your files, so they live under Pictures, not app data.
library_root = {library_root}

# The SQLite catalog. This is what makes a repeated run safe: a source asset
# already recorded here is never staged twice. Identical bytes from a second
# account are kept as their own copy and flagged as an exact duplicate.
catalog = {catalog}

# Where the Shutterfly export is written. Also your files, so also not app data.
export_root = {export_root}

# Where the JSONL audit trail is written. This is the record that answers
# "when a picture is reported missing, where did it go".
audit_log_dir = {audit_log_dir}

[period]
# The one timezone every period boundary resolves in. An IANA name.
timezone = "America/New_York"

# The book year: April 1 to March 31 by default.
# Shared boundary for imports, book-year albums and exports.
book_year_start_month = 4
book_year_start_day = 1

# What the nightly check covers, and what a download covers when no period is
# given: everything since the last successful nightly check, through today
# (the first time, last month and this month). A relative period on purpose:
# an unnamed default is how a scheduled task quietly starts pulling a decade.
default = "since-last-sync"

# One [[accounts]] block per iCloud account. `name` is yours to choose and is
# what photoflow shows you. `session_dir` holds the trusted-session state and
# must live outside any repository.
[[accounts]]
name = "primary"
apple_id = "first.person@example.invalid"
session_dir = {primary_session}

[[accounts]]
name = "secondary"
apple_id = "second.person@example.invalid"
session_dir = {secondary_session}
'''


def _toml_string(path: Path) -> str:
    """A path as a TOML basic string: quoted, backslashes and quotes escaped."""
    return json.dumps(str(path), ensure_ascii=False)


def render_config_template() -> str:
    """The starter config with absolute paths resolved for this machine.

    PhotoFlow's own files (staging, catalog, logs, sessions) go under the
    working folder in local application data, through the same resolver the
    credentials file and face models use. The library and the photo books
    export are the owner's files and go under Pictures. Resolved when called
    rather than at import, so a test or a launch sees the environment it is
    actually running in.
    """
    own = working_folder()
    library = default_photos_folder()
    return _TEMPLATE.format(
        staging_root=_toml_string(own / "staging"),
        library_root=_toml_string(library),
        catalog=_toml_string(own / "photoflow.sqlite"),
        export_root=_toml_string(default_photo_books_folder(library)),
        audit_log_dir=_toml_string(own / "logs"),
        primary_session=_toml_string(own / "sessions" / "primary"),
        secondary_session=_toml_string(own / "sessions" / "secondary"),
    )


def default_config_path() -> Path:
    'Where photoflow looks when `--config` was not given.'
    return runtime_default_config_path()


def write_starter_config(path: Path) -> Path:
    """Write the template to `path` and return it resolved.

    Refuses to overwrite. A config that already exists is the user's, and
    silently replacing one because it failed to parse would throw away the
    paths they typed. `FileExistsError` is the caller's to report.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # "x" rather than a check-then-write: the exclusive-create mode is the
    # check, and it cannot lose a race with anything else on the machine.
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(render_config_template())
    return path.resolve()
