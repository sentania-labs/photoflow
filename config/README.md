# photoflow config schema (Phase 1a)

`config.example.toml` is the synthetic example. Copy it to
`config/config.toml` and edit that copy. `photoflow --config PATH` overrides
the location.

## Format

Configuration uses TOML, parsed by Python's standard-library `tomllib`.
Keep local settings and credentials out of version control.

## Keys

### `[app]`, optional

`check_for_updates` defaults to `true`. Set it to `false` to disable the
background GitHub release check at launch.

### `[paths]`

| Key | Meaning |
| --- | --- |
| `staging_root` | Downloaded originals land in `staging_root/<account>/`, and copies from a local source in `staging_root/<source>/`, until `photoflow place` moves them into the library. `photoflow verify --repair` moves a modified copy aside into `staging_root/quarantine/<account>/` under its own name before re-staging it. Outside the repo. |
| `library_root` | Optional. The managed library: `photoflow place` moves every file with a sure enough date to `library_root/<YYYY>/<MM>/<name>` (naming rule in `docs/SPEC.md` section 2.2, template in `[library] name_format`). Default when left out: a `library` folder beside `staging_root`. A new install writes it explicitly, as `Pictures\PhotoFlow`, so it is not under PhotoFlow's app-data folder. Must not be inside `staging_root`, nor contain it. Outside the repo. |
| `catalog` | The SQLite catalog file: one row per staged file, keyed by source asset (account or local source, asset id, still or video half), plus one row per import, verify, dates, place or local import run, one per iCloud asset the enumeration walk has seen, one per path a local walk has seen, one date decision per staged file once `photoflow dates` has read it, the journal of every move `photoflow place` made or attempted, one Needs Review row per file it held, one duplicate mark per file it left in staging because the library already holds its bytes, and (since schema v9) one perceptual hash per thumbnailed file with the variant groups `photoflow variants` found, (since schema v10) the chain of date decisions a correction replaced, (since schema v11) one kind per judged file (photo, screenshot, document, unknown) with the evidence and your own word when you gave one, (since schema v12) the consolidations you approved with every copy they set aside, (since schema v13) your albums and the book years with their members, and (since schema v14) your AI provider profiles (never a key), their validations and the authorizations you recorded for a cloud profile, (since schema v15) the captions and embeddings `photoflow index` made, (since schema v16) the suggestions `photoflow suggest` cut or asked for with the tags you accepted, (since schema v17) the comparison runs and their results, (since schema v18) the Shutterfly exports `photoflow export run` wrote and the files you excluded from them, (since schema v19) the faces `photoflow faces` found (boxes, embeddings, crop keys; which file and which model), which files it scanned, the people it suggested and the ones you named, and your approvals and rejections, (since schema v20) the SHA-256 of each iCloud original `photoflow coverage hash` downloaded only to compare, (since schema v21) the AI connections that group your profiles with each model's short name and where each capability came from, the routing you chose on the AI features page (Settings, Advanced) and the AI on/off switch, (since schema v22) how each sync run was started (scheduled or manual), which decides what moves the `since-last-sync` anchor, (since schema v23) the held-as-ambiguous date decisions forgotten so an offset of "Z" is read as UTC on the next `dates` pass, and (since schema v24) where each iCloud asset sat in iCloud's list on the latest walk, with the last walk that ran to its end kept as a whole, recorded only so logs and help reports can show whether positions and ids stay put (nothing reads them to decide what a check lists or downloads), and (since schema v25) the library scan's memories: the bytes a library file held before you edited it in place, the files you deleted by hand, and the hand-placed files sitting in a folder that does not match their date (with the ones you chose to leave there), and (since schema v26) for each face with no name the face it is a near twin of and the named person it looks a bit like, your No to a face being a given person, the faces you dismissed, the one change to the people that can still be undone, and the face data you removed while it waits to be erased; the same step drops the suggested people earlier versions made on their own and keeps the name of every person you named, without their old face links (the faces are offered again under "Who is this?"). An older catalog is migrated on first open, with a copy of the state it was found in left at `<catalog>.bak-v1`, `<catalog>.bak-v2`, `<catalog>.bak-v3`, `<catalog>.bak-v4`, `<catalog>.bak-v5`, `<catalog>.bak-v6`, `<catalog>.bak-v7`, `<catalog>.bak-v8`, `<catalog>.bak-v9`, `<catalog>.bak-v10`, `<catalog>.bak-v11`, `<catalog>.bak-v12`, `<catalog>.bak-v13`, `<catalog>.bak-v14`, `<catalog>.bak-v15`, `<catalog>.bak-v16`, `<catalog>.bak-v17`, `<catalog>.bak-v18`, `<catalog>.bak-v19`, `<catalog>.bak-v20`, `<catalog>.bak-v21`, `<catalog>.bak-v22`, `<catalog>.bak-v23`, `<catalog>.bak-v24` or `<catalog>.bak-v25`. `photoflow status --account NAME` reads it (and `photoflow status` with no account shows every source and the last `sync`, recorded as a run of kind `sync`); `photoflow verify` checks every recorded file against it. |
| `export_root` | Optional. Where `photoflow export run` writes the Shutterfly export: `export_root/<book year or album name>/<YYYY-MM>/<name>.<ext>`, named as the file is named in the library (whatever `name_format` it was placed under, with `-2`, `-3` only when two files in one folder would share a name), HEIC and HEIF converted to JPEG at quality 92 with the EXIF dates, orientation and GPS carried over, every other file copied byte for byte, and a `manifest.json` and `manifest.csv` in each folder (the manifest records what PhotoFlow wrote; it does not prove an upload). Default when left out: a `Shutterfly export` folder beside `staging_root`. A new install writes it explicitly, as `Pictures\PhotoFlow photo books`. Must not be inside `staging_root` or `library_root`, nor contain either: an export never writes into the library. Outside the repo. |
| `videos_root` | Optional. A second library tree for videos ("Your videos" in Settings). Left out, videos are filed among the photos. Set, `photoflow place` files every video (`.mov`, `.mp4`, `.m4v`, `.3gp`, `.avi`, `.mkv`, `.mts`, `.m2ts`, `.wmv`) under `videos_root/<YYYY>/<MM>/<name>` by the same date and name rules; every other file stays under `library_root`. The video half of a Live Photo stays with its still unless `[library] live_clips_with_photo` is `false`. Must not be `library_root`, `staging_root`, the thumbnails folder or `export_root`, nor inside or around any of them, nor overlap a `[[local_sources]]` folder. Setting it moves nothing: `photoflow videos` prints what a move would do, `photoflow videos move` moves the videos already filed (copy, verify, delete, one at a time; `--from DIR` names the folder the setting held before a change) and `photoflow videos put-back --ids` returns some. A video copied into the photos folder by hand is moved by the next folder scan. While the folder cannot be reached, videos wait in staging (`place.item` pending, reason `videos_folder_unavailable`) and photos are filed as usual. Outside the repo. |
| `audit_log_dir` | Directory for the JSONL audit trail (`photoflow.jsonl`, rotated by size: see `[logging]`). `photoflow sync` also writes one `sync-YYYYMMDD-HHMMSS.log` per run here and keeps the newest thirty, `photoflow schedule install` saves the Task Scheduler definition here (`photoflow-sync-task.xml`) and makes it the task's working folder, so the windowed exe's `photoflow-last-run.txt` lands here too. |

