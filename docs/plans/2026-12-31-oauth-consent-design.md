# MCP OAuth consent and client authorizations: design

Status: agreed with Giordon on 2026-12-31. Target release: v0.23.0 (Added +
BREAKING).

## Problem

An external security review of v0.22.1 rated one finding HIGH: the MCP
OAuth bootstrap (`broker/src/af_mcp_broker/api/mcp_oauth.py`) mints a PAT for
any client that hosts a client ID metadata document (CIMD), with no user
consent. The broker redirects to Keycloak through its own confidential login
client (`broker.tokenMint`); when the user already has a Keycloak session,
that login is silent, so one crafted link gives the link's author a 90-day
PAT that acts as the user on `/mcp`. Keycloak's own "consent required" does
not fix this: Keycloak sees only the broker, never the MCP client, and it
remembers the consent after the first approval.

## Decisions

1. The consent screen is a **portal page**. The broker's own Keycloak login
   leg is removed: the callback route, the MCP nonce cookie, id_token
   verification, the separate `mcp-gateway` audience check in the callback,
   the `TOKEN_MINT_CLIENT_*` settings and the `broker.tokenMint` chart values
   (BREAKING). The consent API is ordinary JWT-authenticated `/v1`, so the
   audience check and `require_platform_member` apply unchanged.
2. Approvals are **stored** per `(subject, client_id)` and the screen is
   **always shown**, pre-filled from the stored approval on a repeat.
3. On a first approval every permission the user currently holds is checked,
   saved as an **explicit list** (a permission PAT), never an identity PAT;
   state-changing permissions are marked. Expiry defaults to
   `pat_default_expiry_days`; never-expiring is not offered.
4. An optional operator allowlist, `broker.mcpOAuth.allowedClientIds` (empty
   = any client), refuses unlisted clients before the CIMD fetch.
5. No interim mitigation in production; this release is the fix.

Relation to #710 (Claude auto-connect, `jwt-bearer` ID-JAG): the stored
approval is what a future assertion grant checks. Auto-connect would be
honored only when an approval exists for `(subject, client_id)`, and its PAT
would take that approval's permissions and expiry. Out of scope here; the
data model must not preclude it.

## Flow

```text
MCP client --GET /v1/oauth/authorize--> broker
  allowedClientIds (if set) -> CIMD fetch -> redirect_uri match
  -> response_type / PKCE checks (errors redirect to the client, as today)
  -> consent ticket = encrypt({ticket_id, client_id, client_name,
       redirect_uri, mcp_state, code_challenge, iat, exp = iat + 600})
broker --302--> https://<hosts.portal>/authorize/?ticket=<ticket>

portal /authorize: portal OIDC login if needed, then
  GET /v1/oauth/consent?ticket=<ticket>          (Keycloak JWT)
user: Approve (permissions, expiry) or Deny
  POST /v1/oauth/consent                          (Keycloak JWT)
  <- {redirect_url}; the portal navigates there

MCP client --POST /v1/oauth/token--> broker (checks unchanged)
  -> permission PAT, chosen expiry, client_id recorded
```

The ticket carries no user identity: the user is bound only at
`POST /v1/oauth/consent`, by the JWT. The ticket is encrypted with the
existing `BROKER_STATE_KEY` Fernet cipher (`oauth_state.py`), and is single
use: the POST bumps a `shared_state` marker on `ticket_id`, as
`mcp_auth_codes.py` does for codes, and fails closed when the shared store
is unavailable.

The broker learns the portal origin from the value the chart already renders
from `hosts.portal` (`charts/af-mcp-platform/templates/_helpers.tpl`).

## API contract (W1-broker implements, W1-portal consumes)

All routes below require a Keycloak JWT (`keycloak_dependency`); a PAT is
never accepted on `/v1`.

### `GET /v1/oauth/consent?ticket=<ticket>`

200:

```json
{
  "client_id": "https://claude.ai/oauth/claude-code-client-metadata",
  "client_id_host": "claude.ai",
  "client_name": "Claude Code",
  "redirect_uri": "http://localhost:53412/callback",
  "redirect_host": "localhost",
  "redirect_is_loopback": true,
  "redirect_host_matches_client": false,
  "available_permissions": [
    {"permission": "rucio:read", "...": "same shape as GET /v1/permissions"}
  ],
  "previous_approval": null,
  "default_expires_in_days": 90,
  "max_expires_in_days": 90,
  "default_token_name": "Claude Code",
  "expires_at": "2026-12-31T21:10:00Z"
}
```

`previous_approval`, when present:
`{"permissions": [...], "expires_in_days": 30, "approved_at": "<ISO 8601>"}`.
`client_name` may be null. `default_token_name` is the PAT name the form
starts with: `client_name` when none of the caller's live PATs has it
(ignoring case), else null, and the PAT then gets the dated default. 400 `{"detail": ...}` for an invalid, expired or
already-used ticket, or for a client no longer in `allowedClientIds`; 403
for a non-member (existing behavior).

### `POST /v1/oauth/consent`

