'Which work collides with which button the documented contract. No Qt.'

from __future__ import annotations

from collections.abc import Iterable

from photoflow.batch import SUGGEST_ACTIONS
from photoflow.gui.engine import Job, JobKind, Work
from photoflow.gui.names import person_name

__all__ = [
    "AI_EDIT",
    "CHECK",
    "COMPARE",
    "FACE_MODELS_DOWNLOAD",
    "FIND_FACES",
    "FORGET_FACES",
    "FORGET_SEARCH_WORDS",
    "HOLDS",
    "NEEDS",
    "PEOPLE_EDIT",
    "REPAIR",
    "RESCAN_FACES",
    "SETTINGS",
    "SIGN_IN",
    "SUGGESTIONS_EDIT",
    "SUGGESTIONS_RUN",
    "blocked",
    "blocker",
    "doing",
    "held",
    "holds",
    "plain_job",
    "reason",
]

# -- what work holds ---------------------------------------------------------

#: The photos in the folders: the files, and where the catalog says each one is.
LIBRARY = "library"
#: The sign-in to iCloud, and whatever is being fetched through it.
ICLOUD = "icloud"
#: The faces found and the people they are grouped into.
PEOPLE = "people"
#: The two face model files in PhotoFlow's own folder.
FACE_MODELS = "face models"
#: The one face search a person asked for.
FACE_SEARCH = "face search"
#: The event, album and tag suggestions.
SUGGESTIONS = "suggestions"
#: The one run of event ideas a person asked for.
EVENT_SEARCH = "event ideas"
#: The AI connections, their models and what each may be sent.
AI_SETUP = "ai setup"
#: The captions and search words made for each photo.
SEARCH_WORDS = "search words"
#: The saved comparisons between AI models.
COMPARISONS = "comparisons"
#: The photo book folder and which photos are left out of it.
PHOTO_BOOK = "photo book"
#: The settings and PhotoFlow's records, as they were when the job began. Not in `HOLDS`: every job
#: that holds anything holds this too while it is on the window's worker (`held`).
RECORDS = "settings and records"

EVERYTHING = frozenset(
    {LIBRARY, ICLOUD, PEOPLE, FACE_MODELS, FACE_SEARCH, SUGGESTIONS, EVENT_SEARCH, AI_SETUP, SEARCH_WORDS, COMPARISONS, PHOTO_BOOK, RECORDS}
)

#: What each kind of job holds while it runs or waits. A kind that is not
#: here (a read for a page, a background batch, the quick look at whether an
#: account is signed in) holds nothing. `PEOPLE_ACTION`, `SUGGEST_ACTION`
#: and `BATCH` cover several different things, so `holds` looks inside them
#: (`PEOPLE_HOLDS`, `SUGGEST_HOLDS`, `SUGGEST_ACTIONS`); a `VERIFY` that
#: repairs also holds the sign-in.
HOLDS: dict[str, frozenset[str]] = {
    JobKind.SYNC: frozenset({LIBRARY, ICLOUD}),
    JobKind.DOWNLOAD: frozenset({LIBRARY, ICLOUD}),
    JobKind.IMPORT_LOCAL: frozenset({LIBRARY}),
    JobKind.AUTH: frozenset({ICLOUD}),
    JobKind.VERIFY: frozenset({LIBRARY}),
    JobKind.LOCAL_REPAIR: frozenset({LIBRARY}),
    JobKind.REVIEW_SET: frozenset({LIBRARY}),
    JobKind.REVIEW_ACCEPT: frozenset({LIBRARY}),
    JobKind.REVIEW_UNDO: frozenset({LIBRARY}),
    JobKind.CLASSIFY_SET: frozenset({LIBRARY}),
    JobKind.BATCH: frozenset({LIBRARY}),
    JobKind.CONSOLIDATE: frozenset({LIBRARY}),
    JobKind.CONSOLIDATE_UNDO: frozenset({LIBRARY}),
    JobKind.MISMATCH_ACTION: frozenset({LIBRARY}),
    JobKind.REMOVED_ACTION: frozenset({LIBRARY}),
    JobKind.VIDEOS_ACTION: frozenset({LIBRARY}),
    JobKind.LAYOUT_ACTION: frozenset({LIBRARY}),
    # The photo book is copied out of the folders, so it holds them too.
    JobKind.EXPORT: frozenset({PHOTO_BOOK, LIBRARY}),
    JobKind.EXPORT_EXCLUSION: frozenset({PHOTO_BOOK}),
    JobKind.AI_ACTION: frozenset({AI_SETUP}),
    JobKind.INDEX_FORGET: frozenset({SEARCH_WORDS}),
    JobKind.PEOPLE_ACTION: frozenset({PEOPLE}),
    JobKind.SUGGEST_ACTION: frozenset({SUGGESTIONS}),
    JobKind.COMPARE_ACTION: frozenset({COMPARISONS}),
}

