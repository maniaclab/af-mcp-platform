from __future__ import annotations

import pytest
from pydantic import ValidationError

from af_mcp_broker.mcp.diagnostics import WhoamiResult


def test_whoami_result_carries_posix_identity() -> None:
    result = WhoamiResult(
        subject="user-123",
        display_name="Ada Lovelace",
        groups=["atlas"],
        permissions=["read_data"],
        unixname="alovelace",
        uid=50123,
        gid=5000,
    )

    assert result.unixname == "alovelace"
    assert result.uid == 50123
    assert result.gid == 5000


def test_whoami_result_posix_identity_may_be_absent() -> None:
    result = WhoamiResult(
        subject="user-123",
        display_name="user-123",
        groups=[],
        permissions=[],
        unixname=None,
        uid=None,
        gid=None,
    )

    assert result.unixname is None
    assert result.uid is None
    assert result.gid is None


def test_whoami_result_requires_the_posix_fields() -> None:
    # Required-but-nullable, like /v1/identities: the tool always states
    # whether the caller has a POSIX identity rather than omitting the key.
    with pytest.raises(ValidationError):
        WhoamiResult(
            subject="user-123",
            display_name="user-123",
            groups=[],
            permissions=[],
        )
