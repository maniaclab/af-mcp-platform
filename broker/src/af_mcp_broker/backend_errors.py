from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass

import anyio
import httpx2
from fastmcp.exceptions import ToolError

from af_mcp_broker.errors import BrokerError

# Transient-vs-genuine classification of a failed backend tool call (issue
# #216 A.3). This is OBSERVABILITY ONLY: it names an error for the audit log's
# error_class field and changes no control flow -- nothing retries, nothing is
# swallowed, the call still fails exactly as it did. The point is to get real
# numbers on how often backends fail transiently across all users before
# deciding whether the broker should ever retry on their behalf.

# The error_class values a failed call is tagged with. A success/denied/
# unmapped call is never an executed-and-failed backend call, so it carries
# none of these (error_class stays None -- see AuditRecord.error_class).
#
# ERROR_CLASS_TRANSIENT and ERROR_CLASS_BACKEND are classify_backend_error()'s
# two outcomes for a call that raised: the RPC itself never completed
# cleanly, whether because the dial/socket failed (TRANSIENT) or some other
# exception reached the middleware (BACKEND) -- see that function's
# docstring. ERROR_CLASS_TOOL_REPORTED is a third, disjoint case
# classify_backend_error never produces: the RPC completed entirely
# normally, and the tool itself decided to report failure via the MCP
# isError result convention rather than raising (authorization_mw.py's
# on_call_tool sets this directly, no classification needed -- there is
# nothing to walk an exception chain over). A builtin (in-process) tool's
# plain ToolError is the same case: the tool refused the call itself, so
# on_call_tool tags it ERROR_CLASS_TOOL_REPORTED too, without classifying
# it. Keeping it distinct from
# ERROR_CLASS_BACKEND matters because the two are diagnostically different
# questions: "did our own plumbing (credential minting, the connection
# itself, an unexpected bug) break" vs "did a fully-reachable downstream
# tool deliberately refuse this specific call".
ERROR_CLASS_TRANSIENT = "transient_connection"
ERROR_CLASS_BACKEND = "backend_error"
ERROR_CLASS_TOOL_REPORTED = "tool_reported"

# Known-transient exception types a broker->backend HTTP tool call raises when
# the connection itself fails, as opposed to the backend running and returning
# an application error. Deliberately scoped to the three categories issue #216
# names -- connection reset, socket EOF / "closed connection", connect timeout
# -- and no wider: an HTTP 5xx (httpx2.HTTPStatusError) or a read timeout on an
# already-established connection is a backend problem, not a transient dial
# failure, and stays ERROR_CLASS_BACKEND.
#
# fastmcp v4 / mcp SDK v2 are httpx2-only (httpx2.ConnectError is NOT a
# subclass of httpx (1.x)'s ConnectError -- they're unrelated classes), so
# these must be the httpx2 types or none of them ever match again. fastmcp's
# ``ProxyTool.run()`` wraps a proxy transport failure as ``raise
# _proxy_upstream_error(error) from error`` -- a plain chained exception that
# preserves the original httpx2/anyio exception on ``__cause__`` -- so the
# chain walk below still finds it.
#
#   - httpx2.ConnectError / ConnectTimeout: the dial failed (refused/reset) or
#     timed out before a connection was established.
#   - httpx2.ReadError / WriteError: the socket failed mid-exchange ("No more
#     data to read from socket").
#   - httpx2.RemoteProtocolError: the server closed the connection without a
#     complete response (EOF / "Closed Connection").
#   - anyio.EndOfStream / ClosedResourceError / BrokenResourceError: the same
#     failures surfaced at the anyio stream layer fastmcp's client rides on.
#   - builtin ConnectionError: covers ConnectionReset/Aborted/RefusedError
#     when a raw socket op raises rather than httpx2.
_TRANSIENT_CONNECTION_EXC_TYPES: tuple[type[BaseException], ...] = (
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.ReadError,
    httpx2.WriteError,
    httpx2.RemoteProtocolError,
    anyio.EndOfStream,
    anyio.ClosedResourceError,
    anyio.BrokenResourceError,
    ConnectionError,
)


@dataclass
class BackendCallObservation:
    """What the backend client saw of the backend while one tool call ran.

    Filled in by ``BackendClient`` (backend_client.py) from the exchange the
    call already makes, so reading it costs no extra request. The call's
    audit record copies it.
    """

    # The HTTP status of the backend's answer to a failed JSON-RPC POST (>= 400),
    # or None when the backend answered every request with a success status:
    # a tool that fails by returning ``isError`` is not an HTTP failure.
    upstream_status: int | None = None
    # ``serverInfo.version`` of the connection's initialize result, or None
    # when the backend reports none (an empty string counts as none).
    backend_version: str | None = None