#: `PEOPLE_ACTION` by what was asked. Downloading the models touches no
#: person and no photo. "Look for new faces now" adds faces beside the ones
#: already there, as the background search does all day, so it holds only
#: the search itself; "Look at every photo again" rewrites every face, so it
#: holds the people too. Every other action (name, yes, no, take out,
#: dismiss, bring back, rename, remove a name, undo, and removing, restoring
#: or erasing one person's face data) is the `HOLDS` entry: the people.
#: Removing, restoring or erasing every face also holds the search
#: (`holds`): it takes or returns every face, and the search runs on the
#: preparation's thread, so the two must never overlap in either order.
PEOPLE_HOLDS: dict[str, frozenset[str]] = {
    "download-models": frozenset({FACE_MODELS}),
    "scan": frozenset({FACE_SEARCH}),
    "refresh": frozenset({FACE_SEARCH, PEOPLE}),
}

#: `SUGGEST_ACTION` by what was asked, the same way. "Run suggestions" adds
#: ideas beside the ones already there, so answering one meanwhile is no
#: collision; "Refresh suggestions" drops every open one first, so it holds
#: them. Accept, decline and forget are the `HOLDS` entry: the suggestions.
SUGGEST_HOLDS: dict[str, frozenset[str]] = {
    "run": frozenset({EVENT_SEARCH}),
    "refresh": frozenset({EVENT_SEARCH, SUGGESTIONS}),
}


def holds(job: Job) -> frozenset[str]:
    """What this job keeps to itself while it runs or waits."""
    if job.kind == JobKind.PEOPLE_ACTION:
        action = getattr(job.people, "action", "")
        if action in ("remove", "restore", "erase") and getattr(job.people, "all_people", False):
            return HOLDS[JobKind.PEOPLE_ACTION] | {FACE_SEARCH}
        return PEOPLE_HOLDS.get(action, HOLDS[JobKind.PEOPLE_ACTION])
    if job.kind == JobKind.SUGGEST_ACTION:
        return SUGGEST_HOLDS.get(getattr(job.suggest, "action", ""), HOLDS[JobKind.SUGGEST_ACTION])
    if job.kind == JobKind.BATCH and getattr(job.batch, "action", None) in SUGGEST_ACTIONS:
        return frozenset({SUGGESTIONS})
    held = HOLDS.get(job.kind, frozenset())
    if job.kind == JobKind.VERIFY and job.repair:
        return held | {ICLOUD}
    return held


def held(item: Work) -> frozenset[str]:
    """What a piece of work in hand holds: the job's own things, and on the window's worker the settings and records too."""
    own = holds(item.job)
    return own | {RECORDS} if own and not item.handed else own


# -- what a button needs -----------------------------------------------------

#: Check now, and Get earlier photos.
CHECK = "check"
#: Sign in to iCloud.
SIGN_IN = "sign in"
#: Put missing or changed photos back.
REPAIR = "repair"
#: Download face models.
FACE_MODELS_DOWNLOAD = "download face models"
#: Look for new faces now.
FIND_FACES = "find faces"
#: Look at every photo again.
RESCAN_FACES = "scan faces again"
#: Every change on the People page that is not about every face at once: name, yes, no, dismiss, undo and the rest.
PEOPLE_EDIT = "edit people"
#: Remove all face data (and bringing back or erasing such a removal).
FORGET_FACES = "forget faces"
#: Run suggestions, and Refresh suggestions.
SUGGESTIONS_RUN = "run suggestions"
#: Accept, decline and forget on the Suggestions page.
SUGGESTIONS_EDIT = "edit suggestions"
#: Run and forget on the Compare page.
COMPARE = "compare"
#: Add or change an AI connection.
AI_EDIT = "edit ai"
#: Forget the captions and search words.
FORGET_SEARCH_WORDS = "forget search words"
#: Any change of settings: folders, people, PhotoFlow's records.
SETTINGS = "settings"

#: What each button needs left alone. One line per button, and the reason is
#: the sets themselves: a button is blocked while some work holds one of them.
NEEDS: dict[str, frozenset[str]] = {
    CHECK: frozenset({LIBRARY, ICLOUD}),
    SIGN_IN: frozenset({ICLOUD}),
    REPAIR: frozenset({LIBRARY, ICLOUD}),
    FACE_MODELS_DOWNLOAD: frozenset({FACE_MODELS}),
    FIND_FACES: frozenset({FACE_SEARCH, FACE_MODELS}),
    RESCAN_FACES: frozenset({FACE_SEARCH, FACE_MODELS, PEOPLE}),
    PEOPLE_EDIT: frozenset({PEOPLE}),
    FORGET_FACES: frozenset({PEOPLE, FACE_SEARCH}),
    SUGGESTIONS_RUN: frozenset({EVENT_SEARCH, SUGGESTIONS}),
    SUGGESTIONS_EDIT: frozenset({SUGGESTIONS}),
    COMPARE: frozenset({COMPARISONS, AI_SETUP}),
    AI_EDIT: frozenset({AI_SETUP}),
    FORGET_SEARCH_WORDS: frozenset({SEARCH_WORDS}),
    SETTINGS: frozenset({RECORDS}),
}


