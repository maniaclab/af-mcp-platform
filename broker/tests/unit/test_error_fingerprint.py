"""Tests for ``usage/fingerprint.py`` -- the normalised form failures group by in the outcome breakdown.

``error_fingerprint`` replaces the parts of an error text that vary from one
call to the next (numbers, ids, addresses, quoted names) with placeholders, so
failures that differ only in those parts group together.
"""

from __future__ import annotations

import pytest

from af_mcp_broker.usage.fingerprint import error_fingerprint


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("Event 999999999 not found", "Event <num> not found", id="number"),
        pytest.param(
            "Data identifier 'mc20_13TeV:mc20_13TeV.700320.Sh_2211_Zee.deriv."
            "DAOD_PHYS.e8351_s3681_r13144_p6026' not found",
            "Data identifier <str> not found",
            id="rucio-quoted-did",
        ),
        pytest.param(
            'Rucio said: "Details: rule 6f1c2d3e not found"',
            "Rucio said: <str>",
            id="double-quoted",
        ),
        pytest.param(
            "no such dataset `user.ada:data.root`",
            "no such dataset <str>",
            id="backtick-quoted",
        ),
        pytest.param(
            "SECMAN:2007:Failed to end classad message. failed to reach "
            "<192.170.240.120:9618?CCBID=192.170.240.120:9618%3faddrs%3d"
            "192.170.240.120-9618#4211&PrivNet=c040.af.example.org&addrs="
            "192.170.240.120-9618&alias=c040.af.example.org>",
            "SECMAN:<num>:Failed to end classad message. failed to reach <addr>",
            id="condor-sinful-string",
        ),
        pytest.param(
            "connection refused by 10.0.3.7:8443",
            "connection refused by <addr>",
            id="ip-and-port",
        ),
        pytest.param(
            "cannot connect to rucio.cern.ch:443 after 3 attempts",
            "cannot connect to <addr> after <num> attempts",
            id="host-and-port",
        ),
        pytest.param(
            "timeout contacting 192.170.240.12",
            "timeout contacting <addr>",
            id="bare-ip",
        ),
        pytest.param(
            "transform 3F2504E0-4F89-11D3-9A0C-0305E82C3301 failed",
            "transform <uuid> failed",
            id="uuid",
        ),
        pytest.param(
            "task 7f3a9c0b12e4 has no outputs", "task <hex> has no outputs", id="hex"
        ),
        pytest.param("lock 0xDEADBEEF held", "lock <hex> held", id="0x-hex"),
        pytest.param(
            "timed out after 30.5s", "timed out after <num>s", id="decimal-with-unit"
        ),
        # An HTTP status code says which kind of failure it is (a refused
        # request or a broken server), so it stays in the fingerprint.
        pytest.param(
            "Indico returned HTTP 400 for export resource <str>",
            "Indico returned HTTP 400 for export resource <str>",
            id="http-status-kept",
        ),
        pytest.param(
            "backend answered status: 503 after 2 retries",
            "backend answered status: 503 after <num> retries",
            id="status-code-kept",
        ),
        pytest.param(
            "upstream_status=502 from rucio",
            "upstream_status=502 from rucio",
            id="upstream-status-field-kept",
        ),
        pytest.param(
            "can't find the job, it doesn't exist",
            "can't find the job, it doesn't exist",
            id="apostrophes-are-not-quotes",
        ),
        pytest.param(
            "Validation failed: bad value", "Validation failed: bad value", id="no-op"
        ),
    ],
)
def test_error_fingerprint(text: str, expected: str) -> None:
    assert error_fingerprint(text) == expected


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Event 999999999 not found", "Event 12 not found"),
        (
            "Data identifier 'user.ada:a.root' not found",
            "Data identifier 'mc23_13p6TeV:b.root' not found",
        ),
        (
            "failed to reach <192.170.240.120:9618?CCBID=1.2.3.4:9618#1>",
            "failed to reach <192.170.240.77:9618?CCBID=1.2.3.4:9618#88>",
        ),
    ],
)
def test_texts_differing_only_in_variable_parts_share_a_fingerprint(
    first: str, second: str
) -> None:
    assert error_fingerprint(first) == error_fingerprint(second)


def test_texts_differing_in_wording_keep_distinct_fingerprints() -> None:
    assert error_fingerprint("Event 1 not found") != error_fingerprint(
        "Event 1 access denied"
    )


def test_texts_differing_in_http_status_keep_distinct_fingerprints() -> None:
    assert error_fingerprint("Indico returned HTTP 400") != error_fingerprint(
        "Indico returned HTTP 500"
    )
