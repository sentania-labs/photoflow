'The packaging self-test: does this artifact actually work?'

from __future__ import annotations

import json
import platform
import sys
import time
import traceback
from dataclasses import asdict, dataclass
from pathlib import Path

__all__ = ["run_self_test", "SCHEMA_VERSION"]

#: Bumped if any key's meaning changes. The smoke test asserts on it.
#:
#: 2: the onefile checks (`vendored_closure`, `vendor_root_contained`,
#: `onefile_layout`, `licenses_present`, `config_path_resolved`) and the
#: `config_path` and `meipass` info keys. Strictly additive, and bumped
#: anyway: the check-name set is now part of the contract the workflow
#: asserts on, so the version is what tells a report that predates those
#: checks apart from a build that dropped them.
SCHEMA_VERSION = 2

#: Modules that must import inside the frozen binary. This is the
#: hidden-imports check: PyInstaller's analysis missing one of these shows up
#: here rather than at the user's first run, which is the entire point of
#: running it in CI.
REQUIRED_CORE_MODULES = (
    "photoflow.cli",
    "photoflow.audit",
    "photoflow.catalog",
    "photoflow.coverage",
    "photoflow.period",
    "photoflow.exit_codes",
    "photoflow.icloud.adapter",
    "photoflow.thumbnails",
    "photoflow.browser",
    "photoflow.inspector",
    "photoflow.variants",
    "photoflow.correct",
    "photoflow.reorganize",
    "photoflow.classify",
    "photoflow.batch",
    "photoflow.consolidate",
    "photoflow.duplicates",
    "photoflow.remove",
    "photoflow.trash",
    "photoflow.videos",
    "photoflow.faces",
    "photoflow.suggest",
    "photoflow.zones",
)


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


class _Report:
    def __init__(self) -> None:
        self.checks: list[Check] = []
        self.info: dict[str, object] = {
            "photoflow_version": None,
            "python_version": platform.python_version(),
            "pyside_version": None,
            "qt_version": None,
            "platform_name": None,
            "frozen": bool(getattr(sys, "frozen", False)),
            "executable": sys.executable,
            "screenshot_path": None,
            "config_path": None,
            "meipass": None,
            # Slice 9: whether this build can decode a HEIC (pi-heif
            # imported and registered). Information, not a check: a build
            # without it gives a HEIC a placeholder and the result says so.
            "heic_decoder": None,
            # Slice 18: the onnxruntime version the bundle carries, or None.
            # Information, not a check: without it the face pass refuses
            # with the reason and everything else works.
            "face_runtime": None,
        }

    def record(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append(Check(name=name, ok=ok, detail=detail))
        return ok

    def as_dict(self, duration_ms: int) -> dict:
        failed = [check.name for check in self.checks if not check.ok]
        return {
            "schema": SCHEMA_VERSION,
            "ok": not failed,
            **self.info,
            "duration_ms": duration_ms,
            "failed": failed,
            "checks": [asdict(check) for check in self.checks],
        }


def run_self_test(report_path: Path, screenshot_path: Path | None = None) -> int:
    """Run every check, write the report, and return the process exit code.

    Returns 0 when everything passed and 1 otherwise, including when the
    report could not be written.
    """
    started = time.monotonic()
    report = _Report()

    try:
        _run_checks(report, screenshot_path)
    except BaseException as exc:  # noqa: BLE001 - the report is the deliverable
        # Deliberately broad. An artifact this broken is exactly the case the
        # smoke test exists to catch, and it has to produce evidence rather
        # than a traceback on a runner nobody reads.
        report.record(
            "unexpected_error",
            False,
            f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
        )

    duration_ms = int((time.monotonic() - started) * 1000)
    payload = report.as_dict(duration_ms)

    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"photoflow self-test: could not write {report_path}: {exc}", file=sys.stderr)
        return 1

    if not payload["ok"]:
        print(
            f"photoflow self-test FAILED: {', '.join(payload['failed'])} "
            f"(report: {report_path})",
            file=sys.stderr,
        )
        return 1
    return 0


def _check_packaging(report: _Report) -> None:
    """The five checks that ask whether this bundle is what it claims to be.

    Every one of them records unconditionally, in both frozen and unfrozen
    runs. See the module docstring for why a check that vanishes is worse
    than a check that says "not applicable".
    """
    from photoflow import runtime
    from photoflow.icloud import adapter

    meipass = runtime.meipass()
    report.info["meipass"] = str(meipass) if meipass else None

    # -- the vendored closure really imports -------------------------------
    #
    # `_import_upstream()` is *called*, not merely imported. This is the
    # correction the documented contract settles: `REQUIRED_CORE_MODULES` contains
    # `photoflow.icloud.adapter`, and importing that module was believed to
    # prove the vendored tree works. It does not. `_import_upstream` is
    # called from exactly one site, inside a function body, so importing the
    # module never runs it, and today's self-test would pass on a build with
    # no `third_party` tree at all.
    try:
        adapter._import_upstream()
        missing = [
            package
            for package in adapter.vendored_packages()
            if package not in sys.modules and not _importable(package)
        ]
        report.record(
            "vendored_closure",
            not missing,
            "_import_upstream() succeeded and "
            f"{', '.join(adapter.vendored_packages())} import"
            if not missing
            else f"_import_upstream() succeeded but these did not import: {', '.join(missing)}",
        )
    except Exception as exc:  # noqa: BLE001
        report.record("vendored_closure", False, f"{type(exc).__name__}: {exc}")

    # -- and it imports from inside the bundle -----------------------------
    #
    # C2. `_vendor_root()`'s frozen branch does not return on failure: it
    # falls through and walks the parents of `__file__`, returning any
    # `third_party` found anywhere up the tree. So a build shipping no
    # vendored tree at all could resolve one from elsewhere on the machine,
    # import all three packages, and record a green `vendored_closure`.
    # Recording the path is not asserting it. This is the clause that turns
    # the claim into a guarantee, and it is one comparison.
    try:
        vendor_root = adapter._vendor_root()
        if meipass is None:
            report.record(
                "vendor_root_contained",
                True,
                f"not frozen; vendor root is {vendor_root}",
            )
        elif vendor_root is None:
            report.record("vendor_root_contained", False, "_vendor_root() returned None")
        else:
            contained = _is_within(vendor_root, meipass)
            report.record(
                "vendor_root_contained",
                contained,
                f"{vendor_root} is beneath {meipass}"
                if contained
                else f"{vendor_root} is NOT beneath {meipass}: this build resolved a "
                "vendored tree from outside the bundle",
            )
    except Exception as exc:  # noqa: BLE001
        report.record("vendor_root_contained", False, f"{type(exc).__name__}: {exc}")

    # -- the artifact is onefile, not onedir -------------------------------
    #
    # The only check that notices someone reintroducing `COLLECT` and
    # silently shipping onedir again. Under onefile `_MEIPASS` is a temp
    # unpack directory; under onedir it is the `_internal` folder beside the
    # exe, and the exe's own directory is its parent.
    try:
        if not runtime.is_frozen():
            report.record("onefile_layout", True, "not frozen; layout check does not apply")
        elif meipass is None:
            report.record("onefile_layout", False, "frozen but sys._MEIPASS is not set")
        else:
            exe_dir = Path(sys.executable).resolve().parent
            onefile = meipass.resolve() != exe_dir
            report.record(
                "onefile_layout",
                onefile,
                f"_MEIPASS {meipass} is not the executable directory {exe_dir}"
                if onefile
                else f"_MEIPASS equals the executable directory {exe_dir}: this looks "
                "like an onedir build",
            )
    except Exception as exc:  # noqa: BLE001
        report.record("onefile_layout", False, f"{type(exc).__name__}: {exc}")

    # -- the licence notice and the full LGPL v3 text shipped --------------
    #
    # Finding 6. `read_license_notice()` now treats `licenses/LGPL-3.0.txt` as
    # required, not optional: the exe distributes LGPL PySide6/Qt, so a build
    # that ships only the short `NOTICE.md` is a compliance gap. When that text
    # is absent or empty the reader raises `LicenseResourceMissing`, this check
    # records `ok: false`, and `as_dict` folds that into `failed`, so
    # `run_self_test` returns 1 and release.yml's assertion fails the run. A
    # green here now means the full licence surface really shipped, not just
    # the notice.
    try:
        notice = runtime.read_license_notice()
        report.record("licenses_present", True, f"loaded {len(notice)} characters")
    except Exception as exc:  # noqa: BLE001
        report.record("licenses_present", False, f"{type(exc).__name__}: {exc}")

    # Exercise the native lookup and tzdata inside the frozen artifact too.
    try:
        from datetime import datetime, timedelta
        from photoflow.zones import zone_at

        paris = zone_at(48.85, 2.35)
        works = (paris.key == "Europe/Paris" and
                 datetime(2025, 7, 1, tzinfo=paris).utcoffset() == timedelta(hours=2))
        report.record("gps_timezone", works, "Paris boundary and summer offset")
    except Exception as exc:  # noqa: BLE001
        report.record("gps_timezone", False, f"{type(exc).__name__}: {exc}")

    # -- the config resolves somewhere durable -----------------------------
    #
    # Three properties when frozen, because each is a different way the config-location contract
    # could be wrong. Absolute: a relative path is the original bug, and
    # under a double-clicked exe it resolves against whatever working
    # directory Explorer chose. Under the local application-data root: the
    # ruling itself. Not beneath `_MEIPASS`: that directory is deleted when
    # the process exits, so a config written there is a config silently
    # discarded.
    #
    # Unfrozen, only the `_MEIPASS` clause is asserted, and it is vacuous.
    # The other two are deliberately *not* checked, because the config-location contract keeps
    # the repository-relative `config/config.toml` for development: asserting
    # absoluteness here would be asserting the opposite of the ruling. The
    # check still records under its contracted name so the workflow's
    # name-assert sees a stable list.
    try:
        config_path = runtime.default_config_path()
        report.info["config_path"] = runtime.describe_config_path(config_path)

        problems = []
        if meipass is not None and _is_within(config_path, meipass):
            problems.append(
                f"{config_path} is beneath _MEIPASS ({meipass}) and would not survive exit"
            )
        if runtime.is_frozen():
            if not config_path.is_absolute():
                problems.append(f"{config_path} is not absolute")
            expected_root = runtime.local_app_data_root()
            if not _is_within(config_path, expected_root):
                problems.append(f"{config_path} is not beneath {expected_root}")
            detail = f"frozen; resolves to {config_path}"
        else:
            detail = (
                f"not frozen; resolves to the development default {config_path}, "
                "and the frozen-only assertions do not apply"
            )
        report.record(
            "config_path_resolved", not problems, detail if not problems else "; ".join(problems)
        )
    except Exception as exc:  # noqa: BLE001
        report.record("config_path_resolved", False, f"{type(exc).__name__}: {exc}")


