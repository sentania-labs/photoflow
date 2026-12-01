# PhotoFlow Milestone 1: the first real run

This is the short version for the owner's Windows machine. It covers getting
the build, filling in the config, the order to run things the first time,
what a good log looks like, and exactly what to send back when something is
wrong. The Phase 1a walkthrough (`docs/first-run-phase-1a.md`) still
describes the window, the sign-in dialog and the 2FA pause in more detail.

## 1. Get the build

The Milestone 1 build is `PhotoFlow.exe`, version `0.3.0rc1`. A
release-candidate version is built and self-tested but not published, so
the exe comes from the pull request's `Windows onefile check` run: Actions
tab, that run, the `PhotoFlow-Windows` artifact (a zip holding
`PhotoFlow.exe`, the installer `PhotoFlow-Setup-0.0.0.exe` and
`self-test-report.json`). Once the owner pushes a
`v*` tag, the GitHub release carries it instead (see `docs/RELEASING.md`).
Release builds from the next tag onward are signed; this PR-built exe is not,
so SmartScreen will warn: `More info`, then `Run anyway`. A signed release can
also show a reputation prompt for a while after a new publisher first ships.

The release also carries `PhotoFlow-Setup-<version>.exe`, a per-user
installer (see the README) that installs to
`%LOCALAPPDATA%\Programs\PhotoFlow` and upgrades in place. To use the
portable exe instead, put it somewhere permanent, for example
`C:\Tools\PhotoFlow.exe`. The scheduled task records the exe's path, so
moving the exe later means running `schedule install` again.

The exe is windowed: it has no console, so nothing it prints reaches a
PowerShell window, and PowerShell does not wait for it to finish. Every
command therefore writes a copy of what it printed to
`photoflow-last-output.txt` in the configured log folder, replaced on
every run, and the way to run a command and read it is this function,
pasted once into the PowerShell session (adjust the two paths):

```
function pf {
  Start-Process -FilePath "C:\Tools\PhotoFlow.exe" -ArgumentList ($args -join " ") -Wait
  Get-Content "$env:LOCALAPPDATA\PhotoFlow\logs\photoflow-last-output.txt"
}
```

Then `pf status` runs the command, waits for it, and shows its output.
Every command below is written that way. Nothing here needs administrator
rights. The delegate's own one-line summary (`photoflow-last-run.txt`, in
the folder the command ran from) says how the command ended; the output
copy says what it printed.

## 2. The config

Double-click the exe once. With no settings yet the window opens on three
short steps with no sidebar: where your photos should go (one folder, offered
as Pictures > PhotoFlow; Continue writes the settings file at
`%LOCALAPPDATA%\photoflow\config.toml`), whose photos they are (each person
by name, "You" first, with their Apple ID, signed in; or add a folder on this
computer instead), and which photos to get first ("Recent photos" by default:
last month through today). The box under the choices is ticked: PhotoFlow
checks for new photos every night at 2:00 AM (untick it to skip the task).
Start runs the chain with Home's message and progress bar, installs the
nightly task, and lands on Home. Home keeps a Get earlier photos button: its
sheet offers three cards, a photo book year (last year's book to start, worded
like "April 2026 to March 2027", with the days it covers shown), between two
dates, or everything in iCloud, names whose photos it will get, and a Get
photos button. Settings is one page and every change on it
saves as it is made, with no Apply and no restart. Whose photos adds or removes
people and folders and renames a person (the owner shows as "You" until
renamed; the new name is only what the window shows), Where photos go changes the photos and photo book folders and
how new files are named, New photos turns the nightly check on or off and sets its
time, and Photo books sets when the book year starts. More opens Advanced (download
speed, the waiting folder, where PhotoFlow keeps its records, thumbnails and logs,
the time zone, the dates rule, what the nightly check covers and the AI features),
Help (save a report to send for help, open the log folder) and About (the version,
the update link and the licences).

