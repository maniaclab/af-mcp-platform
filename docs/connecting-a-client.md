# Connecting a Client

How to point an MCP client at an AF broker and get real AF tools (Rucio,
AMI, ...) inside it. Examples below use a placeholder deployment
(`https://mcp.example.org/mcp`) as the concrete worked example —
connecting to another facility's deployment follows the same flow against
that facility's own broker hostname and Keycloak realm. This page covers the
client side; see [Architecture](architecture.md) for how the broker itself
authenticates, authorizes, and brokers credentials for every call, and
[Authentication](auth.md) for the full credential chain.

## Prerequisites

Before a tool call succeeds, three things have to be true, in order:

1. **You have an AF account** that can obtain an `aud=mcp-gateway` access
   token from AF Keycloak's `connect` realm. This is the same login the
   portal (`mcp-portal.example.org`) uses.
2. **Your Keycloak group membership grants the permission the tool's
   backend requires** (e.g. Rucio tools require `read_data`). Permissions
   come from your Keycloak groups, which the broker looks up in the
   facility's user directory (not from claims on your token), via
   `policy.yaml`'s `group_permissions` — see
   [Authorization](architecture.md#2-authorization).
   Missing this means the tool is invisible in `tools/list`, not just
   denied at call time (see [Errors](#errors-youll-see) below).
3. **For backends that need your own credential** (`auth_type: bearer` in
   `services.yaml` — Rucio is the Phase 1 example), **you've linked that
   identity provider from the portal's Identities page**
   (`mcp-portal.example.org/identities/`). Without this, the tool is
   visible in `tools/list` (entitlement filtering only checks the
   permission, not linkage) but fails at call time with a "not linked"
   error.

## Getting a bearer token

Every MCP client presents its own `aud=mcp-gateway` bearer token directly —
there is no ForwardAuth proxy in front of `/mcp` (see
[Architecture](architecture.md)). There are now two ways to get one:

- **OAuth discovery (recommended)** — a client that speaks the MCP
  authorization spec bootstraps its own credential with no manual step at
  all. Point it at the server URL with no header/token configured; the
  first request 401s, the client discovers the broker's own
  `/v1/oauth/authorize`/`/v1/oauth/token` (RFC 9728 + RFC 8414 metadata,
  `client_id_metadata_document_supported: true` — see
  [MCP OAuth discovery + PAT bootstrap](auth.md#mcp-oauth-discovery-pat-bootstrap-issue-140)
  for the full mechanism), opens your browser to a real Keycloak login, and
  comes back with a working PAT it stores itself. This is now the default
  path for any interactive client below that supports it.
- **A manually minted PAT** — for CI, scripts, and clients that cannot do
  OAuth (no browser to open, or a client too old to implement the spec).
  Mint one at
  [`mcp-portal.example.org/tokens`](https://mcp-portal.example.org/tokens/)
  and paste it into your client's configuration once (see
  [Programmatic client bootstrap](auth.md#programmatic-client-bootstrap) for
  what that page's mint/list/revoke endpoints actually do, including the
  remaining known limitations and how revocation is enforced). The token's
  value is shown exactly once at mint time — if you lose it, revoke it from
  the portal and mint a new one, rather than trying to retrieve it again.

Either way, the resulting PAT behaves identically once you have it — same
`mcp_pat_…` shape, same `/tokens` list entry, same revocation. The sections
below say which path each client uses.

## Minting a token from the command line

Once you have one `aud=mcp-gateway` bearer (e.g. copied out of a logged-in
portal session), you can mint further tokens without going back to the
browser — handy for CI or scripts that need to rotate their own short-lived
token. The `/tokens` page has a copy-paste "Use from the command line"
section with these exact snippets pre-filled with your broker's origin; this
is the same request:

```bash
read -s -p "Bearer token: " MCP_BEARER_TOKEN
export MCP_BEARER_TOKEN

curl -sS -X POST "https://mcp.example.org/v1/tokens" \
  -H "Authorization: Bearer $MCP_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "my-laptop", "note": "optional free-text note"}'
```

`name` and `note` are both optional (see
[Programmatic client bootstrap](auth.md#programmatic-client-bootstrap)). The
response's `token` field is shown exactly once — the broker never returns a
minted token's value again.

**Only tokens minted this way — through `POST /v1/tokens` — show up in the
portal's `/tokens` list** (name, expiry, revoke). A token obtained directly
from Keycloak (e.g. a local PKCE script) is a perfectly valid `aud=mcp-gateway`
bearer, but the broker never saw it minted, so it has no metadata to list or
revoke there; see the [Programmatic client bootstrap](auth.md#programmatic-client-bootstrap)
known limitations for why.

### What the token endpoints do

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
   registry. The registry itself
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

### Permission PATs

A permission PAT carries a grant that restricts it to a subset of your
permissions (see [Permission PATs](auth.md#permission-pats-issue-144-step-4)).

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

## Claude (Claude.ai, Claude Desktop)

Add a custom connector with just the server URL — no header, no token:

1. Go to **Settings > Connectors > Add custom connector**.
2. Enter the server URL: `https://mcp.example.org/mcp/` (note the
   trailing slash — see [Errors](#errors-youll-see)).
3. Click **Add**, then enable the connector for your conversation via the
   "+" button's Connectors menu.

The first call triggers OAuth discovery: Claude opens a browser window to
Keycloak's login, and on success stores the resulting PAT itself — you never
see or handle the token directly. If your client predates OAuth support (or
the "custom connectors" feature isn't available to you yet), fall back to a
static bearer via **Request headers** instead:

- Name: `Authorization`
- Value: `Bearer <your-token>` — include the literal word `Bearer` and the
  space; Claude sends the value exactly as entered, with no scheme
  prepended.
- Mark it **Required**.

Claude stores either credential securely and does not display it again.

## Claude Code

```bash
claude mcp add --transport http atlas-af https://mcp.example.org/mcp/
```

No `--header` needed. The first tool call 401s, Claude Code discovers the
broker's OAuth metadata, and opens your browser to complete the Keycloak
login — the PAT it gets back is stored for you, not printed to the
terminal.

Equivalent JSON (`.mcp.json` for project scope, `~/.claude.json` for user
scope via `claude mcp add --scope user ...`):

```json
{
  "mcpServers": {
    "atlas-af": {
      "type": "http",
      "url": "https://mcp.example.org/mcp/"
    }
  }
}
```

If you'd rather skip the browser step entirely (e.g. a headless environment
with no way to open one), mint a PAT from the portal and wire it in as a
static header instead, the same way as before:

```bash
read -s -p "Bearer token: " MCP_BEARER_TOKEN
export MCP_BEARER_TOKEN

claude mcp add --transport http atlas-af https://mcp.example.org/mcp/ \
  --header "Authorization: Bearer $MCP_BEARER_TOKEN"
```

Claude Code expands `${MCP_BEARER_TOKEN}` from the environment at connect
time — the token itself never needs to be written into the JSON file.

## Any other MCP-over-HTTP client

The pattern is the same everywhere: HTTP (or SSE) transport, pointed at
`https://mcp.example.org/mcp/`. A client built on an MCP SDK with OAuth
support (e.g. the Python or TypeScript `mcp` SDKs' own client auth helpers)
needs nothing else configured — it follows the same discovery-then-login
sequence described above on its own. A client without that support still
needs an explicit `Authorization: Bearer <token>` header on every request,
using a PAT minted from the portal or the command line above. This is
exactly what `broker/tests/e2e/test_mcp_flow.py` does via the `fastmcp`
Python client (bearer-header path, not OAuth discovery) — read it for a
minimal working example, or run it directly to sanity-check your own token
before wiring up a client:

```bash
read -s -p "Bearer token: " MCP_BEARER_TOKEN
export MCP_BEARER_TOKEN
E2E_BROKER_URL=https://mcp.example.org pixi run test-e2e
```

## What tools you should expect to see

`tools/list` is entitlement-filtered: you only see tools for backends whose
`required_permission` your Keycloak groups grant (see
[Authorization](architecture.md#2-authorization)). Tool names are
namespaced by backend prefix (`<prefix>_<toolname>`), except where a
backend already self-prefixes its own tools (rucio-mcp ships
`rucio_list_dids`, `rucio_whoami`, etc. — namespacing it again would double
up into `rucio_rucio_*`, so its `services.yaml` entry opts out via
`apply_namespace: false`). Either way, every tool you see starts with its
backend's prefix, e.g. `rucio_whoami`.

## Diagnosing tool problems yourself

The broker exposes these tools directly on the aggregator, named with the
reserved `af_` prefix so a backend can never shadow them (see
[Architecture](architecture.md)). They need no permission and stay visible
and callable for every authenticated caller no matter what's broken
elsewhere — that's the point: they answer "why" when a tool is missing or a
call fails, without needing anything else to be working first.

| Tool | Call it when |
|---|---|
| `af_whoami` | A call fails with a permission error, to see your own subject, groups, and effective permissions. |
| `af_list_identities` | A call fails with a "not linked" error, or a backend's tools are missing/non-functional, to see which identity provider it needs and whether you've linked it. |
| `af_list_mcp_servers` | An expected tool is missing from `tools/list`, or a call fails for a reason that isn't an obviously bad argument — lists every backend, its tool prefix, the identity provider it depends on, and a short reason if it's unavailable. A `link_required` service also carries `link_state`: `not_linked` (never linked) or `rejected` (linked, but the service rejected the stored credential, so re-link it). A `permission_required` service carries `granting_groups` (the groups whose membership grants it); every service carries `docs_url`, a link to where it is described. |
| `af_link_identity` | A call fails with a "not linked" error, or `af_list_identities` shows `linked: false` for a provider a backend needs — returns the exact portal URL to visit to link (or re-link) that identity provider. |
| `af_search_tools` | You need a tool but don't know its name — `query` (keywords) and `limit` (1–50, default 10) return the best matches among the tools you are entitled to, each with its service, one-line summary, and annotations. Ranked: exact name, then every word in the name, then description/title/tags; ties by name. A tool you lack permission for never appears. Read-only; served from the cached tool listing. |
| `af_rate_limits` | Before a large batch of state-changing calls, or after a "Rate limit ... exceeded" error — returns the call limits that apply to you (`action_type` and/or tool glob, `limit` per `window_seconds`), your `used` count and `resets_in_seconds` for each, and up to 20 of your tools each limit covers. A one-line `summary` comes first; `note` says what to do when there are no limits or usage could not be read. Counts are yours alone. Read-only. |

An MCP client that lets you invoke tools directly (or an LLM using the
broker through you) can call these the same way as any other tool — no
extra setup, since they don't proxy to a backend at all.

## Your rate limits

An operator can cap how often you call some tools (see
[Tool rate limits](auth.md#tool-rate-limits)).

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

## What the catalog says about a service

The catalog (`GET /v1/catalog`, `af_list_mcp_servers`) tells a rejected
credential apart from one that was never linked, by asking the provider
(`CredentialProvider.is_rejected()`, true only for a stored `rejected_at`):

| State of the caller's credential | `status` | `link_state` |
|---|---|---|
| nothing stored | `link_required` ("Link your identity…") | `not_linked` |
| stored, `rejected_at` set | `link_required` ("Your linked credential was rejected. Re-link your identity…") | `rejected` |
| stored, usable (including after a refresh that fixed a 401, or an AS outage during the refresh) | `available` | `null` |

For a provider with `tracks_rejection` (`OAuth21Provider`) the stored
credential alone decides this. The caller's recorded `unauthorized` listing
failure (see [Catalog status and listing failures](architecture.md#catalog-status-and-listing-failures))
is ignored for it, because the credential may have been refreshed or re-linked
since that 401. Re-linking therefore clears `rejected` at once; no listing
needs to succeed first. The listing itself is not negative-cached after an
injected-credential 401, so a re-linked caller's next `tools/list` already
carries the new token. A caller whose listing was cached as a different
failure (for example `not_linked`, while the credential was rejected) can
still wait out that entry's 30 s negative-cache window
(`_NEGATIVE_LIST_CACHE_TTL_SECONDS`), because linking does not invalidate the
per-caller listing cache (issue #355).
`GET /v1/identities` (and `af_list_identities`) report `linked: false` for a
rejected credential, as `linked` keeps meaning "has a usable credential", and
add `rejected: true` for it: true only for a provider with `tracks_rejection`
whose `is_rejected()` is true, false everywhere else. The portal's Identities
page shows that identity as "Credential rejected" with a re-link action, the
same way its Services page does.

A `/mcp` tool call by such a caller gets the catalog's re-link sentence
("Your linked credential was rejected. Re-link your identity…") plus the
portal link, not the generic "not linked" error, and the elicitation offered
to a capable client says the same.

This is what ends a token with no expiry, so the MCP server must answer
HTTP 401 when the AS rejects the bearer. See
[Adding a Service](mcp-design.md#backends-must-reject-a-bad-bearer-with-http-401).

---

## Errors you'll see

These are the exact strings the aggregator raises (see
`broker/src/af_mcp_broker/mcp/aggregator.py` and
`mcp/middleware/authorization_mw.py`) — a client that surfaces raw MCP tool
errors to you will show one of these verbatim:

| Situation | What you'll see |
|---|---|
| No `Authorization` header sent at all | `Missing Authorization: Bearer <token> header` |
| Token invalid, expired, or wrong audience | `Invalid or expired token` |
| Tool call denied (permission missing) | `Authorization denied: target '<service>' requires permission '<permission>'. Granted by membership in: <groups>.` (the last sentence is omitted when no group grants the permission) |
| Tool name doesn't match any backend | `No service registered for tool '<name>'` |
| Bearer backend, not linked | ``<ProviderClassName> not linked. Visit <portal-identities-link> to connect it, or call `af_link_identity` (provider="<alias>") to get this link. Call `af_list_identities` to see which identity provider this service needs, or `af_list_mcp_servers` for this service's current status.`` (e.g. `OAuth21Provider not linked...` for rucio-mcp-escape) |
| Bearer backend, linked credential rejected | `Your linked credential was rejected. Re-link your identity. ...` followed by the portal Identities link; `af_list_identities` shows `linked: false, rejected: true` for it |
| x509 backend needs unlock | `Credential unlock required. Visit the portal: <portal-url>/v1/x509/proxy` |
| x509 backend, no proxy minted yet | The backend's own tool error surfaces the redeem 404: `No valid x509/VOMS proxy is cached for this account — mint one at the AF portal and retry.` |
| Backend unreachable / times out | A clean MCP tool error naming the failure, never a raw traceback or the backend's HTTP body |

A tool you lack the permission for won't appear in `tools/list` at all
(entitlement filtering, not an error) — it isn't visible-but-denied the way
the "not linked" case is. If a tool you expect is missing, call
`af_list_mcp_servers` (see [above](#diagnosing-tool-problems-yourself)) or
check `GET /v1/permissions` on the broker (or the portal's Services page)
before assuming your token is broken.

**Trailing slash**: point clients at `/mcp/` (trailing slash). Whether a
client that only supports a bare `/mcp` (no trailing slash) works depends
on how it handles the redirect Starlette's `Mount` issues — this is
pending live verification.

## Usage and tracing

Once connected, you can see how much context your tool calls injected (estimated tokens,
via `GET /v1/usage` or the portal's overview page) and, if
your client instruments itself with OpenTelemetry, join the broker's spans
to your own traces — both are covered below.

### Self-service usage: `GET /v1/usage`

Every user can query their own usage — and nobody else's: the subject
comes from the authenticated principal, never from a parameter. Like all
of `/v1`, the endpoint takes a Keycloak JWT (`aud=mcp-gateway`), not a
PAT.

Query parameters:

- `days` — trailing window in UTC calendar days, today inclusive
  (`1..365`, default `30`; `days=1` is just today).

```bash
read -s -p "Bearer token: " MCP_BEARER_TOKEN
export MCP_BEARER_TOKEN

curl -sS "https://mcp.example.org/v1/usage?days=7" \
  -H "Authorization: Bearer $MCP_BEARER_TOKEN"
```

Trimmed response:

```json
{
  "subject": "f1b0…",
  "window_days": 7,
  "totals": {
    "calls": 42,
    "errors": 1,
    "duration_ms": 91834.2,
    "result_bytes": 1048576,
    "result_tokens_est": 262144
  },
  "by_service": [
    {
      "service": "rucio-mcp",
      "calls": 30,
      "errors": 0,
      "result_bytes": 917504,
      "result_tokens_est": 229376
    }
  ],
  "by_day": [
    { "date": "2026-08-24", "calls": 42, "result_tokens_est": 262144 }
  ],
  "by_content_type": [
    { "content_type": "image", "blocks": 3, "bytes": 786432, "tokens_est": 1242 },
    { "content_type": "text", "blocks": 39, "bytes": 262144, "tokens_est": 260902 }
  ]
}
```

**Honesty caveats**: token counts are ESTIMATES of what tool results add to
the LLM client's context, not provider-reported usage and not the user's full
token volume. The full rules
are in [How token counts are estimated](observability.md#how-token-counts-are-estimated); the
endpoint's own description and the `af_usage` tool description state the same
rules.

`by_content_type` is the same sums split per content type. Calls recorded
without a breakdown (unmeasured, or written by a replica older than the
breakdown) are in `totals` but in no `by_content_type` entry, so the entries
can sum to less than the totals, never to more.

An MCP client doesn't need to leave the MCP surface for this: the
broker-native `af_usage` method (alongside `af_whoami` and the builtin
`gateway_service` service's other methods) returns the same payload — totals,
`by_service`, `by_day` — for the calling principal, with the same
`days` parameter and the same honesty caveats in its tool
description, so the LLM can relay them.

`af_*` calls are themselves audited and metered like every other call
(service `gateway_service` in audit lines, usage rows, and metric labels — issue
maniaclab/af-mcp-platform#240), so they show up in this data too. In particular `af_usage` meters
itself: each call to it appears as one `gateway_service` call in the next usage
window it reports — accepted and deliberately visible.

The portal shows the same numbers as a usage card on its overview page
(`mcp-portal.example.org/overview/`), labeled with the same estimate
caveat, and in full — window selector, per-service table, daily activity —
on its Usage page (`mcp-portal.example.org/usage/`), which also splits tokens
by content type (`by_content_type`) and shows calls recorded without a
breakdown as an "Unattributed" row, so the rows always add up to the totals.

### Users: joining your own traces

If your client instruments itself with OpenTelemetry, its trace does not
stop at the broker: a W3C `traceparent` sent inside the MCP request's
`_meta` (SEP-414 — see
[the tracing design](architecture.md#distributed-tracing-opentelemetry))
becomes the remote parent of the broker's `tools/call` span, and an
instrumented backend MCP server continues the same trace.

With the fastmcp Python client (3.4.4+) this is automatic — no manual
`_meta` plumbing. `Client.call_tool` injects the current span context into
`_meta` whenever a span is active and an OTel SDK is configured
(`fastmcp.telemetry.inject_trace_context`; with no SDK installed it
no-ops). A minimal traced script:

```python
import asyncio
import os

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

# Exports to your own collector -- reads OTEL_EXPORTER_OTLP_ENDPOINT.
provider = TracerProvider()
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(provider)
tracer = trace.get_tracer("my-agent")

async def main() -> None:
    transport = StreamableHttpTransport(
        "https://mcp.example.org/mcp/",
        headers={"Authorization": f"Bearer {os.environ['MCP_BEARER_TOKEN']}"},
    )
    async with Client(transport) as client:
        with tracer.start_as_current_span("my-analysis-step"):
            # The client injects the active span's traceparent into _meta;
            # the broker's spans (and an instrumented backend's) join this trace.
            await client.call_tool("rucio_whoami", {})

asyncio.run(main())
```

## See also

- [Architecture](architecture.md) — the full request path from your bearer
  token to a backend MCP server.
- [Observability](observability.md) — checking your own usage and tracing
  your own agent's tool calls.
- [Authentication](auth.md) — how identity providers, IAM-brokered tokens,
  and x509/VOMS proxies work.
- The portal's [Identities page](https://mcp-portal.example.org/identities/)
  — link the accounts your tool calls need credentials for.
