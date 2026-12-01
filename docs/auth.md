# Authentication & Credential Chain

## Overview

Every caller — the portal, Claude Desktop, `curl`, any future MCP client — authenticates to
AF Keycloak on its own and hands the broker a credential: either a short-lived Keycloak-issued
JWT, or a broker-issued PAT obtained through one of the flows below. From there, one fact
explains almost everything else in this document: **the broker never trusts anything a token
claims about what its holder is allowed to do** — no `groups` claim, no `posix` claim, nothing.
It re-resolves the caller's groups, POSIX identity, and (from those) permissions live from
Keycloak's own directory on every request (see
[Authorization is an attribute of the principal, not the token](#authorization-is-an-attribute-of-the-principal-not-the-token)).
A JWT and a PAT differ only in *how* the broker learns "who is this caller" — both defer to the
same live lookup for "what are they allowed to do."

That design choice is also the source of most of the surprising-until-you-trace-it behavior
operators run into. A few common questions, and where to read the answer:

| If you're wondering... | Read |
|---|---|
| How does a browser or CLI get its first token at all? | [Portal auth (OIDC public client)](#portal-auth-oidc-public-client) |
| Does `mcp-gateway`'s audience decide who's allowed to do what, or just who's talking to the broker at all? | [`mcp-gateway`/`mcp-gateway-b`: audience is population, not permission](deployment-runbook.md#mcp-gatewaymcp-gateway-b-audience-is-population-not-permission) |
| Why did `read-token`/`broker` appear or vanish from someone's token when their group membership changed? | [Client scope Scope tab: a filter, not a grant](deployment-runbook.md#client-scope-scope-tab-a-filter-not-a-grant) |
| How does an MCP client (Claude Desktop, Claude Code) get a credential without a human visiting the portal? | [MCP OAuth discovery + PAT bootstrap](#mcp-oauth-discovery-pat-bootstrap-issue-140) |
| Why can't a leaked PAT just mint itself a replacement? | [Where PATs are accepted — and where they deliberately are not](#where-pats-are-accepted-and-where-they-deliberately-are-not) |
| Why doesn't removing someone from a Keycloak group take effect instantly everywhere? | [Authorization is an attribute of the principal, not the token](#authorization-is-an-attribute-of-the-principal-not-the-token) |
| Which Keycloak clients/roles/scopes do I need to create, and why so many? | [Keycloak operator setup reference](deployment-runbook.md#keycloak-operator-setup-reference) |
| Why does Rucio/PanDA/AMI reject a token the broker minted? | [Critical Note: Keycloak Token Exchange Limitations](#critical-note-keycloak-token-exchange-limitations) |

The rest of this document reads narrative-first — what happens when someone uses the system —
followed by an operator-facing Keycloak configuration reference: what you actually click
through in the Keycloak admin console to make the narrative true.

---

## Full Auth Chain

Every caller of the broker — the portal SPA, Claude Desktop, `curl`, any
future MCP client — obtains its **own** OAuth token for the broker's
audience (`mcp-gateway`) and sends it as a Bearer directly. The broker
validates it itself (`HTTPBearer` + `keycloak_dependency` in `api/auth.py`);
there is no ForwardAuth proxy in this path, or in front of the portal's
HTML/static assets — the portal enforces its own client-side OIDC login —
see [Portal auth](#portal-auth-oidc-public-client) below.

```
ATLAS AF User
    │
    │  (1) Login via AF portal / device flow
    ▼
AF Keycloak  ──────────────────────────────────────────────────────────────
    │  issues AF access token (JWT, audience: mcp-gateway)
    ▼
AF Credential Broker  (Identity subsystem)
    │  validates JWT signature + expiry + audience (broker is the sole
    │  validator on this path — no ForwardAuth proxy in front of it)
    │  resolves current groups and POSIX uid/gid/unixname from the
    │  PrincipalDirectory (issue #144 steps 3/3b — NOT from groups/posix
    │  claims; any such claims are ignored), then permissions from those
    │  groups via policy.yaml
    ▼
Credential subsystem
    │
    ├── Path A: ATLAS IAM token (for Rucio, PanDA, AMI)
    │       GET /realms/example/broker/atlas-oidc/token
    │       (Keycloak's stored brokered token for the principal's linked
    │        atlas-auth.cern.ch identity — this is the ONLY way to obtain
    │        a token that atlas-auth.cern.ch will accept)
    │
    └── Path C: x509/VOMS proxy (for AMI, grid jobs, SRM, FTS)
            Linked once at the portal (user passphrase). Minting goes
            through voms-token-service, named by the x509
            identity_providers entry's `service_url` (see the x509 row
            below): the broker asks voms-token-service — the only
            component that mounts user homes — to run voms-proxy-init
            with the passphrase, then persists BOTH the proxy and the
            Globus passphrase in Vault/OpenBao (the issue #112
            custodianship decision). The stored passphrase enables
            HANDS-FREE RENEWAL: an expired stored proxy is re-minted on
            the user's behalf with no interaction. If that re-mint fails
            on a bad passphrase (the user changed their Globus
            password), the identity is unlinked and the portal prompts a
            re-link.

            An x509 backend (auth_type: x509) is called over /mcp with
            an AF Broker Identity Token (aud = the backend) and redeems
            the caller's proxy itself via
            POST /v1/credentials/x509/redeem — issue #112's
            "backend calls back" wire format. Redeem serves the
            Vault-stored proxy, renewing it hands-free in the same
            request when expired (failed renewals write outcome=error
            audit records). The redeem response is the
            ONE deliberate exception to "the PEM never leaves the broker":
            scoped to authenticated backend targets, released once per
            request over in-cluster TLS, audited as a distinct
            x509_proxy_release event, and never persisted backend-side
            (per-call temp file, deleted when the AMI call finishes).
    │
    ▼
Backend MCP server  (receives the brokered credential in the Authorization
                     header; x509 backends redeem their proxy server-side)
```

### The x509 link / re-link UX

- **Link (once)**: the user enters their Globus passphrase at the portal
  (`POST /v1/x509/proxy`, the unlock endpoint). The broker
  mints via the service and stores passphrase + proxy in Vault. A bad
  passphrase is a 400 (and burns the unlock rate-limit budget);
  a service outage is a 502 (and does not). The request body carries no VO
  or lifetime: the broker mints with the `voms` and `valid` of the x509
  identity provider entry.
- **Hands-free renewal**: any consumer hitting an expired stored proxy —
  `issue()` on the `/v1` surface, or the redeem endpoint mid-tool-call —
  triggers a re-mint with the stored passphrase; the user does nothing.
- **Re-link**: if a hands-free re-mint fails on a bad passphrase (the user
  changed their Globus password), the record is deleted (unlink) and the
  user is prompted — redeem answers 404 "re-link at the AF portal",
  `is_linked()` flips to false. Entering the new passphrase at the portal
  re-links.
- **Revoke** (`DELETE /v1/x509/proxy`): clears the stored proxy but keeps
  the link — the next issue renews hands-free. Unlinking is only ever the
  bad-passphrase path above (or a future portal unlink action).
- **Portal visibility**: each x509 `identity_providers` entry is an
  ordinary row on `GET /v1/identities` (its `alias` matching the
  `credential_provider` alias `/v1/catalog` reports for its targets):
  `linked` from `X509Provider.is_linked()` (the Vault link record),
  `link_mechanism: "passphrase"`
  (no `link_url` — linking is the in-portal passphrase form, not a
  redirect), and `proxy_expires_at` from the Vault-stored proxy. The
  Identities page renders it as its own card whose Link/Re-link action
  POSTs to `/v1/x509/proxy`, surfacing the 400/429/502 taxonomy above
  inline.


### Where each x509 piece lives

| | Where |
| --- | --- |
| Mint | HTTP call to voms-token-service (only IT mounts homes) |
| Proxy storage | Vault KV-v2, shared across replicas and restarts |
| Passphrase | persisted in Vault (the issue maniaclab/af-mcp-platform#112 custodianship decision) for hands-free renewal, unless the user declines at link time |
| Expiry | renewed hands-free; user only re-enters on a changed Globus password |
| Credential kind | `x509_proxy_redeem` (no local file; backends redeem the PEM) |
| Broker POSIX/NFS needs | none (POSIX identity is captured at link time and asserted to the service) |

The identity-provider types, their configuration and boot rules, and token
lifetimes are in [Identity Providers](identity-providers.md).

---

## Portal auth (OIDC public client)

The portal (`mcp-portal.example.org`) is a static Astro/Vue SPA — there's
no server-side session to hold a token, so it becomes its own OAuth 2.0
**public client** (`mcp-portal`) and runs Authorization Code + PKCE against
the `example` realm itself, the same way any other caller of the broker does
(see [Full Auth Chain](#full-auth-chain) above). This is Phase B; Phase A
(mcpHost's own direct Bearer validation for Claude Desktop) is in place.

```
Browser (portal SPA)
    │
    │  (1) No valid session → redirect to Keycloak
    │      GET /realms/example/protocol/openid-connect/auth
    │      ?client_id=mcp-portal&response_type=code
    │      &code_challenge=<S256>&scope=openid profile email mcp-gateway
    ▼
AF Keycloak (example realm)
    │  (2) Already has a Keycloak SSO session cookie from a previous login
    │      to any client in this realm? → silent redirect back with `code`,
    │      no interactive login. Otherwise: user signs in once.
    ▼
GET /callback?code=...&state=...     (portal/src/pages/callback.astro)
    │  (3) Exchange code + PKCE verifier for tokens
    │      POST /realms/example/protocol/openid-connect/token
    ▼
sessionStorage                        (portal/src/lib/auth.ts)
    │  access_token: aud=["mcp-gateway", ...], refresh_token, id_token
    ▼
Every /v1/* and /mcp/* fetch          (portal/src/lib/api.ts)
    │  Authorization: Bearer <access_token>
    ▼
AF Credential Broker  — validates the Bearer exactly like it validates
                         Claude Desktop's or curl's; no special-casing.
```

Key points:

- **Client identity vs. resource/audience.** `mcp-portal` is the OAuth
  *client* that runs the code+PKCE flow; `mcp-gateway` is the *audience*
  the broker's `OIDC_AUDIENCE` expects in the token — configured via a
  Keycloak client scope with an Audience mapper, assigned as a default scope
  on `mcp-portal` (and on any future MCP-client identity, e.g. a
  `claude-desktop` client). Different clients, same audience — that's what
  lets the broker's validator stay identical for every caller.
- **Token storage: `sessionStorage`, not `localStorage`.** Confines a token
  stolen via XSS to the tab's lifetime rather than indefinitely across tabs
  and browser restarts, at the cost of losing the session on tab close (a
  fresh — usually silent — SSO redirect recovers it immediately). The
  portal's XSS surface is bounded: it renders only build-time constants and
  Vue-escaped typed broker responses, under the CSP in
  `portal/nginx.conf.template`. See the top-of-file comment in
  `portal/src/lib/auth.ts` for the full tradeoff writeup.
- **Refresh tokens, not re-login.** Keycloak's Standard flow issues a
  refresh token alongside the access token; `oidc-client-ts`'s
  `signinSilent()` uses it via the refresh_token grant (a plain `fetch()` to
  the token endpoint — no hidden iframe, so the CSP only needs
  `connect-src`, not `frame-src`). `api.ts` calls it automatically on an
  expired token or an unexpected 401 before giving up and surfacing
  "session expired."
- **No ForwardAuth proxy gates the portal at all.** `ingress-portal.yaml`'s
  `/` catch-all serves every portal page — public landing, authenticated
  pages (`/overview`, `/catalog`, `/identities`, `/tokens`, `/callback`,
  ...), and static assets — alike. Auth for the authenticated pages is
  enforced entirely client-side: `Base.astro` calls `getUser()` on mount and,
  if there's no valid local session, calls `login()` immediately (keeping a
  splash screen up so the last thing visible is the splash, not a flash of
  portal chrome, before Keycloak's redirect takes over) — see
  `portal/src/layouts/Base.astro`. `/v1/*` and `/mcp/*` carry no gate of
  their own on either host either — see `ingress-portal-api.yaml`.
  An earlier design fronted the authenticated pages with a shared
  oauth2-proxy ForwardAuth gate; it was removed once this client-side guard
  covered the same case, since oauth2-proxy was otherwise out of the `/v1`
  and `/mcp` paths entirely and added a redundant login hop.
- **Runtime, not build-time, OIDC config.** The issuer/client id/scope the
  portal uses come from `GET /config.json` (see `configmap-portal-config.yaml`
  → top-level `oidc.issuer` plus `portal.oidc.clientId`/`scope`), fetched once
  at startup — not baked into the
  image. One built portal image is deployable against any realm, client, or
  institution's fork via a values change and a rolling restart, mirroring
  how the broker itself takes `OIDC_ISSUER` from an env var rather than
  a build constant. Locally, an empty `oidc.issuer` (the checked-in
  `portal/public/config.json` placeholder) makes the portal skip OIDC
  entirely and run in unauthenticated / dev-bypass mode against a broker
  started with `BROKER_DEV_INSECURE_PRINCIPAL` (see
  `docs/local-development.md`).

---

## Critical Note: Keycloak Token Exchange Limitations

**Keycloak Standard Token Exchange (V2) is internal-to-AF only.**

If the broker called Keycloak's token exchange endpoint on behalf of a principal,
the resulting token would have:

- Issuer: `https://auth.example.org/realms/example`
- Audience: whatever `audience` was requested (an AF-internal service)

`atlas-auth.cern.ch` (the CERN IAM instance that issues tokens for Rucio, PanDA,
and AMI) **will reject** this token. It only trusts tokens issued by itself or
by federation partners it has explicitly configured.

**The correct path for ATLAS service credentials** is the stored brokered token
that Keycloak holds after the principal has linked their CERN account:

```
GET https://auth.example.org/realms/example/broker/atlas-oidc/token
Authorization: Bearer <af-token>
```

(`atlas-oidc` is the IdP alias in the example realm; configurable via the
`alias` field of this provider's `keycloak-brokered` entry in
`Settings.identity_providers` / `broker.identityProviders`.)

This returns the ATLAS IAM access token that Keycloak obtained during the
account-linking flow. That token:

- Is issued by `atlas-auth.cern.ch`
- Carries the principal's CERN identity and VO attributes
- Is accepted by Rucio, PanDA, and AMI

The broker always uses this path when the target backend requires an ATLAS IAM
credential. The Keycloak prerequisites are in the
[Deployment Runbook](deployment-runbook.md#2-keycloak).

The broker itself does not infer linkage from anything in the caller's JWT —
Keycloak is the only source of truth for whether a user has completed
account-linking, and that state can't be represented as a token claim anyway
(it's per-IdP, and x509/GitLab-style linkage lives in entirely different
storage). Each `CredentialProvider` instead calls its own `is_linked()` check
against the storage backend it actually understands before `issue()` runs;
for `OIDCProvider` that means a live probe of the broker token endpoint above.
See [docs/architecture.md](identity-providers.md#linkage-detection-is-per-provider)
for the other providers.

---

## Platform membership (`ACCESS_GROUPS`)

Keycloak decides **how** users log in (username/password, a GitHub or CERN
social login, an ORCID link); the broker decides **who is a member** of the
platform. Any account in the realm can obtain a token whose audience is
`mcp-gateway`, including a first-time social login that holds no groups, so
without a membership rule every such account could call the gateway's own
tools (`af_whoami`, `af_list_identities`, `af_list_mcp_servers`, which need no
permission) and mint a PAT.

`broker.accessGroups` (chart, a YAML list) renders the comma-separated
`ACCESS_GROUPS` env var (`Settings.access_groups`). The name follows the other
group setting, `ADMIN_GROUP`; the semantics mirror golang-htcondor's
`HTTP_API_MCP_ACCESS_GROUP`:

- Entries are separated by commas, surrounding whitespace is trimmed, empty
  entries are dropped.
- A principal is a member when it holds **any** listed group, compared
  case-insensitively and exactly.
- **Empty or unset admits every authenticated principal.** That is the
  default, so a deployment that does not set it behaves as before.
- Spell entries the way the broker sees group names: bare names by default,
  full paths (`/example/af`) when `broker.groupFullPath` is true.
- The principal directory reports only the groups a user belongs to
  **directly** (Keycloak's `GET /users/{id}/groups` does not add parent
  groups), so a member of `/example/af/analysis` does not match `/example/af`.
  List every group, subgroups included, that should be admitted.

The check runs once, in `identity.require_platform_member`, right after the
principal's current groups are resolved: `get_principal` (JWT) and
`pat_auth.resolve_pat_principal` (PAT) both call it, so it covers `/v1` and
`/mcp` alike and runs before any route or tool. Groups are re-resolved per
request through the principal cache, so a user removed from the group loses
access within one cache refresh. A non-member gets a `403`:

```json
{"detail": {"error": "not_a_platform_member",
            "message": "You don't have access to this platform. It requires membership in one of: /example/af. Ask to join one of these groups."}}
```

`/mcp` answers the same status with the `message` as its `detail`. The
unauthenticated routes (health, readiness, JWKS, well-known documents,
OpenAPI) stay open. Members keep the gateway tools as a baseline even with no
other permission; membership is a gate in front of authorization, not a
permission. The local-development bypass principal is not checked.

The denial is an expected policy outcome, so it logs at `info` as
`identity.not_a_member` with `subject` and `reason`, and writes no audit
record (audit records are per tool call, and a refused principal never
reaches one). The broker logs `identity.access_groups` once at boot with
`mode` (`open` or `restricted`) and the groups. The portal shows the
message in its "Access not yet granted" state when `/v1` returns this 403.

The token audience check stays: it stops a token minted for another client of
the realm from being replayed at the broker. It answers "was this token meant
for us", membership answers "is this person allowed here", and neither
substitutes for the other.

---

## Authorization is an attribute of the principal, not the token

**Issue maniaclab/af-mcp-platform#144 steps 3 and 3b unified this for every credential type.** Before
this change, a JWT was self-contained -- it carried `groups`/`posix` claims
re-validated on every request -- while a PAT (carrying no authorization or
identity data of its own) always deferred to the principal cache. Two
sources of the same facts, which could in principle disagree: a user could
hold a valid JWT whose embedded claims disagreed with what the directory
currently said about them. As of step 3, `identity.py` never reads a
`groups` claim, even when a token happens to carry one -- **every**
credential type, JWT and identity PAT alike, resolves current groups from
the principal cache. As of step 3b, the same is true for `posix`
(uid/gid/unixname) -- see "Keycloak: POSIX User Attribute mappers" below.
The token answers only "who is this?"; the directory answers "what groups/
POSIX identity do they have?" POSIX identity remains optional on every
principal regardless of source (issue maniaclab/af-mcp-platform#148) -- only x509 credential minting
genuinely needs it, enforced at that point of use.

Three separate concerns, deliberately kept separate in the code:

- **PAT store** (`token_registry.py`) — "who is this token?" (PATs only;
  a JWT's own signature already answers this for JWT callers).
- **Principal cache** (`principal_cache.py`) — "what groups/POSIX identity
  does this user *currently* have?", keyed by **principal id** (the
  Keycloak `sub`), not by credential, so multiple PATs (and any number of
  JWTs) belonging to one user share cached state, and rotating/revoking a
  PAT never disturbs it. A group removal still propagates — within one refresh
  interval (default ~45s, `PRINCIPAL_CACHE_REFRESH_SECONDS`) rather than
  instantly, since neither credential type carries fresh claims of its own
  to re-derive this from anymore. Stale-while-revalidate: a refresh failure
  serves the last-known value for up to
  `PRINCIPAL_CACHE_MAX_STALENESS_SECONDS` (default 6 hours) before failing
  closed, logging loudly the whole time — a brief Keycloak outage should
  not instantly lock out every authenticated caller.
  **Disabling or deleting a user is not an outage.** When the directory
  answers that the user is disabled (Keycloak `enabled: false`) or does not
  exist, the cached value is dropped rather than served stale, and both
  credential types are refused with the same vague 401 (a JWT would
  otherwise get a 503) within one refresh interval (default ~45s) — a
  still-valid access token and an unexpired, unrevoked PAT alike. The cause
  (`disabled` or `not_found`) is only in the broker's
  `principal_cache.principal_rejected` warning log, never in the response.
  Re-enabling the user restores access at the next refresh. A directory view
  that omits `enabled` entirely is treated as enabled; Keycloak's
  `GET /users/{id}` always includes it.
  The rejection is also written to the principal-cache backend as a
  tombstone (an ordinary write to the same record; no new Vault capability
  or policy change is needed). A restarted replica, or another replica with
  nothing cached for that user, therefore fails closed during a Keycloak
  outage instead of seeding the user's last good value, and stays closed
  until Keycloak says the user is active again, at which point the next
  successful resolve overwrites the tombstone. The guarantee is: refused
  within one refresh interval on a replica that can reach Keycloak; durable
  across restarts and replicas during an outage. One limit: a replica that
  already holds that user's value in memory learns of the disablement only
  from its own refresh, so it can keep serving it stale if it never reaches
  Keycloak after the disablement. A failure writing the tombstone is logged
  (`principal_cache.rejection_persist_failed`) and the request is still
  refused.
- **Permission engine** (`authorization/`) — unchanged; still gates on
  `group_permissions` from whatever groups the principal cache currently
  reports, regardless of which credential type asked.

**Availability regression for JWT callers (issue maniaclab/af-mcp-platform#144 steps 3/3b) -- read
this before relying on it in production.** A JWT used to be self-contained:
Keycloak being unreachable never blocked authentication, because the
token's own signature and claims were the whole answer. That is no longer
true. A JWT holder whose principal this cache has never resolved before --
a genuinely new user, or a cold-started replica that has never seen them --
hit during a Keycloak outage has no last-known value to fall back on and
**cannot authenticate at all**, receiving a 503 (`identity.
PrincipalDirectoryUnavailableError`) rather than a 401, specifically so the
error reads as a platform outage rather than a bad credential. maniaclab/af-mcp-platform#150's
persisted cache (below) covers the *restart* case for a principal already
seen by some replica before the outage; it does nothing for a principal no
replica has ever resolved. This is a deliberate tradeoff, not an oversight:
it is what makes group removal a real kill switch for every credential type
uniformly (the entire point of this unification), and it trades a rare,
bounded, loudly-logged unavailability window for eliminating the
JWT-claim/directory disagreement described above. Operators should
understand this before removing the Group Membership mapper or the four
POSIX User Attribute mappers (see below, both) as irreversible without a
plan: after removal, there is no fallback path left at all if the Keycloak
admin service account itself becomes unreachable for an extended period.

**Persisted across restarts (issue maniaclab/af-mcp-platform#144 step 2b).** The principal cache is
backed by a `PrincipalCacheBackend`, selected via
`PRINCIPAL_CACHE_BACKEND`/`broker.principalCache.backend` the same way
`TOKEN_REGISTRY_BACKEND` selects the PAT store's backend — `in_memory`
(single-replica, lost on restart) or `vault` (the same Vault/OpenBao
instance the PAT store and oauth21 token store use, under
`{broker.vault.kvRoot}/principal-cache`). Each persisted record carries the
wall-clock time it was resolved; a cold start (process restart) loads it as
this replica's initial last-known value, subject to the exact same
`PRINCIPAL_CACHE_MAX_STALENESS_SECONDS` bound as an in-process refresh
failure — a record persisted three days ago is not served when the
staleness bound is six hours, same as any other stale value. A resolve is
written back to Vault when its attributes actually differ from what's
currently held (comparing content, not timestamps, so a changed value
writes immediately) *or* when the last write is older than
`PRINCIPAL_CACHE_HEARTBEAT_SECONDS` (default 3 hours, comfortably below the
6-hour staleness bound) — the second condition matters because group
memberships are typically stable for weeks, and writing on content-diff
alone would leave a stable principal's persisted record dated from its
last actual change, defeating the point of persisting at all once that
date is further in the past than the staleness bound. Together, a
population of principals whose groups rarely change still writes only once
per heartbeat, not once per ~45s refresh, while guaranteeing a healthy,
reachable system always has a persisted record well inside the staleness
bound; a Vault read/write failure degrades to the in-memory-only behavior
of the previous design rather than failing a request — see
`principal_cache.py`'s module docstring for the full read/write layering
and the write-amplification arithmetic. Before this persistence existed, a
cold broker restart during a Keycloak outage had no last-known value to
serve for any PAT-authenticated principal and failed closed for them until
the directory recovered — even though their actual authority hadn't
changed. This persistence covers the *restart* case for any principal some
replica had already resolved before the outage started, for both credential
types now that step 3 unified groups resolution -- but not a principal no
replica has ever resolved (see the availability regression callout above).

**Data at rest.** A persisted principal-cache record contains that user's
group memberships and POSIX uid/gid/unixname — the same underlying data
Keycloak already holds, but (when `PRINCIPAL_CACHE_BACKEND=vault`) now also
resident in Vault, alongside the PAT store's own records (see above).

---

## Tool rate limits

`policy.yaml` accepts an optional `rate_limits` list (chart:
`entitlements.rate_limits`) that caps how often one principal may call tools
(issue maniaclab/af-mcp-platform#165). Without the block nothing is counted
and behaviour is unchanged.

```yaml
rate_limits:
  # At most 60 state-changing calls per minute, across all tools.
  - action_type: state_change
    limit: 60
    window_seconds: 60
  # At most 10 condor submissions per hour.
  - tool: "condor_submit_*"
    limit: 10
    window_seconds: 3600
```

- **Selectors.** A rule sets `action_type` (`read` or `state_change`, the
  call's resolved action type), `tool` (an fnmatch glob over the wire tool
  name, as in `target_action_types`), or both, in which case both must
  match. At least one is required.
- **Budget.** `limit` calls per `window_seconds`, both positive integers.
  The window is fixed: it opens at the principal's first matching call and
  closes `window_seconds` later, then the count starts over.
- **Per principal.** Counting is keyed by the principal's subject, never
  global; one user's calls do not use up another's budget.
- **Precedence.** Every rule matching a call applies, each with its own
  count, and the call must pass all of them (the strictest wins). Every
  matching rule counts the attempt, including one that another rule
  refuses, so probing one budget never leaves another untouched. When
  several are exceeded the retry wait is the longest of them.
- **Where it runs.** In the authorization middleware, after the entitlement
  check (a caller refused there spends no budget) and before any credential
  is minted or backend contacted. It applies to `/mcp` tool calls.
- **What the caller sees.** A tool error such as `Rate limit of 10 calls per
  3600s exceeded for condor_submit_job. Retry-After: 1800 seconds; retry_at:
  2026-11-13T12:00:00Z`, the same fields the `/v1` unlock limit returns.
- **Seeing your limits.** Both users and agents can look before a call is
  refused; neither read counts against any limit by itself, apart from the
  note on `af_rate_limits` below.
    - *Portal.* The Entitlements page has a "Rate limits" section: each rule
      as a sentence ("State-changing methods: 60 calls per 5 minutes"), the
      methods of yours it covers, and your usage ("12 of 60 used, resets in
      3 min", or "Limit reached" with a status mark). With no rules it says
      "No rate limits are configured."
    - *API.* `GET /v1/rate-limits` (any authenticated caller, JWT like the
      rest of `/v1`) returns `rate_limits`, one entry per rule with
      `action_type`, `tool`, `limit`, `window_seconds`, and the caller's
      `used` (calls counted in the open window, refused attempts included, so
      it can exceed `limit`), `resets_in_seconds` (null while no window is
      open), `tools` (the caller's tools the rule covers, sorted, matched
      with `RateLimitRule.matches`, the matcher the limiter counts calls
      with, capped at 20) and `tool_count` (the uncapped number), plus
      `usage_available` and `unlisted_services`. It is separate
      from `GET /v1/entitlements`, which is static policy identical for
      every caller; this response reads live per-caller counters. The
      counters are read with `SharedState.get_window` under the same
      `tool_rate_limit_key` the limiter writes, for the authenticated
      subject only. `tools` needs every service's tool list, so with at
      least one rule the route lists each registered service the way
      `GET /v1/catalog/{service}/tools` does (same credentials, same
      per-service cache); with no rules it contacts no backend. Services are
      listed concurrently on every request: a cached listing costs no
      backend call, while a cold cache or a failed listing (failures are not
      cached) costs one, bounded by `mcp_list_timeout_seconds`.
      `unlisted_services` names the services missing from every `tools`:
      the caller lacks the permission to see any of them, or listing failed
      (logged as `rate_limits.service_tools_failed` when it raised).
    - *Gateway tool.* `af_rate_limits` returns the same rules and usage and
      also lists, per rule, up to 20 of the caller's entitled tools it
      covers (`tools`, capped as in the API, with `tool_count` for the full
      number), after a
      one-line `summary`. It is read-only and needs no permission. Calling it
      is itself a tool call, so a rule that matches `af_rate_limits` (for
      example `action_type: read`) counts it. The rate-limit error text
      ends with "Call af_rate_limits to see all your limits and usage."
    - *Store unavailable.* If the shared state store is unreachable (or none
      is installed), the rules are still returned, with `used` and
      `resets_in_seconds` null and `usage_available` false, and the broker
      logs `rate_limits.shared_state_unavailable`. The limits themselves
      still apply: enforcement falls back to per-replica counting as
      described under Replicas, so the visible count is deliberately not
      that partial one.
- **Audit and metrics.** The refused call is written as an audit record with
  `outcome: "rate_limited"` and counted by
  `af_mcp_tool_invocations_rate_limited_total{service,action_type}` (no
  per-user label; per-user questions are answered from the audit log).
- **Fail-closed validation.** The broker refuses to start on an unknown
  `action_type`, a non-positive or non-integer `limit` or `window_seconds`,
  an empty `tool` or one with an unclosed `[`, an unknown key, or a rule
  with neither selector.

**Replicas.** Counters live in the broker's shared state store
(`SHARED_STATE_URL`; see [Replica consistency](architecture.md#replica-consistency-and-the-shared-state-store)),
one counter per rule and principal under the key
`tool-rate-limit:<rule fingerprint>:<subject>`, so with a store configured a limit
is cluster-wide however a user's calls are spread across replicas. The
counts are per replica only when no store is configured
(`allowPerReplicaState` with more than one replica, or a single replica), in
which case the effective limit is up to `limit x N` for N replicas, and
while the store is unreachable: the broker then counts per replica, logs
`tool_rate_limit.shared_state_unavailable`, and goes back to the store when
it recovers. The limiter neither fails open nor refuses every call during an
outage, the same policy as the x509 unlock limiter.
The fingerprint is a short hash of the rule's `action_type`, `tool`, `limit`
and `window_seconds`. Reordering or inserting rules keeps every existing
counter; editing a rule gives it a fresh counter, so it never inherits the
count or the window of the rule it replaced. Identical rules share one
counter, counted once per call.

## AF Broker Identity Token (issue #162)

### Two classes of backends: federated vs AF-native

Every backend the broker fronts falls into one of two classes, and the
credential story is different for each:

**External identity systems** (Rucio, ATLAS IAM — anything whose source of
truth is not AF) are *federation* problems. They require account linking
and a federated credential: OAuth 2.1 (`oauth21-direct`), a brokered OIDC
token (`keycloak-brokered`), or an x509/VOMS proxy. This is the provider
set documented above, unchanged.

**AF-native services** (condor-token-service, future jupyter-mcp,
condor-mcp, and every future internal backend) are the opposite: AF is the
source of truth. No federation occurs, no linking, no exchange — **the
broker is authoritative.** The key architectural fact: *there is no trust
boundary crossed by involving Keycloak in this path.* Round-tripping
through Keycloak per call to re-encode facts the broker already resolved
from the directory (subject, POSIX identity) is an availability and latency
cost with no trust gain. The broker is already the authorization decision
point; having AF-native services trust broker-issued identity assertions
**preserves** that trust boundary rather than expanding it.

In the provider hierarchy:

```
CredentialProvider (ABC — contract unchanged)
├── federated providers      # linking + external credential
│     OAuth21Provider, OIDCProvider (brokered), X509Provider
└── native providers         # broker-authoritative, no linking
      BrokerIssuedProvider   # credentials/broker_issued.py
```

Because there is no linking step, an AF-native backend shows `available`
on the catalog from day one — `is_linked()` is unconditionally true, no
portal action exists or is needed, and `GET /v1/identities` lists the
provider as always linked with no `link_url` and
`link_mechanism: "none"`.

### The token format — an internal protocol

Broker-issued JWTs are **identity assertions, nothing more** (SPIFFE-style:
documented once, every AF-native backend consumes the same format; future
backends — slurm-mcp, k8s-mcp, cvmfs-mcp — never invent a new
authentication story). RS256, signed by the broker's own key, TTL
`BROKER_TOKEN_TTL_SECONDS` (default 600 s — deliberately 2× the credential
cache's 300 s min-remaining floor, so cached tokens are actually servable;
a TTL at or below that floor makes every call a fresh mint).

| Claim      | Required | Value |
|------------|----------|-------|
| `iss`      | yes      | The broker issuer URL — `BROKER_TOKEN_ISSUER`. The chart sets it to `broker.identityToken.issuer`, or `https://<ingress.mcpHost>` when that is empty and the ingress is enabled (the broker itself falls back to `BROKER_PUBLIC_ORIGIN`, which the chart never relies on). Consumers verify `iss` against the origin serving `/.well-known/jwks.json`, the MCP host. |
| `sub`      | yes      | The principal's subject (Keycloak `sub`) |
| `aud`      | yes      | The service's `effective_audience` — its `ServiceSpec.audience` if set, else its `name` (issue #257) — consumers **MUST reject** tokens whose `aud` is not exactly themselves |
| `exp` / `iat` | yes   | Mint time and mint time + TTL |
| `jti`      | yes      | Unique per token (uuid4) |
| `rid`      | optional | The `request_id` of the client request the token was minted for (tool calls and tool listings). A request identifier, not an authorization claim: the redeem call a backend later makes with this token is logged with it as `parent_request_id`. Verifiers may ignore it |
| `uid` / `gid` / `unixname` | optional | POSIX identity from the directory-backed `Principal` (the same source x509 minting uses — never a token claim), included **only** for services that set `requires_posix` |

**Deliberately absent: permissions, groups, or any authorization claim.**
Authorization is an attribute of the principal, decided per-call by the
broker's entitlement check — it must never migrate into tokens (see
"Authorization is an attribute of the principal, not the token" above; the
same reasoning). If a backend is ever written to test `token.permissions`,
this design has failed. Backends use the token to answer "who is this and
did the broker send them," nothing else.

Consumers verify against the broker's JWKS at
`GET /.well-known/jwks.json` (public, unauthenticated, served next to the
other well-known documents and routed by the same ingress) with any
standard JWT library: select the key by the token header's `kid`, then
check signature, `iss`, `aud`, and `exp`. `kid` is the RFC 7638 JWK
thumbprint of the key, so it is stable across replicas and restarts with
no coordination. This also lets services like HTCondor trust the broker as
a token issuer directly via their native token auth (SCITOKENS issuer
config) — no Keycloak in the path.

**First consumer: condor-token-service**
([maniaclab/condor-token-service](https://github.com/maniaclab/condor-token-service)),
verifying `aud=condor-token-service` against this JWKS.

## Programmatic client bootstrap

The chain above ("Full Auth Chain") describes the interactive path: the
portal's own OIDC login (`portal/src/lib/auth.ts`) handles browser-based
login transparently, and a signed-in user never fetches, pastes, or
configures a raw bearer token by hand. That story is unchanged and remains
the default for anyone opening `mcp.example.org` in a browser-capable
client.

It does not cover MCP clients that speak MCP-over-HTTP but can't yet perform
OAuth discovery — Claude Desktop today. Those clients have no browser session
to inherit and no way to run the OIDC dance themselves, so they need a static
credential to put directly in their config's `Authorization` header. The
portal's `mcp-portal.example.org/tokens` page exists for exactly this,
and (issue maniaclab/af-mcp-platform#144 step 2a) it now mints a **broker-issued identity PAT**
(Personal Access Token) rather than exchanging the caller's Keycloak JWT for
another JWT:

1. **Mint** — `POST /v1/tokens` generates a 256-bit random secret and a
   non-secret `lookup_id`, formatted `mcp_pat_<lookup_id>_<secret>`
   (`pat.mint_pat`). No Keycloak round trip is involved in minting — the
   broker is the sole issuer. Only the SHA-256 hash of the secret is ever
   persisted (`pat.hash_secret`; see that module for why plain SHA-256 is
   correct for a 256-bit random secret, unlike a slow KDF meant for
   low-entropy human passwords); the **plain token value is shown exactly
   once**, in this response — the portal never displays it again, and the
   broker never persists it. The registry (below) stores only metadata
   (`lookup_id`, `secret_hash`, the owning principal id, an optional
   user-supplied name or a server-generated `mcp-YYYYMMDD-<lookup_id
   prefix>` default, an optional free-text note, created/expiry/last-used
   times, revocation state) — never anything the token could be
   reconstructed from, and never any groups/permissions (see below).
   `name` is a unique-per-principal identifier, not free text: minting a
   second token whose name matches an existing *live* one for the same
   principal (case-insensitive) is rejected with 409. Live means neither
   revoked nor expired (or never-expiring) — a name freed up by revocation
   or natural expiry can be reused, since the dead token can no longer be
   mistaken for the new one. `note`, unlike `name`, is purely
   self-descriptive free text (up to 256 chars) that the broker never
   inspects or acts on. Expiry defaults to 90 days
   (`Settings.pat_default_expiry_days`, `PAT_DEFAULT_EXPIRY_DAYS`);
   never-expiring is an explicit opt-in (`never_expires: true` in the mint
   request), logged loudly (`tokens.pat_minted_without_expiry`) and never the
   default.
2. **List** — `GET /v1/tokens` shows metadata for PATs minted through this
   endpoint, including ones already revoked (shown with a revoked status
   rather than removed, so the portal can distinguish active/revoked/
   expired). Also covers PATs minted via the MCP OAuth discovery bootstrap
   flow below (issue maniaclab/af-mcp-platform#140) — both mint through the same registry, so a PAT
   obtained either way shows up here identically, named after the MCP
   client's own CIMD `client_name` when the bootstrap flow minted it.
3. **Revoke** — `DELETE /v1/tokens/{lookup_id}` marks the PAT revoked in the
   registry. Unlike the mint-rate-limit window (still per-replica, in-memory
   — see the module docstring in `api/tokens.py` for why that's an
   acceptable tradeoff for a soft anti-abuse counter), the registry itself
   is durable and HA-safe: it's backed by the same Vault/OpenBao KV-v2
   pattern `credentials/vault.py`'s `VaultTokenStore` uses (one entry per
   principal, CAS writes), selected via
   `TOKEN_REGISTRY_BACKEND=vault` the same way `TOKEN_STORE_BACKEND` selects
   the oauth21 token store — so a PAT minted on one broker replica can be
   listed and revoked from another, and survives a pod restart. Revocation
   sets `revoked_at` on the PAT's record with a single CAS write, and that
   field is what `/mcp` enforces (see "Where PATs are accepted" below):
   validation reads the record from Vault on every request, so a revoked PAT
   is rejected with 401 on its next request, on every replica, with no
   cache window. Keycloak JWTs are validated by signature and claims alone;
   the registry is never read for them.
4. **Delete a cleared row** — revoking keeps the row (as a tombstone, so
   revoked tokens stay visible), so revoked and expired rows accumulate.
   `DELETE /v1/tokens/{lookup_id}/record` hard-deletes one of the caller's
   own rows, and `DELETE /v1/tokens?inactive=true` deletes all of them. Only
   a revoked or expired row is deletable: an active token is refused with 409
   (revoke it first), and the bulk form never touches an active one. Each
   deletion emits a `token.deleted` audit event. Both are owner-only; an
   admin can revoke but not delete another user's token (see "Admin
   revocation" below).
5. **Sweep** (operations) — unaffected by this change; see
   `token_sweep.py`/`tokenSweep.*` as before. A never-expiring PAT
   (`expires_at` unset) is never touched by the sweep — there is no natural
   expiry to sweep against; once revoked, its row stays until its owner
   deletes it (step 4).

#### Admin revocation (issue #336)

An operator who needs to cut off another user's PATs uses endpoints gated on
`ADMIN_GROUP` (`require_admin`) instead of editing Vault by hand:

| Endpoint | Effect |
| --- | --- |
| `GET /v1/admin/tokens?subject=<sub>` | List the principal's PATs: name, `lookup_id`, created / last-used / expiry, revoked state. |
| `DELETE /v1/admin/tokens/{lookup_id}` | Revoke one PAT; the owner is resolved from the lookup index, so no owner check applies. |
| `DELETE /v1/admin/tokens?subject=<sub>` | Revoke every active PAT of the principal in one CAS write. Already-revoked and expired tokens are left as they are. |

The portal's Admin page drives these from its **User tokens** panel. Finding the `subject` to pass is `GET /v1/admin/users?search=<text>` (see
[admin.md](admin.md)). `subject` is required on the collection routes. Each revoked token emits a
`token.revoked` audit event, the same event an owner's own revoke emits,
with the admin as the actor (`subject`) and the owner in `args_summary`
as `subject=`. Revocation sets `revoked_at` on the record, so it takes effect
on the owner's next request. There is no admin delete of a row; clearing
revoked rows is the owner's housekeeping (step 4 above).

### MCP OAuth discovery + PAT bootstrap (issue #140)

The portal's mint page above still requires a signed-in human to visit it and
copy-paste a token. Issue maniaclab/af-mcp-platform#140 adds a second way to obtain a PAT that a
spec-compliant MCP client drives entirely itself, with no manual step: point
the client at `mcp.example.org/mcp` with no credential at all, and it
discovers and completes the login on its own.

The broker becomes an **OAuth-facing authorization endpoint for MCP clients
that delegates user authentication to Keycloak and issues broker-native PATs
after successful authentication.** It is emphatically *not* becoming an
identity provider — no passwords, no MFA, no account lifecycle, no login UI
of its own; those stay with Keycloak permanently. The returned PAT is not an
OAuth access token in the security architecture — it is merely *transported*
in the `access_token` field because that is the shape OAuth clients
understand (RFC 6749 deliberately does not specify access-token format, which
is why introspection, RFC 7662, exists at all).

1. **Discovery.** An unauthenticated `/mcp` request now returns a genuine
   HTTP 401 (issue maniaclab/af-mcp-platform#138/maniaclab/af-mcp-platform#144 step 1) carrying
   `WWW-Authenticate: Bearer resource_metadata="…/.well-known/oauth-protected-resource/mcp"`,
   with the metadata URL's own host matching whichever Ingress host the
   `/mcp` request itself arrived on. That URL, and its un-suffixed root form
   (both served identically — `api/wellknown.py`), are RFC 9728
   protected-resource metadata naming **the broker itself** — not the
   Keycloak realm — as the authorization server: `{"resource":
   "https://mcp.example.org/mcp", "authorization_servers":
   ["https://mcp-portal.example.org"]}`. `resource` self-identifies
   whichever host served that request (`/mcp` and this metadata are
   reachable on both `ingress.mcpHost` and `ingress.portalHost` — see
   `docs/architecture.md`'s "Full Data Flow for a Tool Call"), while
   `authorization_servers` is always `broker.publicOrigin` (the portal
   origin) regardless of which host is asked — the two must
   never be conflated into a single fixed value, or a client that validates
   `resource` against the URL it actually queried sees the wrong host back.
   The broker in turn serves its own RFC 8414 metadata at
   `/.well-known/oauth-authorization-server`, describing
   `/v1/oauth/authorize`/`/v1/oauth/token` and advertising
   `client_id_metadata_document_supported: true`.
2. **Client registration is CIMD** (Client ID Metadata Documents,
   `draft-ietf-oauth-client-id-metadata-document`), mirroring rucio-mcp's
   in-house reference implementation (`rucio_mcp/server.py`/`auth/cimd.py`):
   an MCP client's `client_id` is an `https://` URL the broker dereferences
   at authorize time (`cimd_client.py` — SSRF-guarded fetch, self-reference
   check, port-agnostic loopback `redirect_uri` matching for native/CLI
   clients that bind an ephemeral port at runtime). No `/register` endpoint,
   no per-client database. This sidesteps AF Keycloak not advertising CIMD
   itself (it advertises DCR instead) — irrelevant here, since MCP clients
   register with the broker, not Keycloak.
3. **`GET /v1/oauth/authorize`** validates the client's CIMD document and
   `redirect_uri`, then redirects the browser to Keycloak's own login using
   the broker's *own* confidential client (see "Operator setup: the MCP
   OAuth discovery bootstrap login client" below), requesting
   `scope=openid mcp-gateway` — PKCE plus a Fernet-
   encrypted `state` token (`oauth_state.py`'s `McpAuthorizePayload`,
   sibling to the account-linking flow's `StatePayload`) carrying the MCP
   client's own pending `redirect_uri`/`state`/PKCE challenge across the
   round trip, since nothing else survives it.
4. **`GET /v1/oauth/keycloak-login/callback`** receives Keycloak's redirect
   back (nonce-cookie CSRF check, same shape as the account-linking flow's
   callback), exchanges the code at Keycloak's token endpoint, verifies the
   resulting `id_token`, and — issue maniaclab/af-mcp-platform#245 — verifies the exchange's
   **access token** against the broker's `mcp-gateway` audience with the
   same decode `/v1` applies to every bearer
   (`identity.decode_broker_bearer`). The id_token proves *who* logged in;
   the access token proves the login went through a client actually
   entitled to request `mcp-gateway` (see "`mcp-gateway`/`mcp-gateway-b`:
   audience is population, not permission" below) — a login that somehow
   lacks the audience gets an `access_denied` redirect — no authorization
   code, no PAT — symmetric with the `TokenAudienceError` a JWT caller
   would get on `/mcp`. Only then does the broker mint a
   short-lived (120 s), single-use authorization code
   (`mcp_auth_codes.py`) before redirecting the browser back to the MCP
   client's own `redirect_uri` with that code and its original `state`.
   The code is self-contained: a Fernet token (the same `BROKER_STATE_KEY`
   cipher as the authorize→callback state) holding the principal, client,
   `redirect_uri`, PKCE challenge, expiry and a random code id. It is opaque
   to the client, and any replica can open it, so the replica that receives
   the redemption need not be the one that issued the code. Single use is
   enforced through the shared-state store: redemption increments
   `mcp_auth_code:<id>` with a TTL equal to the code's remaining lifetime,
   and only a count of 1 proceeds. With `SHARED_STATE_URL` unset the marker
   lives in process memory, which is correct for exactly one replica.
5. **`POST /v1/oauth/token`** redeems the code: validates it hasn't been
   used already (on any replica), that `client_id`/`redirect_uri` match, and
   that the presented `code_verifier` hashes to the stored PKCE challenge — only then
   mints a **new** PAT (never reuses one) via the same registry the portal's
   `POST /v1/tokens` uses, named after the MCP client's CIMD `client_name`
   when available (falling back to the usual dated default), and returns it
   as `{"access_token": "mcp_pat_…", "token_type": "Bearer", "expires_in": …}`.

`/v1` stays Keycloak-JWT-only throughout this flow, exactly as for the
portal's own mint path — see "Where PATs are accepted" immediately below.

### Where PATs are accepted — and where they deliberately are not

**`/mcp` accepts both identity PATs and Keycloak JWTs.**
`mcp/middleware/identity_mw.py`'s `AsgiAuthMiddleware` recognizes a bearer
starting with `mcp_pat_` and routes it to `pat_auth.resolve_pat_principal`;
anything else follows the existing JWT path (`identity.get_principal`)
unchanged. This is deliberately a *recognition* dispatch, not a cutover —
both credential types work side by side until a future issue maniaclab/af-mcp-platform#144 step 5
flips `/mcp` to PAT-only, now that the OAuth discovery bootstrap flow above
gives every client a way to obtain a PAT without visiting the portal first.
That cutover is deliberately not part of this change — see issue maniaclab/af-mcp-platform#144's
"PAT-only must be the last step, not an early one" resolution.

**`/v1` remains Keycloak-JWT-only, including `POST /v1/tokens` itself.**
`keycloak_dependency` is untouched by this design: a PAT is not a valid JWT,
so it is rejected by ordinary JWT decoding, the same way any other
non-JWT bearer always has been. This is a deliberate security property, not
an oversight: if a PAT could authenticate on `/v1`, a PAT could mint further
PATs — a single leaked credential would become self-renewing, and revocation
would degrade into whack-a-mole against tokens the leaked one itself
created (GitHub disallows this by default for the same reason). A PAT is
therefore always traceable back to an interactive Keycloak login, whether
initiated from the portal or from the MCP OAuth discovery bootstrap flow
above — both authenticate via Keycloak first, and (issue maniaclab/af-mcp-platform#245) both mints
sit behind the same `mcp-gateway` audience gate: the portal mint because
`POST /v1/tokens` requires an audienced Keycloak JWT like the rest of
`/v1`, the bootstrap mint because its callback verifies the login
exchange's access token against that same audience before an
authorization code is ever issued. The portal SPA itself is
never issued a PAT — it keeps using its short-lived Keycloak JWT, since
handing a long-lived credential to browser storage would be strictly worse
than a JWT that expires in minutes.

### Permission PATs (issue #144 step 4)

Every PAT described above is an **identity PAT**: it says "I am this user",
and its authority is always the caller's current permissions, derived
fresh from the principal cache's groups on every request — exactly as if
the caller had presented a Keycloak JWT. A **permission PAT** additionally
carries an explicit grant: a fixed set of permission names, chosen at mint
time, for least-privilege automation credentials (a CI job that only ever
needs `read_data` has no business holding a token that can also mint x509
proxies or submit jobs, even though its owner can).

**The grant is a RESTRICTION, never a source of authority.** This is the
one binding refinement worth over-stating, because the naive design (the
grant supplies authority *instead of* deferring to the principal cache) is
wrong and must not be reintroduced:

> effective permissions = the principal's *current* permissions ∩ the
> grant

Concretely, `authorization.get_principal_permissions` computes the same
group-derived permission set it always has — unchanged for a JWT or an
identity PAT — and, only when `Principal.permission_grant` is not `None`,
intersects that set with the grant before returning it. Two consequences
fall out of intersecting rather than substituting:

1. **The kill switch survives.** If a grant conferred authority
   independently of the principal cache, minting a permission PAT with
   `read_data` and later being removed from the ATLAS group would leave
   that PAT fully functional — reintroducing exactly the staleness problem
   snapshotting groups into a PAT was rejected for (see "Open design gap"
   in issue maniaclab/af-mcp-platform#144). Intersecting means removing a Keycloak group still kills
   every credential the user holds, of any type, within one principal-cache
   refresh interval — a permission PAT included.
2. **Escalation is structurally impossible, not merely validated against.**
   A user cannot mint (or otherwise come to hold) a permission PAT granting
   more than they currently hold, because the intersection can never exceed
   the group-derived set above, regardless of what the grant itself
   contains. `POST /v1/tokens`' `permissions` field is still validated as a
   subset of the caller's permissions at mint time (`MintTokenRequest
   .permissions`, `api/tokens.py`) — but purely for a clear, immediate
   error naming the offending permissions. That check is advisory only and
   is never the only thing standing between a caller and extra access:
   enforcement is the intersection above, on every request, and does not
   consult whether mint-time validation ever ran.

Semantics, stated plainly: *this token may use at most these permissions,
and only while its owner still currently holds them.* A permission PAT is
an identity PAT plus a narrowing filter — it still requires the same
principal-cache lookup an identity PAT does (see "Authorization is an
attribute of the principal, not the token" above); a permission PAT is not
a way to avoid that dependency, because the kill switch it preserves is
exactly what that lookup provides.

**Minting one.** `POST /v1/tokens` accepts an optional `permissions` field
— a list of permission names. Omitted (`None`, the default) mints an
ordinary identity PAT, unchanged from every PAT minted before this field
existed. A non-`None` value (including `[]`, a token scoped to nothing)
mints a permission PAT; the response's and every subsequent `GET
/v1/tokens` row's `permission_grant` field is `null` for an identity PAT or
the sorted list of granted permission names otherwise. The portal's mint
dialog (`TokensPage.vue`) offers this as an opt-in "Restrict permissions"
checkbox that, when checked, lists the caller's *current* permissions
(`GET /v1/permissions`) as choices — never a static or cached list, since
a stale choice list would misrepresent what the resulting grant could
possibly enforce. The token list shows each row's scope via
`tokenDisplay.ts`'s `permissionGrantLabel()`: "Full account access" for an
identity PAT, or the comma-joined permission names for a permission PAT.

**When to prefer one.** An identity PAT remains the right default for a
human's own interactive tooling (Claude Desktop, a personal script) — its
authority tracks whatever the human is currently entitled to, with no
extra bookkeeping. A permission PAT is the better choice for **CI and
long-lived automation** specifically because it is least-privilege: a
credential checked into a pipeline or left running unattended should hold
only the permission it actually exercises, so that a leak exposes the
narrowest possible blast radius — and because the grant can never exceed
what its owner (the human or service account that minted it) currently
holds, rotating that owner's group membership continues to bound every
permission PAT they've ever minted, not just their own interactive access.

**Audit.** A denied tool call's audit record (`AuditRecord
.permission_grant`, written by `mcp/middleware/authorization_mw
.py`) carries the calling PAT's effective permission grant when it has
one — `null` for a JWT or an identity PAT. This is what lets an admin
reading a denial tell "the principal doesn't hold this permission at all"
(grant is `null`, or the permission is missing from a non-`null` grant that
still wouldn't have covered it) apart from "the principal holds it, but
this particular PAT is scoped away from it" (the grant is a non-`null` list
that omits the denied permission) — two very different remediation stories
that a bare denial reason can't distinguish on its own.

## Auth-edge decision

The shared oauth2-proxy (`provider = "keycloak-oidc"`, v7.6.0) validates a
Bearer's `aud` claim against its own `client_id`, not the broker's
audience — so mcpHost's ForwardAuth gate 302'd every Bearer request,
including Claude Desktop's, instead of letting it reach the broker's own
JWT validator:

```
$ curl -sS -o /dev/null -w "HTTP %{http_code}\nLocation: %{redirect_url}\n" https://mcp.example.org/mcp/
HTTP 302
Location: https://oauth2-proxy.example.org/oauth2/sign_in?rd=%2Fmcp%2F
```

Phase A (`ingress-mcp.yaml` / `ingress-portal.yaml` split) removed the
oauth2-proxy annotations from mcpHost so the broker validates Bearers
itself there. Phase B (this doc's [Portal auth](#portal-auth-oidc-public-client)
section) carries the same fix to portalHost: `/v1` and `/mcp` move to a
separate `ingress-portal-api.yaml` with no oauth2-proxy annotations, and the
portal SPA obtains its own `aud=mcp-gateway` Bearer instead of relying on a
cookie oauth2-proxy never actually forwarded as a header anyway. Phase C
removed oauth2-proxy from the portal's authenticated pages too, once
`Base.astro`'s client-side `getUser()`-or-`login()` guard was confirmed to
cover the same "no valid session → redirect to Keycloak" case on its own —
see [Portal auth](#portal-auth-oidc-public-client) above. No ForwardAuth
proxy is left anywhere in this platform's request path.
