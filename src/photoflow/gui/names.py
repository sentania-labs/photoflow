"""How a person is named on screen. No Qt.

An iCloud person is stored under a key in the settings and in the catalog
(`primary`, `You`, `Nora`). The key is how PhotoFlow finds their photos, so it
never changes after the fact. What the window *shows* is a separate, read-time
mapping:

  1. a name the person typed with Rename, kept in the window state file beside
     the catalog (it changes nothing a run does), else
  2. "You" for an account literally called `primary` (what older installs
     named the owner), else
  3. the key itself, exactly as typed.

Every screen asks `person_name`, so one person has one spelling everywhere.
"""

from __future__ import annotations

from photoflow.gui.state import UiState, state_path_for

__all__ = ["YOU", "RENAMES_KEY", "RenameError", "load", "person_name", "possessive", "rename", "validate_rename"]

#: What the owner is called until they pick something else.
YOU = "You"
#: The account name older installs gave the owner.
LEGACY_OWNER_KEY = "primary"
#: The window-state key holding `{key: shown name}`.
RENAMES_KEY = "people_names"
MAX_NAME = 40

_renames: dict[str, str] = {}


class RenameError(ValueError):
    """A new name that cannot be used, worded for the person."""


def load(config) -> None:
    """Read the renames for this settings file's catalog folder (or none with no settings)."""
    global _renames
    stored = UiState(state_path_for(config)).get(RENAMES_KEY) if config is not None else None
    _renames = {str(k): str(v) for k, v in stored.items() if str(v).strip()} if isinstance(stored, dict) else {}


def person_name(key: str) -> str:
    """The name to show for a stored key."""
    return _renames.get(key) or _default_name(key)


def possessive(name: str) -> str:
    """"your" for You, "Nora's" for Nora: for a sentence like "Nora's devices"."""
    return "your" if name == YOU else f"{name}'s"


def _default_name(key: str) -> str:
    if not key:
        return key
    if key.strip().casefold() == LEGACY_OWNER_KEY:
        return YOU
    return key


def validate_rename(config, key: str, new_name: str) -> str:
    """The cleaned new name, or RenameError saying why not."""
    cleaned = " ".join(new_name.split())
    if not cleaned:
        raise RenameError("Type a name.")
    if len(cleaned) > MAX_NAME:
        raise RenameError("That name is too long.")
    if config is not None:
        others = [a.name for a in config.accounts if a.name != key] + [s.name for s in config.local_sources]
        if any(person_name(other).casefold() == cleaned.casefold() for other in others):
            raise RenameError(f"Someone is already called {cleaned}.")
    return cleaned


def rename(config, key: str, new_name: str) -> str:
    """Show `key` as `new_name` from now on and remember it. Returns the cleaned name."""
    cleaned = validate_rename(config, key, new_name)
    global _renames
    updated = {**_renames, key: cleaned}
    # Typing back the name it would have anyway forgets the rename.
    if cleaned == _default_name(key):
        updated.pop(key, None)
    _renames = updated
    if config is not None:
        UiState(state_path_for(config)).set(RENAMES_KEY, dict(_renames))
    return cleaned
