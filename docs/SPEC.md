# PhotoFlow
## Product Steering Specification v2.0

**Repository:** `sentania-labs/photoflow`
**Primary platform:** Windows desktop

This document describes product direction. See [the roadmap](ROADMAP.md) for
current capabilities and planned work.

---

## 1. Executive Summary

PhotoFlow is a local-first, continuously maintained family photo library and management application.

Its primary purpose is to consolidate photographs and videos from multiple independent sources into a locally managed library, preserve original assets, identify duplicates and organizational inconsistencies, and make the collection easy to browse, search, organize, and export.

PhotoFlow combines:

- Reliable iCloud and local-folder ingestion
- A managed local photo library
- Intelligent duplicate and metadata analysis
- A graphical photo browser and review dashboard
- Virtual albums, events, people, and book-year collections
- AI-assisted photo organization and semantic search
- Export workflows optimized for Shutterfly
- Cross-source reconciliation and provenance tracking

**PhotoFlow must prioritize the preservation, discoverability, and correctness of photographs over automation, storage efficiency, or architectural sophistication.**

The application is intended primarily for personal and family use. It is not intended to become a commercial multi-tenant photo management service.

### Core product philosophy

1. Preserve originals.
2. Import safely and incrementally.
3. Organize predictably.
4. Detect problems automatically.
5. Recommend changes intelligently.
6. Require approval for destructive changes.
7. Keep the library usable independently of PhotoFlow.
8. Implement only the complexity necessary to deliver working functionality.

---

## 2. Library Architecture

### 2.1 Independent sources

PhotoFlow supports multiple independent sources:

- One or more Apple iCloud Photos accounts
- Existing local photo directories
- Previously organized historical photo archives
- Additional local directories added later

Each source retains its independent identity.

PhotoFlow must not treat independent sources as synchronized replicas.

A deletion, rename, edit, or organizational change in one source must not automatically propagate to another source.

### 2.2 Managed local library

PhotoFlow creates and maintains a dedicated local master library.

This managed library is authoritative for PhotoFlow's file organization, logical photo relationships, classifications, and user-approved metadata.

However, being authoritative does not imply that every source asset has been successfully imported. Import coverage must be independently tracked.

The library must:

- Retain full-resolution source originals.
- Maintain provenance for every imported file.
- Preserve distinct physical copies during initial import, including exact duplicates from different sources.
- Organize physical files by calendar year and month.
- Support virtual organization independent of physical directories.
- Remain accessible using ordinary filesystem tools.
- Avoid mandatory proprietary storage containers.

An illustrative physical structure:

```text
PhotoFlow/
├── Library/
│   ├── 2014/
│   │   ├── 01-January/
│   │   └── 02-February/
│   ├── 2015/
│   │   ├── 01-January/
│   │   └── 02-February/
│   └── 2026/
│       └── 10-October/
├── NeedsReview/
├── Thumbnails/
├── Exports/
│   └── Shutterfly/
└── Catalog/
```

This is conceptual, not a mandated migration of existing directories or a final directory schema.

#### A separate tree for videos (optional)

The owner may name a second folder for videos (`[paths] videos_root`, "Your videos" in Settings). It is off by default; with it off, videos are filed among the photos as before.

With it on:

- A video is filed under `<videos folder>/<year>/<month>/` by the same date rule, name rule and placement journal as a photo. Only video files go there (`.mov`, `.mp4`, `.m4v`, `.3gp`, `.avi`, `.mkv`, `.mts`, `.m2ts`, `.wmv`); every other file stays in the photos tree.
- The video half of a Live Photo stays beside its still, so the photo still plays. This is a setting (`[library] live_clips_with_photo`, default on); with it off the clip is filed with the videos.
- The videos folder is part of the managed library: the same catalog, the same provenance and integrity checks, the same duplicate and removal rules. It must be separate from the photos folder, the waiting folder, the thumbnails and the photo book copies, with none inside another.
- Choosing a videos folder never moves anything by itself. The owner is offered, once, to move the videos already filed among the photos; declining leaves them and routes only new videos. The same offer is made in reverse when the setting is turned off or changed. Each move is copy, verify, then delete, through the placement journal, and is refused whole when the folder cannot be reached or has no room.
- A video the owner later copies into the photos folder by hand is moved to the videos folder when the folder scan finds it. Home says so and offers to put it back; a video put back is left where the owner put it.
- When the videos folder cannot be reached (an unplugged drive), videos wait in the waiting folder and photos are filed as usual. Home says so.

