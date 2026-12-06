"""``CredentialStoreClient`` backed by golang-htcondor's htcondor-api REST server.

Contract (webapi/httpserver/handlers_credd.go): ``POST {api_url}/api/v1/
creds/service/{service}`` with JSON ``{"cred_type", "credential",
"service", "user", "refresh"}`` stores, and ``DELETE`` on the same path
with ``?user=`` removes. htcondor-api forwards both to credd's STORE_CRED
(a delete is its GENERIC_DELETE mode); acting for a ``user`` other than
the caller requires the caller's identity to be listed in credd's
``CRED_SUPER_USERS``.
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING

import httpx2
import structlog

from af_mcp_broker.credmon.storer import CredentialStoreClient, CredentialStoreError

if TYPE_CHECKING:
    from pathlib import Path

# Upper bound on how much of an htcondor-api error body is relayed into
# CredentialStoreError -- enough for credd's reason, never a full dump.
_MAX_ERROR_DETAIL_CHARS = 300


class HTCondorApiCredentialStore(CredentialStoreClient):
    """Stores and removes OAuth service credentials in credd through htcondor-api, authenticated with the bearer token in *token_file*.

    The file is read on every call rather than once at startup, so a
    rotated token (a re-sealed Secret, which the kubelet rewrites in the
    mounted volume) takes effect without restarting the broker.
    """

    def __init__(
        self,
        *,
        api_url: str,
        token_file: Path,
        http_client: httpx2.AsyncClient,
    ) -> None:
        self._base_url = api_url.rstrip("/")
        self._token_file = token_file
        self._http_client = http_client
        self._log = structlog.get_logger(__name__).bind(
            component="HTCondorApiCredentialStore"
        )

    async def store_service_credential(
        self, *, user: str, service: str, credential: dict[str, str]
    ) -> None:
        # Base64 explicitly: the handler base64-decodes when it can and
        # falls back to the raw string otherwise, so sending raw JSON would
        # depend on it never happening to parse as base64.
        encoded = base64.b64encode(json.dumps(credential).encode()).decode()
        token = self._read_token()
        try:
            resp = await self._http_client.post(
                f"{self._base_url}/api/v1/creds/service/{service}",
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "cred_type": "oauth",
                    "credential": encoded,
                    "service": service,
                    "user": user,
                    # refresh=true -> credd writes <service>.top, the file
                    # the credmon scans; false would write .use directly.
                    "refresh": True,
                },
                timeout=30.0,
            )
        except httpx2.HTTPError as exc:
            self._log.warning(
                "htcondor_api.store.unreachable",
                service=service,
                credd_user=user,
                error=str(exc),
            )
            raise CredentialStoreError("htcondor-api could not be reached.") from exc

        if resp.status_code not in (httpx2.codes.OK, httpx2.codes.CREATED):
            # htcondor-api's error body carries credd's reason (e.g. the
            # caller is not a CRED_SUPER_USER); it never echoes the stored
            # credential, so a truncated copy is safe and actionable.
            detail = resp.text[:_MAX_ERROR_DETAIL_CHARS]
            self._log.warning(
                "htcondor_api.store.failed",
                service=service,
                credd_user=user,
                upstream_status=resp.status_code,
            )
            raise CredentialStoreError(
                f"htcondor-api store failed (status {resp.status_code}): {detail}"
            )

    async def remove_service_credential(self, *, user: str, service: str) -> None:
        # credd deletes <service>.top and <service>.use. A delete naming no
        # service removes the user's whole credential directory, so an empty
        # service is refused here rather than left to htcondor-api's routing.
        if not service.strip():
            raise CredentialStoreError(
                "Refusing to remove a credential with an empty service name."
            )
        token = self._read_token()
        try:
            resp = await self._http_client.delete(
                f"{self._base_url}/api/v1/creds/service/{service}",
                params={"user": user},
                headers={"Authorization": f"Bearer {token}"},
                timeout=30.0,
            )
        except httpx2.HTTPError as exc:
            self._log.warning(
                "htcondor_api.remove.unreachable",
                service=service,
                credd_user=user,
                error=str(exc),
            )
            raise CredentialStoreError("htcondor-api could not be reached.") from exc

        # 404: credd holds no such credential, which is the outcome wanted.
        if resp.status_code not in (httpx2.codes.OK, httpx2.codes.NOT_FOUND):
            detail = resp.text[:_MAX_ERROR_DETAIL_CHARS]
            self._log.warning(
                "htcondor_api.remove.failed",
                service=service,
                credd_user=user,
                upstream_status=resp.status_code,
            )
            raise CredentialStoreError(
                f"htcondor-api remove failed (status {resp.status_code}): {detail}"
            )

    def _read_token(self) -> str:
        try:
            return self._token_file.read_text().strip()
        except OSError as exc:
            raise CredentialStoreError(
                f"htcondor-api token file {self._token_file} could not be read."
            ) from exc
