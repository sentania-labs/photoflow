'The tab registry: how this window grows without being rewritten.'

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

__all__ = ["TabSpec", "LaunchContext", "TAB_REGISTRY", "build_tabs"]


@dataclass(frozen=True)
class LaunchContext:
    """What the window knows about the config beyond the config itself.

    Exists because "there is no config" is now a state the window has to
    render rather than exit on, and rendering it needs two facts a `Config`
    object cannot carry: where photoflow looked, and why what it found did
    not load. Both are `None`-free in the loaded case (`error` is `None`).
    """

    config_path: Path
    error: str | None = None


@dataclass(frozen=True)
class TabSpec:
    #: Stable identifier, used in tests and never shown to the user.
    key: str
    #: The tab's label.
    title: str
    #: `factory(controller, config, context) -> QWidget`.
    factory: Callable[..., object]


def _dashboard_factory(controller, config, context):
    from photoflow.gui.tabs.dashboard import DashboardTab

    return DashboardTab(controller, config, context)


def _browser_factory(controller, config, context):
    from photoflow.gui.tabs.browser import BrowserTab

    return BrowserTab(controller, config, context)


def _suggestions_factory(controller, config, context):
    from photoflow.gui.tabs.suggestions import SuggestionsTab

    return SuggestionsTab(controller, config, context)


def _compare_factory(controller, config, context):
    from photoflow.gui.tabs.compare import CompareTab

    return CompareTab(controller, config, context)


def _settings_factory(controller, config, context):
    from photoflow.gui.settings import SettingsPage

    return SettingsPage(controller, config, context)


def _people_factory(controller, config, context):
    from photoflow.gui.tabs.people import PeopleTab

    return PeopleTab(controller, config, context)


#: Every tab the window shows, in order. Settings is one page: the folders, the
#: people, the nightly check, the book year, Advanced, Help, About and the AI
#: features all live inside it (see `photoflow.gui.settings`), so the window
#: reaches them through it rather than through a tab each.
TAB_REGISTRY: tuple[TabSpec, ...] = (
    TabSpec(key="dashboard", title="Dashboard", factory=_dashboard_factory),
    TabSpec(key="browser", title="Browser", factory=_browser_factory),
    # Slice 20: the Suggestions page, reached from the Dashboard's card too.
    TabSpec(key="suggestions", title="Events", factory=_suggestions_factory),
    # Slice 21: the Compare page, reached from the AI features page and the
    # Browser's selection bar; the window hides it while AI is off.
    TabSpec(key="compare", title="Compare", factory=_compare_factory),
    TabSpec(key="settings", title="Settings", factory=_settings_factory),
    # Slice 18: the People page. Constructed always, shown only while
    # `[ai] enabled` is true (`MainWindow` hides it otherwise), so the
    # self-test can open it and the registry stays a plain list.
    TabSpec(key="people", title="People", factory=_people_factory),
)


def build_tabs(controller, config, context: LaunchContext) -> list[tuple[TabSpec, object]]:
    """Instantiate every registered tab, in registry order."""
    return [(spec, spec.factory(controller, config, context)) for spec in TAB_REGISTRY]
