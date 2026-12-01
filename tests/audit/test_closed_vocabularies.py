'The closed vocabularies the documented contract added, and the tests that keep them closed.'

from __future__ import annotations

import builtins

import pytest

from photoflow.icloud.reasons import (
    EXCEPTION_FAMILY_ALLOWLIST,
    ContentClass,
    FailureStage,
    Reason,
    classify_content_type,
    exception_family,
    reason_for_exception,
)
from photoflow.icloud.reasons import _BY_TYPE_NAME  # the mapping under guard

# ----------------------------------------------------------------------
# The exception-family allowlist
# ----------------------------------------------------------------------


def test_every_mapped_exception_name_is_allowlisted() -> None:
    """The mechanism. the documented contract: "a test must fail when a name in
    `_BY_TYPE_NAME` is missing from the allowlist."

    True by construction today, because the allowlist is derived from the
    mapping. It is asserted anyway, because the derivation is one refactor
    away from becoming a hand-written list, and a hand-written list that falls
    behind fails silently: the exception maps to a correct reason and reports
    its family as `other`, which reads like an unmodelled class rather than
    like a bug in this file.
    """
    missing = sorted(set(_BY_TYPE_NAME) - EXCEPTION_FAMILY_ALLOWLIST)
    assert missing == [], (
        "these names are mapped to a reason but would be reported as `other`: "
        f"{missing}. Add them to EXCEPTION_FAMILY_ALLOWLIST, or restore its "
        "derivation from _BY_TYPE_NAME."
    )


def test_builtin_exception_names_are_allowlisted() -> None:
    for name in ("KeyError", "ValueError", "TypeError", "OSError", "TimeoutError"):
        assert name in EXCEPTION_FAMILY_ALLOWLIST
        assert issubclass(getattr(builtins, name), BaseException)


def test_the_allowlist_does_not_admit_non_exception_builtins() -> None:
    # `dict` and `print` are in builtins. Neither is an exception class, and
    # neither is a name photoflow should ever report as one.
    assert "dict" not in EXCEPTION_FAMILY_ALLOWLIST
    assert "print" not in EXCEPTION_FAMILY_ALLOWLIST


def test_a_mapped_vendored_exception_reports_its_own_name() -> None:
    class PyiCloudAPIResponseException(Exception):
        pass

    exc = PyiCloudAPIResponseException("code 401 for token abc123")
    assert exception_family(exc) == "PyiCloudAPIResponseException"
    assert reason_for_exception(exc) is Reason.PROVIDER_RESPONSE_INVALID


def test_an_unallowlisted_class_reports_other_and_never_its_name() -> None:
    # The case the 4-0 ruling was about. A class name is not closed by
    # construction: this one is built at runtime out of provider text, which
    # is precisely what a future dependency, a plugin, or a `type()` call can
    # put on this path.
    forged = type("Token_hunter2_abc123", (Exception,), {})
    exc = forged("message")

    family = exception_family(exc)
    assert family == "other"
    assert "hunter2" not in family
    assert "abc123" not in family


def test_an_unallowlisted_subclass_of_a_mapped_class_is_other() -> None:
    # Deliberate, and the docstring in `reasons.py` says why: the reason code
    # already carries the base's meaning, so reporting the base's name here
    # would be a stronger claim than photoflow can make about which concrete
    # class was raised.
    class PyiCloudAPIResponseException(Exception):
        pass

    forged = type("Leaky_hunter2", (PyiCloudAPIResponseException,), {})
    exc = forged("x")

    assert reason_for_exception(exc) is Reason.PROVIDER_RESPONSE_INVALID
    assert exception_family(exc) == "other"


# ----------------------------------------------------------------------
# content_class
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("application/json", ContentClass.JSON),
        ("application/json; charset=utf-8", ContentClass.JSON),
        ("APPLICATION/JSON", ContentClass.JSON),
        ("text/json", ContentClass.JSON),
        ("application/octet-stream", ContentClass.BINARY),
        ("image/heic", ContentClass.BINARY),
        ("video/quicktime", ContentClass.BINARY),
        ("audio/mp4", ContentClass.BINARY),
        ("text/html; charset=utf-8", ContentClass.TEXT),
        ("text/plain", ContentClass.TEXT),
        ("application/xml", ContentClass.TEXT),
        (None, ContentClass.MISSING),
        ("", ContentClass.MISSING),
        ("   ", ContentClass.MISSING),
        ("; charset=utf-8", ContentClass.MISSING),
    ],
)
def test_the_content_type_table(raw: object, expected: ContentClass) -> None:
    assert classify_content_type(raw) is expected


def test_the_default_branch_is_unknown_and_swallows_the_raw_value() -> None:
    """The load-bearing line of the whole field set.

    `content_class` is safe because there is no path out of this function that
    returns anything but a member of a five-value enum. A header carrying a
    signed URL, a session token, or an Apple ID is four characters by the time
    it reaches a record.
    """
    hostile = "x-apple-thing/hunter2; token=abc123; url=https://cvws.invalid/sig?k=SECRET"

    result = classify_content_type(hostile)

    assert result is ContentClass.UNKNOWN
    assert str(result) == "unknown"
    assert "hunter2" not in str(result)
    assert "abc123" not in str(result)
    assert "SECRET" not in str(result)


@pytest.mark.parametrize(
    "raw",
    [
        b"application/json",
        ["application/json", "text/html"],
        42,
        object(),
    ],
)
def test_a_non_string_header_is_classified_rather_than_coerced(raw: object) -> None:
    # `str()` on whatever a headers mapping handed back is exactly the
    # operation that would carry the value forward, so it is not performed.
    assert classify_content_type(raw) is ContentClass.UNKNOWN


def test_every_classification_is_a_member_of_the_enum() -> None:
    samples = ["application/json", "image/jpeg", "text/html", "", None, "nonsense/x", 7]
    assert all(classify_content_type(sample) in tuple(ContentClass) for sample in samples)


# ----------------------------------------------------------------------
# failure_stage
# ----------------------------------------------------------------------


def test_the_failure_stage_set_is_exactly_the_six_photoflow_has() -> None:
    assert {str(stage) for stage in FailureStage} == {
        "partial_open",
        "provider_request",
        "provider_stream",
        "local_write",
        "content_verify",
        "catalog_record",
    }