def blocker(action: str, work: Iterable[Work]) -> Work | None:
    """The first piece of work that collides with `action`, the running one before the waiting ones. None when nothing does."""
    needed = NEEDS[action]
    for item in work:
        if held(item) & needed:
            return item
    return None


# -- saying why ----------------------------------------------------------------

FOREGROUND_WORDS = {
    JobKind.REVIEW_SET: "Saving a photo's date",
    JobKind.REVIEW_ACCEPT: "Saving a photo's date",
    JobKind.REVIEW_UNDO: "Undoing a date change",
    JobKind.CLASSIFY_SET: "Saving your change",
    JobKind.BATCH: "Updating photos",
    JobKind.CONSOLIDATE: "Combining copies of a photo",
    JobKind.CONSOLIDATE_UNDO: "Undoing a combine",
    JobKind.MISMATCH_ACTION: "Updating photos",
    JobKind.REMOVED_ACTION: "Updating photos",
    JobKind.VIDEOS_ACTION: "Moving videos",
    JobKind.LAYOUT_ACTION: "Reorganizing your folders",
    JobKind.INDEX_FORGET: "Updating photos",
    JobKind.AI_ACTION: "Asking the AI service",
    JobKind.PEOPLE_ACTION: "Updating people",
    JobKind.SUGGEST_ACTION: "Updating event suggestions",
    JobKind.COMPARE_ACTION: "Comparing photos",
    JobKind.EXPORT: "Making the photo book folder",
    JobKind.EXPORT_EXCLUSION: "Updating the photo book choices",
    JobKind.LOCAL_REPAIR: "Restoring a photo from a local copy",
}

PEOPLE_WORDS = {
    "download-models": "Downloading the face models",
    "scan": "Looking for faces",
    "refresh": "Looking for faces",
}
SUGGEST_WORDS = {"run": "Looking for event ideas", "refresh": "Looking for event ideas"}


def plain_job(job: Job) -> str:
    """What a job is doing, in a person's words: "Saving a photo's date"."""
    if job.kind == JobKind.SYNC:
        return "Checking for new photos"
    if job.kind in (JobKind.DOWNLOAD, JobKind.IMPORT_LOCAL):
        return "Getting new photos"
    if job.kind == JobKind.AUTH:
        return f"Signing in {person_name(job.account)}"
    if job.kind == JobKind.VERIFY:
        return "Putting your photos back" if job.repair else "Checking your photos"
    if job.kind == JobKind.PEOPLE_ACTION:
        return PEOPLE_WORDS.get(getattr(job.people, "action", ""), FOREGROUND_WORDS[JobKind.PEOPLE_ACTION])
    if job.kind == JobKind.SUGGEST_ACTION:
        return SUGGEST_WORDS.get(getattr(job.suggest, "action", ""), FOREGROUND_WORDS[JobKind.SUGGEST_ACTION])
    if job.kind == JobKind.BATCH and getattr(job.batch, "action", None) in SUGGEST_ACTIONS:
        return FOREGROUND_WORDS[JobKind.SUGGEST_ACTION]
    return FOREGROUND_WORDS.get(job.kind, "Working on your photos")


#: How the line under, or the tip on, a greyed button ends on every page but Home (which has its own ending).
COMES_BACK = "This comes back when it is done."


def line(found: Work, *, comes_back: str = COMES_BACK) -> str:
    """One sentence for a greyed button: what is going on, whether it has started, and that the button comes back."""
    words = plain_job(found.job)
    return f"{words} {'is waiting its turn' if found.waiting else 'right now'}. {comes_back}"


def reason(action: str, work: Iterable[Work], *, comes_back: str = COMES_BACK) -> str:
    """Why `action` is greyed, in plain words, or "" when nothing running or waiting collides with it."""
    found = blocker(action, work)
    return "" if found is None else line(found, comes_back=comes_back)


def blocked(controller, action: str) -> str:
    """`reason` for a page that holds a controller: "" when there is none, or it is a stand-in that keeps no work."""
    work = getattr(controller, "work", None)
    return reason(action, work()) if callable(work) else ""


def doing(controller) -> str:
    """What stands in the way of a change of settings, in a person's words ("Checking for new photos"); "" when nothing does."""
    work = getattr(controller, "work", None)
    found = blocker(SETTINGS, work()) if callable(work) else None
    return "" if found is None else plain_job(found.job)