Actual managed filenames must be collision-safe, stable, and human-readable where practical.

#### Managed filenames (slice 5 rule)

A placed file lives at `<library_root>/<YYYY>/<MM>/<name>` by default. Year and month are the file's chosen date read in `[period] timezone`: a value carrying an offset is converted, a wall clock without one is taken as written.

`[library] folder_layout` (config README) changes the folders with a token template (`{year}/{month}-{month_name}` gives `2026/04-April`); photos and videos share it. `<name>` is `<stem>-<h8>.<ext>` by default; `[library] name_format` changes its shape the same way.

Changing either one reorganizes the library: every photo and video PhotoFlow placed is moved and renamed to match, as journaled moves that survive an interruption. The owner is shown how many files move and confirms first (Settings), or runs `photoflow layout apply`; `photoflow layout` shows the plan. A reorganize that was stopped is finished before anything new is placed. Files that are not photos or videos stay where they are, a folder left empty is removed, files in Removed are not touched, and a file the owner filed by hand keeps its name. The last three layouts are kept so the owner can go back to one. There is no separate undo.

The rest of this section describes the default name:

- `<stem>` is the original filename's stem (the source's own name for the asset, from the iCloud inventory; the staged name when the source has none), with every character outside `[0-9A-Za-z._-]` replaced by `_`.
- `<h8>` is the first eight hex digits of the file's SHA-256. A Live Photo video half takes its still's `<h8>`, so the pair sorts together.
- `<ext>` is the staged file's extension, lower-cased.

The same bytes under the same original name always produce the same name, so a rerun computes the same path, and two different files that share a stem differ in `<h8>`. When the full path is nevertheless owned by another catalog row or occupied by a file the catalog does not know (identical bytes preserved from two sources, or a file PhotoFlow did not put there), the next free `<stem>-<h8>-2.<ext>`, `-3`, and so on is used, in catalog row order. Nothing in the library is ever overwritten, and nothing already there is ever renamed to make room.

### 2.3 Logical identity model

PhotoFlow must distinguish three concepts.

**Source asset**

An individual asset observed in a source library.

Examples:

- An iCloud asset from account A
- An iCloud asset from account B
- An existing local file

Source identity includes provider/source information and a stable source-specific identifier wherever available.

**Physical file**

An actual stored file, including:

- Original bytes
- Cryptographic content hash
- File size
- Format
- Managed storage path
- Associated source identity

**Logical photograph**

A photograph or related media item potentially represented by:

- Multiple physical files
- Identical duplicates
- Different encodings
- Edited versions
- Live Photo components

Logical relationships must not imply that the underlying files are interchangeable.

Uncertain relationships require user review.

---

## 3. Import and Background Maintenance

### 3.1 Continuous operation

PhotoFlow supports ongoing maintenance through configurable scheduled scans.

Required capabilities:

- Manual Sync Now
- Per-source synchronization
- Periodic scheduled imports
- Configurable scan frequency
- Import progress and status
- Last-successful-scan reporting
- Import history
- Restartable and resumable operations
- Visible errors and incomplete scans

The default experience should be:

**Configure sources once, allow PhotoFlow to maintain the library, and review findings when convenient.**

Background maintenance must work without requiring the user to keep the interactive application window open, where practical.

Use ordinary Windows scheduling facilities and existing application entry points before considering a custom daemon or service.

### 3.2 Incremental imports

An incremental import must distinguish:

- New source assets
- Previously imported and verified source assets
- Modified or replaced source assets
- Missing managed files
- Incomplete previous imports
- Assets that cannot currently be accessed

Re-running an import must not create another physical copy of the same previously imported source asset unless its underlying content has genuinely changed or an explicit recovery/reimport operation is requested.

This is **import idempotency**, distinct from duplicate consolidation.

### 3.3 Preserve every source copy

During initial ingestion, PhotoFlow must preserve the physical files associated with distinct source assets, even when their content is identical.

For example, an identical JPEG in a local folder and two iCloud accounts can produce three preserved imported copies.

These are cataloged as verified duplicates and grouped for later review.

PhotoFlow may avoid unnecessary source re-downloads when identity and verification permit, but must not silently omit the required preserved source copy from the managed library.

### 3.4 Reliability

All import operations must be:

- Idempotent per source asset
- Auditable
- Recoverable following interruption
- Safe under partial failures
- Resistant to filename collisions
- Explicit about errors and incomplete coverage

Never mark an enumeration or import scope complete unless the corresponding completion conditions are actually satisfied.

An interrupted, canceled, or failed run must not create false completion records that cause future scans to skip assets.

File transfers should use temporary destinations, verification, and atomic publication where supported.

No missing photograph should be silently classified as successfully imported.

---

## 4. Duplicate Detection and Reconciliation

### 4.1 Duplicate categories

PhotoFlow must differentiate:

**Exact duplicates**

Files with identical verified cryptographic hashes, such as SHA-256.

**Equivalent content**

Files representing substantially the same image but using different encodings, compression settings, or resolutions.

Example: HEIC original and a JPEG export.

**Edited variants**

Images originating from the same photograph but containing visible or metadata changes.

**Visually similar photographs**

Distinct photographs with substantially similar content, including burst shots and closely timed captures.

**Compound assets**

Files that jointly represent one media item, such as a Live Photo image and motion component.

These categories must not be conflated.

### 4.2 Detection workflow

PhotoFlow should automatically:

1. Identify exact duplicates using cryptographic hashes.
2. Evaluate likely image equivalence using appropriate visual methods.
3. Identify edited and resized variants where possible.
4. Associate Live Photo components using provider identifiers and compatible metadata.
5. Group related files for review.
6. Show differences in resolution, format, metadata, size, and source.
7. Suggest which files may be redundant.

### 4.3 Consolidation policy

**Manual approval is mandatory for physical duplicate consolidation.**

No background operation may automatically remove, consolidate, or replace physical copies simply because they appear redundant.

Review capabilities should include:

- Side-by-side image previews
- Full-resolution inspection where practical
- Source identity and original path
- Capture dates and metadata differences
- Format, dimensions, and file sizes
- Exact versus probable match indication
- Recommended canonical version
- Explicit retain/consolidate actions
- Batch approval for user-selected verified groups
- A way to say a proposed group is not one picture, or that every copy is wanted, so it is not proposed again

Approved consolidation must use a recoverable workflow, with an audit trail and defined quarantine/retention behavior.

The quarantine is **Removed** (section 4.4): the copies not kept are moved there, and stay until the owner puts them back or deletes them. The kept copy takes the place of the others in the owner's albums and events.

Exact copies (identical bytes) may be approved together in one action, because nothing distinguishes them; the action is still the owner's, and still recoverable. Look-alikes are decided one group at a time.

A group the owner dismisses is identified by exactly which files (exact copies) or which pictures (look-alikes) were in it. The same group is not proposed again; a group that gains a member is a new group.

Deduplication in the managed library must never cause deletion of source files or iCloud assets.

### 4.4 Removing photos and deleting them for good

The owner may remove files from the managed library: one photo, a selection, or everything a filter shows (every screenshot of one year).

**Remove is a move, and it can be taken back.**

- A removed file goes to the Removed folder inside the library (`<library>/set-aside/<date>/...`) through the placement journal: copy, verify, then delete. It leaves the browser, the counts, albums' contents as shown, exports and the photo book, and is listed under Removed.
- What was removed, when, by whom and under which filter is recorded, and the removal is audited.
- A picture is removed whole: the video half of a Live Photo goes with its still, and so does every other library copy of the same bytes. Only a file already in the library can be removed; one still waiting for a date is refused.
- A small removal of plain photos needs no confirmation, because one click puts it back. A large one, or one that takes photos out of an album or a book year, or includes photos whose kind is only a guess, is confirmed first.
- A removed file is never brought back by PhotoFlow: not by the next download from iCloud, not by an import from a folder, not by a repair. Its record and its hash stay in the catalog for exactly that reason. A copy of the same bytes that another source still holds, or delivers later, is kept where it is and not filed; it is not shown as a photo of its own. Only the owner brings the picture back, with Put back or by copying it into the photos folder by hand.
- Put back returns the file to the path it left.

**Delete for good is a separate, explicit act by the owner.**