### `[download]`, optional

`workers` is an integer from `1` to `4`, default `2`. Settings, Advanced has a
Download speed box that writes it; or set `workers = 4` for the
parallel-download pilot, or `workers = 1` for the synchronous path.
It applies to `download` and the download phase of `sync`, including GUI runs.
At most that many assets have a pending transfer. Live Photo complements follow
their still on the same worker. Catalog writes and final placement stay on the
owner thread. Parallel cancellation closes active responses and discards only
uncommitted partials; completed files remain cataloged. A Stop with transfers
in flight cancels them, writes `asset.cancelled` (not `asset.failed`) and
closes the run as stopped; they resume on the next run. One-worker cancellation
retains the existing asset-boundary behavior.

The existing `photoflow.jsonl` event log records:

| Event / fields | Meaning |
| --- | --- |
| `transfer.pool`, `workers` | Effective transfer count. A custom provider without isolated transports uses one. |
| `provider.page`, `page_request_ms`, `request_kind` | Monotonic duration of a CloudKit page request, for enumeration or refresh. |
| `asset.downloaded`, `complement.downloaded`, or their `.failed` events | `get_headers_ms` measures the GET call through response headers, `get_first_byte_ms` the wait through the first streamed chunk, `stream_end_ms` the attempt through response closure, and `write_hash_ms` time spent writing and hashing chunks. |
| Successful download events, `catalog_ms`, `rename_ms` | Catalog commit and final same-directory installation durations. |
| `transfer.progress` | Cumulative `downloaded_bytes` and `elapsed_ms`, at most once per second per active stream. Owner backpressure can coalesce updates; completion carries the final byte count. |
| `transfer.retry`, `retry_cause` | Actual expired-link refresh attempt. Existing refresh success/failure events follow. No new automatic retry policy. |

