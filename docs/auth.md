# Authentication & Credential Chain

This page is for operators who deploy and run the gateway and for developers of
MCP servers behind it. It explains how the broker decides who a caller is,
whether that caller may use the platform, what the caller may do, and how a
per-user credential reaches a backend MCP server. Other pages own the practical
steps:

- Keycloak setup and chart values: [Deployment Runbook](deployment-runbook.md).
- Identity-provider entries and their configuration:
  [Identity Providers](identity-providers.md).
- What a user does to connect a client or mint a token:
  [Connecting a Client](connecting-a-client.md).
- What a backend receives and may trust:
  [MCP design](mcp-design.md#what-a-backend-receives-and-may-trust).
- Stores, caches, and code paths: [Internals](internals.md).

## 📖 How a caller is identified

Every caller of the broker (the portal, an MCP client such as Claude Code,
`curl`) presents one of two credentials as an `Authorization: Bearer` header:

- **A JSON Web Token (JWT) from the identity provider**, with the broker's
  audience `mcp-gateway`. The caller obtains it from Keycloak itself, for
  example through the portal's sign-in.
- **A personal access token (PAT)** that the broker issued, recognizable by its
  `mcp_pat_` prefix. PATs are accepted on `/mcp` only; see
  [Personal access tokens](#personal-access-tokens).

Keycloak is the only supported identity provider today; issue #547 tracks
others. The broker validates every bearer itself: on `/v1` through
`keycloak_dependency` in `api/auth.py`, on `/mcp` through `AsgiAuthMiddleware`
in `mcp/middleware/identity_mw.py`, which sends a `mcp_pat_` bearer to
`pat_auth.resolve_pat_principal` and anything else to `identity.get_principal`.
No proxy in front of the broker checks tokens; the
[last section](#alternatives-considered-why-no-forwardauth-proxy) explains why.

```mermaid
flowchart TD
    user["User"]
    keycloak["Keycloak"]
    broker["Broker: identity, membership, authorization"]
    credential["Broker: credential providers"]
    federated["Federated credential<br>(brokered IAM token, x509 proxy, OAuth 2.1 token)"]
    native["Broker-signed identity token<br>(facility-native backends)"]
    backend["Backend MCP server"]
    user -->|"(1) Sign in through the portal<br>or an MCP client's OAuth discovery"| keycloak
    keycloak -->|"(2) JWT, audience mcp-gateway<br>(or the broker issues a PAT)"| broker
    broker --> credential
    credential --> federated
    credential --> native
    federated --> backend
    native --> backend
```

The credential answers one question only: **who is this?** The broker never
trusts a token to say what its holder may do. It ignores any `groups` or
`posix` claim in a JWT and resolves the caller's current groups and Portable
Operating System Interface (POSIX) identity (uid, gid, unixname) from
Keycloak's directory on every request. A JWT and a PAT differ only in how the
broker learns the subject; both then use the same lookup, described in
[Authorization is an attribute of the principal, not the token](#authorization-is-an-attribute-of-the-principal-not-the-token).

Two Keycloak questions that operators often meet are explained in the runbook:
[the audience decides who reaches the broker, not what they may do](deployment-runbook.md#the-audience-decides-who-reaches-the-broker-not-what-they-may-do),
and [the client scope Scope tab is a filter, not a grant](deployment-runbook.md#client-scope-scope-tab-a-filter-not-a-grant).

## 📖 Portal sign-in: an OIDC public client

The portal (`mcp-portal.example.org`) is a static single-page application with
no server-side session, so it signs the user in itself with OpenID Connect
(OIDC), as an OAuth 2.0 **public client** (chart `portal.oidc.clientId`, for
example `mcp-portal`; the chart has no default) running Authorization Code
with Proof Key for Code Exchange (PKCE) against the realm. It then calls the
broker with the resulting JWT, exactly as any other caller does; the broker
treats it no differently.

```mermaid
flowchart TD
    browser["Browser (portal)"]
    keycloak["Keycloak"]
    callback["/callback<br>(portal/src/pages/callback.astro)"]
    storage["sessionStorage<br>(portal/src/lib/auth.ts)"]
    fetch["Every /v1 and /mcp request<br>(portal/src/lib/api.ts)"]
    broker["Broker"]
    browser -->|"(1) No valid session: redirect to Keycloak"| keycloak
    keycloak -->|"(2) Redirect back with a code<br>(silent if an SSO session exists)"| callback
    callback -->|"(3) Exchange code + PKCE verifier"| storage
    storage -->|"access token (aud includes mcp-gateway),<br>refresh token, ID token"| fetch
    fetch -->|"Authorization: Bearer <access token>"| broker
```

- **Client and audience are different things.** The portal client
  (`portal.oidc.clientId`) is the OAuth client that runs the flow;
  `mcp-gateway` is the audience the broker requires (`OIDC_AUDIENCE`, chart
  `broker.oidc.audience`, default `mcp-gateway`), added by a client scope with
  an audience mapper.
  Any client that should reach the broker gets that scope, so the broker's
  validation is the same for every caller.
- **Tokens live in `sessionStorage`, not `localStorage`.** A token stolen
  through cross-site scripting is then limited to one tab's lifetime. Closing
  the tab loses the session; the next visit recovers it, usually without a
  login prompt, from the Keycloak single sign-on (SSO) session. The top-of-file
  comment in `portal/src/lib/auth.ts` records the trade-off.
- **Refresh, not re-login.** `oidc-client-ts`'s `signinSilent()` uses the
  refresh token with a plain request to the token endpoint (no hidden iframe).
  `api.ts` tries it on an expired token or an unexpected 401 before it reports
  that the session expired.
- **The portal guards its own pages.** Every page, including static assets, is
  served without a gate (`ingress-portal.yaml`). `portal/src/layouts/Base.astro`
  calls `getUser()` on load and, without a valid session, calls `login()`,
  keeping a splash screen visible until Keycloak's redirect takes over. `/v1`
  and `/mcp` on the portal host (`ingress-portal-api.yaml`) have no gate either;
  the broker validates the bearer.
- **Configuration is read at run time.** The portal fetches its issuer, client
  ID, and scope from `/config.json` (rendered by
  `configmap-portal-config.yaml` from `oidc.issuer` and `portal.oidc.*`), so
  one portal image serves any realm. An empty issuer makes the portal skip
  sign-in for local development; see
  [Local development](local-development.md).

## 📖 Platform membership (`ACCESS_GROUPS`)

Keycloak decides **how** a user signs in (password, a social login, a linked
account); the broker decides **who is a member** of the platform. Any account
in the realm can obtain a token with the `mcp-gateway` audience, including a
first-time social login with no groups. Without a membership rule, every such
account could call the gateway's own tools, which need no permission, and mint
a PAT.

The chart value `broker.accessGroups` (a list) renders the comma-separated
`ACCESS_GROUPS` environment variable:

- A principal is a member when it holds **any** listed group, compared exactly
  and without regard to case.
- **An empty list admits every authenticated principal.** The chart renders
  an empty list only with `broker.openToAllUsers: true`.
- Write group names as the broker sees them: bare names by default, full paths
  (`/example/af`) when `broker.groupFullPath` is true.
- The directory reports only the groups a user belongs to **directly**, so a
  member of `/example/af/analysis` does not match `/example/af`. List every
  group that should be admitted, subgroups included.

`identity.require_platform_member` runs once, right after the principal's
groups are resolved, for both JWT and PAT callers, so it covers `/v1` and
`/mcp` before any route or tool runs. Because groups are resolved again on each
request, a user removed from the group loses access within one principal-cache
refresh. A non-member receives a `403`:

```json
{"detail": {"error": "not_a_platform_member",
            "message": "You don't have access to this platform. It requires membership in one of: /example/af. Ask to join one of these groups."}}
```

On `/mcp` the same status carries the `message` as its `detail`. The portal
shows the message in its "Access not yet granted" state. Health, readiness,
JWKS, well-known documents, and the OpenAPI schema stay open, and the
local-development bypass principal is not checked.

The denial is an expected outcome: it is logged at `info` as
`identity.not_a_member` with `subject` and `reason`, and writes no audit record,
because audit records are per tool call. At boot the broker logs
`identity.access_groups` with `mode` (`open` or `restricted`) and the groups.

Membership is a gate in front of authorization, not a permission: a member with
no other permission keeps only the gateway tools. The audience check also
stays. It answers "was this token meant for the broker", membership answers "is
this person allowed here", and neither replaces the other.

## 📖 Authorization is an attribute of the principal, not the token

Every credential type takes its authority from the same place: the principal's
current groups and POSIX identity, read from the directory. Three parts of the
broker keep the concerns apart:

- **PAT store** (`token_registry.py`) answers "which user does this PAT belong
  to?". A JWT answers that with its own signature.
- **Principal cache** (`principal_cache.py`) answers "what groups and POSIX
  identity does this user have now?". It is keyed by the Keycloak `sub`, not by
  credential, so all of a user's JWTs and PATs share one entry, and revoking a
  PAT does not disturb it.
- **Permission engine** (`authorization/`) maps those groups to permissions
  through `policy.yaml`, whatever credential type asked.

The consequence is a single control for every credential: **removing a user
from a Keycloak group removes the access that group gave, for JWTs and PATs
alike**, within one refresh interval (`PRINCIPAL_CACHE_REFRESH_SECONDS`, default
45 seconds). POSIX identity stays optional on a principal; only the backends
that need it (x509, HTCondor, Kerberos) require it, at the point of use.

**Short directory outages.** When a refresh fails, the cache serves the last
known value for up to `PRINCIPAL_CACHE_MAX_STALENESS_SECONDS` (default 6 hours)
and logs each failure, so a brief Keycloak outage does not lock out every
caller. After that bound it fails closed.

**Disabled and deleted users.** When the directory answers that a user is
disabled (`enabled: false`) or does not exist, the cache drops the value
instead of serving it stale. Both credential types are then refused with the
same generic 401 within one refresh interval, even a still-valid JWT or an
unrevoked PAT. The cause (`disabled` or `not_found`) appears only in the
`principal_cache.principal_rejected` log line. The rejection is also stored as
a tombstone in the cache's persistence backend, so a restarted replica, or
another replica with nothing cached, fails closed during a Keycloak outage
instead of loading the user's last good value. One limit remains: a replica
that already holds the user in memory learns of the change only from its own
refresh. A failure to write the tombstone is logged as
`principal_cache.rejection_persist_failed`, and the request is still refused.

**The cost: a new principal during an outage.** Because no JWT is
self-contained, a caller the cache has never resolved (a new user, or a user a
newly started replica has not seen) cannot authenticate while Keycloak is
unreachable. The broker answers 503 (`PrincipalDirectoryUnavailableError`)
rather than 401, so the error reads as a platform outage, not a bad
credential. This is the price of the single control above: trusting claims
inside the JWT would keep such callers working during an outage, but a JWT's
claims and the directory could then disagree, and a group removal would not
reach a holder of an unexpired token.

**Persistence across restarts.** The chart value
`broker.principalCache.backend` (`PRINCIPAL_CACHE_BACKEND`) selects where the
cache is stored: `in-memory` (one replica, lost on restart) or `vault` (the
Vault or OpenBao connection configured under `broker.oauth21.tokenStore.vault`,
under `{broker.vault.kvRoot}/principal-cache`). A
restarted replica loads persisted records as its last known values, under the
same staleness bound. A record is written when its content changes or when the
last write is older than `PRINCIPAL_CACHE_HEARTBEAT_SECONDS` (default 3 hours),
which keeps a stable user's record inside the staleness bound without a write
on every refresh. A Vault failure falls back to in-memory behavior rather than
failing the request. Persistence helps only principals that some replica
resolved before an outage started. The persisted records hold the user's groups,
POSIX identity, email and display name, the same data Keycloak holds.

## 📖 Display names: a label, not an identity

The broker identifies a person by their Keycloak subject (`sub`) everywhere it
stores or logs something: audit records, usage rows, feedback reports, PAT
records, cache keys and log lines. A subject is unique and never changes. A
username can be renamed, or later given to a different person, so keying
records on one would split a person's history or join two people's.

What a person is *shown as* is a separate, configurable label. The chart value
`broker.displayNameAttributes` (`DISPLAY_NAME_ATTRIBUTES`, default
`[firstName, lastName]`) lists Keycloak user fields to join with spaces. Each
entry is a top-level field of the Keycloak user (`username`, `email`,
`firstName`, `lastName`) or, failing that, a custom user attribute, such as the
attribute `broker.posixAttributes.unixname` names for the POSIX unix name. A
user with none of them set is shown by username. For example, `[username]`
shows Keycloak usernames and `[unixname]` shows POSIX unix names when that is
the attribute's key.

The display name is resolved without extra requests to Keycloak:

- **The caller's own name** comes from the principal cache entry that also
  holds their groups, filled by the same directory request. `af_whoami` returns
  it as `display_name`.
- **Someone else's name** comes from the admin user search's profile cache
  (one Keycloak user lookup per person per hour per replica). The feedback
  triage views and the admin user search use it. The maintenance status names
  the admin who enabled it from the principal cache.

Names are personal data. Log lines carry the subject and never a display name.
Feedback notifications to Slack or Mattermost name no person.

## 📖 Personal access tokens

A PAT is a long-lived credential the broker issues, for a client that cannot
run a browser sign-in each time: automation, or an MCP client that does not
support OAuth discovery. A PAT is an identity credential only. Its authority is
the owner's current permissions, resolved through the principal cache on every
request, as for a JWT. How users mint, list, and revoke PATs is in
[Connecting a Client](connecting-a-client.md#personal-access-tokens); how the
broker stores them and limits the mint rate is in
[Internals](internals.md#personal-access-tokens). Only PATs minted by the
broker appear in the portal's token list; a JWT a user obtains directly from
Keycloak is valid at the broker but has nothing to list or revoke there. A PAT
cannot obtain a credential that needs the caller's Keycloak session, such as the
`keycloak-brokered` IAM token; see
[Keycloak token exchange versus the stored brokered token](#keycloak-token-exchange-versus-the-stored-brokered-token).

### Getting a PAT through MCP OAuth discovery

A client that implements
[MCP authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
needs no manual step. It connects
to `https://mcp.example.org/mcp` with no credential and completes the sign-in
itself. The broker acts as the OAuth authorization server for MCP clients, but
it is not an identity provider: Keycloak keeps passwords, multi-factor
authentication, and accounts. What the client receives in `access_token` is a
PAT, carried in the field OAuth clients expect.

1. **Discovery.** An unauthenticated `/mcp` request gets a 401 with
   `WWW-Authenticate: Bearer resource_metadata=".../.well-known/oauth-protected-resource/mcp"`.
   That document (also served without the `/mcp` suffix) names the host the
   request arrived on as `resource`, and always names `broker.publicOrigin` as
   the authorization server. The broker serves its own authorization-server
   metadata at `/.well-known/oauth-authorization-server`.
2. **Client registration** uses Client ID Metadata Documents (CIMD): the
   client's `client_id` is an `https://` URL that the broker fetches at
   authorization time. There is no registration endpoint and no client
   database; see
   [Identity Providers](identity-providers.md#client-id-metadata-document-cimd).
3. **`GET /v1/oauth/authorize`** refuses a `client_id` that is not in
   `broker.mcpOAuth.allowedClientIds` when that list is set, before fetching
   anything. It limits authorization requests per `client_id` host, then
   checks the client document, `redirect_uri` and PKCE (S256 only). Nothing is
   minted here: the browser goes to the portal's `/authorize` page with a
   consent ticket, the pending request encrypted with `BROKER_STATE_KEY` and
   valid for ten minutes. The ticket names no user.
4. **Consent.** The user signs in to the portal with Keycloak as usual. The
   portal calls `GET /v1/oauth/consent?ticket=...` with the user's JWT, so the
   `mcp-gateway` audience and platform membership checks of every `/v1` route
   apply. The page shows the client's `client_id` URL and its host, the name
   the client gives itself, where the browser returns, and the permissions the
   user holds. The user chooses permissions and a lifetime in days (at most
   the default PAT lifetime, `PAT_DEFAULT_EXPIRY_DAYS`, 90 by default),
   optionally a name and a note for the PAT, and approves, or denies, through
   `POST /v1/oauth/consent`. The name and note have the same length limits as
   in `POST /v1/tokens` (200 and 256 characters). The name field starts with
   the consent response's `default_token_name`: the client's `client_name`
   when none of the user's live PATs has that name, otherwise `null`. An
   approval whose name a live PAT of the user already has (ignoring case) is
   refused with HTTP 409 `Token name '<name>' is already in use.` and the
   ticket stays usable, so the user can choose another name. A denial ignores
   the name and note. The ticket is single use, through the shared
   state store (`mcp_consent_ticket:<id>`); without the store the broker
   refuses the decision with a 503. A denial sends the client
   `error=access_denied`. An approval is stored for the user and client, so the
   next request for that client shows the same choice, and the broker issues a
   single-use authorization code valid for 120 seconds. The code is encrypted
   with `BROKER_STATE_KEY`, so any replica can redeem it; single use is
   enforced through the shared state store (`mcp_auth_code:<id>`).
5. **`POST /v1/oauth/token`** checks the code, `client_id`, `redirect_uri`, and
   PKCE verifier, then mints a new permission PAT with the approved
   permissions and lifetime and records the `client_id` it was minted for.
   The PAT has the name chosen at consent; without one, the client's
   `client_name`, or the usual dated default when the client gives no name or
   a live PAT already has it. A chosen name that another PAT took after the
   consent also falls back to the dated default. The note is the one chosen
   at consent, or `Created automatically when you connected an MCP client.`
   without one. The
   mint counts toward the same hourly PAT mint limit as `POST /v1/tokens` and
   writes the same `token.minted` audit record, with
   `via=oauth_bootstrap client_id=<client_id>` in `args_summary`. Past the
   limit the answer is HTTP 429 with a `Retry-After` header and the body
   `{"error": "temporarily_unavailable", "error_description": ..., "retry_after_seconds": ..., "retry_at": ...}`,
   and no PAT is minted. The code was already used, so the client starts the
   sign-in again once the wait is over.

The flow is on whenever `broker.oauth21.existingStateKeySecret` is set;
without it the authorize, consent and token routes answer `503`. Clients find
it through the discovery documents once `broker.publicOrigin` is set too. No
Keycloak client is needed for it.

A user lists the clients they have approved with `GET /v1/oauth/authorizations`
and revokes one with `DELETE /v1/oauth/authorizations/{client_id}` (the
`client_id` URL-encoded). Revoking deletes the approval and revokes every live
PAT minted for that client. Holders of `platform:users:read` list another
user's approvals at `GET /v1/admin/oauth/authorizations?subject=...`; holders
of `platform:tokens:revoke` revoke one at
`DELETE /v1/admin/oauth/authorizations/{client_id}?subject=...`.

### Where PATs are accepted

**`/mcp` accepts PATs and JWTs.** **`/v1` accepts only identity-provider
JWTs**, including `POST /v1/tokens`, which mints PATs. A PAT is not a JWT, so
`/v1` rejects it during ordinary decoding.

This is a settled design. If a PAT could authenticate on `/v1`, a PAT could mint
more PATs: one leaked token would renew itself, and revocation would have to
chase every token it had created. Because only a JWT can mint, every PAT traces
back to an interactive Keycloak sign-in, from the portal or from OAuth
discovery, and both mint paths require the `mcp-gateway` audience. The portal
itself never holds a PAT: its short-lived JWT is safer in browser storage than
a long-lived token.

### Permission PATs

A **permission PAT** carries a fixed set of permission names chosen at mint
time, for automation that needs less than its owner holds (for example a CI job
that only needs `read_data`). The grant restricts; it never adds authority:

```text
effective permissions = the owner's current permissions ∩ the grant
```

The permission engine computes the group-derived set as for any caller and
intersects it with `Principal.permission_grant` when one is present. Two
properties follow:

- **Group removal still applies.** A permission PAT stops working for a
  permission as soon as its owner loses that permission, because the
  intersection uses the owner's current groups.
- **Escalation is impossible by construction.** The intersection cannot exceed
  what the owner holds. `POST /v1/tokens` also checks the requested permissions
  at mint time, but only to give a clear error; enforcement is the
  intersection on every request.

A denied call's audit record carries the PAT's grant in `permission_grant`
(`null` for a JWT or an identity PAT), so an administrator can tell "the user
lacks this permission" from "this token is restricted away from it". When to
choose a permission PAT is in
[Connecting a Client](connecting-a-client.md#when-to-restrict-a-token).

## 📖 How credentials reach backends

This section is for operators choosing how a backend authenticates and for
developers of a backend. After authorization, the broker obtains a credential
for the backend on the user's behalf; the client never holds it.

### Federated and facility-native backends

Backends fall into two classes:

- **Federated backends** trust an identity system outside the facility, such as
  ATLAS Identity and Access Management (IAM) for Rucio, PanDA, and AMI. The
  user must link an external identity once, and the broker obtains a
  credential that the external system accepts: a brokered IAM token
  (`keycloak-brokered`), an x509 Virtual Organization Membership Service
  (VOMS) proxy (`x509`), or a token from an OAuth 2.1 authorization server
  that the broker is a direct client of (`oauth21-direct`). Rucio uses the
  brokered IAM token or an x509 proxy.
  An `oauth21-direct` link lasts as long as its refresh token; the access
  token's lifetime only decides when the broker refreshes it ([Token Lifetime
  and Refresh](identity-providers.md#token-lifetime-and-refresh)).
- **Facility-native backends** (AF-native in the code: native to the analysis
  facility) trust the facility itself. The broker is the authority: it signs a
  short-lived identity token for the backend (`broker-issued`, and the
  HTCondor, Kerberos, and ServiceX providers that build on it). No Keycloak
  request happens per call, because the broker has already resolved the
  subject and POSIX identity from the directory; asking Keycloak to re-sign
  those facts would add latency and a failure point without adding trust.
  `broker-issued` and `condor-token` need no linking at all: `GET
  /v1/identities` lists them as always linked, with `link_mechanism: "none"`.
  `krb5-token` and `servicex-token` still need a one-time secret from the user
  (a Kerberos password or keytab, a ServiceX refresh token); see the table in
  [Linking an identity](#linking-an-identity).

The token a backend receives, and what it may trust in it, is in
[MCP design](mcp-design.md#what-a-backend-receives-and-may-trust). Each
provider type's configuration is in
[Identity Providers](identity-providers.md#identity-provider-types).

### Keycloak token exchange versus the stored brokered token

Keycloak Standard Token Exchange (V2) can mint a token for another audience,
but that token is issued by the facility's realm
(`https://auth.example.org/realms/example`). Only facility-internal services
accept it; `atlas-auth.cern.ch`, which issues the tokens Rucio, PanDA, and AMI
accept, rejects it. The broker therefore does not use token exchange for
external ATLAS services.

It uses the token Keycloak stored when the user linked their CERN account to the
`atlas-oidc` identity provider:

```text
GET https://auth.example.org/realms/example/broker/atlas-oidc/token
Authorization: Bearer <facility token>
```

That token is issued by `atlas-auth.cern.ch`, carries the user's CERN identity
and virtual organization attributes, and is accepted by Rucio, PanDA, and AMI.
The alias `atlas-oidc` comes from the `keycloak-brokered` entry's `alias`.
Keycloak's prerequisites, including the `broker` client's `read-token` role, are
in [Deployment Runbook](deployment-runbook.md#2-keycloak).

The `<facility token>` must be the caller's own Keycloak access token, so only a
caller who presents a Keycloak JWT can use a `keycloak-brokered` provider. A
PAT is not a Keycloak token and the broker holds no Keycloak token for a PAT
caller, so for a PAT caller the broker sends nothing to this endpoint:

- A tool call to a service behind the provider fails with "This service's
  credential comes from your Keycloak sign-in session, which the broker can use
  only when you sign in interactively (as in the portal). A personal access
  token cannot obtain it, so calls made with a personal access token cannot use
  this service."
- `af_list_identities` and `af_link_identity` report the link as `null`, and
  `af_list_mcp_servers` reports the service with `link_state:
  "session_required"`. Each says the link cannot be checked with a personal
  access token and points to the portal's Identities page.
- The broker never serves a PAT caller the IAM token it fetched for the same
  user's Keycloak session, although the credential cache keys entries by user
  and target only.

MCP clients that sign in through OAuth discovery also hold a PAT, so this
applies to them too.

### Linking an identity

The broker does not read linkage from the caller's JWT. Each provider checks
its own store: for a brokered provider, a request to the stored-token endpoint
above. Per-provider detection is described in
[Identity Providers](identity-providers.md#linkage-detection-is-per-provider).

`GET /v1/identities` gives each provider a `link_mechanism` that tells the
portal how to link it:

| Provider type                          | `link_mechanism` | How the user links                             |
| -------------------------------------- | ---------------- | ---------------------------------------------- |
| `keycloak-brokered`, `oauth21-direct`  | `redirect`       | A browser redirect                             |
| `broker-issued`, `condor-token`        | `none`           | No step; always linked                         |
| `krb5-token`                           | `credential`     | Username and password, or a keytab, in the portal |
| `x509`                                 | `passphrase`     | Globus passphrase in the portal                |
| `servicex-token`                       | `servicex-token` | A ServiceX refresh token pasted in the portal  |

A brokered link uses Keycloak's own account-linking action
(`kc_action=LINK_IDP`). The broker cannot remove a brokered link, because that
needs Keycloak administrator rights it does not hold: the unlink request
(`DELETE /v1/identities/link/<alias>`) answers 501 and points the user at the
Keycloak account console. It does unlink `oauth21-direct`, `krb5-token`, and
`servicex-token` identities by deleting the credential it stores.
Linking or revoking a credential clears the cached tool list for that user and
service on every replica, so new tools appear without waiting for a cache
timeout; see
[Internals](internals.md#when-a-new-link-shows-up-in-toolslist).

### x509 proxies: link, renewal, and re-link

An x509 backend needs a VOMS proxy, which only the user's Globus passphrase can
create. The broker never mounts user home directories; voms-token-service
does, and runs `voms-proxy-init` for the broker.

- **Link once.** The user enters the passphrase in the portal
  (`POST /v1/x509/proxy`). The broker sends it with the user's POSIX identity to
  voms-token-service, and stores the proxy and, by default, the passphrase in
  Vault. A wrong passphrase is a 400 and counts against the unlock rate limit;
  a service outage is a 502 and does not.
- **Hands-free renewal.** When a stored proxy has expired, any consumer that
  needs it triggers a new mint with the stored passphrase; the user does
  nothing.
- **Declining custody.** A user may link without storing the passphrase
  (`remember: false`). The link then lasts exactly as long as the proxy.
- **Re-link.** If a renewal fails because the passphrase changed, the broker
  deletes the link and the portal asks the user to link again.
- **Revoke** (`DELETE /v1/x509/proxy`) clears the stored proxy but keeps the
  link; the next use renews it.
- **Forget passphrase** (`DELETE /v1/x509/passphrase`) deletes only the stored
  passphrase and ends hands-free renewal. A proxy that is still valid keeps
  working until it expires, so the link becomes `until-expiry`; with no valid
  proxy the identity reads as unlinked. The broker logs `x509.passphrase_forgotten`.
  The portal offers both Revoke proxy and Forget passphrase in the x509 card's
  action row, each behind a second click; Forget passphrase appears only while
  a passphrase is stored.

The backend obtains the proxy itself. The broker calls it with a broker-signed
identity token whose audience is that backend, and the backend redeems the
proxy with `POST /v1/credentials/x509/redeem`, which renews a proxy that has
expired, or has less than 900 seconds left, in the same request. This is the
one place a proxy leaves the broker: only to an authenticated backend, once per
request, over in-cluster TLS, audited as `x509_proxy_release`. The backend must not store it: the broker keeps custody
so that revoking, renewing, and auditing the proxy stay in one place (see
[U4: Redeem credentials through the broker](mcp-design.md#u4-redeem-credentials-through-the-broker)).
If the stored passphrase is rejected during x509 redemption, the identity is
unlinked and the backend receives a 404 telling the user to re-link at the
portal; a stored proxy that is still valid is released instead, and the broker
logs `credential_redeem.stored_released` with `reason=unlinked`. Kerberos and ServiceX
backends redeem their credentials the same way, through
`POST /v1/credentials/krb5/redeem` and `POST /v1/credentials/servicex/redeem`;
see [Redeeming credentials](mcp-design.md#redeeming-credentials). The x509
entry's configuration is in
[Identity Providers](identity-providers.md#identity-provider-types).

## 📖 Portal prompts through multi-round-trip results

This section is for operators and MCP server developers. Some tool calls need
something only the user can do in the portal: link an identity, re-link a
rejected credential, or unlock a credential with a passphrase. Such a call fails
with a plain-text tool error that names the portal link. A client that supports
MCP multi-round-trip results (specification enhancement proposal SEP-2322,
protocol `2026-07-28`) gets the same
link as an input prompt instead, and the call continues when the user confirms.

```text
client                         broker                          portal
  | tools/call toy_x ------------>|                                |
  |                               | not linked: ActionRequiredError|
  |<-- input_required ------------|                                |
  |    inputRequests: one form    |                                |
  |      (message = link,         |                                |
  |       no fields)              |                                |
  |    requestState: sealed       |                                |
  | show the link to the user ---------------------------------->  | user links
  | tools/call toy_x (+ inputResponses, requestState) ->          |
  |                               | verify the state, check        |
  |                               | is_linked() again, run the call|
  |<-- tool result ---------------|                                |
```

**What the prompt carries.** One embedded form request. Its message names the
identity provider and the portal link (the same link as the plain error and
`af_link_identity`), and its schema has no fields: the user confirms and types
nothing. A passphrase or credential is entered only in the portal; the unlock
prompt says so.

**Which clients get which prompt.** `prompt_route` (`mcp/input_required.py`)
is the one place that decides, from the negotiated connection, not the client
name:

| Negotiated | Prompt |
|---|---|
| Protocol `2026-07-28` or later, form-mode elicitation declared | An `InputRequiredResult`, as this section describes; needs `broker_state_key` to seal `request_state` |
| An earlier protocol, form-mode elicitation declared | A form-mode elicitation from the server within the same request, with the same message and the options `I've linked it — try again` and `Cancel`; after `I've linked it — try again` the call runs once more |
| Anything else: no elicitation, URL-only elicitation, or protocol `2026-07-28` without `broker_state_key` | The plain error text, unchanged |

A URL-only declaration cannot show the form; an empty `elicitation: {}` counts
as form mode. A client on protocol `2026-07-28` that cannot elicit would repeat
a call that returns only a state, with no user involved, so it gets the plain
error. If the elicitation on an earlier protocol fails, the broker logs
`mcp.portal_prompt_elicit_failed` at `warning` level with `exc_type` and returns
the plain error. Both routes prompt at most once per call.

**`request_state`.** The state is self-contained, so the retry can reach any
replica. It is sealed twice:

| Layer | Key | Binds | Refuses |
|---|---|---|---|
| MCP transport (`RequestStateSecurity`) | An AES-256-GCM key derived with HMAC from `broker_state_key` under a fixed label, the same on every replica | Tool name, argument digest, expiry (600 s) | A forged or changed state; a state sealed under another key |
| Broker (`InputRequiredState`) | Fernet over `broker_state_key`, through `encrypt_claims` and `decrypt_claims` | Subject, tool, service, issuer, expiry (600 s) | Another user, tool or service; an expired state |

The SDK's default transport key is different in each process, so a retry that
reached another replica would be refused; the broker therefore derives the
transport key from `broker_state_key`. The broker adds its own layer because the
transport's binding to the user depends on an access token the broker does not
use, and the transport does not know about services.

**The retry.** `AuthorizationMiddleware` verifies a state it sealed before
anything runs, and refuses an expired or wrongly bound one with
`Invalid or expired requestState` (log event `mcp.input_required_state_refused`).
It then runs the original call again from the start. The state does not say
that the user is linked: `is_linked()`, `is_rejected()` and the unlock check run
again. A call gets at most one prompt: a retry that is still blocked, because
the user confirmed without acting or declined, gets the plain error.

On such a retry the broker hides `inputResponses` and `requestState` from the
proxy. fastmcp's proxy passes both to a backend on the `2026-07-28` protocol, so
that a backend's own multi-round-trip request can be answered; here they belong
to the broker, and the backend would refuse the state. A state the broker did
not seal belongs to a backend and is passed on unchanged.

**Audit.** A call answered with a prompt is audited with
`outcome: "input_required"`, and `error` holds the plain text. Like a denied or
rate-limited call, it is not metered or counted as usage. The retry is audited
as a call of its own. A tool or backend that asks for input itself, such as
the confirmation of `af_report_feedback`, is audited the same way, with
`error` empty.

## 📖 Tool rate limits

An operator can cap how often one user calls tools, to protect backends and the
facility from a runaway client. The limits are rules in `policy.yaml` (chart
`entitlements.rate_limits`); without rules nothing is counted. Each field is
described in
[Values reference](values-reference.md#entitlements), and what a user sees and
how a user checks their limits is in
[Connecting a Client](connecting-a-client.md#your-rate-limits).

- **Counted per user.** Every count is keyed by the caller's subject. One user's
  calls never use another user's budget.
- **Matched by kind of call.** A rule selects calls by `action_type` (`read` or
  `state_change`), by a `tool` name pattern, or both. A typical use is a low
  budget for state-changing calls and a separate one for a costly tool.
- **Every matching rule applies.** A call must pass all rules that match it,
  and each matching rule counts the attempt. The window is fixed: it opens at
  the first matching call and resets after `window_seconds`.
- **After authorization, before the backend.** The check runs on `/mcp` tool
  calls after the permission check, so a refused caller spends no budget, and
  before any credential is minted. A refused call is audited with
  `outcome: "rate_limited"` and counted in
  `af_mcp_tool_invocations_rate_limited_total`. `resources/read` and
  `prompts/get` are not rate limited; they take the permission check only.
- **Shared across replicas.** Counters live in the shared state store
  (`SHARED_STATE_URL`; see
  [Architecture](architecture.md#replica-consistency-and-the-shared-state-store)),
  under `tool-rate-limit:<rule fingerprint>:<subject>`, so a limit holds however
  a user's calls are spread. With more than one replica the broker refuses to
  start without a store unless `broker.sharedState.allowPerReplicaState` is
  set. In that case, or while the store is unreachable, each replica counts on
  its own, so the effective limit can be up to the limit times
  the number of replicas. During an outage the broker logs
  `rate_limits.shared_state_unavailable` and returns to the store when it
  recovers; it neither admits nor refuses every call.
- **Editing a rule starts a new count.** The fingerprint is a hash of the rule's
  fields, so reordering rules keeps existing counts and changing a rule starts
  fresh.

## 📖 Alternatives considered: why no ForwardAuth proxy

A common pattern puts an authenticating proxy, such as oauth2-proxy with
ForwardAuth, in front of a web service. This platform deliberately has none, on
either host, and an operator should not add one.

The broker must validate every bearer itself in any case: it checks the
`mcp-gateway` audience, accepts PATs on `/mcp`, and resolves groups from the
directory, none of which a generic proxy does. A proxy in front would be a
second validator with different rules. oauth2-proxy, for example, checks a
token's audience against its own client ID, so it redirects valid broker tokens
to a login page instead of passing them through, and it does not recognize PATs
at all. With the broker as the only validator, `/mcp` and `/v1` share one
implementation, and a browser has one login, not two. The portal's pages are
protected by the portal's own sign-in check, described in
[Portal sign-in](#portal-sign-in-an-oidc-public-client).
