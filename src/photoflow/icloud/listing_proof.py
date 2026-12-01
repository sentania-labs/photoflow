"""When a list of iCloud's photos proves itself complete.

One definition, used by both the listing's own verdict (`ICloudAdapter.enumerate_period`)
and the position recording (`photoflow.listing_positions`), so the two cannot disagree.

A listing is proven complete when all of these hold:

* the walk reached the end of iCloud's list (not stopped by an error or a request),
* iCloud gave its own total for the library, and that total is more than nothing,
* what was read plus what was deliberately skipped (extra copies of one original,
  records with no original returned) equals that total exactly.

iCloud's readiness check can answer "not ready" for a library that its website lists
in full. That answer says the list *may* be short; this says it was not. The check's
verdict is still asked for and recorded either way. A total of nothing proves nothing,
because an empty answer is the very thing a library that is not ready gives.

Pure functions over the facts a source reports (`listing_facts`); nothing here asks
iCloud anything, and nothing here ever raises.
"""

from __future__ import annotations

from collections.abc import Mapping

__all__ = ["REACHED_END", "counts_match", "proven_complete", "skipped_on_purpose"]

#: `EnumerationResult.ended` when the walk ran to the end of the list.
REACHED_END = "reached_end"


def _number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def skipped_on_purpose(facts: Mapping[str, object]) -> int | None:
    """Records read and then left out on purpose, or None when the source did not say."""
    same, missing = _number(facts.get("skipped_same_master")), _number(facts.get("skipped_master_missing"))
    return None if same is None or missing is None else same + missing


def counts_match(facts: Mapping[str, object], read: int) -> bool | None:
    """Whether read plus skipped on purpose equals iCloud's own total; None when either is not known."""
    total, skipped = _number(facts.get("server_count")), skipped_on_purpose(facts)
    return None if total is None or skipped is None else read + skipped == total


def proven_complete(facts: Mapping[str, object], *, read: int, reached_end: bool) -> bool:
    """True when the walk reached the end and read plus skipped equals iCloud's total, which is more than nothing."""
    total = _number(facts.get("server_count"))
    return bool(reached_end and total and total > 0 and counts_match(facts, read) is True)
