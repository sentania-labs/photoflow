# Releasing PhotoFlow

Releases are cut by pushing an annotated `v*` tag on main. Nothing else
publishes a release: a merge to main builds nothing for release, and no commit
is needed to cut one.

## 0.7.14

First public release.

- Fixed the photo filter panel layout.
- Fixed the Suggestions page freeze on large libraries with paged loading.
- Adopted the MIT license and the decode-only pi-heif HEIC library, with
  expanded third-party notices.
- Added the Events page with a short event queue and quiet search-word tags.
- Provider hostnames containing an `int` label require cloud authorization;
  local status is reserved for localhost and private or link-local IPs.

## Cutting a release

From an up-to-date checkout of main, with the commit you want to ship at HEAD:

```
git tag -a v0.7.14 -m "PhotoFlow 0.7.14"
git push origin v0.7.14
```

The tag must be of the form `vX.Y.Z`, annotated (`-a`), and on main.
`.github/workflows/release.yml` refuses a tag that is lightweight, not
reachable from main, or whose release already exists. Otherwise it:

1. Writes the tag's version into `src/photoflow/_version.py` (no commit; the
   file only changes inside the build).
2. Runs the diagnose acceptance gate, builds the Windows onefile exe and
   verifies it with the self-test.
3. Builds the per-user Inno Setup installer from that exe.
4. Publishes `PhotoFlow-Setup-<version>.exe` and the portable `PhotoFlow.exe`
   with SHA-256 hashes, then downloads both assets and checks their hashes.

If a run fails for a reason that is not the code (a runner outage), re-run the
failed job from the Actions tab. To retry from scratch, delete the release
first, since the workflow will not publish over an existing one.

## Versions between releases

`src/photoflow/_version.py` on main holds a dev version (for example
`0.7.15.dev1`) and does not have to change in a pull request. The version in a
released exe always comes from the tag, never from that file.

Pull requests still get a Windows build and self-test from the candidate
workflow, so a release is not the first time the exe is built.

The candidate Windows workflow checks that the exe's first icon group matches
`photoflow.ico` (`tools/check_exe_icon.py`), then silently installs the
installer, checks the Start menu shortcut carries the app's AppUserModelID
(which ties the taskbar button to the shortcut's icon), launches the installed
executable with `--version`, reruns the installer to check an upgrade keeps app
data, and uninstalls it (app data stays).
Pull request builds are never signed (signing secrets are not
for PR builds). Public releases are signed; see Signing below.

## Signing

The release workflow signs both `PhotoFlow.exe` and
`PhotoFlow-Setup-<version>.exe` with the sentania-labs shared `windows-sign`
action (Azure Artifact Signing), pinned by commit SHA. The six signing secrets
are org secrets. The job refuses to start when any is empty, so an unsigned
release cannot publish by accident. Order: build, sign the exe, self-test the
signed exe, build the installer from it, sign the installer, publish. The
published SHA-256 hashes are of the signed files. The pull request candidate
workflow never signs.

The uninstaller Inno Setup embeds in the installer (`unins000.exe`) is
generated at install time and is not signed: Inno's `SignTool` is not
available with the cloud action. The setup exe itself is signed.

To prove the secrets before a tag, dispatch `signing-selftest.yml` in
sentania-labs/.github. After the tag, check the assets with
`Get-AuthenticodeSignature`. A newly signed publisher can still see a
SmartScreen reputation prompt for a while.
