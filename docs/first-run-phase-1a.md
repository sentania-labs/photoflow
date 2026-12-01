# Phase 1a: First Run Walkthrough (Windows)

This document walks through the first live test of Phase 1a on Windows, using the PhotoFlow GUI release.

## 1. Download and Run

Download `PhotoFlow-Setup-<version>.exe` from the GitHub Releases page and run it to install (see the README), or download the portable `PhotoFlow.exe`.

Launch PhotoFlow from the Start menu (installer) or double-click `PhotoFlow.exe` (portable).
**Cold Unpack Wait**: On the very first launch, the single-file executable extracts its bundled contents to a temporary directory. You will need to wait `<FIRST_LAUNCH_SECONDS: measured after the release is cut>` for the application window to appear. Please do not launch a second copy while waiting.

## 2. Configuration

Before the first launch, no manual configuration file setup is required. The application handles configuration internally.

When the application opens with no settings, it shows three short steps with no sidebar: where your photos should go (one folder, offered as Pictures > PhotoFlow), whose photos they are, and which photos to get first. Continue on the first step writes the settings file at `%LOCALAPPDATA%\photoflow\config.toml` (e.g., `C:\Example\YourUser\AppData\Local\photoflow\config.toml`) with the folder you chose; the second step adds each person by name ("You" first) and Apple ID and signs them in; the third picks the first photos to get ("Recent photos" by default: last month through today, with a ticked box that sets up the nightly check) and Start runs the first import and lands on Home. `docs/FIRST-RUN.md` section 2 has the full description.

The one Settings page (Whose photos, Where photos go, and Advanced) changes the folders and people later and apply their changes in place; after editing the file by hand, restart `PhotoFlow.exe`.

*Note: iCloud sessions are stored in the configured session directory (by default under `%LOCALAPPDATA%\PhotoFlow\sessions`), ensuring credentials and session state never enter the repo.*

## 3. Authentication and 2FA

Phase 1a requires establishing a session for each account. **Interactive Apple 2FA is a manual step** and the design accommodates this pause. You must have your trusted Apple device handy.

On the **Home** screen, check whose photos are up to date. If an account needs you to sign in, Home says so at the top with a **Sign in** button for that person; click it to start the authentication process.

**What to expect at the 2FA prompt:**
The UI will open a sign-in sheet over the window. If Apple wants a password it asks for that first (Continue), then for a two-factor code:
1. Check your iPhone/iPad/Mac for the Apple ID sign-in request.
2. Tap "Allow" and note the 6-digit code.
3. Enter the 6-digit code into the boxes and click Verify.

While the sheet says "Checking with Apple..." it is waiting on Apple's answer. A refused code puts the sheet back on the code boxes with a hint, and you get up to three tries before the sign-in is recorded as rejected. On success the sheet shows "Signed in" and the sync continues; click Done.

**Session Lifespan:**
A valid session is saved in the session directory you configured. On later runs, the application re-uses this session without prompting. If the token expires, the session health will show Sign-in needed, and you will need to authenticate again.

## 4. The Test Download

To trigger the incremental download to your staging tree, use the **Home** screen and click **Check now** (which also organizes and checks what it downloads).

### What a Good Run Looks Like
A successful run will silently enumerate the iCloud library for the configured period and download the target files to the staging directory. It enforces **idempotency per source asset**: an asset already staged and recorded in the SQLite catalog is never staged twice, a staged file that went missing is put back, and the same photo present in both accounts is kept once per account and flagged as an exact duplicate. If you cancel and restart the run, it is perfectly safe to repeat.

## 5. Artifacts: Audit Log and Catalog

Phase 1a enforces two core guarantees: idempotency and auditability. These artifacts land in the locations defined in your config:

*   **The Catalog (`catalog.db`):**
    This SQLite database holds one row per staged file (source account, asset id, role, path, sha256). It is what keeps a repeated run from staging an asset twice, and what groups exact duplicates across accounts. It also records every import run (started, finished, complete or not, counts) and every asset the iCloud walk has observed, so `photoflow status --account NAME` can report the last successful run, its counts, and how much of the account is not yet imported. Home shows the same last-import line beside each source.
*   **The Audit Log (`audit.jsonl`):**
    This JSON Lines file captures every action taken on selected assets (e.g., downloaded, skipped_exists). When a picture is reported missing, search this file by date or filename to trace its custody.
