"""The credential redeem routes re-check the token's subject against the directory.

A broker identity token, and above all a credmon top token, outlives the
request it was minted in, so ``POST /v1/credentials/{x509,krb5,servicex}/redeem``
checks again, at redeem, that its subject is still enabled in the directory
and still a platform member (``Settings.access_groups``) before releasing
anything. The token is minted for the x509 target ``ami``; the krb5 and
servicex routes refuse its audience with 403 once the subject passes, which
is enough to show the check runs first on all three.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from x509_redeem_support import _BACKENDS_YAML

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient

_ROUTES = [
    pytest.param("/v1/credentials/x509/redeem", id="x509"),
    pytest.param("/v1/credentials/krb5/redeem", id="krb5"),
    pytest.param("/v1/credentials/servicex/redeem", id="servicex"),
]

_GROUP = "/example/af"
_SUBJECT = "sub-abc"


@pytest.fixture
def gated_redeem_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An x509 service ``ami`` and a platform gated on ``_GROUP``."""
    services_file = tmp_path / "services.yaml"
    services_file.write_text(_BACKENDS_YAML)
    monkeypatch.setenv("SERVICES_FILE", str(services_file))
    monkeypatch.setenv("ACCESS_GROUPS", _GROUP)


def _headers(client: TestClient) -> dict[str, str]:
    token, _ = client.app.state.broker.broker_token_issuer.mint(_SUBJECT, "ami")
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize("route", _ROUTES)
def test_member_passes_the_check(
    route, gated_redeem_env, app_directory, app_client_factory
) -> None:
    app_directory.groups_by_subject[_SUBJECT] = [_GROUP]
    with app_client_factory() as (client, _):
        resp = client.post(route, json={}, headers=_headers(client))

    # x509 finds nothing stored (404); krb5/servicex refuse the x509 audience.
    assert resp.status_code in {403, 404}
    assert "not_a_platform_member" not in resp.text
    assert app_directory.resolve_calls == [_SUBJECT]


@pytest.mark.parametrize("route", _ROUTES)
def test_subject_no_longer_a_member_is_403(
    route, gated_redeem_env, app_directory, app_client_factory
) -> None:
    app_directory.groups_by_subject[_SUBJECT] = ["/example/other"]
    with app_client_factory() as (client, _):
        resp = client.post(route, json={}, headers=_headers(client))

    assert resp.status_code == 403
    assert resp.json()["detail"]["error"] == "not_a_platform_member"


@pytest.mark.parametrize("route", _ROUTES)
def test_subject_disabled_in_the_directory_is_401(
    route, gated_redeem_env, app_directory, app_client_factory
) -> None:
    app_directory.disabled_subjects.add(_SUBJECT)
    with app_client_factory() as (client, _):
        resp = client.post(route, json={}, headers=_headers(client))

    assert resp.status_code == 401
    assert resp.json()["detail"] == "Invalid or expired token"


@pytest.mark.parametrize("route", _ROUTES)
def test_unreachable_directory_is_503(
    route, gated_redeem_env, app_directory, app_client_factory
) -> None:
    app_directory.unavailable_subjects.add(_SUBJECT)
    with app_client_factory() as (client, _):
        resp = client.post(route, json={}, headers=_headers(client))

    assert resp.status_code == 503
    assert "directory is temporarily unavailable" in resp.json()["detail"]


@pytest.mark.parametrize("route", _ROUTES)
def test_invalid_token_never_reaches_the_directory(
    route, gated_redeem_env, app_directory, app_client_factory
) -> None:
    with app_client_factory() as (client, _):
        resp = client.post(route, json={}, headers={"Authorization": "Bearer nonsense"})

    assert resp.status_code == 401
    assert app_directory.resolve_calls == []