Durations are milliseconds from monotonic clocks. Stage durations overlap
between workers, so adding them does not give wall time. `write_hash_ms` is a
subset of `stream_end_ms`, not extra time. `url_age_ms` remains the age of the
page's signed URL when GET starts, not request duration. No URLs, cookies,
response bodies or credentials are added to the log. Compare whole-run elapsed
time, bytes and failure rates on Windows before concluding the pilot is faster.

### `[logging]`, optional

How much the audit log (`photoflow.jsonl` in `audit_log_dir`) says, and how large it may grow.

| Key | Meaning |
| --- | --- |
| `level` | `"normal"` (the default) or `"detailed"`. Normal leaves out the per-item lines that only record that nothing happened: a file already present, unchanged since the last walk, already recorded, or skipped as not a photo (`classify.item`, `variants.item`, `faces.item`, `index.item`, `thumbnails.item`, `local.item`, `verify.item` of class `ok`, and `export.file` with outcome `present`). It always writes every step's summary line (`*.finished`, with the counts of what was left out), every item that was acted on, every failure or anomaly, and everything the help report and the iCloud listing and position recordings read. Detailed writes every line, for debugging. Settings, Advanced has a "How much the log says" box that writes it, and `photoflow --log-level detailed COMMAND` overrides it for one command. The record that opens each check (`sync.started`, `run.started`) carries a `log_level` field with the level in force, and the help report states it. |
| `max_mb` | A whole number of megabytes from `1` to `4096`, default `25`. When `photoflow.jsonl` passes this size it is renamed to `photoflow.YYYYMMDD-HHMMSS.jsonl` (UTC, at a line boundary, never mid-record) and a new one begins, with an `audit.rotated` line naming the file it left. |
| `keep` | A whole number from `1` to `100`, default `5`. How many rotated files are kept beside the current one; the oldest beyond that are deleted. A rotated file that still holds lines of the newest check (the sync or download run the help report reads) is kept past this count until a newer check has started, so the only record of an unfinished check is never deleted. |

The whole log is therefore at most about `max_mb * (keep + 1)` megabytes, plus any file the newest check still needs. Rotation applies at both levels. The GUI, the console and the scheduled task may all write the log at once: every writer in a process shares one handle, a small `photoflow.jsonl.rotating` file keeps two processes from rotating together, and on Windows (where a file another program has open cannot be renamed) a handle idle for five seconds is closed, and a writer whose rename is refused keeps appending to the current file and tries again later, so a rotation can be late but no line is lost or torn. The help report, the file inspector and `diagnose` read the current file and the rotated ones as one log. The per-run `sync-*.log` files are already bounded (the newest thirty are kept) and `photoflow-last-output.txt` is replaced each run, so neither needs this.

### `[period]`

| Key | Meaning |
| --- | --- |
| `timezone` | IANA name. The one zone every period boundary resolves in, and the zone `photoflow dates` reads an EXIF or QuickTime wall clock in when the tag carries no offset and the file has no GPS position (a position's own zone is used instead, offline; see the README's Capture dates and GPS). Required. Settings, Advanced (Time zone) edits it. |
| `book_year_start_month` | Default `4`. The shared book-year start for imports, albums and exports. Legacy `[library] book_year_start` is read if these keys are absent and migrated on the next settings save. If both are present, these keys win and a warning identifies the ignored value. |
| `book_year_start_day` | Default `1`. See `book_year_start_month`. |
| `default` | Period used when `--period` is omitted, and the period every `photoflow sync` downloads for every account, so it is what the nightly check covers. Default `since-last-sync`: everything from the month before the last scheduled sync began through the end of this month, so the check is up to date with today. The month of overlap catches a photo from the end of that month that reached iCloud late, and photos already downloaded are skipped. A sync that stopped, failed or needed a sign-in is not the last sync, so a run of bad nights is covered by the next good one; with no scheduled sync finished yet it counts from the first one tried, and with none tried it is last month plus this month. Manual imports such as Home's "Get earlier photos", the first run's "Another period" or `photoflow sync --period` never move it. An older file that says `last-month` is read as `since-last-sync` with no edit; any other period (`this-book-year` for one) is kept as written. `all` is refused here: a scheduled sync must name a bounded period. Settings, Advanced (What the nightly check covers) writes this value. For a one-off, `photoflow sync --period SPEC` (or `download --period SPEC`) takes `YYYY-MM`, `YYYY-MM..YYYY-MM`, `book-year:YYYY`, `range:YYYY-MM-DD..YYYY-MM-DD` (both days included, in the configured time zone) or `all`. |

