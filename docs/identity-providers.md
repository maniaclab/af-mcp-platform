# Identity Providers

This page is the operator reference for `broker.identityProviders`: the identity-provider types, how to add one, what each needs at boot, and how long the credentials they broker live.

## Adding a new Identity Provider

If your new service needs its own credential-linking flow (rather than
reusing one already configured), add an entry to `broker.identityProviders`
in your HelmRelease values. Each entry's `alias` doubles as the id shown on
the portal's Identities page — no separate mapping to keep in sync.

- **`type: oauth21-direct`** — use this when the service is itself an OAuth
  2.1 authorization server (e.g. rucio-mcp). No Keycloak IdP configuration
  is needed at all; the broker is a direct OAuth 2.1 client via its own
  CIMD document (`GET /.well-known/cimd`). Also requires
  `broker.publicOrigin` to be set to the portal's origin (see below) — the
  broker refuses to start otherwise. See
  [Worked example: one rucio-mcp per site](adding-a-service.md#worked-example-one-rucio-mcp-per-site) for a concrete, deployed
  worked example of this provider type (one entry per Rucio site).

  ```yaml
  broker:
    publicOrigin: "https://mcp-portal.example.org"
    identityProviders:
      - type: oauth21-direct
        alias: my-service-oauth
        targets: ["my-new-service"]
        authorizationEndpoint: "https://my-new-service.example/authorize"
        tokenEndpoint: "https://my-new-service.example/token"
        issuer: "https://my-new-service.example"
        displayName: "My New Service"
        enables: "Access to my-new-service on your behalf"
  ```

  `broker.publicOrigin` is the canonical origin (scheme + host, no trailing
  slash) every OAuth 2.1 URL the broker constructs itself is built from: the
  `redirect_uri` it sends to the service's authorization server, and every
  `redirect_uris` entry in the CIMD document above. Register the service's
  authorization server client with exactly
  `<publicOrigin>/v1/oauth/callback/<alias>` as its redirect_uri whitelist
  entry (or point it at the CIMD document, which advertises the same URL).

  If the authorization server only accepts pre-registered clients (e.g.
  JupyterHub), see
  [Confidential oauth21-direct clients](#confidential-oauth21-direct-clients)
  below.

- **`type: keycloak-brokered`** — use this when the service is (or can be
  registered as) an OIDC identity provider. This *does* require configuring
  the service as an Identity Provider in Keycloak (Settings → Identity
  Providers), with "Store Tokens" and "Stored Tokens Readable" both on, plus
  the `read-token` client role from Keycloak's `broker` client granted to
  callers (see `docs/auth.md`).

  ```yaml
  broker:
    identityProviders:
      - type: keycloak-brokered
        alias: my-service-oidc
        targets: ["my-new-service"]
        displayName: "My New Service"
        enables: "Access to my-new-service on your behalf"
  ```

- **`type: x509`** — use this when the service's real credential is a VOMS
  proxy (e.g. ami-mcp). Unlike the two types above, delivery is
  **service-side redemption, not header injection**: the aggregator injects
  only an AF Broker Identity Token, and the service redeems the caller's
  proxy itself via `POST /v1/credentials/x509/redeem` (issue maniaclab/af-mcp-platform#112's wire
  format — proxy PEM material never transits the aggregator). The service
  must also be marked `auth_type: x509` in the aggregator service list
  (Step 1); the broker refuses to start when the entry's `targets` and the
  `auth_type: x509` services drift in either direction — including when a
  service has no explicit entry at all, since there is no synthesized
  fallback. The entry's `serviceUrl` (the voms-token-service base URL) is
  required, as are the broker signing key
  (`broker.identityToken.existingSigningKeySecret`) and the shared Vault
  connection (`broker.oauth21.tokenStore.vault`) — see
  [Worked example: an x509 backend](adding-a-service.md#worked-example-an-x509-backend-ami-mcp).

  ```yaml
  broker:
    identityProviders:
      - type: x509
        alias: x509
        targets: ["my-x509-service"]
        serviceUrl: "http://voms-token-service.voms-token.svc.cluster.local:8080"
        voms: "atlas"       # required: the experiment's VOMS attribute set
        valid: "192:00"     # optional, default "192:00"
        displayName: "Grid certificate (x509)"
        enables: "VOMS proxy minting for x509-authenticated services"
  ```

See `docs/identity-providers.md#identity-provider-types` for how the types differ.

### Confidential oauth21-direct clients

Some authorization servers cannot identify the broker by its CIMD URL
because they only accept clients registered ahead of time, often as
confidential clients. JupyterHub is one: every OAuth client is a hub
service with a fixed `oauth_client_id`, and its token endpoint requires a
`client_secret`. For these, give the entry its own `clientId` and, if the
client is confidential, an `existingClientSecretSecret`:

```yaml
broker:
  publicOrigin: "https://mcp.example.org"
  identityProviders:
    - type: oauth21-direct
      alias: jupyterhub
      targets: ["jupyterhub_service"]
      authorizationEndpoint: "https://jupyterhub.example.org/hub/api/oauth2/authorize"
      tokenEndpoint: "https://jupyterhub.example.org/hub/api/oauth2/token"
      issuer: "https://jupyterhub.example.org"
      # JupyterHub scopes are space-separated in the OAuth `scope` param.
      scope: "servers!user access:servers!user read:users:name!user"
      clientId: "service-af-mcp-platform"
      existingClientSecretSecret: "af-mcp-platform-jupyterhub-client"
      displayName: "JupyterHub"
      enables: "Launching and driving your JupyterHub servers via af-jupyterhub-mcp"
```

- **`clientId`**: the id the AS registered the broker under. If you leave
  it out, the broker uses its CIMD URL. If every oauth21-direct entry has
  its own `clientId`, the CIMD id is never used. Entries with their own
  `clientId` are also left out of the CIMD document's `redirect_uris`.
- **`revocationEndpoint`** (optional): the service's RFC 7009 token
  revocation URL. When set, unlinking also revokes the token upstream; when
  unset, unlinking deletes only the broker's stored copy.
- **`existingClientSecretSecret`**: the name of a pre-existing Secret
  (create it with a SealedSecret; the chart does not create it) whose
  `client-secret` key holds the client secret. Setting it makes the entry
  confidential. The chart passes the secret to the broker as the env var
  `OAUTH21_CLIENT_SECRET_<ALIAS>`, never in `IDENTITY_PROVIDERS`.
  `<ALIAS>` is the alias uppercased with each non-alphanumeric character
  replaced by `_`, so `jupyterhub` becomes `OAUTH21_CLIENT_SECRET_JUPYTERHUB`.
  The broker sends the secret with `client_secret_post` on the code
  exchange, refresh and revocation calls. It refuses to start if a
  confidential entry's secret is missing or empty, or if the entry has no
  `clientId`.
- **PKCE** is always sent. An AS that ignores it, as JupyterHub does,
  still works.

On the JupyterHub side, register the broker as a hub service whose
`api_token` is the same value as the Secret above. JupyterHub uses a
service's `api_token` as its OAuth client secret.

```yaml
jupyterhub:
  hub:
    services:
      af-mcp-platform:
        oauth_client_id: service-af-mcp-platform
        oauth_redirect_uri: https://mcp.example.org/v1/oauth/callback/jupyterhub
        oauth_no_confirm: true
        oauth_client_allowed_scopes:
          - servers!user
          - access:servers!user
          - read:users:name!user
```

JupyterHub never issues refresh tokens, and its tokens last 14 days by
default. The broker serves the linked token until 60 seconds before it
expires. After that the user re-links from the portal's Identities page.
JupyterHub has no revocation endpoint either, so unlinking deletes only
the broker's stored copy, and the token stays valid at the hub until it
expires. See [Token Lifetime and Refresh](#token-lifetime-and-refresh).

## Identity provider types

The broker links a user's account to an external identity three ways,
declared side by side in `Settings.identity_providers` (env
`IDENTITY_PROVIDERS`, chart `broker.identityProviders`). All authenticate
the principal via Keycloak first (the chain above) — they differ only in
*how the backend credential is obtained, stored, and delivered* once that's
done:

| | `keycloak-brokered` | `oauth21-direct` | `x509` |
|---|---|---|---|
| Handled by | `OIDCProvider` | `OAuth21Provider` | `X509Provider` |
| Backend credential source | Keycloak's stored-broker-token pattern — the user links via `kc_action=LINK_IDP`, Keycloak stores the resulting token internally | The broker itself is an OAuth 2.1 client to the backend's own authorization server (PKCE + CIMD `client_id`, see `docs/identity-providers.md#client-id-metadata-document-cimd`; or, for an AS with a static client registry such as JupyterHub, a per-provider `client_id`, optionally confidential with `client_secret_post` — see [Adding a Service](#confidential-oauth21-direct-clients)) | A VOMS proxy minted from the user's grid certificate — the user enters their Globus passphrase once at the portal; voms-token-service (the entry's required `service_url`) mints and Vault persists (hands-free renewal) |
| Broker retrieves it via | `GET /realms/<realm>/broker/<alias>/token` | `TokenStore.get(sub, alias)`, refreshing on demand near expiry (a token with no refresh token is served until shortly before expiry, then needs a re-link — see [Token Lifetime and Refresh](#token-lifetime-and-refresh)) | `VaultX509Store.get_proxy(sub)`, re-minting hands-free with the stored passphrase when expired |
| Credential persistence | Keycloak (broker holds no copy) | The broker's own `TokenStore` (in-memory or Vault-backed — see PR3) | Vault KV-v2 |
| Delivery to the backend | `Authorization: Bearer` header injected by the aggregator | `Authorization: Bearer` header injected by the aggregator | **Backend-side redemption, not header injection**: the aggregator injects only an AF Broker Identity Token (`aud` = the backend), and the backend redeems the proxy PEM itself via `POST /v1/credentials/x509/redeem` — issue maniaclab/af-mcp-platform#112's "backend calls back" wire format, chosen so proxy material never transits the aggregator |
| Requires backend to be | An OIDC-compatible IdP Keycloak can broker to | An OAuth 2.1 authorization server (no OIDC discovery needed) | An MCP server that verifies broker JWTs and redeems proxies (ami-mcp's `--auth broker`, via `af-credentials`), marked `auth_type: x509` in `services.yaml` |
| Portal `link_url` | Always `null` — the portal re-runs its own client-side `startIdpLink()` flow | Full URL to the broker's own `/v1/oauth/authorize/{alias}` | Always `null` — `link_mechanism: "passphrase"`, an in-portal form POSTing the Globus passphrase to `/v1/x509/proxy` |

Use `keycloak-brokered` when the backend is (or can be registered as) an
OIDC identity provider Keycloak already understands — this is the path for
ATLAS IAM (`atlas-oidc`). Use `oauth21-direct` when the backend is an OAuth
2.1 authorization server in its own right and cannot be made to look like an
OIDC IdP to Keycloak — this is the path for rucio-mcp. See
[Worked example: one rucio-mcp per site](adding-a-service.md#worked-example-one-rucio-mcp-per-site) for the concrete, deployed
`oauth21-direct` configuration rucio-mcp uses, one entry per Rucio site.
Use `x509` for backends whose real credential is a VOMS proxy (ami-mcp) —
see [Worked example: an x509 backend](adding-a-service.md#worked-example-an-x509-backend-ami-mcp) for the deployed
configuration.

A fourth `identity_providers` type, `broker-issued`, is deliberately **not**
in the table above: it links nothing, because there is no external identity
to link. It is the native half of the two-class doctrine below.

An `x509` entry carries one extra coupling the other types don't: each of
its targets must also be marked `auth_type: x509` in `services.yaml` — that
flag is what drives the aggregator's identity-JWT injection branch and the
redeem endpoint's audience gate. The broker refuses to start when the two
drift in either direction (an x509 backend no entry targets, or an entry
targeting a non-x509 backend) — **there is no synthesized fallback**: every
`auth_type: x509` backend must be covered by an explicit entry, and every
entry names its voms-token-service with a required `service_url`. Every
x509 entry also requires the broker signing key and the Vault connection:
boot fails naming the affected services when either is missing, the same
fail-closed reasoning as the broker-issued/condor-token checks (see
[AF Broker Identity Token](auth.md#af-broker-identity-token-issue-162)). Multiple x509 entries
with different voms-token-service URLs/VOs are supported.

`GET /v1/identities` surfaces each entry like any other, with `linked`
probed from `X509Provider.is_linked()` and `proxy_expires_at` from the
Vault-stored proxy. Every entry also carries `link_mechanism`, which
tells the portal how a linking flow starts: `"redirect"`
(keycloak-brokered, oauth21-direct), `"passphrase"` (x509 — there is no URL
to redirect to, so `link_url` stays null), or `"none"` (the AF-native types
below, which have no linking step).

### When a new link shows up in `tools/list`

The aggregator caches each caller's listing per (subject, service), and a
failed listing (for an x509/krb5/servicex service, an unlinked caller's
skipped one) is cached for 30 seconds. Completing a link must not leave the
caller waiting that out, so the `/v1` routes that complete one call
`CredentialCache.notify_linked(subject, target)` — the counterpart of
`revoke()`'s `on_revoke` — for every target of the identity-provider entry.
That drops the caller's cached listing and their own caller-specific listing
failure record (`not_linked`/`unauthorized`) for those services (no other
caller's, no other service's, and never a service-wide `unavailable`), and their next `tools/list`
reaches the backend. `app.py` wires both hooks to `ListCacheInvalidator`, which
drops the entries on the replica that handled the event and publishes the
drop over the shared state store so every other replica drops its own copy
(see "Replica consistency" in `docs/architecture.md`). Without a store, or
while it is down, the other replicas keep their entries until the TTL expires.

| Type | Link event the broker sees | Listing cache after linking |
|---|---|---|
| `oauth21-direct` | `GET /v1/oauth/callback/{alias}` stores the token | dropped on a successful callback |
| `servicex-token` | `POST /v1/servicex/link` | dropped on success |
| `krb5-token` | `POST /v1/krb5/keytab` (keytab link) and `POST /v1/krb5/ticket` (ticket mint) | dropped on success |
| `x509` | `POST /v1/x509/proxy` (proxy mint) | dropped on success |
| `keycloak-brokered` | none — the link happens in Keycloak and the broker only fetches the brokered token later | not dropped; relies on the 30 s negative-entry TTL |
| `broker-issued`, `condor-token`, service account | none — always linked | nothing to drop |

A routine token refresh (`CredentialCache.put`) is not a link event and does
not invalidate anything.

---

## Client ID Metadata Document (CIMD)

Some backends act as their own OAuth 2.1 authorization server rather than
delegating entirely to Keycloak (rucio-mcp is the first). Instead of
pre-registering the broker as a client via Dynamic Client Registration against
every such backend, the broker publishes a public, unauthenticated
`GET /.well-known/cimd` endpoint implementing
[draft-ietf-oauth-client-id-metadata-document](https://datatracker.ietf.org/doc/draft-ietf-oauth-client-id-metadata-document/):
a self-describing JSON document whose `client_id` is the URL of the document
itself. A backend's authorization server fetches this URL directly to learn
the broker's `redirect_uris` (one per `oauth21-direct` entry in
`Settings.identity_providers`) and client metadata, with no per-backend
registration step required.

Every `redirect_uris` entry, and the `redirect_uri` the broker itself sends
in the authorize/token-exchange calls, is built from
`Settings.broker_public_origin` (chart `broker.publicOrigin`) — the
canonical `<scheme>://<host>` the portal SPA is served from, with no
trailing slash. Neither URL is derived from the incoming request: the same
broker deployment is reachable through more than one ingress host, and the
linking flow's nonce cookie is host-only, so a request-relative callback
would land on whichever host a given request happened to arrive through and
drop the cookie on the callback leg. `broker_public_origin` is required
(the broker refuses to start otherwise) whenever `identity_providers`
contains an `oauth21-direct` entry.

## Identity providers are a single, unified list

`Settings.identity_providers` (env `IDENTITY_PROVIDERS`, chart
`broker.identityProviders`) is the one config surface for every identity
provider the broker can link a user's account to. Each entry is a
discriminated union on `type` (see [Identity provider types](#identity-provider-types)).

An entry's `alias` doubles as the portal-facing id on `GET /v1/identities` —
there is no separate id-to-alias mapping. `wiring/credentials.py` builds one
`CredentialProvider` instance per entry, keyed by alias, on
`BrokerState.identity_providers`, and registers each entry's `targets` with the
`CredentialRegistry` the same way regardless of provider type — `x509`
entries included: every backend wired with `auth_type: x509` must be
covered by an explicit `x509` entry, or the lifespan refuses to start
(there is no synthesized fallback — see `docs/auth.md`). The identities API
(`api/identities.py`) iterates this dict — in the same order the entries
were configured — to build `GET /v1/identities`'s `providers` list.

## Linkage detection is per-provider

Before calling `issue()`, the API layer (`api/credentials.py`) gates on
`provider.is_linked(principal)` — an abstract method every `CredentialProvider`
implements against its own storage backend, since linkage state lives in
whichever system actually holds it and cannot be represented uniformly as a
JWT claim:

- `OIDCProvider` probes Keycloak's stored-brokered-token endpoint
  (`GET /realms/<realm>/broker/<alias>/token`) with the principal's own
  bearer token; HTTP 200 means linked. The result is cached per subject for a
  short TTL to avoid a Keycloak round-trip on every call.
- `OAuth21Provider` checks the `TokenStore` for a non-expired stored token
  for `(principal.sub, alias)`.
- `ServiceProvider` always reports linked — the broker's own service account
  is the credential source, so there is no user-side linkage to check.

The service tier's shared token comes from `AF_SERVICE_TOKEN`,
`AF_SERVICE_TOKEN_FILE`, or a `client_credentials` grant (in that order of
precedence). `ServiceProvider.issue()` honours `min_remaining_seconds` like
the per-user providers: a cached token with less than the requested lifetime
left is refreshed, and a refreshed token that is still shorter is returned
as is. A `client_credentials` token expires per `expires_in`. A static token
that is a JWT expires at its `exp` claim (read without verifying the
signature, since the broker is not its audience); once past it, issuance
fails with a "has expired" error until the Secret or file is replaced. A
static token with no readable `exp` (opaque, or a JWT lacking the claim) is
treated as non-expiring, and the broker logs `service.token.static_no_expiry`
once at warning level, because it cannot tell when the token stops working.

An unlinked provider surfaces as `404` before `issue()` is ever called, rather
than as an opaque failure from inside the provider. `GET /v1/identities`'s
`providers[].linked` is built the same way — by probing `is_linked()` — so it
reflects Keycloak's (or the OAuth 2.1 `TokenStore`'s) actual state instead of
a claim that may be absent from the token.

## Configuring broker-issued identity tokens

The token contract lives on the **service** entry (issue #257): the
`audience` it mints and whether it carries POSIX identity are properties of
the backend, so they sit next to `name`, not on the provider. The
`broker-issued` `identity_providers` entry only declares who mints (the
alias) and which services it serves (`targets`), plus the signing key:

```yaml
aggregator:
  services:
    - name: af-jupyterlab-mcp
      prefix: jlab
      url: "http://af-jupyterlab-mcp.mcp.svc.cluster.local:80/mcp"
      transport: http
      required_permission: manage_jupyter
      auth_type: bearer
      # audience omitted ⇒ aud = name (af-jupyterlab-mcp). Set it explicitly to
      # rename `name` without moving the aud the backend validates — renaming
      # `name` alone silently re-points the contract and 401s the backend.
      requires_posix: true      # launches the notebook AS the caller
broker:
  identityProviders:
    - type: broker-issued
      alias: af-native
      displayName: "AF-native services"
      targets: ["af-jupyterlab-mcp"]   # must match the service name
  identityToken:
    existingSigningKeySecret: af-mcp-identity-token-signing-key
```

`audience` (the exact `aud` the backend validates) and `requires_posix`
(stamp the caller's directory-resolved uid/gid/unixname, and 404 if the
caller has none) are read from the service's `ServiceSpec` at wiring time —
so every token property of a service is declared in one place. `audience`
defaults to `name`; **renaming `name` while a backend still expects the old
`aud` is exactly what 401'd every AF-native backend on 2026-08-26** — set an
explicit `audience` and the rename is safe.

The Secret must carry the RS256 private key PEM under the key name
`signing-key.pem`; the chart mounts it read-only and points
`BROKER_SIGNING_KEY_FILE` at it. **Fail-closed:** any entry that needs
broker-signed tokens (`broker-issued`, `condor-token`, `krb5-token`,
`servicex-token`, `x509`) with no signing key configured refuses to boot (a
startup `RuntimeError` naming the affected services, consistent with the
`unreachable_permissions`/`ungated_backends` checks) rather than failing at
first request. Likewise an `auth_type: krb5` or `auth_type: servicex` service
not targeted by a `krb5-token` / `servicex-token` entry refuses to boot, so
every service that authenticates with a broker-signed token is guaranteed
the key at runtime; a broker with none of those entries boots cleanly with the
feature absent (`/.well-known/jwks.json` answers 503). A service with `requires_posix` whose caller has no POSIX identity
gets an actionable 404 naming the backend at issue time — the same
point-of-use requirement as x509's `PosixIdentityRequiredError`.

Generate a key for local development (never commit one, never auto-generate
in production paths — production keys arrive as SealedSecrets like every
other broker secret):

```bash
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 \
  -out /tmp/broker-signing-key.pem
export BROKER_SIGNING_KEY_FILE=/tmp/broker-signing-key.pem
```

## CondorTokenProvider: HTCondor IDTOKENs (issue #169)

HTCondor IDTOKENS are signed with the pool password — a **symmetric** key
that can mint tokens for any identity in the pool, so it never leaves
Condor infrastructure and never enters the broker. `CondorTokenProvider`
(`credentials/condor.py`) is the second native provider and the identity
token's first end-to-end use: it mints an AF Broker Identity Token with
`aud=condor-token-service` and the principal's `uid`/`gid`/`unixname`
claims, exchanges it at condor-token-service's `POST /v1/token` (which
runs `condor_token_create -identity <unixname>@example.org` next to
the pool key), and caches the returned IDTOKEN in the `CredentialCache`
keyed `(subject, target)` with TTL = the service's `expires_at`. Delivery
to condor-mcp is the existing aggregator `bearer` branch — no aggregator
changes.

Configuration is one `identity_providers` entry of type `condor-token`
with a required `service_url` (the service's base URL — the provider
appends `/v1/token`) and an `audience` defaulting to
`condor-token-service`:

```yaml
broker:
  identityProviders:
    - type: condor-token
      alias: condor
      displayName: "HTCondor"
      targets: ["condor-mcp"]
      serviceUrl: http://condor-token-service.af-mcp.svc:8080
```

The same fail-closed rule applies as for `broker-issued`: a
`condor-token` entry with no signing key configured refuses to boot,
since the provider cannot mint the identity token it exchanges. POSIX
identity is required unconditionally (not per-target config — an IDTOKEN
*is* a unix-account credential): a principal without one gets an
actionable 404 naming the backend at issue time. Service failures surface
generically — a 429 passes through with its `Retry-After`; everything
else (the service rejecting the broker's token, minting failure,
unreachable) maps to a 502 whose detail never carries the service's
response body. IDTOKENS are not server-side revocable; `revoke()` drops
the cache entry and the short lifetime is the actual revocation bound. If
HTCondor is later configured to trust the broker's JWKS directly
(SCITOKENS issuer config), only this provider's implementation changes —
the `CredentialProvider` contract, condor-mcp, and the registry wiring
are untouched.

## KrbTokenProvider: CERN Kerberos tickets (issue #274)

Unlike `CondorTokenProvider` above, krb5-token-service holds no standing
secret the broker can redeem on its own: the CERN password is a live,
non-recoverable secret (krb5-token-service runs `kinit` against CERN's
realm with it) that must be supplied fresh on every mint call, not a
passphrase that merely unlocks an already-stored credential.
`KrbTokenProvider` (`credentials/krb5.py`) therefore raises `NeedsUnlockError`
(pointing at `POST /v1/krb5/ticket`) whenever nothing usable can be
produced with no user interaction, mirroring `X509Provider`'s
passphrase-unlock doctrine rather than `CondorTokenProvider`'s
unconditional `is_linked() -> True`.

`issue()` works through a five-tier fallback before ever raising
`NeedsUnlockError`. Tiers 1-4 all need **no user interaction**: once a keytab
is linked (see `POST /v1/krb5/keytab` below), renew and remint can keep
a linked user's tickets flowing indefinitely without ever prompting for
a password again:

1. **Cache** — an unexpired ticket already sits in the in-process
   `CredentialCache`.
2. **Vault repopulation** — a fresh-enough ticket sits in Vault even
   though the in-process cache was evicted or the pod restarted; served
   straight from there with no network call.
3. **Renew** — the Vault-stored ticket is past its `not_after` but still
   within its own `renew_until` window: `Krb5TokenServiceClient.renew()`
   (`POST /v1/renew`) extends it with **no credential at all**.
4. **Keytab remint** — a keytab was previously linked via
   `KrbTokenProvider.link_keytab()` (below):
   `Krb5TokenServiceClient.mint()` with `keytab_b64` mints a fresh ticket
   with **no live password**. A rejected keytab (e.g. the CERN password
   backing it was rotated) proactively unlinks the identity and falls
   through as if no link had ever existed.

Only when none of those four tiers can produce a ticket does `issue()`
raise `NeedsUnlockError` — tiers 3 and 4 in particular mean a linked user with
a linked keytab never has to re-enter a password at all, the same
hands-free renewal story `X509Provider` already has for VOMS proxies.
Tier 5, the interactive fresh mint, still requires a live username and
password:

`POST /v1/krb5/ticket` (`KrbTicketRequest` → `KrbTicketMetadata`,
`api/credentials.py`) accepts optional `username` and `password` (a
`SecretStr`, never logged or echoed), an optional `target` (defaults to
the entry's first configured target), and optional
`lifetime`/`renewable_lifetime` strings forwarded verbatim to
krb5-token-service. The response carries `target`, `principal`, `realm`,
`expires_at`, `remaining_seconds`, and `renew_until` (null when the
ticket isn't renewable) — **`ccache_b64` is deliberately absent**: the
ticket is cached server-side in the `CredentialCache`, the same
"credentials never transit to the client" rule x509's proxy metadata
follows for the PEM.

`username`/`password` are optional so a caller can attempt a hands-free
mint first: an empty body still runs through `issue()`'s full tier
fallback, so a linked keytab (tier 4) or a still-renewable ticket (tier
3) can satisfy the request with **no credential at all**. Only when none
of tiers 1-4 can produce a ticket does the route map the resulting
`NeedsUnlockError` onto `409` — `{"error": "krb5_unlock_required",
"unlock_endpoint": "/v1/krb5/ticket"}` — telling the caller a live
password is genuinely needed this time. The portal's "Refresh ticket"
button (`Krb5IdentityCard.vue`) sends the empty-body request first and
only falls back to its password form on that 409, rather than always
demanding a password a linked keytab may have made unnecessary.

```jsonc
// POST /v1/krb5/ticket
{"username": "gstark", "password": "<cern password>"}

// 201
{
  "target": "krb5-token-service",
  "principal": "gstark@CERN.CH",
  "realm": "CERN.CH",
  "expires_at": "2026-09-04T18:00:00+00:00",
  "remaining_seconds": 36000,
  "renew_until": "2026-09-11T06:00:00+00:00"
}
```

```jsonc
// POST /v1/krb5/ticket -- hands-free attempt, no credential
{}

// 409 -- nothing usable without one (tiers 1-4 all missed)
{
  "detail": {
    "error": "krb5_unlock_required",
    "unlock_endpoint": "/v1/krb5/ticket"
  }
}
```

**The broker cannot mint a keytab itself.** The obvious approach —
bootstrapping one from the same password a caller just typed, via
krb5-token-service's `cern-get-keytab`-backed `mint_keytab()` — is
unreachable from this facility's network: `cern-get-keytab`'s
`msktutil` backend needs CERN-internal LDAP/AD reachability (to
`cerndc.cern.ch`, on a port other than the KDC's 88) plus an HTTPS call
to `lxkerbwin.cern.ch`, and neither host is reachable from here
(confirmed by testing: the call hangs and hangs until it times out). An SSH-tunnel-through-lxplus
workaround was investigated and ruled out: lxplus enforces mandatory
multi-factor SSH (Kerberos plus a registered SSH key plus an
interactive 2FA prompt), and that interactive step cannot be satisfied
by an unattended service. Tier 4 above (remint from an already-linked
keytab) is **unaffected** by any of this: `kinit -kt` only needs the
CERN KDC on port 88, already open and already used by every other tier.

Instead, `POST /v1/krb5/keytab` (`KrbKeytabLinkRequest` →
`KrbTicketMetadata`, same response shape as `/krb5/ticket` above) lets
the user upload a keytab they generated **themselves** — e.g. on
lxplus, which has no such reachability problem since it runs directly
on CERN's network. `KrbTokenProvider.link_keytab()`
(`credentials/krb5.py`) validates the upload by minting a ticket with
it — the exact same `Krb5TokenServiceClient.mint(..., keytab_b64=...)`
call tier 4 already uses, so a bad keytab surfaces as the same
`Krb5TokenBadCredentialError` (400) tier 4's remint already handles —
and only on success stores it via `Krb5VaultStore.store_link()`, the
identical link-half schema and tier-4 remint logic the old "remember"
auto-bootstrap used to populate. Validation happens **before** the
store, never after: a caller can never end up with a bad keytab
persisted to Vault.

Whether a keytab is durably linked is exposed separately from plain
linkage on `GET /v1/identities`'s krb5-token entry:
`KrbTokenProvider.has_keytab_link()` backs `IdentityProvider.
krb5_has_keytab`, distinct from `linked` — a caller with nothing more
than a live cached or still-renewable ticket also reads as `linked`,
even with no keytab at all. The portal shows a "keytab linked" badge
only when `krb5_has_keytab` is true.

```jsonc
// POST /v1/krb5/keytab
{"username": "gstark", "keytab_b64": "<base64-encoded keytab bytes>"}

// 201 — same KrbTicketMetadata shape as /krb5/ticket
{
  "target": "krb5-token-service",
  "principal": "gstark@CERN.CH",
  "realm": "CERN.CH",
  "expires_at": "2026-09-04T18:00:00+00:00",
  "remaining_seconds": 36000,
  "renew_until": "2026-09-11T06:00:00+00:00"
}
```

Both routes map krb5-token-service failures onto the same HTTP statuses
(see the table below): 400 bad credential, 403 account error, 422
invalid request, 429 rate-limited, and 502 for anything else (including
the broker's own token being rejected by krb5-token-service — see the
401-folding note below).

`Krb5VaultStore` (`credentials/krb5_vault.py`) persists one KV-v2 record
per subject and mirrors `VaultX509Store`'s **link half / ticket half**
split:

- the **link half** — a keytab and its username, written only via
  `store_link()`, called from `link_keytab()` when the user uploads a
  keytab they generated themselves. This is the durable, custody-gated
  piece that makes tier 4 (keytab remint) possible.
- the **ticket half** — the last-minted ccache and its `not_after` /
  `renew_until` deadlines, written on *every* successful mint or renewal
  regardless of whether a keytab is linked. This is what makes tier 3
  (renew) possible for every linked user, not just ones who've linked a
  keytab.

Unlike x509's `store_link` (which wipes a stale proxy on re-link, since a
new passphrase may not be able to re-mint the old one), a krb5 ticket's
validity has nothing to do with which keytab is currently on file, so
`Krb5VaultStore.store_link()` never touches the ticket half.

`is_linked()` reports True on the first hit among: a live cached ticket
for one of the entry's targets, a stored keytab (link half), or a
still-renewable stored ticket — so a linked identity reads as linked
even between mints, unlike a bare cached-ticket check which can flip
`linked: true` → `false` purely because the cache entry expired.
`GET /v1/identities` marks the entry's `link_mechanism` as `"credential"`
— a two-field username+password form, distinct from x509's one-field
`"passphrase"` — so the portal renders the right form shape.

`DELETE /v1/identities/link/{alias}` now has a real `krb5-token` branch:
it calls `KrbTokenProvider.unlink()`, which deletes the entire Vault
record (keytab **and** any ticket half) via `Krb5VaultStore.delete()` —
the same "forget me" scope as `oauth21-direct`'s existing unlink, and
distinct from `revoke()` (drops only the cached/Vault ticket half,
leaving a stored keytab in place so the next `issue()` can still remint
via tier 4). This is a stronger operation than x509 has today: x509 has
no user-initiated unlink route at all, only the automatic self-unlink
`X509Provider.renew_from_stored_link()` performs when a stored
passphrase is rejected — see `api/identities.py`'s `unlink_identity` for
the comment marking that gap as a deliberate, tracked-separately scope
decision rather than an oversight.

`Krb5TokenServiceClient.mint()` (`credentials/krb5_service.py`) maps
krb5-token-service's `POST /v1/mint` responses onto exceptions the
endpoint turns into HTTP statuses, the same client-actionable-vs-infra
split `CondorTokenProvider` and `VomsTokenServiceClient` already use:

| krb5-token-service status | Exception | Endpoint status |
|---|---|---|
| 400 (wrong username/password) | `Krb5TokenBadCredentialError` | 400 |
| 403 (account revoked or password expired) | `Krb5TokenAccountError` | 403 |
| 422 (malformed username/lifetime) | `Krb5TokenInvalidRequestError` | 422 |
| 429 (rate-limited) | `Krb5TokenRateLimitedError`, `Retry-After` forwarded | 429 |
| anything else — unreachable, timeout, **401**, 5xx | `Krb5TokenMintError` | 502 |

401 is deliberately folded into the generic 502 rather than surfaced as a
client-facing 401: it means krb5-token-service rejected the *broker's
own* AF Broker Identity Token, a broker↔service contract failure the end
user cannot act on — it must never read as "your CERN password was
wrong." As with `VomsTokenServiceClient` and `CondorTokenProvider`, the
service's response body is never logged or relayed verbatim; every
mapped error carries a fixed, generic message instead.

Configuration is one `identity_providers` entry of type `krb5-token`
with a required `service_url` (the service's base URL — the provider
appends `/v1/mint`) and an `audience` defaulting to
`krb5-token-service`. **Unlike the mint-only version of this section,
Vault connection settings are now unconditionally required**: a
`krb5-token` entry always requires its Vault store —
`service_url` is mandatory on every entry — and since a given entry
can't declare ahead of time whether any caller will ever link a keytab,
`Settings._validate_vault_config` (`config.py`) requires
`vault_addr`/`vault_auth_role` at boot for *any* `krb5-token` entry, not
only ones a caller actually links a keytab through. A `krb5-token` entry
with no Vault connection configured refuses to boot, the same fail-closed
doctrine as a `vault`-backed token store or principal cache with no
Vault settings:

```yaml
broker:
  identityProviders:
    - type: krb5-token
      alias: krb5
      displayName: "CERN Kerberos ticket"
      enables: "Kerberos-authenticated access"
      # No downstream aggregator.services consumer is defined yet (issue
      # #274) -- leave targets empty until one is chosen.
      targets: []
      serviceUrl: http://krb5-token-service.invalid

  # Vault connection settings -- shared by every Vault-backed store
  # (oauth21's token store, the token registry, the principal cache,
  # x509 service mode, and now any krb5-token entry above), even though
  # the field lives under oauth21.tokenStore for historical reasons.
  # Required as soon as ANY krb5-token entry exists, whether or not a
  # caller ever links a keytab.
  oauth21:
    tokenStore:
      vault:
        addr: https://vault.example.com
        authRole: af-mcp-broker
```

The same fail-closed rule applies as for `broker-issued`/`condor-token`:
a `krb5-token` entry with no signing key configured refuses to boot,
since the provider cannot mint the identity token it exchanges with
krb5-token-service.

**Redeeming the ticket: `POST /v1/credentials/krb5/redeem`.** Mirrors
`redeem_x509_proxy` exactly in shape (`api/credentials.py`): mounted on
the same `backend_router` as `POST /v1/credentials/x509/redeem` (not the
Keycloak-gated router), authenticated by an AF Broker Identity Token in
the `Authorization` header rather than a Keycloak JWT, and requiring its
`aud` to map to a configured krb5 target via `BrokerState.krb5_audiences`
— an `effective_audience -> target` reverse map, the same shape as
`x509_audiences` (issue #257's audience/target split applies here too,
since the token's `aud` is the service's `effective_audience`, which can
differ from the krb5 target name the ticket/provider are keyed under).
An `aud` that doesn't map to any krb5 target 403s and writes a
`krb5_ticket_release` audit record with `outcome="denied"` — the same
audit scope x509's redeem writes on its own audience-mismatch path.

**Read-only — this route never mints or renews.** Once the audience
resolves to a target, it calls `KrbTokenProvider.peek_ticket(subject,
target, min_remaining_seconds=0)`: whatever is already cached in-process
or Vault-stored, at **zero** freshness margin — not `issue()`'s
300-second "plenty of runway" default. A synchronous backend-to-backend
call has no way to prompt a user for a CERN password, so unlike x509's
redeem (which can hands-free-renew from a stored passphrase in
voms-token-service mode), there's nothing this route can do to freshen an
expiring ticket — it serves whatever is valid *right now*, at zero
margin, or 404s with a hint pointing at `POST /v1/krb5/ticket`. A
300-second buffer here would silently 404 tickets that are still
genuinely usable for tens of minutes; using `issue()`'s default was
exactly this route's own shipped bug, and 0 is the fix.

On success, it writes a second `krb5_ticket_release` audit record
(`outcome="success"`, `args_summary` naming the released principal and
target — never the ccache itself) and returns `KrbTicketRedeemResponse`:
`ccache_b64`, `principal`, `realm`, `expires_at`, `remaining_seconds`,
and `renew_until` (null when the ticket isn't renewable). This is the
krb5 analogue of `ProxyRedeemResponse` — the same deliberate, audited
exception to "credentials never transit to the client" that x509's PEM
redeem makes, scoped identically: authenticated backend targets only,
over in-cluster TLS, one release per request.

**The aggregator's `auth_type: "krb5"` dispatch.** `_make_client_factory`
(`mcp/aggregator.py`) carries a `krb5` branch identical in shape to the
existing `x509` one: on an authorized `tools/call`, it gates on
`_require_linked`, then mints an AF Broker Identity Token (`aud` = the
service's `effective_audience`) and injects it as `Authorization:
Bearer` — mint-and-inject only, exactly like x509. The backend is
expected to redeem its own ccache via `POST /v1/credentials/krb5/redeem`
above; no ccache material ever transits the aggregator. On a
`tools/list` (or a stale-cache refresh — no `authorized_call_target`
match), it falls back to the same best-effort identity-header mint the
x509 branch uses, gated by `_might_be_entitled`, so a listing never
hard-fails or eats a wasted mint attempt just because a krb5 service is
in the catalog. A caller must have linked the credential (a stored ticket,
`is_linked()` true) for the service's tools to be listed: for an unlinked
caller the branch raises `NotLinkedForListingError` before anything is minted,
so no identity header is attached and the backend is never contacted. The
service then contributes no tools to that caller's list (the rest of the
list is unaffected), the outcome is recorded as `not_linked` for that
caller (logged at INFO as `aggregator.service_list_failed`, catalog status
"Link your identity…"), and a direct `tools/call` of one of its tools
still gets the friendly not-linked error rather than "Unknown tool"
(`_ObservableProxyProvider._get_tool` resolves it to a stand-in whose run
reaches the authorized branch above). `unauthorized` ("Your linked
credential was rejected") is reserved for a caller whose credential the
backend rejected. The x509, servicex and bearer branches do the same: a
`bearer` service's list-time mint (`resolve_list_time_headers`) raises
`NotLinkedForListingError` for a caller whose provider is not linked, so for
every auth type that carries a per-user credential an unlinked caller's
listing sends the backend no request. A provider that needs no user action
(`broker-issued`, `condor-token`, the service-account provider) reports
`is_linked()` true, so it is unaffected; a mint that fails for an
operational reason, or a provider that does not resolve, still connects
without a credential and is classified `unavailable`. A caller who holds none of the service's
permissions is skipped before any of this, for every auth type, and classified
`not_entitled` (INFO, never recorded, no link prompt): the broker neither mints
a credential nor contacts the backend for a caller whose tools are hidden
anyway, and a direct call gets the permission denial. `resolve_list_time_credential` — the portal's
per-service tool-listing entry point into this same logic
(`api/catalog_tools.py`, which reports `not_linked` for the unlinked caller
without contacting the backend) — folds `"x509"` and `"krb5"` into one shared
`auth_type in ("x509", "krb5")` branch, since the two were byte-identical:
mint an identity token, return it as an `Authorization` header, and
— critically — never call `provider.issue()` for either, since minting
a real credential is exactly the operation a best-effort, unauthenticated
list-time code path must never trigger.


## ServiceXProvider: ServiceX access tokens (issue #295)

ServiceX has no OAuth 2.1 authorization server to redirect through
(`oauth21-direct` does not apply here — verified against
`servicex.servicex_adapter.ServiceXAdapter._get_token`, which does a
bespoke `POST {backend}/token/refresh` with the refresh token as a bearer
header, not an RFC 6749 `grant_type=refresh_token` token-endpoint call).
Its personal refresh token is instead a long-lived secret the user pastes
in once, closer in shape to x509's Globus passphrase than to any OAuth
flow — so `ServiceXProvider` (`credentials/servicex.py`) mirrors
`X509Provider`'s voms-token-service mode: the refresh token is captured via
`POST /v1/servicex/link` (a Keycloak-authenticated portal form, one
secret field) and persisted in
Vault (`VaultServiceXStore`, `credentials/servicex_vault.py`) alongside the
last-redeemed access token. `issue()` serves the stored access token while
it has enough remaining validity, else redeems a fresh one via
`ServiceXTokenServiceClient` (`credentials/servicex_service.py`) — an AF
Broker Identity Token with `aud=servicex-token-service` (default),
exchanged at servicex-token-service's `POST /v1/redeem`
(maniaclab/servicex-token-service) for `{access_token, expires_in}`. A
rejected refresh token (the service's 400) unlinks the identity — the
same bad-passphrase-unlinks-and-prompts-a-re-link rule x509's hands-free
renewal follows — since a stale token is a link problem, not a
transient-failure problem; every other failure (unreachable, timeout,
401/403/429/5xx) leaves the link untouched. Unlike x509 there is no POSIX
identity requirement at all: a ServiceX access token is a pure bearer
credential, not tied to a unix account.

When ServiceX rejects a token at link time, the broker cannot tell revoked
from expired from signed before a ServiceX key rotation. It logs
`servicex_service.redeem.bad_refresh_token` (WARNING: subject, upstream
status, `request_id`; never the token or the service's body) and returns
400 whose `detail` says ServiceX rejected the token, to generate a new one
and re-link, ending in `(ref: <request_id>)`; the body also carries
`request_id`. The same id is sent to servicex-token-service as
`X-Request-ID`, so its audit line can be joined to the broker's.

Configuration is one `identity_providers` entry of type `servicex-token`
with a required `service_url` (the servicex-token-service deployment's
base URL — the provider appends `/v1/redeem`) and an `audience` defaulting
to `servicex-token-service`:

```yaml
broker:
  identityProviders:
    - type: servicex-token
      alias: servicex
      displayName: "ServiceX access token"
      targets: ["servicex-mcp"]
      serviceUrl: http://servicex-token-service.servicex-token.svc:8080
```

A `servicex-token` entry always requires Vault (same reasoning as
`krb5-token`: `service_url` is mandatory on every entry, and the refresh
token it vaults has no in-memory fallback), and always requires the
broker's signing key (same fail-closed rule as `broker-issued`/
`condor-token`/`krb5-token` — the provider mints identity tokens both for
the servicex-token-service redeem call and for the aggregator's mint-and-
inject delivery below).

Delivery to a backend is the same redeem-pull pattern x509/krb5 use for
a backend that needs the raw credential material itself (not header
injection): the aggregator's `mcp/aggregator.py` carries a `servicex`
branch identical in shape to the existing `x509`/`krb5` ones — mint an AF
Broker Identity Token (`aud` = the service's `effective_audience`) and
inject it as `Authorization: Bearer`, mint-and-inject only. The backend
(servicex-mcp, in a future broker-mode client factory — not yet built, see
maniaclab/servicex-mcp#2) redeems the actual access token itself via
`POST /v1/credentials/servicex/redeem`; no access token material ever
transits the aggregator. `resolve_list_time_credential` folds `"servicex"`
into the same `auth_type in ("x509", "krb5", "servicex")` best-effort
list-time branch, for the same reason: never call `provider.issue()` from
an unauthenticated tool listing.


---

## Credmon top tokens: credentials on HTCondor worker nodes

When `CREDMON_ENABLED`, the broker also mints long-lived (default 24h) AF
Broker Identity Tokens with `aud=af-credmon/<kind>` and stores them in
HTCondor's credd; an AP-side credmon presents them to the existing
`POST /v1/credentials/<kind>/redeem` endpoints, which map that audience to
the kind's first configured identity target. The claim set is unchanged
(identity only, issue #162) -- the kind lives in the audience. The broker
keeps no copy. See [HTCondor Credmon](credmon.md) for the full chain,
configuration and AP prerequisites.

## Token Lifetime and Refresh

| Credential type | Typical lifetime | Refresh strategy |
|---|---|---|
| AF access token (portal SPA) | 5 minutes | `oidc-client-ts` silent renew via refresh_token grant (see [Portal auth](auth.md#portal-auth-oidc-public-client)) |
| Broker-issued PAT (most MCP clients) | 90 days by default, or never-expiring by explicit opt-in | Not refreshed — revoke and re-mint (manually, or via [MCP OAuth discovery](auth.md#mcp-oauth-discovery-pat-bootstrap-issue-140) again) |
| ATLAS IAM token (brokered) | 1 hour | Broker re-fetches from Keycloak on cache miss |
| `oauth21-direct` backend token | Whatever the backend AS's `expires_in` says; e.g. 14 days for JupyterHub's default. **No expiry** when the response omits `expires_in` (Indico, GitHub OAuth Apps): the token is treated as valid until a backend rejects it | With a refresh token: `refresh_token` grant once under 5 minutes (or the caller's `min_remaining_seconds`) remain. **Without one** (JupyterHub never issues them): served as-is until 60 seconds before expiry, after which the account shows as unlinked and the user re-links from the portal's Identities page. A token with no expiry is never refreshed. In every case, a backend answering HTTP 401 marks the token rejected (see below) |
| x509 VOMS proxy | 12–192 hours (configurable) | Hands-free re-mint with the Vault-stored passphrase when the stored proxy expires |

The `CredentialCache` stores each credential with its `expires_at` timestamp.
A background janitor coroutine sweeps the cache every 60 seconds and evicts
expired entries, triggering a fresh mint on the next request.

### Rejected `oauth21-direct` tokens

When an MCP server answers HTTP 401 to a request carrying an injected
`oauth21-direct` token, on `tools/list`, `tools/call` or the portal's
per-service tool listing, the broker reacts in one of three ways (issue #344):

- **The token has a refresh token** (Rucio): the broker refreshes once, since
  the AS may still honor the refresh token, and the user does nothing. The
  refreshed token is flagged `refreshed_after_rejection`. If it also gets a
  401, it is rejected (below), so a backend that rejects every token never
  causes a refresh loop. A routine refresh or a re-link clears the flag.
- **No refresh token** (Indico, JupyterHub), **the AS refuses the refresh**,
  or **the refreshed token also gets a 401**: the broker records
  `rejected_at` on the stored credential. From then on `is_linked()` is false
  and `issue()` answers 401 with a re-link hint, but the credential is still
  stored, so `is_rejected()` is true. The broker keeps the rejected token and
  never re-links on the user's behalf, because the AS may need the user's
  consent again. Re-linking from the portal's Identities page replaces the
  token and drops `rejected_at`.
- **The AS can't be reached during that refresh** (network error or 5xx):
  the broker leaves the credential as it was and logs
  `oauth21.mark_rejected.refresh_failed`. The next 401 tries again. An AS
  outage never forces a re-link.

A 401 only counts against the token that was actually sent, so a late 401
for a token that has since been refreshed or re-linked is ignored. A request
that got a 401 is never replayed, because a tool call may have side effects.
When the 401 lands on the listing that runs ahead of a tool call, the call
itself already uses the refreshed token. That's because a listing that
failed this way is not negative-cached like other listing failures, so the
next listing tries again.

A caller whose credential is already rejected gets no listing request at
all, because `is_linked()` is false: the listing raises `NotLinkedForListingError`
with `rejected` set, which is recorded as `unauthorized` for that caller (not
`not_linked`) and, for the portal's per-service tool listing, reported with
the same "credential was rejected, re-link" status. Like any other
turned-away listing it is negative-cached for 30 s, so tools can take that
long to reappear after a re-link (issue #355).

### What the caller sees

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