Request: `{"ticket": "...", "decision": "approve" | "deny",
"permissions": ["..."], "expires_in_days": 30, "name": "...", "note": "..."}`;
`permissions` and `expires_in_days` are required for `approve` and ignored for
`deny`. `name` and `note` are optional, limited as in `POST /v1/tokens` (422
past 200 and 256 characters), and ignored for `deny`; blank or absent, the PAT
gets the default name and the automatic note. A `name` that one of the
caller's live PATs has, ignoring case, is a 409 `Token name '<name>' is
already in use.` and the ticket is not consumed. The auth code carries the
name and note to `/v1/oauth/token`; a name another PAT took in between falls
back to the dated default.
`permissions` must be non-empty and a subset of the caller's current
permissions (400 naming the offending permission, as `POST /v1/tokens`);
`expires_in_days` is between 1 and `pat_default_expiry_days`.

200: `{"redirect_url": "<redirect_uri>?code=...&state=..."}` for approve;
`{"redirect_url": "<redirect_uri>?error=access_denied&state=..."}` for deny.
The ticket is consumed in both cases. Approve also upserts the stored
approval.

### `GET /v1/oauth/authorizations`

200: `{"authorizations": [{"client_id", "client_id_host", "client_name",
"permissions", "expires_in_days", "approved_at", "live_token_count"}]}`.

### `DELETE /v1/oauth/authorizations/{client_id}`

`client_id` URL-encoded. Deletes the approval and revokes every live PAT of
the caller whose `client_id` matches. 200:
`{"client_id": "...", "revoked_token_count": N}`; 404 when no approval
exists.

Admin equivalents follow the existing admin token routes' permission table
(`platform:users:read` to list another user's, the existing token-revocation
permission to delete).

## Data

`ClientAuthorization` (new), stored through the token registry's backend
selection (`TOKEN_REGISTRY_BACKEND`: `in_memory` or `vault`), keyed by
`(subject, client_id)`: `subject`, `client_id` (full CIMD URL), `client_name`
(self-declared, at approval time), `permissions` (frozenset), `expires_in_days`,
`approved_at`. A repeat approval overwrites it.

`TokenRecord` gains `client_id: str | None` (None for portal-minted PATs and
for bootstrap PATs minted before this release, which have no such field).

The MCP auth code (`mcp_auth_codes.py`) gains `permissions`,
`expires_in_days`, `token_name` and `token_note`;
`TokenService.mint_for_client` takes `client_id`, `permissions`,
`expires_in_days`, `name` and `note` and mints a permission PAT with them.

## Consent screen (portal `/authorize`)

- Heading "Authorize <client_name>" with "(self-declared name)"; the
  `client_id` host is the prominent identity, the full URL in a disclosure.
- "After you approve, you return to <redirect host>." A warning when the
  redirect host is neither the `client_id` host nor a loopback address.
- "You have not authorized this app before", or "Previously approved on
  <date>" with the form pre-filled.
- The permission picker is extracted from `MintTokenDialog.vue` into one
  shared component used by both. First approval: everything checked,
  state-changing permissions marked.
- Expiry selector; Approve is disabled with no permission checked; Deny
  returns `access_denied`. Nothing submits automatically.
- Expired or used ticket: "This request expired; start again from your
  app." Non-member: the existing `NoAccessScreen`.
- The page keeps the portal's `frame-ancestors 'none'` header (tested).
- The portal's post-login return path is validated to same-origin relative
  paths only (the review's LOW finding; this flow depends on it).

The Tokens page gains a "Connected apps" section: name, `client_id` host,
permissions, approved date, live PAT count, and "Revoke app". The token list
shows "minted by <client>" for PATs with a `client_id`.

## CIMD fetch hardening

- Resolve DNS once, check the address, and connect to that address with the
  original host for SNI and `Host`, so the address check and the fetch see
  the same IP.
- Stream the body and abort past the 64 KB limit.
- Cache a fetched document for 5 minutes per `client_id`.
- Rate-limit `/v1/oauth/authorize` per `client_id` host through the existing
  shared-state limiter.

## Logging and audit

New events: `mcp_oauth.consent.approved`, `mcp_oauth.consent.denied`,
`client_authorization.revoked` (fields `subject`, `client_id`, and for
approval `permission_count` and `expires_in_days`). `mcp_oauth.pat_minted` and the `token.minted`
audit line gain `client_id`. The removed events `mcp_oauth.keycloak_login_succeeded`,
`mcp_oauth.keycloak_login_failed`, `mcp_oauth.keycloak_token_exchange_failed`
and `mcp_oauth.bootstrap_not_entitled` are listed as removed in
`docs/deployment-runbook.md` ("Renamed log and audit fields").

## Tests

- Unit: ticket encrypt/decrypt/expiry; `ClientAuthorization` store on both
  backends; allowlist matching; CIMD address pinning and streaming cap;
  `TokenRecord.client_id` decoding of a record without the field.
- Integration: authorize -> consent GET -> approve -> token -> the permission
  PAT is enforced on `/mcp`; deny; replayed ticket; expired ticket; another
  user's JWT; non-member; allowlist refusal; permission not held; revoking
  an app revokes its PATs; the removed callback route answers 404.
- Portal: Vitest for the consent page, the shared picker and Connected apps.
- E2E: a live Claude Code connection against the reference deployment after
  rollout.

## Release and rollout

v0.23.0. Changelog upgrade steps: remove `broker.tokenMint.*`; optionally set
`broker.mcpOAuth.allowedClientIds`; after the upgrade, delete the Keycloak
login client and its Secret. Existing PATs keep working. Production: one
flux change (drop `tokenMint`, set `allowedClientIds` to the Claude
clients' metadata URLs), live E2E, then delete the Keycloak login client.

## Out of scope (separate issues)

#710 assertion grants; offboarding sweep of stored user secrets; per-backend
narrowing of brokered upstream tokens; durable shipping of broker and
ingress logs (the bootstrap look-back could see only about 28 hours).