### `[library]`, optional

| Key | Meaning |
| --- | --- |
| `name_format` | Default `"{stem}-{id}"`, the slice 5 name (`IMG_4821-3fa91c2e.heic`). The template for the name of a file `photoflow place` puts in the library, without its extension (the staged file's, lower-cased, is added). Tokens: `{date}` (YYYYMMDD), `{time}` (HHMMSS), `{year}` `{month}` `{day}` `{hour}` `{minute}` `{second}` (the chosen date in `[period] timezone`, the same reading that picks the folder), `{stem}` (original name), `{source}` (account or local source name) and `{id}` (first eight hex digits of the SHA-256). The result is sanitised to `[0-9A-Za-z._-]`; a format with a path separator, an unknown token, unbalanced braces or no token is refused when the config loads. A format without `{id}` still never overwrites: when two different files would share a name, `-<id>` is appended to the later one (files are ordered by SHA-256, not by download order, so the choice is the same on every run), then `-2`, `-3`. A rendered name over 200 characters is cut and ends on `-<id>`, and a Windows device name (`CON`, `NUL`, `COM1`, ...) gets a trailing `_`. A change renames the files already in the library too (see `folder_layout`). Settings, Where photos go, File names edits it. Legacy `book_year_start` in this table is migrated (see `[period]`). |
| `folder_layout` | Default `"{year}/{month}"`. The folders `photoflow place` files a photo or video into under `library_root` (and `videos_root`), from its chosen date. Tokens: `{year}`, `{month}` (two digits), `{month_name}` (April), `{month_short}` (Apr), `{day}`. `/` or `\\` starts a new level, so `"{year}/{month}-{month_name}"` gives `2026/04-April`. Any shape is allowed; a layout with an unknown token, no token, an absolute path, a `..` level or a character Windows forbids in a folder name is refused when the config loads. Changing it, or `name_format`, reorganizes the library: the photos and videos PhotoFlow placed are moved and renamed to match, by the next run or by `photoflow layout apply` (`photoflow layout` shows what would move). Files that are not photos or videos stay put, emptied folders are removed, and the last three layouts are remembered for going back. Settings, Where photos go, Folder layout edits it and asks before moving anything. |
| `live_clips_with_photo` | Default `true`. With `[paths] videos_root` set, whether the video half of a Live Photo stays beside its still under `library_root` (`true`) or is filed with the videos (`false`). Ignored without `videos_root`. Settings, Where photos go, Keep Live Photo clips with their photo edits it. |

### `[dates]`, optional

| Key | Meaning |
| --- | --- |
| `tolerance_seconds` | Default `120`. Settings, Advanced (Two dates are the same when within) edits it in whole minutes. How far apart two trustworthy date sources (EXIF, QuickTime, the iCloud asset date) may be and still agree. Within it, two agreeing sources are `high` confidence; beyond it they are a `conflict` that `photoflow dates` records for review and never resolves by guessing. A date tag with no timezone is read in the zone at the file's GPS position, else in `[period] timezone`, before the comparison; if only some other zone would bring it within the tolerance, the file is `medium` (one source's word, with a note), not `high` and not a `conflict`. The whole table may be omitted. |

### `[variants]`, optional

| Key | Meaning |
| --- | --- |
| `max_distance` | Default `6`. How many of the 64 bits of two files' perceptual hashes may differ and the two still be one picture (the same picture at another size, quality or format, a HEIC and its JPEG export, a Live Photo still and its export). `photoflow variants` (and the window's background preparation) hashes each file's grid thumbnail and groups the files within this distance whose dates agree within `[dates] tolerance_seconds`; a resize or a re-encode moves none to three bits, a small crop up to six, a different picture about thirty. The groups are shown with the evidence and a suggested keeper; nothing moves. From `0` (identical hashes only) to `16`. The whole table may be omitted. |

