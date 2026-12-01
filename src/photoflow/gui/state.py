"""Remembered window state: a small JSON file beside the catalog. No Qt.

Roadmap slice 10: the inspector pane is a toggle that remembers its state
across launches. That is the first thing the window remembers, so this is
the store for it: one JSON object, one key per remembered thing, in
`photoflow-gui-state.json` beside the catalog file (the same durable
folder the thumbnail cache lives in, `thumbnails.thumbnails_root_for`),
never a config key and never the registry. It is not config: nothing in
it changes what a run does, and deleting it costs nothing but the
remembered layout. Every key has a default in code, so a missing or
unreadable file is the default state and a folder that cannot be written
loses nothing but the memory.

With no config there is no catalog folder and nothing is remembered; the
`UiState(None)` form answers defaults and writes nowhere, which is also
what the self-test uses before it points the store at a scratch folder.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

__all__ = ["GUI_STATE_NAME", "UiState", "state_path_for"]

#: The file's name beside the catalog.
GUI_STATE_NAME = "photoflow-gui-state.json"


def state_path_for(config) -> Path | None:
    """Where the window's state lives for this config, or None with no config."""
    if config is None:
        return None
    return Path(config.catalog_path).parent / GUI_STATE_NAME


class UiState:
    """A dict persisted as JSON. `get` never raises; `set` writes through and never raises."""

    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._values: dict[str, object] = {}
        self.read_error: str | None = None
        self.write_error: str | None = None
        self._load()

    def _load(self) -> None:
        self._values = {}
        if self.path is None or not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.read_error = f"{type(exc).__name__}: {exc}"
            return
        if isinstance(loaded, dict):
            self._values = dict(loaded)

    def relocate(self, path: Path | None) -> None:
        """Read from (and write to) another file from now on: the self-test's scratch folder."""
        self.path = path
        self.read_error = None
        self.write_error = None
        self._load()

    def get(self, key: str, default: object = None) -> object:
        return self._values.get(key, default)

    def set(self, key: str, value: object) -> None:
        self._write({key: value}, ())

    def remove(self, key: str) -> None:
        """Forget `key` for good: the file loses it, and no other store's write brings it back."""
        self._values.pop(key, None)
        self._write({}, (key,))

    def _write(self, updates: dict[str, object], removals: tuple[str, ...]) -> None:
        """Merge this change into what the file holds now, not into a cached copy.

        Several stores can point at one file (the Photos screen keeps its own),
        so a write starts from the file's current contents; otherwise a stale
        copy would quietly restore a key another store just removed.
        """
        if self.path is not None and self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._values = {**loaded, **{k: v for k, v in self._values.items() if k in updates}}
            except (OSError, ValueError):
                pass
        self._values.update(updates)
        for key in removals:
            self._values.pop(key, None)
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            partial = self.path.with_name(self.path.name + ".partial")
            partial.write_text(json.dumps(self._values, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(partial, self.path)
            self.write_error = None
        except OSError as exc:
            self.write_error = f"{type(exc).__name__}: {exc}"
