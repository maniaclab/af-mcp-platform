# Architecture

The design of the gateway: what it guarantees, how a tool call passes through
it, and what follows for the people who run it and build for it. The page is
for operators and for developers of the Model Context Protocol (MCP) servers
behind the gateway. Operators will want the sections on authorization,
replicas and the portal host; MCP server developers, the request path (with
what each `auth_type` delivers to a backend) and catalog status. Facility users
connecting a client start at [Connecting a Client](connecting-a-client.md);
readers without a computing background, at the [Overview](overview.md).

Related pages: [Authentication](auth.md) (sign-in and credential paths),
[Identity Providers](identity-providers.md), [Observability](observability.md)
(metrics, logs, tracing settings), [Internals](internals.md) (the broker's code
structure), the [MCP Design Guide](mcp-design.md) and
[Adding a Service](adding-a-service.md).

## 📖 What the gateway guarantees

For both operators and MCP server developers. The gateway sits between large
language model (LLM) clients and the facility's backend MCP servers. Its
design follows from four guarantees:

- **A client never holds a backend credential.** The broker obtains the
  caller's credential and attaches it to the request it sends to the backend.
  The client's own bearer is never forwarded, and the credentials the backend
  redeems itself (x509 proxies, Kerberos tickets, ServiceX tokens) never pass
  through the aggregator.