def _check_dashboard(report: _Report, window, app) -> None:
    """Slice 8: the Dashboard tab renders, and the Needs Review view opens.
    Slice 11: the Variants card counts a real group and opens the variants view.
    Slice 13: the Screenshots and documents card counts a real judgement and
    opens the Browser filtered to it.

    Four checks, each recorded whatever happens. The dashboard value is built
    by the real query (`photoflow.dashboard.build_dashboard`) against a
    catalog in a temporary folder that holds one staged file with a hold on
    it, so the Needs Review section has a count and the view has a row, and
    two Pillow-drawn JPEGs of one picture at two sizes, thumbnailed by the
    real cache and hashed and grouped by the real `photoflow.variants` pass
    (this is what proves the hash runs inside the exe), so the Variants
    card has a group to open, and one Pillow-drawn PNG at an iPhone's
    screen size, thumbnailed and judged a screenshot by the real
    `photoflow.classify` pass (the facts sidecar written by the cache and
    the border rule run inside the exe), so the Screenshots and documents card has a count and
    its button has somewhere to go. The folder is deleted afterwards;
    nothing is written beside the artifact. No engine job is queued (the window's own
    refresh path is gated with `check_sessions_on_launch`), and no dialog
    is constructed: the views are pages inside the tab.
    """
    import hashlib
    import io
    import shutil
    import tempfile
    from dataclasses import replace

    scratch = Path(tempfile.mkdtemp(prefix="photoflow-self-test-"))
    try:
        from photoflow.browser import KIND_NOT_PHOTO, BrowserFilter, build_browser
        from photoflow.catalog import Catalog, DateRow, ReviewRow
        from photoflow.classify import KIND_SCREENSHOT, run_classify
        from photoflow.dashboard import build_dashboard
        from photoflow.gui.app import build_offline_config
        from photoflow.gui.tabs.dashboard import PAGE_REVIEW, PAGE_VARIANTS
        from photoflow.thumbnails import ThumbnailCache, thumbnails_root_for
        from photoflow.variants import run_variants

        tab = window.tab_widgets.get("dashboard")
        if tab is None:
            for name in _DASHBOARD_CHECKS:
                report.record(name, False, "the window has no dashboard tab")
            return

        config = replace(
            build_offline_config(),
            catalog_path=scratch / "catalog.sqlite",
            thumbnails_root=scratch / "Thumbnails",
        )
        from PIL import Image, ImageDraw

        staging = scratch / "staging" / "personal"
        staging.mkdir(parents=True)
        picture = Image.new("RGB", (640, 480), (40, 120, 200))
        draw = ImageDraw.Draw(picture)
        draw.ellipse([60, 40, 300, 280], fill=(250, 220, 60))
        draw.rectangle([360, 200, 600, 440], fill=(160, 70, 40))
        large = staging / "IMG_0002.JPG"
        small = staging / "IMG_0002-export.jpg"
        picture.save(large, format="JPEG", quality=92)
        picture.resize((320, 240)).save(small, format="JPEG", quality=70)
        # Slice 13: a PNG at the iPhone 12 screen size with no camera
        # facts, which the classify rules call a screenshot.
        screenshot = staging / "IMG_0003.PNG"
        shot = Image.new("RGB", (1170, 2532), (245, 245, 250))
        ImageDraw.Draw(shot).rectangle([0, 0, 1170, 140], fill=(20, 20, 30))
        shot.save(screenshot, format="PNG")

        with Catalog(config.catalog_path) as catalog:
            catalog.record(
                sha256="0" * 64,
                path=str(scratch / "staging" / "personal" / "IMG_0001.HEIC"),
                account="personal",
                asset_id="self-test-asset",
                byte_size=1,
            )
            copy = catalog.copy_for_path(str(scratch / "staging" / "personal" / "IMG_0001.HEIC"))
            assert copy is not None and copy.id is not None
            catalog.hold_for_review(
                ReviewRow(
                    file_id=copy.id,
                    sha256="0" * 64,
                    reason="conflict",
                    confidence="conflict",
                    candidates_json=(
                        '[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"},'
                        ' {"source": "icloud_asset_date", "key": "asset_date", "value": "2025-05-01T00:00:00+00:00"}]'
                    ),
                )
            )
            for path in (large, small, screenshot):
                catalog.record(
                    sha256=hashlib.sha256(path.read_bytes()).hexdigest(), path=str(path), account="personal",
                    asset_id=f"self-test-{path.stem}", byte_size=path.stat().st_size,
                )
            # The variant date guard admits only capture dates: both
            # synthetic files get one, a few seconds apart.
            dated = [catalog.copy_for_path(str(path)) for path in (large, small)]
            catalog.record_dates(
                [
                    DateRow(
                        file_id=record.id, sha256=record.sha256, confidence="high", source="exif",
                        chosen=f"2025-04-12T14:03:{seconds:02d}", candidates_json="[]",
                    )
                    for record, seconds in zip(dated, (0, 20))
                    if record is not None and record.id is not None
                ]
            )
            cache = ThumbnailCache(thumbnails_root_for(config))
            for record in catalog.copies_for_account("personal"):
                if record.path != copy.path:
                    cache.generate(record.id, record.sha256, record.path)
            classified = run_classify(
                config, account_name="personal", sink=_QuietSink(), catalog=catalog, stream=io.StringIO()
            )
            report.info["classify_pass"] = classified.counts()
            variants = run_variants(
                config, account_name="personal", sink=_QuietSink(), catalog=catalog, stream=io.StringIO()
            )
            report.info["variants_pass"] = variants.counts()
            dashboard = build_dashboard(config, catalog)
            shot_copy = catalog.copy_for_path(str(screenshot))
            shot_row = catalog.classification_for(shot_copy.id) if shot_copy is not None else None
            not_photos = build_browser(config, catalog, BrowserFilter(kind=KIND_NOT_PHOTO))

        window.tabs.setCurrentIndex(window._tab_order.index("dashboard"))
        tab.render(dashboard)
        app.processEvents()
        cards = sorted(tab.cards)
        section_shown = tab.review_section.isVisibleTo(tab) and tab.review_section.count == 1
        report.record(
            "dashboard_render",
            bool(cards) and section_shown and not dashboard.empty,
            f"{len(cards)} card(s): {', '.join(cards)}; Needs Review count {tab.review_section.count}"
            if cards
            else "the dashboard rendered no cards",
        )

        tab.open_needs_review()
        app.processEvents()
        rows = tab.review_view.table.rowCount()
        opened = tab.pages.currentIndex() == PAGE_REVIEW
        tab.review_view.table.selectRow(0)
        candidates = tab.review_view.candidates.count()
        report.record(
            "needs_review_view",
            opened and rows == 1 and candidates == 2,
            f"page {tab.pages.currentIndex()}, {rows} row(s), {candidates} candidate(s) offered",
        )
        tab.show_cards()
        app.processEvents()

        # Slice 11: the two JPEGs are one picture, so the pass made one
        # group; the card says so and its button opens the view.
        card = tab.cards.get("variants")
        groups = len(dashboard.variant_groups)
        has_button = card is not None and card.button is not None
        if has_button:
            card.button.click()
            app.processEvents()
        opened_variants = tab.pages.currentIndex() == PAGE_VARIANTS
        top = tab.variants_view.tree.topLevelItemCount()
        members = tab.variants_view.tree.topLevelItem(0).childCount() if top else 0
        report.record(
            "dashboard_variants",
            variants.hashed == 3
            and groups == 1
            and dashboard.variant_groups[0].size == 2
            and has_button
            and opened_variants
            and top == 1
            and members == 2,
            f"pass hashed {variants.hashed}, skipped {variants.skipped}; {groups} group(s); "
            f"card {'is a button' if has_button else 'has no button'}; page {tab.pages.currentIndex()}, "
            f"{top} group node(s), {members} member row(s)",
        )
        tab.show_cards()
        app.processEvents()

        # Slice 13: the PNG was judged a screenshot by the real pass, the
        # card counts it, and its button opens the Browser filtered to
        # screenshots and documents. The Browser's re-query is held off
        # for the click (no engine job runs in the self-test) and the
        # filtered read is made here from the scratch catalog instead.
        browser_tab = window.tab_widgets.get("browser")
        kind_card = tab.cards.get("classify")
        kind_button = kind_card is not None and kind_card.button is not None
        opened_browser = filtered = False
        chips: list[str] = []
        if kind_button and browser_tab is not None:
            real_refresh = browser_tab.request_refresh
            browser_tab.request_refresh = lambda: None
            try:
                kind_card.button.click()
                app.processEvents()
                opened_browser = window.tabs.currentIndex() == window._tab_order.index("browser")
                filtered = browser_tab.filter == BrowserFilter(kind=KIND_NOT_PHOTO)
                chips = browser_tab.chips.labels()
                browser_tab.set_filter(BrowserFilter(), requery=False)
            finally:
                browser_tab.request_refresh = real_refresh
        judged_screenshot = shot_row is not None and shot_row.kind == KIND_SCREENSHOT
        one_cell = len(not_photos.items) == 1 and not_photos.items[0].kind == KIND_SCREENSHOT
        report.record(
            "dashboard_classify",
            classified.judged == 3
            and judged_screenshot
            and dashboard.not_photos == 1
            and kind_button
            and opened_browser
            and filtered
            and chips == ["Screenshots and documents"]
            and one_cell,
            f"pass judged {classified.judged}, kinds {classified.kinds}; the PNG is "
            f"{shot_row.kind + ' (' + shot_row.confidence + ')' if shot_row is not None else 'not judged'}; "
            f"card {'is a button' if kind_button else 'has no button'}; browser "
            f"{'opened' if opened_browser else 'not opened'}, filter {'set' if filtered else 'not set'}, "
            f"chips {chips}, {len(not_photos.items)} cell(s) in the filtered read",
        )
        window.tabs.setCurrentIndex(window._tab_order.index("dashboard"))
        app.processEvents()
    except Exception as exc:  # noqa: BLE001
        names = {check.name for check in report.checks}
        for name in _DASHBOARD_CHECKS:
            if name not in names:
                report.record(name, False, f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


_DASHBOARD_CHECKS = ("dashboard_render", "needs_review_view", "dashboard_variants", "dashboard_classify")


class _QuietSink:
    """An audit sink that keeps nothing: the self-test writes no log."""

    def emit(self, event: str, fields) -> None:
        return None


_BROWSER_CHECKS = (
    "browser_render", "browser_preview", "browser_filter", "browser_inspector", "browser_correction", "browser_batch",
    "browser_consolidate", "browser_albums", "browser_search",
)


def _check_browser(report: _Report, window, app) -> None:
    """Slice 9: a thumbnail is generated in the bundle, the grid paints it, the preview opens.
    Slice 10: a filter narrows the grid, the inspector shows the held file's facts.
    Slice 12: the inspector on a placed, corrected file shows the correction block.
    Slice 14: two held files selected in the grid and answered by one real batch.
    Slice 15: a duplicate group consolidated and undone by the real journaled moves.
    Slice 16: the Albums list opened with the book years and an album of the owner's,
    the grid filtered to the album, and one real batch remove.

    Eight checks, each recorded whatever happens. A real JPEG is drawn with
    Pillow into a temporary folder, recorded in a scratch catalog with a
    hold on it (so the cell carries a corner mark), a second one placed in
    a scratch library and corrected to another month by the real correction
    (so the grid has two months and the inspector an undo), the cache entry is
    generated by the real `ThumbnailCache.generate` (this is what proves
    Pillow shipped in the exe), the Browser tab is rendered from the real
    `build_browser` read, the grid is painted, and the preview page is
    opened on the cell with Next and Previous exercised. No engine job is
    queued and no dialog is constructed. The folder is deleted afterwards.
    """
    import hashlib
    import io
    import shutil
    import tempfile
    from dataclasses import replace

    scratch = Path(tempfile.mkdtemp(prefix="photoflow-self-test-"))
    try:
        from photoflow import thumbnails
        from photoflow.browser import BrowserFilter, build_browser
        from photoflow.catalog import PLACEMENT_DONE, Catalog, DateRow, ReviewRow
        from photoflow.gui.app import build_offline_config
        from photoflow.gui.tabs.browser import PAGE_PREVIEW
        from photoflow.inspector import build_inspector

        report.info["heic_decoder"] = bool(thumbnails.HEIC_SUPPORTED)
        from photoflow import faces as faces_module

        report.info["face_runtime"] = faces_module.runtime_version()

        tab = window.tab_widgets.get("browser")
        if tab is None:
            for name in _BROWSER_CHECKS:
                report.record(name, False, "the window has no browser tab")
            return
        # The window's remembered state goes to the scratch folder, not
        # beside the offline config's catalog path (the working directory).
        tab.use_state_path(scratch / "photoflow-gui-state.json")

        from PIL import Image

        staging = scratch / "staging" / "personal"
        staging.mkdir(parents=True)
        first = staging / "IMG_0001.JPG"
        second = staging / "IMG_0002.JPG"
        Image.new("RGB", (640, 480), (40, 120, 200)).save(first, format="JPEG")
        Image.new("RGB", (480, 640), (200, 120, 40)).save(second, format="JPEG")

        config = replace(
            build_offline_config(),
            catalog_path=scratch / "catalog.sqlite",
            thumbnails_root=scratch / "Thumbnails",
        )
        outcomes = []
        with Catalog(config.catalog_path) as catalog:
            for path in (first, second):
                sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
                catalog.record(
                    sha256=sha256, path=str(path), account="personal",
                    asset_id=f"self-test-{path.stem}", byte_size=path.stat().st_size,
                )
            copy = catalog.copy_for_path(str(first))
            assert copy is not None and copy.id is not None
            catalog.hold_for_review(
                ReviewRow(
                    file_id=copy.id, sha256=copy.sha256, reason="low", confidence="low",
                    candidates_json='[{"source": "filename", "key": "name", "value": "2025-04-12T00:00:00"}]',
                )
            )
            cache = thumbnails.ThumbnailCache(thumbnails.thumbnails_root_for(config))
            for record in catalog.copies_for_account("personal"):
                outcomes.append(cache.generate(record.id, record.sha256, record.path).outcome)
            # Slice 12: the second file is in the library with a decision,
            # then corrected by the real correction (the journaled move
            # inside the bundle), so the inspector offers Undo correction.
            placed = catalog.copy_for_path(str(second))
            assert placed is not None and placed.id is not None
            library = scratch / "library" / "2025" / "04"
            library.mkdir(parents=True)
            dest = library / f"IMG_0002-{placed.sha256[:8]}.jpg"
            second.rename(dest)
            placement_id = catalog.start_placement(
                file_id=placed.id, sha256=placed.sha256, source_path=str(second), dest_path=dest.as_posix(),
                reason="high", chosen="2025-04-12T14:03:00",
            )
            catalog.record_placed(placement_id, file_id=placed.id, dest_path=dest.as_posix())
            catalog.set_placement_state(placement_id, PLACEMENT_DONE)
            catalog.record_dates(
                [
                    DateRow(
                        file_id=placed.id, sha256=placed.sha256, confidence="high", chosen="2025-04-12T14:03:00",
                        source="exif",
                        candidates_json='[{"source": "exif", "key": "DateTimeOriginal", "value": "2025-04-12T14:03:00"}]',
                    )
                ]
            )
            from photoflow.correct import correct_date

            library_config = replace(config, library_root=scratch / "library")
            correct_date(
                library_config, file_id=placed.id, date_text="2024-12-25", catalog=catalog,
                sink=_QuietSink(), stream=io.StringIO(),
            )
            corrected = catalog.copy_by_id(placed.id)
            index = build_browser(config, catalog)
            # Slice 10: the same reads the engine would run, done here so
            # no job is queued: the grid narrowed to one name, and the held
            # file's facts (no audit log: the offline config has none).
            narrowed = build_browser(config, catalog, BrowserFilter(name="0001"))
            facts = build_inspector(config, catalog, copy.id, audit_path=None)
            corrected_facts = build_inspector(config, catalog, placed.id, audit_path=None)

        window.tabs.setCurrentIndex(window._tab_order.index("browser"))
        tab.render(index, start_pass=False)
        app.processEvents()
        tab.grid.viewport().repaint()
        app.processEvents()
        cells = tab.grid.visible_cells()
        marked = any(cell.item.needs_review for cell in cells)
        report.record(
            "browser_render",
            outcomes == ["generated", "generated"]
            and len(index) == 2
            and len(cells) == 2
            and tab.grid.painted_ready == 2
            and marked
            and len(tab.grid.model.sections) == 2,
            f"generate outcomes {outcomes}; {len(index)} item(s), {len(cells)} cell(s) in view, "
            f"{tab.grid.painted_ready} painted from the cache, {tab.grid.painted_placeholder} placeholder(s), "
            f"Needs Review mark {'present' if marked else 'absent'}, {len(tab.grid.model.sections)} month(s)",
        )

        tab.open_preview(0)
        app.processEvents()
        opened = tab.pages.currentIndex() == PAGE_PREVIEW and tab.preview.has_image
        tab.preview.show_next()
        app.processEvents()
        moved = tab.preview.index == 1 and tab.preview.has_image and not tab.preview.next_button.isEnabled()
        tab.preview.show_previous()
        app.processEvents()
        back = tab.preview.index == 0 and tab.preview.has_image
        report.record(
            "browser_preview",
            opened and moved and back,
            f"page {tab.pages.currentIndex()}, image {'shown' if opened else 'missing'}, "
            f"next {'ok' if moved else 'failed'}, previous {'ok' if back else 'failed'}; "
            f"caption {tab.preview.caption.text()!r}",
        )
        tab.show_grid()
        app.processEvents()

        # Slice 10: the filter, applied the way the bar applies it, rendered
        # from the read the worker would have returned.
        tab.set_filter(BrowserFilter(name="0001"), requery=False)
        tab.render(narrowed, start_pass=False)
        app.processEvents()
        tab.grid.viewport().repaint()
        app.processEvents()
        narrowed_cells = tab.grid.visible_cells()
        chips = tab.chips.labels()
        report.record(
            "browser_filter",
            narrowed.total == 2
            and narrowed.matched == 1
            and len(narrowed_cells) == 1
            and narrowed_cells[0].item.name == "IMG_0001.JPG"
            and chips == ["Name contains '0001'"]
            and "1 of 2 photos match" in tab.summary.text()
            and tab.filters.name.text() == "0001",
            f"{narrowed.matched} of {narrowed.total} matched, {len(narrowed_cells)} cell(s) in view, "
            f"chips {chips}, summary {tab.summary.text()!r}",
        )

        # The inspector pane on the held file: shown, its facts rendered,
        # the Needs Review actions live with the candidate offered.
        tab.show_inspector(True)
        tab.select_file(copy.id, inspect=False)
        tab.inspector.show_facts(facts)
        tab.inspector.date_toggle.setChecked(True)
        app.processEvents()
        text = tab.inspector.text()
        candidates = [tab.inspector.candidates.itemData(i) for i in range(tab.inspector.candidates.count())]
        report.record(
            "browser_inspector",
            facts is not None
            and tab.inspector.isVisibleTo(tab)
            and tab.inspector_button.isChecked()
            and "File: IMG_0001.JPG" in text
            and f"SHA-256: {facts.sha256}" in text
            and "State: Needs Review (low)" in text
            and tab.inspector.actions.isVisibleTo(tab.inspector)
            and tab.inspector.accept_button.isEnabled()
            and tab.inspector.set_button.isEnabled()
            and candidates == ["filename:name"]
            and tab.grid.selected_file_id == copy.id
            and (scratch / "photoflow-gui-state.json").exists(),
            f"pane {'shown' if tab.inspector.isVisibleTo(tab) else 'hidden'}, {len(text.splitlines())} line(s), "
            f"candidates {candidates}, state file {'written' if (scratch / 'photoflow-gui-state.json').exists() else 'absent'}",
        )
        # Slice 12: the inspector on the placed file the real correction
        # moved: the correction block open, Correct date live, Undo offered.
        tab.render(index, start_pass=False)
        tab.select_file(placed.id, inspect=False)
        tab.inspector.show_facts(corrected_facts)
        app.processEvents()
        corrected_text = tab.inspector.text()
        correction_candidates = [
            tab.inspector.correction_candidates.itemData(i) for i in range(tab.inspector.correction_candidates.count())
        ]
        moved = corrected is not None and "/2024/12/" in corrected.path.replace("\\", "/") and Path(corrected.path).is_file()
        report.record(
            "browser_correction",
            corrected_facts is not None
            and moved
            and corrected_facts.corrected
            and "State: placed in the library" in corrected_text
            and "Date: 2024-12-25T00:00:00 (high, from you)" in corrected_text
            and "Previously: 2025-04-12T14:03:00 (high, from exif), corrected by you" in corrected_text
            and tab.inspector.correction.isVisibleTo(tab.inspector)
            and tab.inspector.correct_button.isEnabled()
            and tab.inspector.correct_accept_button.isEnabled()
            and tab.inspector.undo_button.isVisibleTo(tab.inspector.correction)
            and correction_candidates == ["exif:DateTimeOriginal"]
            and not tab.inspector.actions.isVisibleTo(tab.inspector),
            f"file {'moved to ' + corrected.path if moved else 'not moved'}; block "
            f"{'shown' if tab.inspector.correction.isVisibleTo(tab.inspector) else 'hidden'}, "
            f"undo {'offered' if tab.inspector.undo_button.isVisibleTo(tab.inspector.correction) else 'absent'}, "
            f"candidates {correction_candidates}",
        )
        # Slice 14: a two-file batch accept. A third JPEG is recorded and
        # held like the first, the grid is narrowed to Needs Review and
        # every shown cell selected, the selection bar offers the one
        # source both files have, and the real `photoflow.batch.run_batch`
        # answers both inside the bundle; no engine job is queued.
        from photoflow.batch import ACTION_ACCEPT, BatchRequest, run_batch
        from photoflow.browser import STATE_NEEDS_REVIEW

        third = staging / "IMG_0003.JPG"
        Image.new("RGB", (640, 480), (120, 200, 40)).save(third, format="JPEG")
        with Catalog(config.catalog_path) as catalog:
            sha256 = hashlib.sha256(third.read_bytes()).hexdigest()
            catalog.record(
                sha256=sha256, path=str(third), account="personal",
                asset_id="self-test-IMG_0003", byte_size=third.stat().st_size,
            )
            other = catalog.copy_for_path(str(third))
            assert other is not None and other.id is not None
            catalog.hold_for_review(
                ReviewRow(
                    file_id=other.id, sha256=other.sha256, reason="low", confidence="low",
                    candidates_json='[{"source": "filename", "key": "name", "value": "2025-06-01T00:00:00"}]',
                )
            )
            held_index = build_browser(config, catalog, BrowserFilter(state=STATE_NEEDS_REVIEW))
        tab.set_filter(BrowserFilter(state=STATE_NEEDS_REVIEW), requery=False)
        tab.render(held_index, start_pass=False)
        app.processEvents()
        selected = tab.select_all()
        app.processEvents()
        bar_shown = tab.selection_bar.isVisibleTo(tab.selection_dialog)
        bar_count = tab.selection_bar.count.text()
        bar_sources = [tab.selection_bar.sources.itemData(i) for i in range(tab.selection_bar.sources.count())]
        request = BatchRequest(ACTION_ACCEPT, tab.selected_ids(), "filename")
        with Catalog(config.catalog_path) as catalog:
            batch_report = run_batch(config, request, catalog=catalog, sink=_QuietSink(), stream=io.StringIO())
            left = len(catalog.held_for_review("personal"))
            answers = [
                (catalog.review_for(file_id).resolved_date, catalog.review_for(file_id).resolved_how)
                for file_id in request.file_ids
            ]
        tab.selection_bar.show_report(batch_report)
        app.processEvents()
        report.record(
            "browser_batch",
            held_index.matched == 2
            and selected == 2
            and bar_shown
            and bar_count.startswith("2 selected")
            and bar_sources == ["filename"]
            and tab.selection_bar.accept_button.isEnabled()
            and batch_report.applied == 2
            and batch_report.refused == 0
            and batch_report.failed == 0
            and left == 0
            and sorted(answers) == [
                ("2025-04-12T00:00:00", "accepted:filename:name"),
                ("2025-06-01T00:00:00", "accepted:filename:name"),
            ]
            and "Updated 2 photos. 0 need attention" in tab.selection_bar.status.text(),
            f"{held_index.matched} held cell(s), {selected} selected, bar {'shown' if bar_shown else 'hidden'} "
            f"{bar_count!r}, sources {bar_sources}; batch {batch_report.summary_line()}; {left} left held; "
            f"answers {answers}",
        )
        tab.set_filter(BrowserFilter(), requery=False)
        tab.select_file(None)
        app.processEvents()

        # Slice 15: one consolidate and one undo on the exe. A fourth file
        # with the corrected file's exact bytes is placed in the library
        # (a duplicate group of two library copies); the real
        # `consolidate_group` keeps the corrected file and moves the other
        # into the set-aside folder by the journal, the inspector shows the
        # consolidation and the grid the set-aside cell, then the real
        # `undo_consolidation` puts it back. No engine job is queued.
        from photoflow.browser import STATE_SET_ASIDE
        from photoflow.consolidate import VIA_INSPECTOR, consolidate_group, undo_consolidation

        fourth_dest = scratch / "library" / "2025" / "04" / f"IMG_0004-{placed.sha256[:8]}.jpg"
        fourth_dest.write_bytes(Path(corrected.path).read_bytes())
        with Catalog(config.catalog_path) as catalog:
            catalog.record(
                sha256=placed.sha256, path=str(staging / "IMG_0004.JPG"), account="personal",
                asset_id="self-test-IMG_0004", byte_size=fourth_dest.stat().st_size,
            )
            fourth = catalog.copy_for_path(str(staging / "IMG_0004.JPG"))
            assert fourth is not None and fourth.id is not None
            fourth_placement = catalog.start_placement(
                file_id=fourth.id, sha256=fourth.sha256, source_path=str(staging / "IMG_0004.JPG"),
                dest_path=fourth_dest.as_posix(), reason="high", chosen="2025-04-12T14:03:00",
            )
            catalog.record_placed(fourth_placement, file_id=fourth.id, dest_path=fourth_dest.as_posix())
            catalog.set_placement_state(fourth_placement, PLACEMENT_DONE)
            before = build_inspector(config, catalog, placed.id, audit_path=None)
            consolidate_status = consolidate_group(
                library_config, group=f"d{placed.sha256[:12]}", keep=placed.id, via=VIA_INSPECTOR,
                catalog=catalog, sink=_QuietSink(), stream=io.StringIO(),
            )
            moved_copy = catalog.copy_by_id(fourth.id)
            kept_copy = catalog.copy_by_id(placed.id)
            aside_on_disk = moved_copy is not None and Path(moved_copy.path).is_file()
            library_left = not fourth_dest.exists()
            set_aside_index = build_browser(config, catalog, BrowserFilter(state=STATE_SET_ASIDE))
            during = build_inspector(config, catalog, placed.id, audit_path=None)
            totals = catalog.set_aside_totals()
            undo_status = undo_consolidation(
                library_config, group=f"d{placed.sha256[:12]}", via=VIA_INSPECTOR,
                catalog=catalog, sink=_QuietSink(), stream=io.StringIO(),
            )
            restored_copy = catalog.copy_by_id(fourth.id)
            after = build_inspector(config, catalog, placed.id, audit_path=None)
            left_aside = catalog.set_aside_totals().files
        tab.set_filter(BrowserFilter(state=STATE_SET_ASIDE), requery=False)
        tab.render(set_aside_index, start_pass=False)
        app.processEvents()
        set_aside_cells = tab.grid.visible_cells()
        tab.inspector.show_facts(during)
        app.processEvents()
        during_text = tab.inspector.text()
        undo_offered = tab.inspector.undo_consolidation_button.isVisibleTo(tab.inspector.consolidation)
        tab.inspector.show_facts(after)
        app.processEvents()
        set_aside_path = moved_copy.path if moved_copy is not None else ""
        moved_parts = {
            "row": moved_copy is not None,
            "under set-aside": "/set-aside/" in set_aside_path.replace("\\", "/"),
            "on disk": aside_on_disk,
            "left the library": library_left,
            "keeper in place": kept_copy is not None and corrected is not None and kept_copy.path == corrected.path,
        }
        moved_ok = all(moved_parts.values())
        restored_ok = (
            restored_copy is not None
            and Path(restored_copy.path) == fourth_dest
            and fourth_dest.is_file()
            and not Path(set_aside_path).exists()
            and left_aside == 0
        )
        report.record(
            "browser_consolidate",
            before is not None
            and before.group_id == f"d{placed.sha256[:12]}"
            and before.consolidation is None
            and str(consolidate_status) == "ok"
            and moved_ok
            and totals.files == 1
            and during is not None
            and during.consolidation is not None
            and during.consolidation.undoable
            and "Consolidation: " in during_text
            and undo_offered
            and len(set_aside_index) == 1
            and len(set_aside_cells) == 1
            and set_aside_cells[0].item.set_aside
            and str(undo_status) == "ok"
            and restored_ok
            and after is not None
            and after.consolidation is None
            and tab.inspector.consolidate_button.isVisibleTo(tab.inspector.consolidation),
            f"consolidate {consolidate_status}, moved {'ok' if moved_ok else 'not as expected: ' + str(moved_parts)} to {set_aside_path}; "
            f"{totals.files} set aside ({totals.bytes} bytes); {len(set_aside_cells)} set-aside cell(s); "
            f"undo {'offered' if undo_offered else 'absent'}; undo {undo_status}, "
            f"restored {'ok' if restored_ok else 'not as expected'}, {left_aside} left aside",
        )
        tab.set_filter(BrowserFilter(), requery=False)
        tab.select_file(None)
        app.processEvents()

        # Slice 16: the Albums list on the exe. One album of the owner's
        # holding the corrected file, the book years rebuilt from every
        # file's chosen date by the real pass (the file the batch check
        # answered lands in a book year by its answer, in no album of the
        # owner's), the tab rendered from the real read (the list: All
        # files, the book years, then the album),
        # the grid filtered to the album, the inspector naming it, and the
        # file taken out again by one real batch. No engine job is queued.
        from photoflow.albums import add_member, create_album, rebuild_book_years
        from photoflow.batch import ACTION_ALBUM_REMOVE

        album_name = "Self-test album"
        with Catalog(config.catalog_path) as catalog:
            album = create_album(album_name, catalog=catalog, sink=_QuietSink(), stream=io.StringIO())
            add_member(config, file_id=placed.id, album=album_name, catalog=catalog, sink=_QuietSink(), stream=io.StringIO())
            book_report = rebuild_book_years(config, catalog=catalog, sink=_QuietSink(), stream=io.StringIO())
            again = rebuild_book_years(config, catalog=catalog, sink=_QuietSink(), stream=io.StringIO())
            albums_index = build_browser(config, catalog)
            album_index = build_browser(config, catalog, BrowserFilter(album=album_name))
            album_facts = build_inspector(config, catalog, placed.id, audit_path=None)
            held_facts = build_inspector(config, catalog, copy.id, audit_path=None)
        tab.render(albums_index, start_pass=False)
        app.processEvents()
        labels = tab.album_labels()
        book_year_labels = [label for label in labels if label.startswith("Book year ")]
        tab.inspector.show_facts(album_facts)
        app.processEvents()
        album_text = tab.inspector.text()
        tab.set_filter(BrowserFilter(album=album_name), requery=False)
        tab.render(album_index, start_pass=False)
        tab.select_all()
        app.processEvents()
        current = tab.chips.labels()
        remove_offered = tab.selection_bar.remove_album_button.isEnabled()
        remove_text = tab.selection_bar.remove_album_button.text()
        with Catalog(config.catalog_path) as catalog:
            remove_report = run_batch(
                config, BatchRequest(ACTION_ALBUM_REMOVE, tab.selected_ids(), album_name),
                catalog=catalog, sink=_QuietSink(), stream=io.StringIO(),
            )
            left_in_album = catalog.album(album.id).count if catalog.album(album.id) is not None else -1
            still_placed = catalog.copy_by_id(placed.id)
        tab.selection_bar.show_report(remove_report)
        app.processEvents()
        list_ok = (
            len(labels) >= 2
            and labels[-1] == f"{album_name} (1)"
            and len(book_year_labels) >= 1
            and labels[:len(book_year_labels)] == book_year_labels
        )
        report.record(
            "browser_albums",
            list_ok
            and book_report.albums_created == len(book_year_labels)
            and not again.changed
            and album_facts is not None
            and ("user", album_name) in album_facts.albums
            and any(kind == "book_year" for kind, _name in album_facts.albums)
            and held_facts is not None
            and not any(kind == "user" for kind, _name in held_facts.albums)
            and any(kind == "book_year" for kind, _name in held_facts.albums)
            and f"Albums: {album_name}" in album_text
            and len(album_index) == 1
            and current == [f"Album {album_name}"]
            and remove_offered
            and remove_text == f"Remove from {album_name!r}"
            and remove_report.applied == 1
            and remove_report.refused == 0
            and left_in_album == 0
            and still_placed is not None
            and corrected is not None
            and still_placed.path == corrected.path,
            f"list {labels}; book years {book_report.summary_line()}; rebuild again changed {again.changed}; "
            f"inspector albums {album_facts.albums if album_facts is not None else None}; answered file albums "
            f"{held_facts.albums if held_facts is not None else None}; {len(album_index)} cell(s) under the album, "
            f"filter chips {current!r}, remove {'offered' if remove_offered else 'absent'} as {remove_text!r}; "
            f"batch {remove_report.summary_line()}; {left_in_album} left in the album; file still at its path: "
            f"{still_placed is not None and corrected is not None and still_placed.path == corrected.path}",
        )
        tab.set_filter(BrowserFilter(), requery=False)
        tab.select_file(None)
        app.processEvents()

        # Slice 19: a baseline query typed into the search box, with AI off:
        # the words are read as a name, a month and a noise word, the grid
        # narrows to the one file, the chips show the parse, the cell carries
        # its reason, and nothing is sent anywhere (the offline config has
        # AI off, so the search never reaches the gate).
        query_text = "IMG_0002 December 2024 photos"
        with Catalog(config.catalog_path) as catalog:
            searched = build_browser(config, catalog, BrowserFilter(query=query_text))
        tab.filters.query.setText(query_text)
        tab.set_filter(BrowserFilter(query=query_text), requery=False)
        tab.render(searched, start_pass=False)
        app.processEvents()
        tab.grid.viewport().repaint()
        app.processEvents()
        search_cells = tab.grid.visible_cells()
        search_chips = tab.chips.labels()
        search_reason = search_cells[0].item.reason if search_cells else None
        report.record(
            "browser_search",
            searched.matched == 1
            and len(search_cells) == 1
            and search_cells[0].item.name.startswith("IMG_0002")
            and searched.parsed is not None
            and search_chips == ["Words 'img_0002'", "December 2024"]
            and not searched.ranked
            and (search_reason or "").startswith("name has")
            and tab.filters.current().query == query_text
            and f"1 of {searched.total} photos match" in tab.summary.text()
            and "AI off" in tab.summary.text(),
            f"{searched.matched} of {searched.total} matched, {len(search_cells)} cell(s), chips {search_chips}, "
            f"reason {search_reason!r}, ranked {searched.ranked}; summary {tab.summary.text()!r}",
        )
        tab.set_filter(BrowserFilter(), requery=False)
        app.processEvents()
    except Exception as exc:  # noqa: BLE001
        names = {check.name for check in report.checks}
        for name in _BROWSER_CHECKS:
            if name not in names:
                report.record(name, False, f"{type(exc).__name__}: {exc}")
    finally:
        tab = window.tab_widgets.get("browser")
        if tab is not None:
            tab.use_state_path(None)
        shutil.rmtree(scratch, ignore_errors=True)


def _check_providers(report: _Report, window, app) -> None:
    """Slice 17: the Providers page rendered from a scratch catalog with one local and one cloud profile.

    The real `build_ai_status` reads a scratch catalog where one local
    profile (a private address) and one cloud profile with an authorization
    for `metadata` were added by the real functions; the page is rendered
    from it and opened. No engine job is queued, no keyring is consulted
    (`NoCredentialStore`), nothing is sent anywhere: validation is not run
    here because it would contact an endpoint.
    """
    import shutil
    import tempfile

    scratch = Path(tempfile.mkdtemp(prefix="photoflow-self-test-"))
    try:
        from photoflow.catalog import Catalog
        from photoflow.providers import (
            AiConfig,
            NoCredentialStore,
            ProfileSpec,
            add_profile,
            authorize,
            build_ai_status,
            grant_authorization,
        )

        tab = window.tab_widgets.get("providers")
        if tab is None:
            report.record("providers_page", False, "the window has no providers tab")
            return
        sink = _QuietSink()
        with Catalog(scratch / "catalog.sqlite") as catalog:
            local = add_profile(
                ProfileSpec("spark", "openai_compatible", "llama", "http://10.0.0.5:8000/v1", ("text", "vision")),
                catalog=catalog, sink=sink,
            )
            cloud = add_profile(ProfileSpec("oai", "openai", "gpt-4o", "", ("text", "vision", "embeddings")), catalog=catalog, sink=sink)
            grant_authorization(cloud, "metadata", via="self-test", catalog=catalog, sink=sink)
            ai = AiConfig(enabled=True, preferred={"caption": "spark"})
            allowed_local = authorize(local, "caption", "thumbnail", ai=ai, catalog=catalog, sink=sink)
            refused_cloud = authorize(cloud, "caption", "thumbnail", ai=ai, catalog=catalog, sink=sink)
            allowed_cloud = authorize(cloud, "search", "metadata", ai=ai, catalog=catalog, sink=sink)
            refused_off = authorize(local, "caption", "thumbnail", ai=AiConfig(enabled=False), catalog=catalog, sink=sink)
            status = build_ai_status(ai=ai, catalog=catalog, credentials=NoCredentialStore())
        window._select_tab("providers")
        tab.render(status)
        app.processEvents()
        vision = tab.routing_boxes["vision"]
        choices = {vision.itemData(i) for i in range(vision.count())}
        report.record(
            "providers_page",
            choices == {"", "spark", "oai"} and vision.currentData() == "spark"
            and tab.store_line.text() == "Credentials: not consulted."
            and allowed_local.allowed and allowed_cloud.allowed and not refused_cloud.allowed and not refused_off.allowed,
            f"vision choices {sorted(choices)}, chosen {vision.currentData()!r}; gate local {allowed_local.allowed}, cloud without "
            f"authorization {refused_cloud.allowed}, cloud with authorization {allowed_cloud.allowed}, AI off {refused_off.allowed}; "
            f"store line {tab.store_line.text()!r}",
        )
    except Exception as exc:  # noqa: BLE001
        report.record("providers_page", False, f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _check_preparation(report: _Report, window, app) -> None:
    """the documented contract: the background preparation gets drawn pictures ready with no check run, and Home says how far it is.

    Three Pillow-drawn JPEGs and a file that is not a picture are recorded
    in a scratch catalog and one real sweep of `photoflow.prepare` is run on
    this thread (no thread is started, no engine job is queued, nothing is
    sent anywhere). Proved: every file has its thumbnail entry or
    placeholder, every picture a kind and a hash, each pass closed one
    `complete` run row, a second sweep adds none, and Home's line reads
    the pass and the count while its action buttons stay as they were.
    The folder is deleted afterwards.
    """
    import hashlib
    import shutil
    import tempfile
    from dataclasses import replace

    name = "background_preparation"
    scratch = Path(tempfile.mkdtemp(prefix="photoflow-self-test-"))
    try:
        from PIL import Image

        from photoflow.catalog import Catalog
        from photoflow.gui.app import build_offline_config
        from photoflow.gui.home_status import prepare_line
        from photoflow.prepare import PREPARE_ACCOUNT, STATE_PAUSED, STATE_WORKING, Preparation, Progress
        from photoflow.thumbnails import ThumbnailCache

        config = replace(
            build_offline_config(),
            catalog_path=scratch / "catalog.sqlite",
            thumbnails_root=scratch / "Thumbnails",
            staging_root=scratch / "staging",
            library_root=scratch / "library",
            audit_log_dir=scratch / "logs",
        )
        account = config.source_names()[0]
        folder = scratch / "library" / "2026" / "10"
        folder.mkdir(parents=True)
        said: list[Progress] = []
        with Catalog(config.catalog_path) as catalog:
            for index, colour in enumerate(((40, 120, 200), (200, 120, 40), (60, 180, 90))):
                path = folder / f"IMG_{index:04d}.JPG"
                Image.new("RGB", (640 + index, 480), colour).save(path, format="JPEG")
                catalog.record(sha256=hashlib.sha256(path.read_bytes()).hexdigest(), path=str(path), account=account,
                               asset_id=path.stem, byte_size=path.stat().st_size)
            junk = folder / "NOT_A_PICTURE.JPG"
            junk.write_bytes(b"not a picture")
            catalog.record(sha256=hashlib.sha256(junk.read_bytes()).hexdigest(), path=str(junk), account=account,
                           asset_id=junk.stem, byte_size=junk.stat().st_size)
            preparation = Preparation(config, catalog=catalog, sink=_QuietSink(), on_progress=said.append)
            finished = preparation.sweep()
            cache = ThumbnailCache(config.thumbnails_root)
            copies = catalog.copies_for_account(account)
            thumbed = sum(1 for copy in copies if cache.has(copy.id, copy.sha256))
            kinds = sum(1 for copy in copies if catalog.classification_for(copy.id) is not None)
            hashed = sum(1 for copy in copies if catalog.perceptual_hash_for(copy.id) is not None)
            rows = {kind: catalog.runs_for(PREPARE_ACCOUNT, kind) for kind in ("thumbnails", "classify", "variants")}
            again = preparation.sweep(retry=False)
            rows_after = sum(len(catalog.runs_for(PREPARE_ACCOUNT, kind)) for kind in rows)
        passes_ok = all(len(found) == 1 and found[0].status == "complete" for found in rows.values())
        home = window.home
        before = [control.isEnabled() for control in home.action_buttons]
        home.on_preparation(Progress(STATE_WORKING, "thumbnails", 12400, 31000))
        app.processEvents()
        working = home.prepare_text.text()
        shown = not home.prepare.isHidden() and home.prepare_button.text() == "Pause"
        home.on_preparation(Progress(STATE_PAUSED, "thumbnails", 12400, 31000))
        paused = home.prepare_button.text() == "Resume"
        home.on_preparation(Progress())
        app.processEvents()
        hidden = home.prepare.isHidden() and prepare_line(Progress()) is None
        untouched = before == [control.isEnabled() for control in home.action_buttons]
        report.record(
            name,
            finished and again and thumbed == 4 and kinds == 4 and hashed == 3 and passes_ok and rows_after == 3
            and working == "Getting your photos ready: pictures, 12,400 of 31,000" and shown and paused and hidden and untouched
            and {progress.stage for progress in said} >= {"thumbnails", "classify", "variants"},
            f"sweep finished {finished}, again {again}; {thumbed} of 4 thumbnailed, {kinds} kinds, {hashed} hashes; "
            f"run rows complete {passes_ok}, {rows_after} after a second sweep; Home said {working!r}, "
            f"shown {shown}, paused {paused}, hidden when idle {hidden}, buttons untouched {untouched}",
        )
    except Exception as exc:  # noqa: BLE001
        report.record(name, False, f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _check_people(report: _Report, window, app) -> None:
    """the documented contract: the faces-first People page drawn from a scratch catalog the real functions matched and named.

    Three synthetic faces are recorded through `Catalog.record_file_faces`
    (no model runs here: the self-test must not download 38 MB), matched
    by the real `match_faces` (two near twins and one face alone) and one
    of them named by the real `name_face`; the page is drawn from the
    real `build_people_view`, shown (the tab is hidden while AI is off,
    so it is made visible for the check), and what it shows is read. No
    engine job is queued and nothing is sent anywhere.
    """
    import shutil
    import tempfile

    scratch = Path(tempfile.mkdtemp(prefix="photoflow-self-test-"))
    try:
        from photoflow.catalog import Catalog, NewFace
        from photoflow.faces import build_people_view, match_faces, name_face, pack_embedding
        from photoflow.providers import AiConfig

        tab = window.tab_widgets.get("people")
        if tab is None:
            report.record("people_page", False, "the window has no people tab")
            return
        sink = _QuietSink()
        config = window.config
        offline = type(config)(**{**config.__dict__, "catalog_path": scratch / "catalog.sqlite", "thumbnails_root": scratch / "Thumbnails", "ai": AiConfig(enabled=True)})
        with Catalog(offline.catalog_path) as catalog:
            for n in (1, 2, 3):
                path = scratch / f"IMG_{n:04d}.JPG"
                catalog.record(sha256=f"{n:064x}", path=str(path), account="personal", asset_id=f"a{n}", byte_size=10, role="original")
            copies = {c.asset_id: c for c in catalog.copies_for_account("personal")}
            same = pack_embedding([1.0] + [0.0] * 127)
            other = pack_embedding([0.0, 1.0] + [0.0] * 126)
            catalog.record_file_faces(copies["a1"].id, sha256=copies["a1"].sha256, provider="self-test", model="m", version="1", faces=[NewFace((0.1, 0.1, 0.3, 0.3), (), 0.9, same, "k1")])
            catalog.record_file_faces(copies["a2"].id, sha256=copies["a2"].sha256, provider="self-test", model="m", version="1", faces=[NewFace((0.2, 0.2, 0.3, 0.3), (), 0.9, same, "k2"), NewFace((0.6, 0.2, 0.3, 0.3), (), 0.9, other, "k3")])
            matching = match_faces(catalog, sink=sink)
            first = catalog.who_leads(1, questions_out=False)[0]
            named = name_face(first.face_id, "Self Test", catalog=catalog, sink=sink, expect=first.faces)
            view = build_people_view(offline, catalog, models_directory=scratch / "no-models")
        index = window._tab_order.index("people")
        window.tabs.setTabVisible(index, True)
        window.tabs.setCurrentIndex(index)
        tab.render(view)
        app.processEvents()
        names = [(person.name, person.faces) for person in view.people]
        offered = [unit.faces for unit in view.who]
        report.record(
            "people_page",
            (matching.faces, matching.units) == (3, 2) and first.faces == 2 and named.faces == 2 and named.created
            and names == [("Self Test", 2)] and offered == [1] and len(tab.who_tiles) == 1 and len(tab.person_tiles) == 1
            and tab.summary.text() == "PhotoFlow found 3 faces in your photos. 2 have a name so far."
            and not view.questions_on and not view.models.models_present and view.enabled,
            f"matched {matching.faces} face(s) into {matching.units} unit(s); named {named.faces}; people {names}; offered {offered}; "
            f"summary {tab.summary.text()!r}; models {view.models.summary}",
        )
        window.tabs.setTabVisible(index, window.people_visible)
    except Exception as exc:  # noqa: BLE001
        report.record("people_page", False, f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _check_suggestions(report: _Report, window, app) -> None:
    """Slice 20: the Suggestions page rendered from a scratch catalog where the real functions ran with AI off.

    Three JPEGs are placed in a scratch library within one hour, so the
    real `run_suggest` (AI off: no profile, no gate, nothing sent) cuts
    one unnamed event candidate; the real `accept_suggestion` accepts it
    under a typed name, which makes an album of kind `event`; a tag
    suggestion is recorded and accepted, which writes a `tags` row; a
    declined album suggestion stays declined. The page is rendered from
    the real `build_suggestions` read, of every state, and opened. No
    engine job is queued, no dialog is constructed, nothing leaves the
    process.
    """
    import hashlib
    import io
    import shutil
    import tempfile
    from dataclasses import replace

    scratch = Path(tempfile.mkdtemp(prefix="photoflow-self-test-"))
    try:
        from PIL import Image

        from photoflow.catalog import ALBUM_KIND_EVENT, PLACEMENT_DONE, SUGGESTION_KIND_ALBUM, SUGGESTION_KIND_TAG, Catalog, DateRow
        from photoflow.gui.app import build_offline_config
        from photoflow.events import EventQuery, read_events, rebuild
        from photoflow.suggest import accept_suggestion, decline_suggestion, run_suggest

        tab = window.tab_widgets.get("suggestions")
        if tab is None:
            report.record("suggestions_page", False, "the window has no suggestions tab")
            return
        config = replace(build_offline_config(), catalog_path=scratch / "catalog.sqlite", thumbnails_root=scratch / "Thumbnails")
        sink = _QuietSink()
        library = scratch / "library" / "2025" / "06"
        library.mkdir(parents=True)
        with Catalog(config.catalog_path) as catalog:
            ids = []
            for n, minute in enumerate((0, 20, 45), start=1):
                path = library / f"IMG_010{n}.JPG"
                Image.new("RGB", (320, 240), (60 * n, 100, 150)).save(path, format="JPEG")
                sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
                catalog.record(sha256=sha256, path=str(path), account="personal", asset_id=f"self-test-event-{n}", byte_size=path.stat().st_size)
                copy = catalog.copy_for_path(str(path))
                assert copy is not None and copy.id is not None
                chosen = f"2025-06-14T10:{minute:02d}:00"
                placement_id = catalog.start_placement(
                    file_id=copy.id, sha256=sha256, source_path=str(scratch / "staging" / path.name), dest_path=path.as_posix(),
                    reason="high", chosen=chosen,
                )
                catalog.record_placed(placement_id, file_id=copy.id, dest_path=path.as_posix())
                catalog.set_placement_state(placement_id, PLACEMENT_DONE)
                catalog.record_dates([DateRow(file_id=copy.id, sha256=sha256, confidence="high", chosen=chosen, source="exif", candidates_json="[]")])
                ids.append(copy.id)
            run = run_suggest(config, catalog=catalog, sink=sink, stream=io.StringIO())
            candidates = catalog.ai_suggestions(kind="event")
            accepted = accept_suggestion(config, suggestion_id=candidates[0].id, catalog=catalog, sink=sink, stream=io.StringIO(), name="Self-test picnic") if candidates else None
            tag = catalog.record_ai_suggestion(kind=SUGGESTION_KIND_TAG, key=f"tag:{ids[0]}:picnic", text="picnic", file_id=ids[0], provider="self-test", model="none")
            accept_suggestion(config, suggestion_id=tag.id, catalog=catalog, sink=sink, stream=io.StringIO())
            album = catalog.record_ai_suggestion(kind=SUGGESTION_KIND_ALBUM, key="album:summer picnics", text="Summer picnics", members=ids, provider="self-test", model="none")
            decline_suggestion(config, suggestion_id=album.id, catalog=catalog, sink=sink, stream=io.StringIO())
            events = catalog.albums(ALBUM_KIND_EVENT)
            tags = catalog.tags_of_file(ids[0])
            # Every state: the filters are part of the read, and the page's two boxes follow the read it draws.
            rebuild(config, catalog)
            suggestions = read_events(config, catalog, EventQuery("saved"))
        # Showing the page would queue its own read, and on a fresh catalog a "look" job after it:
        # real jobs that render over what is drawn below and can still be running when the window
        # closes. With no config the page queues nothing, so the self-test starts no job.
        tab.reconfigure(None)
        window.tabs.setCurrentIndex(window._tab_order.index("suggestions"))
        tab.render(suggestions)
        app.processEvents()
        rows = tab.view.occasions
        report.record(
            "suggestions_page",
            run.candidates == 1 and accepted is not None and accepted.state == "accepted"
            and len(events) == 1 and events[0].name == "Self-test picnic" and events[0].count == 3
            and tags == ("picnic",)
            and len(rows) == 1 and rows[0].name == "Self-test picnic",
            f"{run.candidates} candidate(s); events {[(e.name, e.count) for e in events]}; tags {tags}; "
            f"{len(rows)} named event(s); summary {tab.summary.text()!r}",
        )
    except Exception as exc:  # noqa: BLE001
        report.record("suggestions_page", False, f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _check_face_runtime(report: _Report) -> None:
    """Slice 18: a check, not information. The bundle must run an ONNX session.

    `photoflow.faces.runtime_self_check` runs a tiny model built in memory
    (no file, no download) through the CPU provider. A bundle that carries
    the `onnxruntime` package but not its native library would otherwise
    pass CI and fail on the owner's machine at "Find faces".
    """
    try:
        from photoflow import faces as faces_module

        ok, detail = faces_module.runtime_self_check()
        report.record("face_runtime", ok, detail)
    except Exception as exc:  # noqa: BLE001
        report.record("face_runtime", False, f"{type(exc).__name__}: {exc}")


def _check_compare(report: _Report, window, app) -> None:
    """Slice 21: the Compare page rendered from a scratch catalog where the real `run_comparison` ran against an injected opener.

    Two local profiles (private addresses) are added by the real functions
    with AI on; the real `run_comparison` captions one placed JPEG (its
    grid thumbnail made by the real cache) with both, through the real
    gate, the transport replaced by an opener that answers canned JSON
    (one profile reporting usage and logprobs, the other neither) so
    nothing leaves the process; a third, cloud profile with no
    authorization is refused by the gate with the other two still
    answering. The page is rendered from the real `build_compare` read and
    opened. No engine job is queued, no dialog is constructed.
    """
    import hashlib
    import io
    import json
    import shutil
    import tempfile
    from dataclasses import replace

    scratch = Path(tempfile.mkdtemp(prefix="photoflow-self-test-"))
    try:
        from PIL import Image

        from photoflow.catalog import PLACEMENT_DONE, Catalog, DateRow
        from photoflow.compare import run_comparison
        from photoflow.gui.app import build_offline_config
        from photoflow.gui.compare_model import build_compare
        from photoflow.providers import AiConfig, NoCredentialStore, ProfileSpec, add_profile
        from photoflow.thumbnails import thumbnail_batch

        tab = window.tab_widgets.get("compare")
        if tab is None:
            report.record("compare_page", False, "the window has no compare tab")
            return
        config = replace(
            build_offline_config(), catalog_path=scratch / "catalog.sqlite", thumbnails_root=scratch / "Thumbnails", ai=AiConfig(enabled=True),
        )
        sink = _QuietSink()
        library = scratch / "library" / "2025" / "06"
        library.mkdir(parents=True)
        with Catalog(config.catalog_path) as catalog:
            path = library / "IMG_0201.JPG"
            Image.new("RGB", (320, 240), (90, 140, 200)).save(path, format="JPEG")
            sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
            catalog.record(sha256=sha256, path=str(path), account="personal", asset_id="self-test-compare-1", byte_size=path.stat().st_size)
            copy = catalog.copy_for_path(str(path))
            assert copy is not None and copy.id is not None
            placement_id = catalog.start_placement(
                file_id=copy.id, sha256=sha256, source_path=str(scratch / "staging" / path.name), dest_path=path.as_posix(), reason="high",
                chosen="2025-06-14T10:00:00",
            )
            catalog.record_placed(placement_id, file_id=copy.id, dest_path=path.as_posix())
            catalog.set_placement_state(placement_id, PLACEMENT_DONE)
            catalog.record_dates([DateRow(file_id=copy.id, sha256=sha256, confidence="high", chosen="2025-06-14T10:00:00", source="exif", candidates_json="[]")])
            thumbnail_batch(config, catalog=catalog, sink=sink, limit=10)
            add_profile(ProfileSpec("spark", "openai_compatible", "llava", "http://10.0.0.5:8000/v1", ("vision", "text")), catalog=catalog, sink=sink)
            add_profile(ProfileSpec("ollama", "openai_compatible", "moondream", "http://127.0.0.1:11434/v1", ("vision",)), catalog=catalog, sink=sink)
            add_profile(ProfileSpec("cloud", "openai", "gpt-4o-mini", "", ("vision", "text")), catalog=catalog, sink=sink)

            def opener(request, timeout):
                body = json.loads(request.data or b"{}")
                if body.get("model") == "llava":
                    answer = {
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "A blue rectangle on a plain background."},
                                     "logprobs": {"content": [{"token": "A", "logprob": -0.1}, {"token": " blue", "logprob": -0.4}]}}],
                        "usage": {"prompt_tokens": 300, "completion_tokens": 9, "total_tokens": 309},
                    }
                else:
                    answer = {"choices": [{"index": 0, "message": {"role": "assistant", "content": "A solid colour test image."}}]}
                return 200, {"Content-Type": "application/json"}, json.dumps(answer).encode()

            run = run_comparison(
                "caption", ["spark", "ollama", "cloud"], [copy.id], config=config, catalog=catalog, sink=sink, stream=io.StringIO(),
                credentials=NoCredentialStore(), opener=opener,
            )
            view = build_compare(config, catalog, credentials=NoCredentialStore())
        # The window's config has AI off, so the page is hidden (spec: with
        # AI off the page is hidden); shown here to render it, then hidden again.
        compare_index = window._tab_order.index("compare")
        hidden_with_ai_off = not window.tabs.isTabVisible(compare_index)
        # Rendered from this check's own read: the page's first-open read
        # would queue a real job (and ask the credential store, which a
        # headless machine may block on), and the self-test queues nothing.
        tab._loaded = True
        window.tabs.setTabVisible(compare_index, True)
        window.tabs.setCurrentIndex(compare_index)
        tab.render(view)
        app.processEvents()
        cells = tab.cell_texts()
        texts = cells[0] if cells else []
        report.record(
            "compare_page",
            run.answered == 2 and run.refused == 1 and len(cells) == 1 and len(texts) == 3
            and texts[0].startswith("A blue rectangle on a plain background.") and "300 in, 9 out tokens; cost not reported" in texts[0]
            and "confidence: logprob per token -0.1, -0.4 (2 token(s), as the provider returned them)" in texts[0]
            and texts[1].startswith("A solid colour test image.") and "not reported; cost not reported" in texts[1] and "confidence: not reported" in texts[1]
            and texts[2].startswith("refused: no authorization recorded for cloud")
            and tab.summary.text().startswith("Run 1: caption over 1 target(s) with spark, ollama, cloud")
            and hidden_with_ai_off,
            f"{run.answered} answered, {run.refused} refused; {len(cells)} row(s); cells {texts!r}; summary {tab.summary.text()!r}; "
            f"hidden with AI off: {hidden_with_ai_off}",
        )
        window.tabs.setTabVisible(compare_index, False)
    except Exception as exc:  # noqa: BLE001
        report.record("compare_page", False, f"{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _importable(name: str) -> bool:
    import importlib

    try:
        importlib.import_module(name)
    except Exception:  # noqa: BLE001
        return False
    return True


def _is_within(path: Path, root: Path) -> bool:
    """Is `path` at or beneath `root`?

    `resolve()` on both sides first, because on Windows `%TEMP%` is commonly
    an `8.3` short path (`C:\\Example\\PERSON~1\\...`) while `sys.executable` is
    long-form, and a raw string comparison of those two says "different" for
    the same directory. Comparing resolved paths rather than strings is also
    what makes this correct across the case-insensitivity of NTFS.
    """
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
    except ValueError:
        return False
    return True


def _run_checks(report: _Report, screenshot_path: Path | None) -> None:
    from photoflow import __version__

    report.info["photoflow_version"] = __version__

    # The packaging checks run first, and that ordering is load-bearing.
    # `qt_import` and `window_construct` both `return` on failure, so
    # anything after them is not merely unrun on a broken artifact, it is
    # *absent from `checks[]`* on a broken artifact. That is the exact C1
    # hole: the workflow name-asserts these, and a build with no Qt would
    # otherwise fail the name-assert for reasons that have nothing to do with
    # whether the vendored tree shipped. Running them first means a broken-Qt
    # report still answers "did the bundle contain what it should".
    _check_packaging(report)

    # -- Qt is present -----------------------------------------------------
    try:
        import PySide6
        from PySide6 import QtCore

        report.info["pyside_version"] = PySide6.__version__
        report.info["qt_version"] = QtCore.qVersion()
        report.record(
            "qt_import", True, f"PySide6 {PySide6.__version__}, Qt {QtCore.qVersion()}"
        )
    except Exception as exc:  # noqa: BLE001
        report.record("qt_import", False, f"{type(exc).__name__}: {exc}")
        return

    # -- the hidden-imports check -----------------------------------------
    import importlib

    missing = []
    for name in REQUIRED_CORE_MODULES:
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            missing.append(f"{name} ({type(exc).__name__}: {exc})")
    report.record(
        "core_imports",
        not missing,
        "all core modules imported" if not missing else "; ".join(missing),
    )

    # -- a QApplication ----------------------------------------------------
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    report.record("qapplication", True, "constructed")

    platform_name = QGuiApplication.platformName()
    report.info["platform_name"] = platform_name
    report.record(
        "platform_plugin",
        bool(platform_name),
        f"platformName() is {platform_name!r}"
        if platform_name
        else "platformName() is empty: the platform plugin did not resolve",
    )

    # -- the real window ---------------------------------------------------
    #
    # The real MainWindow, not a placeholder QWidget. A smoke test that
    # constructs a bare window proves Qt works and proves nothing about
    # photoflow, and the imports it would miss are precisely the ones a
    # PyInstaller analysis is most likely to have missed too.
    #
    # `check_sessions_on_launch=False` is what keeps this off the modal path:
    # the launch health check queues real jobs against a real config, and
    # this process has neither.
    window = None
    try:
        from photoflow.gui.app import build_offline_config
        from photoflow.gui.main_window import MainWindow

        window = MainWindow(build_offline_config(), check_sessions_on_launch=False)
        window.resize(900, 640)
        tabs = window.tabs.count()
        report.record("window_construct", tabs >= 1, f"{tabs} tab(s) constructed")
    except Exception as exc:  # noqa: BLE001
        report.record("window_construct", False, f"{type(exc).__name__}: {exc}")
        return

    try:
        window.show()
        app.processEvents()
        # Before the grab, so the screenshot shows the dashboard with its
        # cards rather than the "not refreshed" placeholder.
        _check_dashboard(report, window, app)
        _check_browser(report, window, app)
        _check_providers(report, window, app)
        _check_preparation(report, window, app)
        _check_people(report, window, app)
        _check_face_runtime(report)
        _check_suggestions(report, window, app)
        _check_compare(report, window, app)
        # Back on the Dashboard for the grab, the screen the window opens on.
        window.tabs.setCurrentIndex(window._tab_order.index("dashboard"))
        app.processEvents()
        image = window.grab().toImage()
        rendered = not image.isNull() and image.width() > 0 and image.height() > 0
        report.record(
            "window_render",
            rendered,
            f"rendered {image.width()}x{image.height()}"
            if rendered
            else "grab produced a null image",
        )

        if screenshot_path is not None:
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            written = image.save(str(screenshot_path), "PNG")
            size = screenshot_path.stat().st_size if screenshot_path.exists() else 0
            report.info["screenshot_path"] = str(screenshot_path)
            report.record(
                "screenshot",
                bool(written) and size > 0,
                f"wrote {size} bytes" if written and size else "the PNG was not written",
            )
    finally:
        # Closing goes through the real closeEvent, which joins the worker
        # thread. Without this the process can outlive the report it just
        # wrote, and a CI step would look like a hang.
        window.close()