### `[classify]`, optional

| Key | Meaning |
| --- | --- |
| `device_screens` | Default `[]`. Screen sizes, as `"WIDTHxHEIGHT"` strings, added to the built-in table `photoflow classify` (and the window's background preparation) matches each file's pixel size against: a file exactly the size of a known iPhone, iPad, Android or desktop screen is probably a screenshot. The pass judges every file a `photo`, a `screenshot`, a `document` or `unknown` from its pixel size, its container (a PNG with no camera maker note, camera model or GPS), its EXIF camera facts, its name (`Screenshot`, `Scan`, `Receipt`, `IMG_`) and a near-white border on its thumbnail, with the evidence shown in the inspector; a size added here reaches the files already judged on the next pass. `photoflow classify set ID KIND` records your own word, which no later pass overrides (`auto` withdraws it). No AI provider is used and nothing moves. The whole table may be omitted. |

### `[faces]`, optional

| Key | Meaning |
| --- | --- |
| `twin_distance` | Default `0.3`. The cosine distance (0 identical, 1 unrelated) within which a face is "just like" another: its near twin. Naming a face on the People page (or `photoflow people name FACE NAME`) names that face and the faces within this distance of that face itself, never of a neighbour of a neighbour, and nothing looser. SFace calls a distance under about 0.64 the same identity; this is far tighter on purpose. From `0.05` to `0.6`. |
| `loose_distance` | Default `0.55`. The cosine distance within which a face with no name "looks a bit like" a face you confirmed for a named person. Such a face is only ever asked about ("Is this Scott?", yes or no), once three people are named, and never named on PhotoFlow's own word. From `0.1` to `1.0`, and not smaller than `twin_distance`. |
| `min_score` | Default `0.8`. The detector's confidence below which a box is not counted as a face. From `0.1` to `1.0`. |
| `min_face_size` | Default `40`. The smaller side of a face box, in pixels of the preview thumbnail (long edge 1280), below which the face is too small to embed usefully and is left out. From `8` to `1280`. |
| `threshold`, `min_cluster` | Ignored. They belonged to the grouping that strung faces into suggested people, which is gone. Both are still accepted, with any value, so settings written for an earlier version load. |

The models (YuNet 2023mar, MIT, 233 KB; SFace 2021dec, Apache 2.0, 38.7 MB; both from OpenCV's model zoo at a pinned commit) are not in the exe and not config: `photoflow faces download-models` or the People page's "Download face models" button fetches them once into `face-models` under `photoflow` in the user's local application data (`%LOCALAPPDATA%` on Windows; the environment variable `PHOTOFLOW_FACE_MODELS` names another folder), checks each file's byte count and SHA-256 against the values pinned in `photoflow.faces` before it is used, and saves the local profile `local-faces` (type `local_onnx`) that the `faces` task then uses. They run on this machine through the `onnxruntime` CPU wheel; nothing leaves it. Face crops (160 pixel square JPEGs) are cached under `faces` beside the thumbnails; embeddings, boxes, the people you named, your yes and no answers and what you dismissed live in the catalog (schema v19 and v26). `photoflow people remove PERSON` or `remove --everyone` sets them aside for thirty days (`photoflow people restore ID` brings them back) and then erases them; `photoflow people erase ID` erases them at once. The whole table may be omitted.

### `[coverage]`, optional

| Key | Meaning |
| --- | --- |
| `max_age_days` | Default `30`. How old a complete walk of an iCloud account may be and still count as a current enumeration. `photoflow coverage` only says a file is "verified not in iCloud" when every account has such a walk and every asset in it has been hashed; an older walk leaves the file "not verified (unknown)". A whole number of days, 1 or more. |

`photoflow coverage hash --account NAME` walks the account and downloads each original not yet hashed (and each Live Photo video half) only to take its SHA-256; the bytes are discarded and only the hash is kept, in the catalog (schema v20). Nothing is uploaded and nothing in iCloud or in a local folder is changed. The whole table may be omitted.

### `[suggest]`, optional

| Key | Meaning |
| --- | --- |
| `event_gap_hours` | Default `4`. `photoflow suggest run` walks every placed file in time order and starts a new event candidate where the gap to the previous file is longer than this many hours. A candidate is a suggestion of kind `event` with its start, end and count; it exists with AI off, unnamed, and you can accept it under a name you type, which makes an album of kind `event` in the Browser's Albums list under "Events". These three keys drive the command line only; the Events page picks its own occasions by day (decision 034, December 2026 amendment) and does not read them. |
| `event_distance_km` | Default `25`. When two consecutive files both carry a GPS position (read from the EXIF into the thumbnail cache's facts sidecar; a sidecar written before this slice is upgraded once from the file's bytes), a new candidate also starts where they are further apart than this many kilometres. A file with no position never splits a burst. |
| `min_event_files` | Default `3`. A burst of fewer files than this is not a candidate. |

The whole table may be omitted. With `[ai] enabled = true` and a profile declaring `text` chosen for the `suggest` task, the run also asks that model, through `authorize(profile, "suggest", "metadata")`, for a name per candidate, up to five tags per captioned photo and album proposals across the library; what is sent is text only (dates, counts, the captions `photoflow index` stored and approved people's names), never a file name, a location or an image. Every suggestion is stored with provider, model, version, time and the evidence it was made from. Events and albums are applied only when you accept one (`photoflow suggest accept ID`, or by naming an occasion on the Events page); generated tags are applied quietly as search words, with nothing to approve, and can be removed from a photo's details. `suggest decline ID` records a no that is never suggested again; `suggest refresh [--declined]` drops the open suggestions and runs again; `suggest forget` deletes the open suggestions and nothing else. Tags are a Browser filter (`tag=`), appear in the inspector as "PhotoFlow noticed" and are read by the search.

### `[ai]`, optional

| Key | Meaning |
| --- | --- |
| `enabled` | Default `false`; the initial value only. Once you flip the AI switch on the AI features page (Settings, Advanced) the choice is saved in the catalog and overrides this key. While false, every AI call is refused by the authorization gate (`photoflow.providers.authorize`) and only a local profile can be validated, so core photo management runs with AI entirely off. Set `true` once a profile is saved and, for a cloud profile, authorized. |
| `credentials_file` | Default: `ai-credentials.enc` under `photoflow` in the user's local application data (`%LOCALAPPDATA%` on Windows). Where an API key goes **only when no OS keyring is available** on the machine; on Windows the key goes to Credential Manager through the `keyring` package and this file is never written. `photoflow ai status` and the AI features page (Settings, Advanced) say plainly which store is in use. The file is encrypted with a key kept in a second file beside it; neither holds a key in plaintext. |

### `[ai.tasks]`, optional

| Key | Meaning |
| --- | --- |
| `caption`, `embed`, `faces`, `search`, `suggest` | Each optional; the value is a saved profile's **name**. The provider that task uses; the initial choice only, since a routing choice saved on the AI features page (Settings, Advanced) overrides it. A task not named here falls back to the first local profile declaring the task's capability (`vision`, `embeddings`, `face`, `text`, `text` respectively), then to a cloud profile that holds at least one authorization, and never to a cloud profile without one. `photoflow ai status` shows the choice and its reason per task. `suggest` (roadmap slice 20) is the text model that names event candidates and proposes tags and albums; it receives metadata only, under the `metadata` authorization for a cloud profile. |

Profiles and keys are **not** config. A profile (name, type `openai`, `anthropic` or `openai_compatible`, model, base URL, declared capabilities) is saved in the catalog by `photoflow ai add NAME --type T --model M [--base-url URL] [--capabilities text,vision,embeddings,face] [--cloud]` or the window's AI features connection dialog (Settings, Advanced) (a connection owns its models; each model is still a profile underneath; profiles saved before schema v21 that share an address and key are grouped when the credential store becomes available, and the original rows are kept), so the config holds only the profile's name. A key is given with `--key-stdin`, through the environment variable `PHOTOFLOW_AI_KEY_<NAME>`, or typed at a terminal with no echo (`photoflow ai set-key NAME`); never on the command line and never in this file. A profile's locality is decided from its address: `localhost` (including its subdomains) and private or link-local IP addresses are local; everything else is cloud and sends nothing until `photoflow ai authorize NAME --kind metadata|thumbnail|crop|full_image` (or the cloud permission checkboxes in that dialog) has shown exactly what would be transmitted and recorded your word, with its wording and time, in the catalog. `photoflow ai authorizations` lists them; `photoflow ai revoke` withdraws one. `--cloud` marks a profile cloud whatever its address says; nothing can mark a cloud address local. A fourth type, `local_onnx`, is the face models running in this process (`photoflow faces download-models` saves it as `local-faces`); it has no address, is local by construction and cannot be marked cloud. The `faces` task (roadmap slice 18) is the face pass: it runs only while `enabled` is true and a profile with the `face` capability is chosen, every pass starts at the gate for the `crop` payload kind, and a cloud vision profile chosen for it receives only the small face crop, never the picture. The semantic index and the search (roadmap slice 19): `photoflow index` captions each photo from its grid thumbnail through the `caption` task's profile (`authorize(profile, "caption", "thumbnail")`) and embeds each caption plus the file's catalog words through the `embed` task's profile (`authorize(profile, "embed", "metadata")`); the window's background preparation runs it (a check does not), and `photoflow index forget` deletes every caption and vector. The Browser's search box and `photoflow search "words"` read years, months, seasons, holidays, kinds, states, sources, albums, book years and approved people's names from the catalog alone, with AI off or on; with AI on and an index built, the plain words are embedded once through the `embed` task's gate and the results rank by meaning. No setting is added for any of this: the index and the search take their profiles from `[ai.tasks]` and the fallback rule above.

### `[[accounts]]`, one table per account

| Key | Meaning |
| --- | --- |
| `name` | photoflow's name for the account. Used in paths, logs, and `--account`. Not only dots, and no two account or local source names may differ only in capital letters (they would share one folder on Windows). |
| `apple_id` | The Apple ID to authenticate as. |
| `session_dir` | Where the iCloud session and cookie jar live. Outside the repo, always. |

The whole array may be omitted: a config with no account loads, and the window's Settings, Whose photos adds the first one.

### `[[local_sources]]`, optional, one table per local folder

| Key | Meaning |
| --- | --- |
| `name` | photoflow's name for the folder. Letters, digits, `.`, `_` and `-` only. It shares one namespace with the account names: every pass that takes `--account NAME` (`verify`, `dates`, `place`, `review`, `status`) takes a local source's name too, and `import-local --source NAME`, `duplicates --source NAME` and `local-only --source NAME` name it the same way. |
| `path` | The folder to import, walked recursively. **Read only**: `photoflow import-local` copies each photo and video under it into `staging_root/<name>/` (a rerun skips files whose size and mtime are unchanged without reading them; `--full-hash` hashes every file again); nothing under the folder is ever written, renamed or deleted, and `place` moves the staged copy, never the original. Must not be inside `staging_root` or `library_root`, nor contain either. Hidden folders and files (names starting with `.`, and Synology `@eaDir` folders) and symlinks are skipped; files that are not a photo or a video are skipped and reported. |

The whole array may be omitted. A local file's asset id is its sha256, so a file moved or renamed inside the folder is the same asset and is not staged twice, and a file whose bytes change is a new asset (the old row keeps its staged copy and its history). A local file whose bytes an iCloud account also holds is staged like any other and listed by `photoflow duplicates`; `place` puts one copy of such a pair in the library and marks the other. `photoflow local-only --source NAME` lists what the folder holds that no iCloud account does.

## What is deliberately absent

There is no password key, no two-factor key, and no AI API key.

An AI provider's key goes to the OS keyring (or, when there is none, to
the encrypted file named by `[ai] credentials_file`) through `photoflow ai
set-key` or the AI features connection dialog (Settings, Advanced); the config holds only the profile's name,
and `[ai]` refuses any other key with the reason.

A password, when one is needed at all, is read from the environment variable
`PHOTOFLOW_PASSWORD_<ACCOUNT>` (account name upper-cased, non-alphanumerics
replaced with `_`). A trusted session usually needs no password, because the
stored session token is revalidated first.

A two-factor code is typed by a human, either into the PhotoFlow window (Sign in on Home
or under Settings, Whose photos; the only route the windowed `PhotoFlow.exe` has, since it runs
with no console) or into `photoflow auth` at a terminal. It is never read from
config, an environment variable, or a stored file. This is a constitution
invariant, and the absence of a config key for it is how the invariant is
enforced structurally rather than by policy.

## Windows paths on a Linux host

Development runs on Linux and the target runtime is Windows, so the loader
accepts drive-letter and UNC paths and normalizes them rather than mangling
them. Write the config for the target machine.