- Only files already in Removed can be deleted. PhotoFlow never deletes a file from the library in one step, and nothing in Removed expires: no background or scheduled operation deletes anything.
- Removed is PhotoFlow's own recycle bin, and deleting from it is emptying that bin: the owner is asked once, and the default answer is not to delete. PhotoFlow does not sort the files by whether another copy exists; the owner decided that when he removed them.
- Each file is checked before it is deleted: it must be inside the Removed folder, a plain file, and still the bytes the catalog recorded. Anything else is left alone and reported.
- On Windows the file goes to the Recycle Bin when the drive has one and Windows accepts it; otherwise it is deleted outright.
- The catalog remembers the deletion (the hash stays), so the photo is not downloaded or imported again.
- Deleting from the managed library never deletes anything in iCloud or in a source folder (section 2.1).

---

## 5. Metadata Validation and Physical Organization

### 5.1 Metadata inspection

Inspect applicable metadata, including:

- EXIF capture timestamps
- Subsecond timestamps
- Timezone information
- QuickTime creation dates
- GPS information
- Original filenames
- File modification timestamps
- Image dimensions and orientation
- Apple Content Identifier and relevant asset identifiers

Metadata extraction must tolerate corrupt, incomplete, or unsupported files without aborting an entire import.

### 5.2 Confidence-based organization

PhotoFlow must evaluate multiple sources of date evidence rather than blindly accepting any single timestamp.

Potential evidence includes:

- Camera capture metadata
- Provider creation metadata
- Original source-folder placement
- Filename-derived date
- File timestamps
- Related media metadata

Organizational decisions should indicate their evidence and confidence.

**High confidence:** Automatically place files in the appropriate year/month directory.

**Ambiguous or conflicting evidence:** Place the managed copy in Needs Review.

**Missing reliable evidence:** Preserve the original and request manual classification.

Do not pretend that filesystem modification timestamps necessarily represent capture dates.

### 5.3 Review workflow

Flag problems such as:

- EXIF timestamp versus directory mismatch
- Capture date versus filename mismatch
- Missing or implausible timestamps
- Unexpected future dates
- Inconsistent timezone interpretation
- Filename collisions
- Incorrect media classification
- Missing Live Photo counterparts
- Unrecognized or corrupt files

Allow users to:

- Compare relevant metadata
- Set or correct an authoritative organizational date
- Approve renaming or relocation
- Apply corrections to selected batches
- Inspect prior decisions

Original embedded metadata should be preserved by default.

Corrections should initially update PhotoFlow's catalog and managed organization. Editing original file metadata must be a separate, explicit operation.

---

## 6. Photo Browser and Dashboard

Both are primary application experiences.

### 6.1 Dashboard

The dashboard should surface actionable information:

- Import health by source
- Last successful sync
- Assets imported recently
- Incomplete imports
- Potential duplicates
- Metadata inconsistencies
- Needs Review items
- Missing or corrupt managed files
- AI suggestions awaiting approval
- Local photos with uncertain iCloud coverage
- Storage statistics

Clicking an issue should open the corresponding review workflow, not just a log file.

### 6.2 Photo Browser

Provide a responsive visual browser with:

- Thumbnail grid
- Full-size preview
- Chronological navigation
- Year/month filters
- Media-type filters
- Source filters
- Albums and event collections
- People filters when available
- Duplicate/review indicators
- Selecting one photo, several, or everything the current filters show, and removing the selection (section 4.4)
- Metadata inspection
- Logical grouping of related assets

The browser must remain responsive with large collections.

Thumbnail generation and caching should not block imports or require AI inference.

### 6.3 Virtual organization

Support logical collections independent of physical files:

- User-created albums
- People
- Events
- Book years
- AI-suggested collections

A photograph may belong to multiple collections without creating additional physical files.

### 6.4 Book-year support

Maintain the existing configurable book-year concept, such as April 1 through March 31.

Book years are virtual organizational and export boundaries.

They must not require restructuring the physical calendar-year/month library.

---

## 7. AI-Assisted Photo Management

### 7.1 Long-term capabilities

PhotoFlow should support:

- Semantic image search
- Natural-language search
- Face detection
- Face grouping and suggested person identities
- Screenshot and document classification
- Scene descriptions
- Event grouping and naming suggestions
- Image similarity analysis
- Suggested tags and albums

Examples:

- "a child's name swimming in 2015"
- "Family pictures at Christmas"
- "Photos from our vacation"
- "Screenshots that aren't family photographs"

Search should combine suitable visual signals with catalog metadata, dates, and approved people labels.

### 7.2 Provider support

The AI interface must support configurable backends:

1. OpenAI
2. Anthropic
3. OpenAI-compatible endpoints, including local vLLM or Ollama deployments