- **The broker checks every request itself.** No proxy in front of the broker
  validates tokens. Every caller (the portal, an MCP client, a script)
  presents its own bearer, and the broker validates it on `/v1` and on `/mcp`
  ([Authentication](auth.md#how-a-caller-is-identified)).
- **A token says who the caller is, never what they may do.** Groups and
  POSIX (Portable Operating System Interface) identity come from Keycloak's
  directory through a short-lived cache (refreshed every
  `PRINCIPAL_CACHE_REFRESH_SECONDS`, default 45), so a group change takes
  effect within one refresh and needs no new token
  ([why](auth.md#authorization-is-an-attribute-of-the-principal-not-the-token)).
- **A misconfiguration stops the broker instead of weakening it.** The
  broker refuses to start on a missing or empty policy or services file, a
  missing signing key, an x509 entry that does not match the services, a
  service with no access gate, a `required_permission` that is neither
  built in nor declared in `custom_permissions` or that no group grants, or
  more than one replica without a shared store (unless the operator opts
  in).

Keycloak is the only supported identity provider today.

## 📖 Trust tiers

For operators and MCP server developers. The platform classifies components in
three trust tiers, taken from the parent collaboration's vocabulary (see the
[glossary](#elwood-vocabulary)):

- **user-tier**: acts only with per-user credentials; the lowest privilege.
- **service-tier**: acts on shared infrastructure; needs a runbook, a policy
  and a named reviewer.
- **infrastructure-tier**: holds platform-wide secrets or can change the
  platform; the highest governance requirement.

A registered service declares its tier with `trust_tier` in `services.yaml`
([MCP Design Guide, P3](mcp-design.md#p3-declare-a-trust_tier)), and the MCP
`instructions` tell the agent to take more care with service-tier and
infrastructure-tier services.

### The broker is infrastructure-tier

The broker holds the signing key for broker identity tokens
(`broker.identityToken.existingSigningKeySecret`) and access to the
Vault-backed stores that keep linked users' credentials: x509 proxies and
passphrases, Kerberos keytabs, ServiceX tokens and, when its `backend` is
`vault`, the OAuth 2.1 token store (`broker.oauth21.tokenStore`). Together
these can obtain a credential for any linked user. It also runs a Keycloak
directory client (`broker.keycloakAdmin`) with the `view-users` and
`query-groups` roles only. Its posture follows from that:

- It fails closed at startup
  ([What the gateway guarantees](#what-the-gateway-guarantees)).
- No token carries authority: a broker-issued JSON Web Token (JWT) asserts
  who the caller is, nothing more ([Authentication](auth.md)).
- Every secret comes from an existing Kubernetes Secret that the operator
  creates; the chart never creates one.

### Per-mode tiers differ

What the broker can do depends on configuration:

- **x509 minting** is delegated to voms-token-service (the `serviceUrl` of
  each `x509` entry in `broker.identityProviders`). The broker pod mounts no
  user home directories and holds no Kubernetes role-based access control
  (RBAC) permissions; only voms-token-service reads users' `~/.globus`.
- **Execution model.** Every credential provider is `DELEGATED`: it passes on
  the user's own credential, so it has user-tier posture.
- **Registered services** express their posture through `auth_type` (which
  credential reaches them) and `required_permission` (who may call them).
  `required_permission: __none__` suits only user-tier, read-only services.

## 📖 How a tool call travels through the gateway

This section is for both operators and MCP server developers. The broker is
one FastAPI process that serves two surfaces: the MCP aggregator at `/mcp`,
which LLM clients talk to, and the `/v1` HTTP API, which the portal and
scripts use. A caller presents a JWT or a personal access token (PAT) that
the broker issued. An LLM client never holds a backend credential: the broker
validates the caller, checks what they may do, obtains the per-user
credential and attaches it to the request it sends to the backend.

```mermaid
flowchart TD
    client["MCP client<br>(Authorization: Bearer JWT or PAT)"]
    auth["AsgiAuthMiddleware<br>validates the bearer, resolves groups,<br>checks platform membership"]
    maint["AsgiMaintenanceMiddleware<br>maintenance mode gate"]
    ident["IdentityMiddleware<br>hands the principal to the MCP pipeline"]
    ent["EntitlementMiddleware<br>tools/list: hides tools the caller may not call"]
    authz["AuthorizationMiddleware<br>tools/call: permission, rate limits,<br>audit record, trace span;<br>resources/read, prompts/get: permission, audit record"]
    schema["OutputSchemaMiddleware<br>checks the result against the output schema"]
    factory["client_factory<br>one branch per auth_type"]
    backend["Backend MCP server"]
    client --> auth
    auth -->|"401 invalid bearer<br>403 not a platform member<br>503 directory unavailable"| client
    auth --> maint
    maint -->|"503 for non-admins"| client
    maint --> ident --> ent --> authz --> schema --> factory --> backend
    backend -.->|"result"| client
```

1. The client sends `tools/call` to `/mcp` with its own bearer: a JWT from
   Keycloak with the audience set in `broker.oidc.audience` (default
   `mcp-gateway`), or a PAT (prefix `mcp_pat_`).
2. `AsgiAuthMiddleware` validates the bearer itself; no proxy in front of the
   broker checks tokens. It resolves the caller's groups and Portable
   Operating System Interface (POSIX) identity from Keycloak's directory, not
   from token claims, and refuses a caller outside `ACCESS_GROUPS` with 403.
   [Authentication](auth.md#how-a-caller-is-identified) explains this step.
   It runs at the HTTP layer, before the MCP session handling, because only
   there can it still answer with an HTTP status: a 401 with
   `WWW-Authenticate` is what starts a client's OAuth discovery.
3. `AsgiMaintenanceMiddleware` answers 503 to every caller except admins
   while maintenance mode is on. It needs the principal, so it runs after the
   identity check.
4. `AuthorizationMiddleware` maps the tool name to a service by its prefix,
   checks the caller's permissions against the service's
   `required_permission`, applies the `rate_limits` rules of `policy.yaml`,
   opens the trace span and, for every outcome, writes the audit record. A
   denied call ends here as an MCP error and never reaches the credential
   step. On `tools/list`, `EntitlementMiddleware` does the same permission
   filtering, so a caller sees only the tools they may call. A
   `resources/read` or `prompts/get` takes the same check and audit record
   against the service's `__resource__` or `__prompt__` permission, else its
   default permission, without rate limits; the
   service is the one whose provider resolves the URI or prompt name, and
   that provider lists its resources and prompts only to callers who pass
   the same check.
5. `client_factory` (`mcp/aggregator.py`) builds the connection to the
    backend. What it attaches depends on the service's `auth_type`:

    | `auth_type` | What the backend receives |
    |---|---|
    | `none` | No `Authorization` header. |
    | `bearer` (default) | The credential the service's identity provider issues, as `Authorization: Bearer`: for example a brokered identity and access management (IAM) token, an OAuth 2.1 access token, or a broker-signed identity token (`broker-issued` provider). |
    | `x509`, `krb5`, `servicex` | A broker-signed identity token as `Authorization: Bearer`. The backend then redeems the real credential (VOMS proxy, Kerberos ticket, ServiceX token) server-side at `POST /v1/credentials/x509/redeem`, `/v1/credentials/krb5/redeem` or `/v1/credentials/servicex/redeem`; that credential never passes through the aggregator. |

    A broker-signed identity token's `aud` is the service's `audience` in
    `services.yaml`, or its `name` when `audience` is unset; the backend
    verifies it against the broker's `/.well-known/jwks.json`.
    [What a backend receives and may trust](mcp-design.md#what-a-backend-receives-and-may-trust)
    describes it from the backend's side. A caller who has not linked the
    identity the service needs gets a "not linked" error that points to the
    portal, and the service's tools are not listed for them. The caller's own
    inbound bearer is never forwarded.

6. The backend's result returns through the aggregator. The aggregator
   validates its structured content against the tool's output schema from
   its cached listing; a violation fails the call with
   `Invalid structured content returned by tool <name>: …` and is audited as
   `error`. A result the backend itself marks `isError` is relayed without
   validation. With a cached listing a call costs the backend one
   `tools/call`; a cold or expired listing adds one `tools/list`.

The credential paths differ by backend, and the difference matters:
Keycloak's token exchange mints tokens that only facility-internal services
accept, so a credential for an external ATLAS service (Rucio, PanDA, AMI)
comes from Keycloak's stored brokered token, which requires the user to have
linked their CERN account; x509 proxies are minted by voms-token-service and
stored in Vault. [How credentials reach backends](auth.md#how-credentials-reach-backends)
explains each path.

## Surfaces

What the broker exposes to clients, the portal and backends.

### 📖 `/v1` is the platform boundary

This section is for operators and for anyone who calls the broker directly.
The `/v1` HTTP API is the contract the gateway offers; the aggregator, the
backends and the credential providers behind it are implementation that can
be replaced. The aggregator does not call `/v1` over HTTP: its middleware
calls the same in-process functions as the `/v1` route bodies, so the catalog
the portal shows and the permission check on `/mcp` cannot give different
answers. No `/v1` route returns a minted credential to its caller: credentials
reach a backend only through the aggregator, which mints them after the
permission check, and through the backend redeem routes.

`/v1` accepts only identity-provider JWTs. PATs are accepted on `/mcp` only,
by design, so a PAT cannot mint further PATs or change the caller's linked
identities. A script that needs `/v1` signs in to Keycloak, as the portal
does.

### 📋 `/v1` endpoints

All routes are under the broker's host, for example
`https://mcp.example.org/v1/…`. Unless the table says otherwise, a route
takes a Keycloak JWT with the audience set in `broker.oidc.audience` and is
refused with 503 to non-admins while maintenance mode is on. The table marks
the routes that the maintenance gate does not apply to.

| Route | Purpose | Documented in |
|---|---|---|
| `GET /v1/identities` | The caller's identity, linked accounts and linkable providers | [Identity Providers](identity-providers.md) |
| `DELETE /v1/identities/link/{provider}` | Unlink an identity. The broker unlinks `oauth21-direct`, `krb5-token` and `servicex-token` itself; `keycloak-brokered` and `x509` answer 501 | [Identity Providers](identity-providers.md) |
| `GET /v1/permissions` | The caller's granted permissions | |
| `GET /v1/entitlements` | The group-to-permission table | |
| `GET /v1/catalog` | The services visible to the caller, each with a per-caller status | [Catalog status and listing failures](#catalog-status-and-listing-failures) |
| `GET /v1/catalog/{service}/tools` | One service's tools as the caller would see them on `/mcp` | |
| `GET /v1/rate-limits` | The tool rate limits, the caller's usage and the tools each covers | [Authentication](auth.md#tool-rate-limits) |
| `GET /v1/usage` | The caller's own usage | [Observability](observability.md) |
| `/v1/feedback` | Report a problem; list, read and add to the caller's own reports. Needs `report_feedback`; 404 while the feedback inbox is off | [Admin](admin.md#feedback-inbox) |
| `/v1/triage/feedback` | List, read and triage every report. Needs `manage_feedback`; 404 while the feedback inbox is off | [Admin](admin.md#feedback-inbox) |
| `DELETE /v1/credential` | Discard the caller's cached credentials | |
| `POST /v1/x509/proxy`, `GET /v1/x509/proxy/status`, `DELETE /v1/x509/proxy`, `DELETE /v1/x509/passphrase`, `GET /v1/x509/preflight` | Link and unlock an x509 identity, check it, revoke the proxy, forget the stored passphrase, check readiness | [Authentication](auth.md#x509-proxies-link-renewal-and-re-link) |
| `POST /v1/krb5/keytab`, `POST /v1/krb5/ticket` | Store a Kerberos keytab; mint a ticket | [Identity Providers](identity-providers.md) |
| `POST /v1/servicex/link` | Link a ServiceX token | [Identity Providers](identity-providers.md) |
| `/v1/tokens` | Mint, list, revoke and delete PATs | [Connecting a Client](connecting-a-client.md) |
| `/v1/admin/…` | Admin API; a platform permission or `admin`. Not maintenance-gated | [Admin](admin.md) |
| `GET /v1/oauth/authorize`, `POST /v1/oauth/token` | MCP OAuth discovery: how an MCP client obtains a PAT. No bearer; not maintenance-gated | [Authentication](auth.md#getting-a-pat-through-mcp-oauth-discovery) |
| `GET`/`POST /v1/oauth/consent`, `/v1/oauth/authorizations` | The portal's consent step for an MCP OAuth client, and the caller's approved clients (list, revoke) | [Authentication](auth.md#getting-a-pat-through-mcp-oauth-discovery) |
| `GET /v1/oauth/authorize/{alias}` | Start linking an `oauth21-direct` identity (browser redirect) | [Identity Providers](identity-providers.md) |
| `GET /v1/oauth/callback/{alias}` | The backend's redirect back after an `oauth21-direct` link. No bearer; not maintenance-gated | [Identity Providers](identity-providers.md) |
| `POST /v1/credentials/{x509,krb5,servicex}/redeem` | Backend-facing: release the caller's credential to the backend named in `aud`. Takes the broker-signed identity token, never a Keycloak token. Not maintenance-gated | [MCP Design Guide](mcp-design.md#redeeming-credentials) |
| `GET /v1/healthz` | Liveness probe. No bearer; not maintenance-gated | |
| `GET /v1/readyz` | Readiness probe; fails only when the Keycloak JSON Web Key Set (JWKS) cannot be fetched. No bearer; not maintenance-gated | |

The broker also serves discovery documents under `/.well-known/`
(`oauth-protected-resource`, `oauth-protected-resource/mcp`,
`oauth-authorization-server`, `jwks.json`, `cimd`). Prometheus metrics are not
on the API port; they are served on the metrics port (9090, `METRICS_PORT`).

### 📋 Reserved paths on the portal host

For operators and portal contributors. The portal host
(`hosts.portal`, for example `mcp-portal.example.org`) serves the static
portal build from `ingress-portal.yaml`'s `/` rule. A second Ingress on the
same host, `ingress-portal-api.yaml`, sends these paths to the broker, and the
longest prefix wins:

- `/v1` and `/mcp`;
- `/.well-known/oauth-protected-resource`,
  `/.well-known/oauth-protected-resource/mcp`,
  `/.well-known/oauth-authorization-server`, `/.well-known/jwks.json` and
  `/.well-known/cimd`.

Neither Ingress has an authentication gate; the broker validates every bearer,
and the portal signs users in itself ([Portal sign-in](auth.md#portal-sign-in-an-oidc-public-client)).
The portal's pages are `/`, `/callback/`, `/catalog/`, `/identities/`,
`/entitlements/`, `/tokens/`, `/usage/`, `/admin/`, `/overview/` and
`/design/` (`portal/src/pages/`). A new page must not start with a reserved
path: the broker would receive its requests.

### 📋 Catalog status and listing failures

For operators reading the portal catalog and MCP server developers debugging
why their tools do not appear. `GET /v1/catalog` and `af_list_mcp_servers`
report one `status` per service for the caller: `available`, `link_required`,
`permission_required` or `unavailable`. The broker computes it
(`service_status.py`) from data it already holds: the caller's permissions,
whether the caller's credential provider reports a link, and the last
classified `tools/list` failure. It makes no request to the backend for it.
What a user does about each status is in
[Connecting a Client](connecting-a-client.md#service-status-in-the-catalog).

A failed listing is recorded with a reason, and the reason decides whose
status it changes:

| Reason | Describes | Recorded against | Catalog status |
|---|---|---|---|
| `unavailable` | The backend: down, an unexplained 401, or a reply the broker cannot parse | The service, for every caller | `unavailable` |
| `timeout` | The backend: no answer within `MCP_LIST_TIMEOUT_SECONDS` (default 10) or within the service's `timeout_seconds` | The service, for every caller | `unavailable` |
| `unauthorized` | One caller's credential, which the backend rejected, or a stored `oauth21-direct` credential already marked rejected (no request is sent) | That caller and service | `link_required`, `link_state: "rejected"` (not used for `oauth21-direct`; see below) |
| `not_linked` | One caller with no credential for the service. For `bearer`, `x509`, `krb5` and `servicex` services the listing is skipped without minting a credential or contacting the backend. Logged at INFO | That caller and service | `link_required`, `link_state: "not_linked"` |
| `expired` | One caller whose stored `oauth21-direct` credential ran out with nothing to renew it. The listing is skipped as for `not_linked`. Logged at INFO | That caller and service | `link_required`, `link_state: "expired"` |
| `not_entitled` | One caller who holds none of the permissions the service can require. Every credentialed service skips the listing. Logged at INFO; not a prompt to link | Not recorded | `permission_required`; a direct call gets the permission denial |

Every entry carries `docs_url`; a `permission_required` entry also carries
`granting_groups`, the groups that would grant access.

An `oauth21-direct` credential that a backend rejected with 401 is marked
rejected ([Rejected `oauth21-direct` tokens](identity-providers.md#rejected-oauth21-direct-tokens)).
That provider refreshes or rejects its credential itself, so its stored state
alone decides the status: `link_state: "rejected"` while it is rejected, and
back to normal as soon as it is refreshed or linked again, whatever the
caller's `unauthorized` record says. A stored credential that ran out (an
expired access token with no refresh token, or with an expired one) shows as
`link_state: "expired"` rather than `"not_linked"`, because the broker keeps
the record until the user re-links
([Expired `oauth21-direct` links](identity-providers.md#expired-oauth21-direct-links)).

A backend that answers a request with HTTP 200 and a body that is not JSON
(an undecoded gzip body, an HTML page from a proxy) fails the request when the
response arrives. The broker logs `aggregator.backend_invalid_response` with
the service, status code and content type, never the body; a listing records
`unavailable`, and a `tools/call` returns an error naming the service.

A successful listing clears the caller's own record and the service-wide one,
never another caller's. Listings are cached per caller and service, a failed
one for 30 seconds. Linking or revoking a credential through the broker drops
that caller's cached listing and own record at once, so the next `tools/list`
reaches the backend ([Internals](internals.md#when-a-new-link-shows-up-in-toolslist)).
A `keycloak-brokered` link happens in Keycloak, which the broker does not see,
so it waits out the 30 seconds. Caller records are held in process memory, at
most 4096 (the least recently recorded is dropped first), and each replica
keeps its own: a caller whose requests reach different replicas can see a
different status on each until each replica has seen a listing.

### 📋 Rate-limit responses

Every rate limit on `/v1` answers with the same 429: a `Retry-After` header in
whole seconds and this body. What a user does about a rate-limit error is in
[Connecting a Client](connecting-a-client.md#your-rate-limits).

```json
{
  "detail": "Too many failed unlock attempts. Try again in 42 seconds.",
  "retry_after_seconds": 42,
  "retry_at": "2026-07-22T18:34:12Z"
}
```

| Limiter | Where | Limit |
|---|---|---|
| Failed x509 unlocks | `POST /v1/x509/proxy`, credential issue | `CREDENTIAL_UNLOCK_MAX_FAILURES` per `CREDENTIAL_UNLOCK_WINDOW_SECONDS`, per uid |
| PAT minting | `POST /v1/tokens`, `POST /v1/oauth/token` | 10 per hour per subject, both routes together |
| Feedback submissions | `POST /v1/feedback`, `/mcp` `af_report_feedback` | One per `FEEDBACK_SUBMIT_INTERVAL_SECONDS` (default 600) per subject, both surfaces together |
| HTCondor token service | `/mcp` `tools/call` to an HTCondor service | The service's own limit, passed on |
| Kerberos token service | `POST /v1/krb5/ticket`, `POST /v1/krb5/keytab` | The service's own limit, passed on |
| Tool rate limits | `/mcp` `tools/call` | The `rate_limits` rules in `policy.yaml` ([Authentication](auth.md#tool-rate-limits)) |

`POST /v1/oauth/token` answers its 429 in the OAuth error shape (RFC 6749,
section 5.2) instead of `detail`: `error` is `temporarily_unavailable`, next to
`error_description`, `retry_after_seconds` and `retry_at`, with the same
`Retry-After` header
([Authentication](auth.md#getting-a-pat-through-mcp-oauth-discovery)).

A backend service that answers 429 without a usable `Retry-After` (missing, or
in the HTTP-date form) is reported with 60 seconds. On `/mcp` the wait is in
the tool error text as `Retry-After: N seconds; retry_at: <timestamp>.`. Each
refusal logs one `rate_limit.exceeded` event
([Observability](observability.md#finding-rate-limit-refusals)).

## 📖 Authorization: the technical gate and the model-facing policy

This section is for operators writing `policy.yaml` and `services.yaml`, and
for MCP server developers deciding what their service declares. The chart
renders `policy.yaml` from `entitlements` (`group_permissions`,
`custom_permissions`, `target_action_types`, `rate_limits`) and
`services.yaml` from `aggregator.services`. Two layers act on every call, and
they do different jobs.

**The technical gate** decides. Each service declares in `services.yaml` the
permission its tools require (`required_permission`); `services.yaml` is the
only place that mapping lives. A caller's permissions come from their
Keycloak groups through `group_permissions` in `policy.yaml`, and the broker
resolves the groups from Keycloak's directory, never from a token claim
([why](auth.md#authorization-is-an-attribute-of-the-principal-not-the-token)).
`required_permission` is optional: without it the credential layer is the
gate, and the broker refuses to start if that would leave a service with no
gate at all; `__none__` opens a service to every authenticated caller. A
refused call returns an error to the client whatever the client or model
intends. [Adding a Service](adding-a-service.md#required_permission-who-may-call-the-tools)
lists the forms `required_permission` takes.

**The model-facing policy** guides. The aggregator returns text in the MCP
`initialize` response (`instructions`) that the LLM agent reads: a platform
preamble (a denial is a policy decision, not a transient error, so do not
retry it; a missing credential means the user must link an identity), then,
where credmon is enabled, the paragraph on job credentials
([HTCondor credmon integration](credmon.md#what-agents-see)), then the
gateway service's own `agent_policy`, and last a paragraph that tells the
agent to call `af_list_mcp_servers` before its first call to a service's
tools and to follow that service's `agent_policy`, with the names of the
services that declare one. The other services' policies are not in the
instructions: `af_list_mcp_servers` returns each service's `agent_policy` in
its entry. Clients may truncate long instructions from the end (Claude Code
keeps the first 4096 characters by default), and the policies together are
longer than that. A model can
ignore this text; the technical gate still stops the call. Its purpose is to
make a cooperative agent behave well, for example to confirm with the user
before it changes real facility state. The instructions also say that the
user's explicit allowance for the current task, naming the service or the
whole gateway, is that confirmation, and that a request which only implies
the action is not; each service's `agent_policy` says what an allowance
covers for that service. `agent_policy` is separate from
`description` (catalog text for people) and from `required_permission` (the
gate). [MCP Design Guide, P2](mcp-design.md#p2-write-an-agent_policy-for-the-service)
says how to write one.

The gateway's own methods (`af_whoami`, `af_list_identities`,
`af_list_mcp_servers`, `af_link_identity`, `af_usage`, `af_search_tools`,
`af_rate_limits`) pass through the same gate. The registry always registers a
builtin service, `gateway_service`, with the prefix `af` and
`required_permission: __none__`, so these methods are authorized, audited and
metered like any other while staying available to a caller with no
permissions: they are what an unlinked new user needs first. The aggregator
serves them itself, so no credential is minted and nothing is forwarded.
The gateway's other methods are gated by a permission instead, and a caller
without it does not see them: the [feedback inbox](admin.md#feedback-inbox)
tools (`report_feedback`, `manage_feedback`) and `af_admin_tool_outcomes`
(`platform:usage:read`, see
[Tool-call outcomes](observability.md#tool-call-outcomes)).
`gateway_service` appears in `/v1/catalog` like any other service;
`services.yaml` can neither define nor remove it.

## 📖 Credentials and the unlock limit

This section is for operators. Each identity-provider entry in
`broker.identityProviders` has a credential provider that issues the
credential its services need; the entry types and how each detects a link are
in [Identity Providers](identity-providers.md). The broker caches issued
credentials in process, keyed by `(subject, target)`, for their lifetime.

Every provider has the `DELEGATED` execution model (`ExecutionModel` in
`credentials/base.py`): it passes on the user's own credential.

An x509 link is protected by a passphrase, and the passphrase is what stands
between a person who can read a user's `~/.globus` and that user's proxy. The
broker therefore limits failed unlock attempts per POSIX uid. Only a wrong
passphrase counts; a failure of voms-token-service does not. A wrong
passphrase opens a window of `CREDENTIAL_UNLOCK_WINDOW_SECONDS` (default
900); within it the broker accepts up to `CREDENTIAL_UNLOCK_MAX_FAILURES`
failures (default 5) and refuses the next attempt with 429 until the window
closes, before the
passphrase reaches voms-token-service. Five tolerates a mistyped passphrase
and slows a guesser; fifteen minutes is close to how often a browser session
re-authenticates anyway. Both settings must be at least 1, because zero would
disable the limit. A plain cache miss ("nothing cached, no passphrase given")
does not count: a client checking whether an unlock is needed must not use up
the user's budget. The counters live in the shared state store, so the budget
holds across replicas ([Replica consistency](#replica-consistency-and-the-shared-state-store)).

## 📖 Audit, metering and tracing

This section explains the design that [Observability](observability.md)
configures and queries; it is for operators, and for MCP server developers
who want their own spans to join the broker's. The field list of an audit line,
the metrics table and the tracing settings are on that page.

**One audit record per call, at the point of decision.**
`AuthorizationMiddleware` writes one structured record for every tool call,
whatever the outcome (`success`, `denied`, `rate_limited`, `input_required`,
`error`), including calls to the gateway's own `af_*` methods, and for every
`resources/read` and `prompts/get` of a backend's resource or prompt. It sits where
authorization is decided, so it sees denied calls and knows the caller from the
validated bearer and the directory, not from anything the client reports. The
record carries the calling token's `token_id` (a PAT's public `lookup_id`, `null` for
a JWT), so the calls of one leaked PAT can be found and that token revoked.
`af_usage` is metered too, so each call to it appears in the usage it reports.

**Audit is authoritative; metering is best-effort.** Measuring a result
(`result_bytes`, `result_tokens_est`, the per-content-type `result_content`)
costs time, so a successful or failed call puts its record and result on a
queue and returns; a background worker measures the result and writes the
line. A tool call never waits on measurement or audit input/output. Denied and
unmapped calls are written at once, in the request: they are
security-relevant and have nothing to measure. The transport is selected by
`METERING_BACKEND`: `in_process` (the queue and worker) or `inline` (measure
and write in the call, available for tests and local development; the
default is `in_process`); the broker refuses to start with any other value. A
different transport, if the queue becomes the limit, is one new backend, not a
redesign.

**No metric carries a user.** Prometheus series are kept long and are readable
by anyone with dashboard access; the audit log already holds every call with
the caller's identity, behind access control. A per-user label would repeat
the audit log less precisely while adding storage cost and a privacy risk, so
per-user questions are answered from the audit log. Metric labels come from
`services.yaml` and `policy.yaml` (`service`, `action_type`, `target`) or from
a service's fixed tool set (`tool`). A tool name that matches no service comes
from the client and has no bound, so it is never a label; a raw token, `jti`
or request ID never is either. The module docstring of `metrics.py` has the
full reasoning.

### Distributed tracing (OpenTelemetry)

**Traces join the audit log.** When tracing is on, `AuthorizationMiddleware`
opens a `tools/call <name>` server span on every outcome path, with `user.id`
(the subject), `af.service`, `af.permission`, `af.action_type` and
`af.outcome`. Measurements are not span attributes, because the worker
computes them after the response has left; instead every audit record carries
the span's `trace_id` (`null` when tracing is off), so a trace, its audit
lines and the usage derived from them join on one key. Tool arguments and
results never become span attributes, the same rule the audit log's
`args_summary` follows (argument names, no values). The broker only emits
spans; it ships no trace backend.

**A user's own trace continues through the broker.** A client that traces
itself sends a W3C `traceparent` in the MCP request's `_meta`. The broker
reads it as the remote parent of its span and never forwards it unchanged; the
context it sends to the backend is its own, in the outbound request's `_meta`,
never in an HTTP header, so a backend that emits spans continues the same
trace. When FastMCP telemetry is off (`FASTMCP_TELEMETRY_MODE=off`), the
broker adds no trace keys and a caller's own `traceparent` reaches the backend
unchanged. The caller's other `_meta` keys (a progress token, application
metadata) always reach the backend unchanged, so a backend must not trust
them ([What a backend receives and may trust](mcp-design.md#what-a-backend-receives-and-may-trust)).
`/v1` requests get HTTP server spans (health probes excluded); `/mcp` is
excluded from HTTP instrumentation so that an HTTP-level span cannot replace
the client's `_meta` parent.

## Running more than one replica

These sections are for operators who run more than one broker replica,
which the chart does by default (`broker.replicaCount: 2`).

### 📖 `/mcp` transport mode and replica safety

An MCP streamable-HTTP session is state in the memory of the broker replica
that created it, and the chart's ingress balances each request separately,
with no session affinity by default. Protocol sessions belong to MCP revisions
before 2026-07-28; that revision removed them, so stateless is also the
protocol's default ([MCP Design Guide, X1](mcp-design.md#x1-serve-streamable-http-statelessly)).

- **Stateless (`broker.mcpStatelessHttp: true`, the default).** Every request
  stands alone, so any replica can serve any request. Progress and log
  notifications sent during a tool call still arrive on that call's response
  stream. What is lost is the separate server-to-client stream (the
  standalone `GET`), which carries `notifications/tools/list_changed` and any
  request the server starts itself, such as sampling or elicitation.
- **Stateful (`broker.mcpStatelessHttp: false`).** Needed only if a feature
    requires that stream. With more than one replica it is safe only with
    session affinity in front of the ingress, for example with ingress-nginx:

    ```yaml
    nginx.ingress.kubernetes.io/upstream-hash-by: "$binary_remote_addr"
    ```

    Hashing on `$http_mcp_session_id` does not work: `initialize` carries no
    session header, so it lands on any replica, and the session id that replica
    creates can hash to a different replica for the next request. Client-IP
    hashing needs the ingress to see the real client IP (all clients behind one
    network address translation (NAT) address land on one replica) but needs
    nothing from the client. A shared session store is not an option: a session
    of the MCP software development kit (SDK) holds running tasks and open
    streams, not data that can be stored.

Without affinity, a stateful broker with more than one replica fails
intermittently with `McpError: Session terminated` when a request reaches a
replica that did not create the session; a single-replica test never shows
this. The broker cannot see whether affinity exists, so it logs
`mcp.stateful_multi_replica` at startup instead of refusing to start, and the
chart's install notes print a warning.

### 📖 Replica consistency and the shared state store

Some broker state lives in process memory. Where that state has to be one
value for the whole deployment, a copy per replica is wrong, not just late: a
brute-force limiter whose budget grows with the number of replicas does not
limit. The broker therefore keeps that state in a shared state store
(`shared_state.py`) with two backends:

- `in_memory` (the default): in the process; correct for exactly one replica.
- `redis`: any server that speaks the Redis protocol, at a `redis://` or
  `rediss://` URL. Redis is recommended; Valkey, Dragonfly and KeyDB also
  work. The chart does not deploy one. The state is small, short-lived
  counters and caches, so it is kept out of Postgres and Vault.

More than one replica without a store must be an explicit choice. The chart
refuses to render when `broker.replicaCount` is above 1 and neither
`broker.sharedState.url` nor `broker.sharedState.existingSecret.name` is set,
unless `broker.sharedState.allowPerReplicaState: true`. The broker refuses to
start when `MCP_REPLICA_COUNT` is above 1 and `SHARED_STATE_URL` is empty,
unless `ALLOW_PER_REPLICA_STATE=true`; with that setting it logs
`shared_state.per_replica_state` at startup. The chart sets
`MCP_REPLICA_COUNT` itself. Setting up the store is step 5 of the
[Deployment Runbook](deployment-runbook.md#5-redis-needed-for-more-than-one-replica).

Every key and channel the broker uses on the store starts with
`broker.sharedState.keyPrefix` (`SHARED_STATE_KEY_PREFIX`; the chart defaults
it to `<release name>:`, the broker to `af-mcp:`), so two releases can share
one store. A Redis database number in the URL does not separate them, because
publish/subscribe ignores it. Changing the prefix on a running release resets
the short-lived state once: rate-limit windows, PAT mint windows,
authorization codes and lint tables. No data is lost.

**When the store is unreachable** the broker treats each kind of state
differently:

- **Limiters count per replica.** The unlock limiter, the tool rate limits
  and the PAT mint cap fall back to a count in each replica, which is the
  behaviour without a store. An outage never makes a limiter weaker than
  running without a store, and never blocks every unlock or every tool call.
- **Caches fail open.** A stale or missing entry costs one extra backend
  call, never a wrong answer.
- **MCP authorization codes fail closed.** A code must be used only once
  (RFC 6749, section 4.1.2), and a count per replica would let a copied code
  succeed once on each replica. `/v1/oauth/token` answers `invalid_grant` and
  logs `mcp_oauth.token_refused_shared_state_unavailable`; the client starts
  the sign-in again.

**Cache invalidation across replicas.** Linking or revoking a credential
drops the cached listings on the replica that handled it, then publishes
`{origin, kind, subject, target}` on one publish/subscribe channel; every other
replica drops the same entries. `kind` is `link` or `revoke`. For a `revoke`
(unlinking an identity, revoking an x509 proxy), every other replica also
drops that user's cached credential for `target` from its in-process
credential cache, so it stops serving a revoked x509 proxy, Kerberos ticket or
token. `DELETE /v1/credential` publishes one `revoke` with `target` `null`:
every other replica drops all of that user's cached credentials and listings,
including those for targets the handling replica never cached. Only a `revoke`
may leave out `target`. The message never carries a credential. A counter that every reader
checks would also work, but it would put a store round trip (up to the 2-second socket timeout
during an outage) in front of every `tools/list` and every `tools/call` with
arguments; publish/subscribe touches the store only on the rare link and
revoke events. Delivery is at most once, so a replica that subscribes again
after an outage drops all its cached listings and cached credentials
(`list_cache_invalidation.resubscribed`) rather than assume it missed
nothing. A store host that dies can leave the subscription's connection open
with nothing arriving on it, so after 30 seconds without traffic the
subscriber sends the store a `PING`. When no reply comes within another 30
seconds, it logs `list_cache_invalidation.shared_state_unavailable` and
subscribes again, so a dead store is noticed within about a minute.

**Admin lint tables.** `GET /v1/admin/annotation-mismatches` and
`GET /v1/admin/tool-mapping-drift` read one record per service from the
store, written when a caller lists that service's tools (when the findings
change, and at most every 5 minutes otherwise; it expires after 24 hours
without a refresh), so every replica answers the same. Each service carries
`last_observed`; `null` means no observation is on record, and the portal
says "not yet observed" instead of showing an empty table. A listing that
returns no tools (backend unreachable, caller not linked) does not count as an
observation.

**Service status.** When a backend's `tools/list` fails because the backend
did not answer (`unavailable`) or did not answer in time (`timeout`), the
replica that saw it writes that reason to the store, and the next successful
listing of the service on any replica deletes it. `af_list_mcp_servers`,
`GET /v1/catalog` and the daily report's Services section read this one record,
so every replica and the report show the same status. The record expires after
`SERVICE_LIST_FAILURE_TTL_SECONDS` (default 3600) without a new failure, so a
backend that nobody has listed since it recovered stops showing as
unavailable. A failure that concerns one caller's credential (`unauthorized`,
`not_linked`) stays on the replica that saw it.

### 📋 Per-replica state

| Item | Location | Without a store, at more than one replica | Store unreachable |
|---|---|---|---|
| Failed x509 unlocks (per uid) | `credentials/cache.py` | Budget multiplied by the replica count | Counts per replica; logs `credential_cache.shared_state_unavailable` |
| Tool rate limits (`rate_limits` in `policy.yaml`) | `authorization/rate_limit.py`, `mcp/middleware/authorization_mw.py` | Budget multiplied by the replica count | Counts per replica; logs `tool_rate_limit.shared_state_unavailable` |
| PAT mint cap (10 per hour per subject) | `token_registry.py` | Cap multiplied by the replica count | Counts per replica; logs `token_registry.shared_state_unavailable` |
| Feedback submission limit (per subject) | `feedback/service.py` | Limit multiplied by the replica count | Counts per replica; logs `feedback.shared_state_unavailable` |
| Per-(subject, service) `tools/list` cache, 30-second negative cache | `mcp/aggregator.py`, `mcp/cache_invalidation.py` | A link or revoke clears only the replica that handled it | Local drop still happens; logs `list_cache_invalidation.shared_state_unavailable`; other replicas wait for the time-to-live |
| Cached credentials (x509 proxies, Kerberos tickets, minted tokens) | `credentials/cache.py`, `mcp/cache_invalidation.py` | A revoke drops the credential only on the replica that handled it | Local drop still happens; logs `list_cache_invalidation.shared_state_unavailable`; other replicas serve the revoked credential until it expires |
| Service-wide listing failures (service status) | `service_registry.py` | Status differs by replica; the daily report shows its Services section as not available | Each replica records and reads its own failures; logs `service_registry.shared_state_unavailable`; the daily report shows the section as not available |
| Caller listing-failure records | `service_registry.py` | Status differs by replica until each lists again | Cleared with the listing cache; fails open |
| Admin lint tables | `lint_observations.py` | Each replica reports only what it observed | Reports this replica's observations; logs `lint_observations.shared_state_unavailable` |
| MCP OAuth authorization codes | `mcp_auth_codes.py` | A code used once on one replica can be used again on another | Redemption refused with `invalid_grant`; the code is not used up |
| PATs and their revocation (`broker.tokenRegistry`), principal cache (`broker.principalCache`), `oauth21-direct` tokens (`broker.oauth21.tokenStore`) | Vault with `backend: vault`; in process by default | Each replica keeps its own copy unless the store's `backend` is `vault` | — |
| Usage (`broker.usage`), maintenance mode (`broker.maintenanceMode`) | Postgres (maintenance mode: Postgres or Vault) when configured; in process by default | Each replica keeps its own copy unless configured | — |
| x509, Kerberos and ServiceX credentials, credmon lease | Vault (required by those features) | Shared | — |

The shared state store holds none of the last three rows, and the check that
refuses more than one replica without a shared store does not look at them.
At the chart defaults each of those stores is in process, so a PAT works only
on the replica that minted it and a maintenance toggle reaches only one
replica. Step 3 of the
[Deployment Runbook](deployment-runbook.md#3-vault-or-openbao) says which
stores to move to Vault or Postgres for more than one replica.

## 📖 Replacing the embedded aggregator

For operators and contributors weighing the aggregator. The broker embeds
FastMCP as a library and serves both the MCP protocol and credential brokering
in one process, which is the simplest design that is correct. If that has to
change, there are two further steps, and the `/v1` contract stays the same in
each:

1. **Embedded FastMCP** (today): one process.
2. **FastMCP as a sidecar**: a separate container in the same pod that talks
   to the broker over loopback, if the aggregator needs to scale on its own.
3. **[agentgateway](https://agentgateway.dev/)**, an open-source MCP gateway,
   in place of the FastMCP aggregator, with the broker unchanged.

agentgateway qualifies only if it has an `ext_authz` or `ext_proc` hook (or an
equal interceptor) that:

1. runs on every `tools/call`;
2. receives the tool name, the tool arguments and the caller's identity;
3. can block the call before the backend receives it; and
4. can inject a credential into the outbound request (for example set
   `Authorization`) without the LLM client ever seeing it.

All four must hold; a workaround counts as a failure.

## 📋 Elwood vocabulary

The platform's terms are mapped onto the Elwood glossary of its parent
collaboration, so that readers who work with that collaboration can translate
between the two. The glossary has no public page yet; the closest public
description is MANIACLab's
[agentic projects](https://maniaclab.uchicago.edu/projects/#agentic).

| Platform term | Elwood term | Note |
|---|---|---|
| service (an entry in `services.yaml`) | Service | A packaged interface to one backend system: an MCP server. |
| tool | Method | "Tool" stays correct in code and on the MCP wire. |
| permission (`policy.yaml`, `GET /v1/permissions`) | no equivalent | Not an Elwood Capability. |
| broker | Gateway / Orchestration-Platform boundary | The user-facing entry point; multi-agent orchestration sits above the platform. |
| LLM client | Reasoning Engine and Agent (client side) | In Elwood, "Agent" is the running implementation of a Capability. |

In these documents "capability" means only an Elwood Capability (a named agent
role that owns Services), the `/Capability=NULL` field of a VOMS attribute,
or an MCP client capability.