On a new Windows setup the one folder question sets the library to the folder
you pick (default `Pictures\PhotoFlow`) and the Shutterfly export beside it, in
`Pictures\PhotoFlow photo books`. Downloads (where new files wait for a date),
the catalog, thumbnails, logs and iCloud sessions default under
`%LOCALAPPDATA%\PhotoFlow` (local, not roaming, because downloads are large),
alongside the settings file. An install made before this default changed has its
`C:\photoflow` working files (downloads, catalog, logs, thumbnails, sign-in
sessions) moved here automatically the first time it opens, quietly, with
nothing shown and nothing to answer: the folders are renamed into place and the
settings switch to match. The photo library and the photo books folder never
move, and a folder you pointed somewhere else on purpose is left alone. If the
move cannot happen PhotoFlow keeps using the old folder and notes why in its
log. This is a temporary step and will be removed in a later build.
Settings, Advanced can change the catalog, thumbnails and logs paths.
Account session paths can be changed in the configuration file. Existing
settings and account session paths are preserved when upgrading.

For the rest, open the file in Notepad and fill in:

- `[paths]`: `staging_root` (downloads land here, per source), `library_root`
  (the managed library; if left out, a `library` folder beside staging, so
  set it to a folder under Pictures),
  `catalog` (the SQLite file), `audit_log_dir` (the log folder: the JSONL
  audit trail, the sync logs and the task definition all go here; the audit
  trail rotates at 25 MB and keeps five older files, see `[logging]` in
  `config/README.md`),
  `thumbnails_root` (the Photos library's thumbnail cache, optional, default
  a `Thumbnails` folder beside the catalog; safe to delete, it is rebuilt).
- `[period]`: `timezone` (`America/Chicago`), the book year (also editable in
  Settings, Photo books), and `default`,
  the period `sync` downloads every time. The default is `since-last-sync`:
  everything since the last nightly run that finished, through today, so
  the check is up to date. It reopens the month before that run too, in case
  a photo from the end of the month reached iCloud late; photos already
  downloaded are skipped. A file that still says `last-month` is read as
  `since-last-sync`. For the first run use a small explicit month, see
  below.
- `[[accounts]]`: one table per iCloud account, with `name`, `apple_id` and
  a `session_dir` outside any synced folder.
- `[[local_sources]]`: one table per folder to import, with `name` and
  `path`. The folder is only read.

All paths outside the repo. There is no password key
and no two-factor key; see `config/README.md`.

## 3. Sign in once per account

On the window's Home screen click the `Sign in` button Home shows for a person who needs it (or the one beside them in Settings, Whose photos), and enter the
code from your device when asked. This is the one step a person does. A
scheduled run that finds the session expired, or that is asked for or
refused a code or password, records `needs_sign_in`, raises a toast, skips
that account's download and carries on. Photos that account had already
downloaded are still dated and put in their folders; the same is true after
any download that fails or stops partway. The fix is the same button.

## 4. The order the first time

Run these one at a time with the `pf` function and read each one's output
before the next. Use a small, recent month for the first download so a
problem shows up in minutes.

```
pf download --account <name> --period 2025-09
pf download --account <other name> --period 2025-09
pf import-local --source <folder name>
pf dates
pf place
pf verify
pf status
```

Then the whole chain in one go, first as a dry run, then for real:

```
pf sync --dry-run
pf sync
pf status
```

`sync` downloads the config's `default` period for every account, imports
every local source, then runs `dates` and `place` for every source. That is
all a check does: thumbnails, kinds, look-alikes, faces, the
search index, the book years and the slow re-hash of every file are done by
the window in the background while it is open, and each still has its own
command (`pf verify`, `pf thumbnails` and so on). A second `sync` right
after the first should download nothing, stage nothing and place nothing:
that is the idempotency check.

When the manual chain and two syncs look right, schedule it:

```
pf schedule install --at 02:00
pf schedule show
```

`--every N` adds a repeat every N hours after the daily start. `schedule
remove` deletes the task. The task runs as you, only while you are logged
on, with no elevation; the exe's path, the config path and the log folder
are written into it. The task starts in the folder you ran `schedule
install` from, so a relative path in the config points at the same file
for the scheduled run as it did when you ran the chain by hand. Run
`schedule install` from the folder you ran the manual chain in.

## 5. What good looks like in the log

Every `sync` writes `sync-YYYYMMDD-HHMMSS.log` in `audit_log_dir` and keeps
the newest thirty. A good one reads, top to bottom:

```
photoflow sync 0.3.0rc1 started 2026-10-25 02:00:03 CDT
accounts: primary, family
local sources: onedrive
period: since-last-sync (America/Chicago)
...
== download primary
period since-last-sync: [...]
primary: ok (observed 1240, in period 312, downloaded 312, already recorded 0, ...)
== download family
family: ok (...)
== import-local onedrive
onedrive: import-local ok (seen 980, hashed 940, staged 940, ...)
== dates primary
primary: dates ok (undecided 312, decided 312, high 300, medium 12, low 0, conflict 0, ...)
...
== place onedrive
onedrive: place ok (placed 940, ...)

counts per step:
  download primary: ok (...)
  ...
sync complete: 9 step(s) finished
```

Signs that it worked:

- The last line says `sync complete`.
- The second sync's `download` lines show `downloaded 0` and
  `already recorded N`, its `import-local` line `staged 0`, and its `place`
  lines `placed 0`.
- Every step line says `ok`. For the same check on what is already filed,
  run `pf verify`: each line should say `missing 0, modified 0, unrecorded 0`.
- `status` shows `sync: last sync <time>: complete` and
  `sync: next scheduled run <time>`.
- Nothing in the local folder was created, changed or removed.

Signs that need a look, and are not data loss:

- `held N` on a `place` line: files whose date is uncertain, waiting in
  `review`. Expected on a real library.
- `duplicates N`: the same bytes in two sources, kept once in the library.
- `needs_sign_in` on a download: iCloud wants or refused a two-factor code
  or password, or the saved session expired and the scheduled run has no
  password to renew it with. Sign in from the window and the next sync
  carries on. A provider fault reads `failed` instead, with the message
  on the same line.

## 6. What to send back when something is wrong

Send these lines, copied as they are, and nothing else is needed to start:

1. The last line of the sync log (`sync did not finish (exit N): ...
   failing steps: ...`).
2. The whole `counts per step:` block from the same log.
3. The `== <step> <source>` block for the failing step, from the `==` line
   to the next `==` line.
4. The output of `pf status` (the output copy it prints).
5. From `photoflow.jsonl` in the log folder, the lines whose `run_id` is
   the one in the failing step's `run.started` or `local.started` record
   and whose `event` ends in `.item`, `.failed` or `.incomplete`. Fifty is
   plenty. The log is rotated by size: if that run's start is not in
   `photoflow.jsonl`, look in the `photoflow.YYYYMMDD-HHMMSS.jsonl` files
   beside it (the newest name is the next oldest). The record that opens each
   check says `log_level`; at the default `normal` the lines that only say a
   photo was already there or unchanged are not written (the step's
   `*.finished` line has the count). To get every line for a run you are
   about to repeat, set Settings, Advanced, "How much the log says" to
   Detailed, or run `pf --log-level detailed <command>`.
6. If the window or the exe itself misbehaved, or a scheduled sync left no
   `sync-*.log` at all (it could not read the config or open the catalog,
   so it stopped before the log opened): `photoflow-last-run.txt` from the
   folder you ran `schedule install` in (the task starts there), and the
   task's Last Run Result from Task Scheduler.

The audit log carries no URLs, passwords or codes. Account names and file
names are in it; strip them if you like, the fields are what matter.