# The observation of the tool call running in this context. The mutable object
# is shared with the tasks the client spawns for its transport, which copy the
# context but not the binding.
_backend_call: ContextVar[BackendCallObservation | None] = ContextVar(
    "backend_call", default=None
)


def observe_backend_call() -> BackendCallObservation:
    """Start observing the tool call running in this context and return its (empty) observation.

    A later call in the same context replaces it, so one is never filled by
    two calls.
    """
    observation = BackendCallObservation()
    _backend_call.set(observation)
    return observation


def current_backend_call() -> BackendCallObservation | None:
    """Return the observation of the tool call running in this context, or None outside one (a listing, for example)."""
    return _backend_call.get()


def classify_backend_error(exc: BaseException) -> str:
    """Classify a failed backend tool call as transient-connection or backend error.

    Returns ``ERROR_CLASS_TRANSIENT`` when *exc* -- or any exception in its
    cause/context chain -- is one of the known-transient connection types,
    else ``ERROR_CLASS_BACKEND``. The chain walk matters because fastmcp's
    core ``call_tool`` re-raises a backend exception as ``ToolError(...) from
    e`` (mask_error_details defaults to False), so the original httpx2/anyio
    connection error survives only on ``__cause__`` (or ``__context__`` for a
    bare re-raise), never as the top-level type the middleware catches.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, _TRANSIENT_CONNECTION_EXC_TYPES):
            return ERROR_CLASS_TRANSIENT
        current = current.__cause__ or current.__context__
    return ERROR_CLASS_BACKEND


class BackendInvalidResponseError(BrokerError):
    """A backend answered a JSON-RPC request with HTTP 200 and a body the mcp SDK transport cannot parse (issue #280).

    Carries only the service name, status code and content type, never the
    backend's body: the message reaches logs and, for a tools/call, the
    caller. Classified as ``"unavailable"`` like any other unusable backend.
    """


class ListDeadlineExceededError(BrokerError):
    """A backend's tools/list (credential setup included) did not finish within ``Settings.mcp_list_timeout_seconds``.

    ``_classify_list_failure`` maps it to ``"timeout"`` regardless of what
    credential state was recorded before the stall: the broker gave up on the
    backend, which says nothing about the caller's linkage.
    """


class NotLinkedForListingError(BrokerError):
    """A caller who has not linked the credential a service redeems cannot list that service's tools.

    Raised before any credential is minted and before any request reaches
    the backend. ``rejected`` is set when the caller did link a credential
    but a backend rejected it (``CredentialProvider.is_rejected``), so the
    listing outcome can say so instead of "never linked". ``expired`` is set
    when the linked credential ran out with nothing to renew it
    (``CredentialProvider.is_expired``).
    ``session_required`` is set when the caller's credential (a PAT) cannot
    check the link at all (``CredentialProvider.requires_interactive_session``).
    ``_classify_list_failure`` maps it to ``"not_linked"`` (or
    ``"unauthorized"`` when ``rejected``, ``"expired"`` when ``expired``,
    ``"session_required"`` when ``session_required``); ``api/catalog_tools.py`` reports the same status
    for the /v1 per-service listing, which a PAT never reaches.
    """

    def __init__(
        self,
        message: str,
        *,
        rejected: bool = False,
        expired: bool = False,
        session_required: bool = False,
    ) -> None:
        super().__init__(message)
        self.rejected = rejected
        self.expired = expired
        self.session_required = session_required


class NotEntitledForListingError(BrokerError):
    """A caller who holds none of the permissions a service can require cannot list that service's tools.

    Raised before any credential is minted and before any request reaches
    the backend: EntitlementMiddleware hides the service's tools from this
    caller anyway, so the listing could only be discarded.
    ``_classify_list_failure`` maps it to ``"not_entitled"``. Unlike
    ``NotLinkedForListingError`` it is not a prompt to link an identity, and
    a direct call is refused by AuthorizationMiddleware's per-tool check.
    """


class ActionRequiredError(ToolError, BrokerError):
    """A tool call blocked on something only the user can do in the portal: link an identity, re-link a rejected credential, or unlock a credential.

    ``str(exc)`` is the plain-text failure every client has always received.
    ``AuthorizationMiddleware`` turns it into a multi-round-trip
    input-required result instead when the client supports one, using
    ``prompt`` (what the user is shown) and ``url`` (the portal deep link,
    already embedded in both texts). Neither text asks for a secret: the
    portal is the only place a passphrase or credential is entered.
    """

    def __init__(self, message: str, *, kind: str, url: str, prompt: str) -> None:
        super().__init__(message)
        self.kind = kind
        self.url = url
        self.prompt = prompt


# ActionRequiredError.kind values, carried into the sealed request_state so a
# retry is bound to the action that was asked for.
ACTION_LINK = "link"
ACTION_RELINK = "relink"
ACTION_UNLOCK = "unlock"
