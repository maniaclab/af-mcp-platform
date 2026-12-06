"""Tests for the htcondor-api credential store client (docs/credmon.md).

``HTCondorApiCredentialStore`` speaks golang-htcondor's REST contract
(webapi/httpserver/handlers_credd.go): ``POST {url}/api/v1/creds/service/
{service}`` with JSON ``{"cred_type", "credential", "service", "user",
"refresh"}``. ``credential`` is sent base64-encoded because the handler
base64-decodes it when it can and falls back to the raw string otherwise
-- explicit base64 removes that ambiguity. ``refresh: true`` makes credd
write a ``.top`` file (the credmon's input) rather than a ``.use``.
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING

import anyio
import httpx2
import pytest

from af_mcp_broker.credmon.htcondor_api import HTCondorApiCredentialStore
from af_mcp_broker.credmon.storer import CredentialStoreError

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

_API_URL = "https://htcondor-api.af.example.org"


@pytest.fixture
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token"
    path.write_text("storer-idtoken\n")
    return path


@pytest.fixture
def make_store(
    token_file: Path,
) -> Callable[..., tuple[HTCondorApiCredentialStore, list[httpx2.Request]]]:
    def _make(
        responder: httpx2.Response | Exception | None = None,
        api_url: str = _API_URL,
    ) -> tuple[HTCondorApiCredentialStore, list[httpx2.Request]]:
        requests: list[httpx2.Request] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            if isinstance(responder, Exception):
                raise responder
            if responder is None:
                return httpx2.Response(201, json={"exists": True})
            return responder

        store = HTCondorApiCredentialStore(
            api_url=api_url,
            token_file=token_file,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
        )
        return store, requests

    return _make


async def test_store_posts_oauth_top_credential_for_user(make_store) -> None:
    store, requests = make_store()

    await store.store_service_credential(
        user="alice", service="af_krb5", credential={"access_token": "top-token"}
    )

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == f"{_API_URL}/api/v1/creds/service/af_krb5"
    assert request.headers["Authorization"] == "Bearer storer-idtoken"
    body = json.loads(request.content)
    assert body["cred_type"] == "oauth"
    assert body["service"] == "af_krb5"
    assert body["user"] == "alice"
    assert body["refresh"] is True
    assert json.loads(base64.b64decode(body["credential"])) == {
        "access_token": "top-token"
    }


async def test_trailing_slash_in_api_url_is_normalized(make_store) -> None:
    store, requests = make_store(api_url=f"{_API_URL}/")

    await store.store_service_credential(
        user="alice", service="af_x509", credential={"access_token": "t"}
    )

    assert str(requests[0].url) == f"{_API_URL}/api/v1/creds/service/af_x509"


async def test_error_status_raises_with_status_and_detail(make_store) -> None:
    store, _ = make_store(
        httpx2.Response(
            500, json={"error": "Failed to store service credential: denied"}
        )
    )

    with pytest.raises(CredentialStoreError) as exc_info:
        await store.store_service_credential(
            user="alice", service="af_krb5", credential={"access_token": "top-token"}
        )

    message = str(exc_info.value)
    assert "500" in message
    assert "denied" in message
    assert "top-token" not in message


async def test_transport_error_raises_credential_store_error(make_store) -> None:
    store, _ = make_store(httpx2.ConnectError("connection refused"))

    with pytest.raises(CredentialStoreError, match="could not be reached"):
        await store.store_service_credential(
            user="alice", service="af_krb5", credential={"access_token": "t"}
        )


async def test_token_file_is_reread_for_every_store(
    make_store, token_file: Path
) -> None:
    """A rotated token (re-sealed Secret, which kubelet rewrites in place)
    takes effect without restarting the broker."""
    store, requests = make_store()

    await store.store_service_credential(
        user="alice@af.example.org", service="af_krb5", credential={"access_token": "t"}
    )
    await anyio.Path(token_file).write_text("rotated-idtoken\n")
    await store.store_service_credential(
        user="alice@af.example.org", service="af_krb5", credential={"access_token": "t"}
    )

    assert requests[0].headers["Authorization"] == "Bearer storer-idtoken"
    assert requests[1].headers["Authorization"] == "Bearer rotated-idtoken"


async def test_unreadable_token_file_raises_credential_store_error(
    make_store, token_file: Path
) -> None:
    store, requests = make_store()
    await anyio.Path(token_file).unlink()

    with pytest.raises(CredentialStoreError, match="token file"):
        await store.store_service_credential(
            user="alice@af.example.org",
            service="af_krb5",
            credential={"access_token": "t"},
        )
    assert requests == []


# ---------------------------------------------------------------------------
# Removal: DELETE {url}/api/v1/creds/service/{service}?user=<user>
# ---------------------------------------------------------------------------


async def test_remove_deletes_the_service_credential_of_the_user(make_store) -> None:
    store, requests = make_store(httpx2.Response(200, json={"deleted": True}))

    await store.remove_service_credential(
        user="alice@af.example.org", service="af_krb5"
    )

    assert len(requests) == 1
    request = requests[0]
    assert request.method == "DELETE"
    assert request.url.path == "/api/v1/creds/service/af_krb5"
    assert dict(request.url.params) == {"user": "alice@af.example.org"}
    assert request.headers["Authorization"] == "Bearer storer-idtoken"


@pytest.mark.parametrize("service", ["", "   "])
async def test_remove_refuses_an_empty_service_before_any_request(
    make_store, service: str
) -> None:
    """credd's delete with no service removes the user's whole credential
    directory, so the client never sends one."""
    store, requests = make_store()

    with pytest.raises(CredentialStoreError, match="service"):
        await store.remove_service_credential(
            user="alice@af.example.org", service=service
        )
    assert requests == []


async def test_remove_of_a_credential_already_gone_succeeds(make_store) -> None:
    store, _ = make_store(httpx2.Response(404, json={"error": "Credential not found"}))

    await store.remove_service_credential(
        user="alice@af.example.org", service="af_krb5"
    )


async def test_remove_error_status_raises_with_status_and_detail(make_store) -> None:
    store, _ = make_store(
        httpx2.Response(
            500, json={"error": "Failed to delete service credential: denied"}
        )
    )

    with pytest.raises(CredentialStoreError) as exc_info:
        await store.remove_service_credential(
            user="alice@af.example.org", service="af_krb5"
        )

    assert "500" in str(exc_info.value)
    assert "denied" in str(exc_info.value)


async def test_remove_transport_error_raises_credential_store_error(
    make_store,
) -> None:
    store, _ = make_store(httpx2.ConnectError("connection refused"))

    with pytest.raises(CredentialStoreError, match="could not be reached"):
        await store.remove_service_credential(
            user="alice@af.example.org", service="af_krb5"
        )


async def test_remove_with_unreadable_token_file_raises(
    make_store, token_file: Path
) -> None:
    store, requests = make_store()
    await anyio.Path(token_file).unlink()

    with pytest.raises(CredentialStoreError, match="token file"):
        await store.remove_service_credential(
            user="alice@af.example.org", service="af_krb5"
        )
    assert requests == []
