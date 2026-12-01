"""Reason codes: closed, total, and sanitized by construction."""

from __future__ import annotations

from photoflow.icloud.reasons import Reason, message_for, reason_for_exception, refine_reason


def test_every_reason_has_a_fixed_message() -> None:
    # Total: a reason added without a message fails here rather than
    # producing a KeyError in the middle of a failing run.
    for reason in Reason:
        assert message_for(reason)


def test_upstream_exception_types_map_onto_photoflow_reasons() -> None:
    cases = {
        "PyiCloudFailedLoginException": Reason.AUTH_FAILED,
        "PyiCloudServiceUnavailableException": Reason.PROVIDER_THROTTLED,
        "PyiCloudServiceNotActivatedException": Reason.PROVIDER_NOT_ACTIVATED,
        "PyiCloud2SARequiredException": Reason.AUTH_MFA_REQUIRED,
        "PyiCloudConnectionErrorException": Reason.PROVIDER_CONNECTION_ERROR,
        "PyiCloudAPIResponseException": Reason.PROVIDER_RESPONSE_INVALID,
    }
    for name, expected in cases.items():
        exc = type(name, (Exception,), {})("some provider text")
        assert reason_for_exception(exc) is expected


def test_a_subclass_lands_on_its_base_reason() -> None:
    base = type("PyiCloudAPIResponseException", (Exception,), {})
    subclass = type("PyiCloudSomethingNewException", (base,), {})
    assert reason_for_exception(subclass("x")) is Reason.PROVIDER_RESPONSE_INVALID


def test_a_record_shape_failure_reads_as_a_bad_response() -> None:
    # Apple moving a field, or upstream's unguarded accesses
    # (services/photos.py:553, :869-874) surfacing as a bare lookup error.
    assert reason_for_exception(KeyError("addedDate")) is Reason.PROVIDER_RESPONSE_INVALID
    assert reason_for_exception(TypeError("NoneType")) is Reason.PROVIDER_RESPONSE_INVALID


def test_an_unknown_exception_is_not_silently_a_success() -> None:
    assert reason_for_exception(RuntimeError("who knows")) is Reason.PROVIDER_UNEXPECTED_ERROR


def test_refine_reason_reclassifies_a_410_as_an_expired_link() -> None:
    assert (
        refine_reason(Reason.PROVIDER_RESPONSE_INVALID, 410) is Reason.PROVIDER_LINK_EXPIRED
    )


def test_refine_reason_leaves_other_statuses_and_reasons_alone() -> None:
    assert refine_reason(Reason.PROVIDER_RESPONSE_INVALID, 502) is Reason.PROVIDER_RESPONSE_INVALID
    assert refine_reason(Reason.PROVIDER_RESPONSE_INVALID, None) is Reason.PROVIDER_RESPONSE_INVALID
    assert refine_reason(Reason.PROVIDER_CONNECTION_ERROR, 410) is Reason.PROVIDER_CONNECTION_ERROR


def test_reason_messages_never_carry_provider_text() -> None:
    # The mapping is type to code, and the text comes from a fixed table, so
    # there is no path by which a password, token, or signed URL reaches a
    # log line through a reason code.
    secret = "password=hunter2 token=abc123 https://icloud.invalid/signed?sig=xyz"
    exc = type("PyiCloudFailedLoginException", (Exception,), {})(secret)
    message = message_for(reason_for_exception(exc))
    for fragment in ("hunter2", "abc123", "sig=xyz"):
        assert fragment not in message