The optional DGX Spark is a supported inference target, not a requirement.

Allow multiple saved provider/model profiles.

Configuration should include:

- Provider type
- Model identifier
- Base URL where applicable
- API credentials
- Supported capabilities
- Connectivity and capability validation
- Preferred provider per task

Do not assume every provider exposes equivalent vision, embedding, or face-recognition capabilities.

Use task-appropriate models and supported APIs.

Specialized local image embedding and face-recognition components may be appropriate where generic LLM APIs are insufficient.

### 7.3 Model comparisons

Users should be able to run selected supported AI tasks against multiple configured models.

Comparison results should include:

- Provider and model
- Prompt and relevant settings
- Model output
- Execution time
- Reported usage/cost where available
- Confidence or uncertainty, when meaningfully supported

Do not fabricate confidence scores or treat a model's self-reported confidence as calibrated probability.

Comparison results remain suggestions until accepted.

Do not create an autonomous multi-agent architecture.

### 7.4 Privacy and availability

Core photo management must function with AI entirely disabled.

The application should clearly distinguish local inference from external cloud processing.

Sending photographs, image crops, thumbnails, or identifying metadata to OpenAI or Anthropic requires explicit user authorization and a clear explanation of what is transmitted.

Cloud provider credentials must use secure storage rather than plaintext configuration files or logs.

AI results should be stored locally, associated with provider/model/version information, and be independently refreshable.

Losing AI connectivity must not affect local browsing, importing, or ordinary organizational operations.

---

## 8. Cross-Source Cloud Coverage

PhotoFlow should provide visibility into where photographs exist.

Examples:

- Present locally and in iCloud account A
- Present locally and in iCloud account B
- Present in both accounts
- Present locally but not verified in either account
- Present in an iCloud account but not yet imported
- Previously observed in iCloud but no longer present

Coverage must distinguish:

- Verified present
- Verified absent after a complete, sufficiently current scan
- Unknown or unverified
- Source currently unavailable

Filename or timestamp similarity alone cannot establish verified presence.

The goal is visibility and informed reconciliation, not automatic synchronization.

PhotoFlow should eventually help identify historical local photographs that could be uploaded to an iCloud account, without automatically uploading them or creating unnecessary duplicates.

A future explicit upload workflow may be explored separately after confirming provider capabilities.

---

## 9. Shutterfly Export

PhotoFlow must support clean, reproducible export collections suitable for manual Shutterfly uploading.

Required long-term capabilities:

- Select a configurable book year
- Select specific albums or events
- Exclude screenshots and unwanted assets where approved
- Export selected photograph versions
- Convert HEIC to JPEG where necessary
- Preserve relevant capture metadata
- Avoid filename collisions
- Group exports into understandable folders
- Generate an export manifest
- Track export generation history

Exports are derived artifacts and must not alter managed originals.

Automated Shutterfly uploading is out of scope unless separately approved.

An export manifest does not prove successful upload to Shutterfly.

---

## 10. Data Integrity and Recovery

Data preservation is a first-class product requirement.

### Required safeguards

- Source files are not destructively modified during import.
- Every imported file has verifiable integrity information.
- Import history and provenance are retained.
- Incomplete operations can be resumed safely.
- Managed filename collisions cannot overwrite existing files.
- Destructive actions require approval.
- A file leaves the managed library only by the owner's action, and first to Removed, where it can be put back (section 4.4). Deleting for good is a second, explicit action on files already in Removed; no background operation ever performs it.
- Duplicate consolidation supports recovery.
- Source and managed-library deletions remain independent.
- Catalog corruption must not render original files inaccessible.
- Relevant user-authored organization and decisions can be backed up and restored.

### Catalog

Retain SQLite unless the repository assessment establishes a concrete reason to change.

The catalog should support source assets, physical files, logical relationships, import runs, metadata assessments, collections, and review decisions.

Do not impose a wholesale schema rewrite without demonstrated necessity.

### Backup portability

Evaluate a simple, durable export/backup approach for cataloged user decisions, album membership, people labels, and organizational metadata.

Preserve the ability to recover usable photos and organizational information without dependence on a proprietary service.

A managed library is not itself a complete backup strategy. PhotoFlow should clearly communicate backup health and avoid implying that one local copy protects against disk failure.

---

## 11. Implementation Principles

PhotoFlow should remain a modest, maintainable desktop application.

Prefer:

- Existing Python application and libraries
- PySide6 GUI
- SQLite catalog
- Existing CLI functionality
- Existing iCloud adapter
- Existing packaging/release workflows
- OS-native background scheduling
- Straightforward service/module boundaries
- Testable, narrowly scoped implementation slices

Avoid:

- Microservices without a concrete requirement
- Kubernetes dependencies
- Custom message brokers
- Distributed workers
- Generic workflow engines
- Multi-agent orchestration
- Reimplementing mature photo/metadata libraries
- Generic provider frameworks unrelated to actual features
- Unnecessary schema or framework migrations
- Large speculative abstractions

Refactoring is allowed when it solves an identified problem, reduces measurable complexity, or enables an approved feature safely.

**Do not refactor merely to make the architecture appear more extensible.**

---

## 12. Delivery Roadmap

### Milestone 1: Reliable managed-library ingestion

- Validate and repair existing iCloud downloads.
- Establish source identity and provenance.
- Support managed library imports.
- Preserve distinct source copies.
- Support repeatable, resumable imports.
- Implement verified cross-source exact duplicate cataloging.
- Add periodic scheduled import support.
- Handle conflicting dates conservatively.

**Exit criterion:** Real source collections can be repeatedly imported without data loss, skipped assets masquerading as successful imports, or unintended duplicate creation from reruns.

### Milestone 2: Browser and actionable dashboard

- Photo thumbnails and preview
- Basic filters
- Import health
- Needs Review
- Duplicate groups
- Metadata inspection

**Exit criterion:** Users can understand and navigate their collections without relying on filesystem exploration or logs.

### Milestone 3: Housekeeping and guided corrections

- Advanced duplicate analysis
- Variant recognition
- Metadata correction workflow
- Screenshot classification
- Batch review
- Explicit, recoverable consolidation
- Virtual album management

**Exit criterion:** The application reliably helps improve an existing collection while preserving the ability to recover from decisions.

### Milestone 4: AI-assisted organization

- Configurable OpenAI, Anthropic, and OpenAI-compatible providers
- Optional DGX Spark integration
- Face detection and grouping
- Semantic indexing and search
- Automatic event suggestions
- Provider/model comparison
- Approval-based classification

**Exit criterion:** Users can find and organize photographs using semantic descriptions and people identities, with usable offline baseline functionality.

### Milestone 5: Export and cloud reconciliation

- Shutterfly book-year export
- Export transformations and manifest
- Cross-account cloud coverage analysis
- Identification of historical photos not verified in iCloud
- Guided upload preparation

**Exit criterion:** Users can reliably prepare photo-book collections and understand the coverage of their historical photo archives.

Milestone ordering is directional, not authorization to implement everything. Small changes from a later milestone may be pulled forward when they directly enable the approved next slice.

---

## 13. Acceptance and Testing Strategy

Tests should include representative synthetic and permitted real-world corpora covering:

- Repeated imports
- Interrupted downloads
- Authentication expiration
- Partial source enumeration
- Identical files across sources
- Different content with identical filenames
- HEIC and JPEG equivalents
- Edited image variants
- Live Photos
- Missing or incorrect EXIF data
- Timestamp and timezone disagreements
- Conflicting year/month placement
- Source assets removed after import
- Managed files missing after import
- Failed cloud connectivity
- Catalog recovery scenarios
- AI services unavailable
- Large directory browsing and thumbnail generation

Synthetic tests should verify deterministic behavior and failure safety.

Real collection tests must confirm integration with actual iCloud behavior.

Do not use private family photographs as committed test fixtures.

Tests must not modify actual source libraries or transmit private assets to cloud inference services without explicit authorization.

---

## 14. Definition of Success

PhotoFlow is successful when a user can:

1. Configure multiple independent iCloud and local photo sources.
2. Reliably import them into one managed local library.
3. Leave scheduled maintenance running with minimal supervision.
4. Browse family photographs through a fast, intuitive application.
5. Identify and review duplicates, metadata errors, and organizational problems.
6. Preserve every original unless explicitly approving consolidation.
7. Find photos by time, people, events, or natural-language descriptions.
8. Prepare clean Shutterfly photo-book exports.
9. Understand which historical photographs exist locally versus in each iCloud account.
10. Trust that PhotoFlow never silently loses, overwrites, or destructively modifies family photographs.

**Final principle: PhotoFlow exists to manage photographs, not to become an engineering project in its own right.**
