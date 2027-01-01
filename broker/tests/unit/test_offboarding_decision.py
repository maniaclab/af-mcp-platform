"""The offboarding sweep's decision rules (issue #751): who the directory says has left, and when their window has run out.

A subject counts as gone when the directory reports it deleted or disabled,
or when it is no longer a platform member (``ACCESS_GROUPS``). Its stored
credentials are due for removal only once it has been gone continuously for
the grace window; a return inside the window clears the record, and a
directory that cannot answer never counts as gone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from af_mcp_broker.config import Settings
from af_mcp_broker.offboarding.decision import Observation, decide, observe
from af_mcp_broker.principal_directory import (
    PrincipalAttributes,
    PrincipalDirectory,
    PrincipalDisabledError,
    PrincipalNotFoundError,
)

if TYPE_CHECKING:
    from collections.abc import Callable

DAY = 24 * 60 * 60.0
GRACE = 14 * DAY
NOW = 1_800_000_000.0

PRESENT = Observation("present", "member")
GONE = Observation("gone", "disabled")
UNKNOWN = Observation("unknown", "directory_error")


# --- decide ----------------------------------------------------------------------


def test_a_newly_gone_subject_starts_its_window_and_is_not_due() -> None:
    decision = decide({}, {"sub-a": GONE}, now=NOW, grace_seconds=GRACE)

    assert decision.gone_since == {"sub-a": NOW}
    assert decision.due == []


def test_a_subject_gone_for_less_than_the_window_is_kept() -> None:
    since = NOW - GRACE + 1
    decision = decide({"sub-a": since}, {"sub-a": GONE}, now=NOW, grace_seconds=GRACE)

    assert decision.gone_since == {"sub-a": since}
    assert decision.due == []


def test_a_subject_gone_for_the_whole_window_is_due() -> None:
    since = NOW - GRACE
    decision = decide({"sub-a": since}, {"sub-a": GONE}, now=NOW, grace_seconds=GRACE)

    assert decision.due == ["sub-a"]
    # The record stays until the removal succeeds; the caller drops it then.
    assert decision.gone_since == {"sub-a": since}


def test_a_subject_who_returns_inside_the_window_has_its_record_cleared() -> None:
    decision = decide(
        {"sub-a": NOW - GRACE + DAY}, {"sub-a": PRESENT}, now=NOW, grace_seconds=GRACE
    )

    assert decision.gone_since == {}
    assert decision.due == []


def test_a_return_restarts_the_window_when_the_subject_leaves_again() -> None:
    first = decide(
        {"sub-a": NOW - 10 * DAY}, {"sub-a": PRESENT}, now=NOW, grace_seconds=GRACE
    )
    again = decide(
        first.gone_since, {"sub-a": GONE}, now=NOW + DAY, grace_seconds=GRACE
    )

    assert again.gone_since == {"sub-a": NOW + DAY}
    assert again.due == []


def test_an_unanswered_directory_never_makes_a_subject_due() -> None:
    """A directory outage keeps every subject: the window neither starts nor completes on it."""
    long_gone = NOW - 100 * DAY
    decision = decide(
        {"sub-a": long_gone},
        {"sub-a": UNKNOWN, "sub-b": UNKNOWN},
        now=NOW,
        grace_seconds=GRACE,
    )

    assert decision.due == []
    # The record is left as it was: an outage is no evidence of a return.
    assert decision.gone_since == {"sub-a": long_gone}


def test_a_subject_with_nothing_stored_any_more_drops_out_of_the_record() -> None:
    decision = decide({"sub-a": NOW - DAY}, {}, now=NOW, grace_seconds=GRACE)

    assert decision.gone_since == {}
    assert decision.due == []


def test_a_zero_window_makes_a_gone_subject_due_on_first_sight() -> None:
    decision = decide({}, {"sub-a": GONE}, now=NOW, grace_seconds=0)

    assert decision.due == ["sub-a"]


# --- observe ---------------------------------------------------------------------


class _Directory(PrincipalDirectory):
    def __init__(self, answer: Callable[[str], PrincipalAttributes]) -> None:
        self._answer = answer

    async def resolve(self, principal_id: str) -> PrincipalAttributes:
        return self._answer(principal_id)


def _member_of(*groups: str) -> Callable[[str], PrincipalAttributes]:
    def _answer(_principal_id: str) -> PrincipalAttributes:
        return PrincipalAttributes(
            uid=None, gid=None, unixname=None, groups=list(groups), email=""
        )

    return _answer


def _raises(exc: Exception) -> Callable[[str], PrincipalAttributes]:
    def _answer(_principal_id: str) -> PrincipalAttributes:
        raise exc

    return _answer


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("ACCESS_GROUPS", "af-users")
    return Settings(_env_file=None)


async def test_a_member_is_present(settings: Settings) -> None:
    observation = await observe(_Directory(_member_of("af-users")), "sub-a", settings)

    assert observation == Observation("present", "member")


async def test_a_subject_outside_the_access_groups_is_gone(settings: Settings) -> None:
    observation = await observe(_Directory(_member_of("other")), "sub-a", settings)

    assert observation == Observation("gone", "not_in_access_groups")


async def test_without_access_groups_every_enabled_subject_is_present() -> None:
    observation = await observe(
        _Directory(_member_of()), "sub-a", Settings(_env_file=None)
    )

    assert observation == Observation("present", "member")


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (PrincipalNotFoundError("sub-a"), "not_found"),
        (PrincipalDisabledError("sub-a"), "disabled"),
    ],
    ids=["deleted", "disabled"],
)
async def test_a_deleted_or_disabled_subject_is_gone(
    settings: Settings, exc: Exception, reason: str
) -> None:
    observation = await observe(_Directory(_raises(exc)), "sub-a", settings)

    assert observation == Observation("gone", reason)


@pytest.mark.parametrize(
    "exc",
    [ConnectionError("keycloak down"), RuntimeError("HTTP 503"), ValueError("bad uid")],
    ids=["unreachable", "server-error", "malformed"],
)
async def test_any_other_directory_failure_is_unknown(
    settings: Settings, exc: Exception
) -> None:
    """Never remove on uncertainty: an outage or a bad answer is not a departure."""
    observation = await observe(_Directory(_raises(exc)), "sub-a", settings)

    assert observation == Observation("unknown", "directory_error")
