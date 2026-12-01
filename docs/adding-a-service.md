# Adding a Service

The platform is designed so that adding the Nth service requires **no code
changes** — only configuration. The five steps below are the complete procedure.

---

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
  [Worked example: one rucio-mcp per site](#worked-example-one-rucio-mcp-per-site) for a concrete, deployed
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
  [Worked example: an x509 backend](#worked-example-an-x509-backend-ami-mcp).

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

See `docs/auth.md#identity-provider-types` for how the types differ.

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
expires. See [Token Lifetime and Refresh](auth.md#token-lifetime-and-refresh).

### Backends must reject a bad bearer with HTTP 401

The broker learns that an `oauth21-direct` token was revoked only when the
MCP server it was sent to answers **HTTP 401**. Verify the bearer at the
transport, before any tool runs: pass a `token_verifier` that checks the
token against the AS, the way af-jupyterhub-mcp's `HubTokenVerifier` checks
`/hub/api/user`. A rejection reported as a tool error inside a 200 response
is invisible to the broker, which then keeps serving the token.

This matters most for an AS whose tokens never expire and that issues no
refresh token, such as Indico or a GitHub OAuth App. Its token response
leaves out `expires_in`, and the broker serves the token until a backend
rejects it. The caller's catalog entry then reads `link_required` with
`link_state: "rejected"` until they re-link. See
[Rejected `oauth21-direct` tokens](auth.md#rejected-oauth21-direct-tokens).

### Migrating from the pre-unification chart values

Older chart releases configured identity providers across four separate
values. All four are consolidated into `broker.identityProviders` above:

| Old value | New equivalent |
|---|---|
| `broker.oidc.idpAlias` | A `keycloak-brokered` entry's `alias` |
| `broker.oauth21.providers` | `oauth21-direct` entries (same fields, still camelCase) |
| `broker.cimd.idpAliases` | Derived automatically from `oauth21-direct` entries — remove this value entirely |
| `broker.identitiesLinkClientId` | Removed entirely — `keycloak-brokered` entries no longer need it; the portal links them via its own client-side flow regardless |

---

## Step 1 — Add the service to the aggregator service list

Edit the HelmRelease for the platform (typically
`clusters/<cluster>/af-mcp-platform/helmrelease.yaml`) and add one entry under
`values.aggregator.services`. The chart's `values.schema.json` requires at
least one entry and rejects keys outside the `ServiceSpec` fields (the broker
would otherwise drop a misspelt key silently), so `helm lint` and
`helm template` catch a typo before Flux applies it:

```yaml
values:
  aggregator:
    services:
      # existing services omitted for brevity
      - name: my-new-service
        url: http://my-new-service.af-mcp-backends.svc.cluster.local:8000/mcp
        required_permission: my-new-service:use
        timeout_seconds: 30
        auth_type: none  # or "bearer" (default) / "x509" -- see below
        tools_cache_ttl: 300  # seconds; see below
```

`required_permission` is the permission string the broker's Authorization
subsystem will check before forwarding any tool call to this service.
When adding a service, also state its trust tier (Elwood v5 / Shannon:
user-tier, service-tier, or infrastructure-tier) in its deployment
manifests in the GitOps repo, and choose `required_permission` accordingly
— see docs/architecture.md "Trust tiers". `required_permission: __none__`
(open to any authenticated user) is only appropriate for user-tier
read-only services.

`auth_type` controls what per-user credential the aggregator injects into
the service call and **defaults to `bearer`** if omitted — meaning the
broker will try to mint a per-user credential for every caller, which
requires an identity provider configured for this service's `name` (see
"Adding a new Identity Provider" above) and fails with a friendly
"not linked" error otherwise. Set `auth_type: none` explicitly if the
service authorizes itself some other way (e.g. a platform k8s service
account) and needs no per-user credential forwarded at all. `auth_type: x509`
marks a service whose per-user credential is a VOMS proxy (e.g. ami-mcp):
the aggregator injects an AF Broker Identity Token (`aud` = the service's
`audience`, defaulting to its `name` — issue maniaclab/af-mcp-platform#257) and the service
redeems the caller's cached proxy itself via
`POST /v1/credentials/x509/redeem` (issue maniaclab/af-mcp-platform#112) — this requires the broker
signing key to be mounted (`broker.identityToken.existingSigningKeySecret`),
and the service to run in a mode that verifies broker JWTs and redeems
proxies (ami-mcp's `--auth broker`, via the `af-credentials` library). The new service's `name` must be added to some `identityProviders` entry's
`targets` — every `auth_type: x509` service needs an explicit entry
covering it, or the broker refuses to start naming it (there is no
synthesized fallback; see "Adding a new Identity Provider" above).
`auth_type: krb5` and `auth_type: servicex` services follow the same rule with
a `krb5-token` / `servicex-token` entry: one with no covering entry of the
matching type also refuses to boot, naming it.
For a `bearer` service, the aggregator also attempts a best-effort per-user
credential mint during `tools/list` (not only `tools/call`), so a service
whose own MCP endpoint requires auth just to list tools (e.g. rucio-mcp)
isn't invisible to every caller — see `mcp/aggregator.py`'s
`_make_client_factory` docstring for the full rationale.
For every auth type that carries a per-user credential (`bearer`, `x509`,
`krb5` and `servicex`), a caller must have linked the credential for the
service's tools to be listed: an unlinked caller's listing is skipped (no
token minted, the backend not contacted, even if it would list its tools
without a credential) and recorded as `not_linked`; a direct call of one of
its tools still returns the not-linked error. A caller whose linked
credential was rejected (`oauth21-direct` only) is likewise not listed and
is recorded as `unauthorized`. A `bearer` service whose provider needs no
user action (`broker-issued`, `condor-token`, the service-account provider)
counts as always linked, so it is listed for everyone entitled to it, and a
mint that fails for an operational reason is `unavailable`, not
`not_linked`. A `bearer` service with no resolvable credential provider is
still listed without a credential.

A caller who holds none of the service's required permissions is skipped for
every auth type before any credential is minted or request sent, and recorded
as `not_entitled` (INFO). This is not a link prompt: a direct call is refused
by the per-tool permission check.

`tools_cache_ttl` (seconds, default 300, matching fastmcp's own
`ProxyProvider` default) controls how long a cached component list for this
service may be served from a by-name lookup (e.g. resolving a tool during a
`tools/call`) before refreshing. Tool *schemas* are assumed
caller-independent, so a schema cached under one caller's credential being
served to another isn't a credential leak — only set this to `0` for a
service whose tool list genuinely personalizes per caller.

`timeout_seconds` (default 30) is the per-request read timeout for calls to
this service. It does not bound `tools/list`: the broker gives each service
one broker-wide listing deadline, `MCP_LIST_TIMEOUT_SECONDS` (default 10),
covering that service's whole listing attempt including list-time credential
setup. A service that has not answered by then is left out of that `tools/list`
(the other services' tools are returned as normal), logged as
`aggregator.service_list_failed` with `reason: unavailable`, and shown as
`unavailable` to every caller until a listing succeeds. The failure is
negative-cached for 30 seconds per caller, so a service that stays down costs
each caller the deadline at most once per 30 seconds. The deadline also bounds
`GET /v1/catalog/{service}/tools` (the portal's Methods list). The chart does
not expose it; set the environment variable on the broker pod if the default
does not suit.

### `apply_namespace` — tool naming

`apply_namespace` controls whether the aggregator mounts this service's
tools as `<prefix>_<toolname>` and **defaults to `true`** — the safe
choice, since it's what prevents two services from advertising the same
tool name and one silently shadowing the other in `tools/list`. Leave it
unset unless you have a specific reason to change it.

Set it to `false` only for a service whose tools are already self-prefixed
at the source (baked into the tool names the service itself advertises,
not added by the aggregator). rucio-mcp is the shipped example: it serves
tools already named `rucio_list_dids`, `rucio_whoami`, etc., so leaving
`apply_namespace: true` would double-prefix them into
`rucio_rucio_list_dids`. The shipped `services.yaml` therefore sets
`apply_namespace: false` on its `rucio` entry, and callers see the plain
`rucio_list_dids` name. The aggregator routes calls to an `apply_namespace:
false` service by that same prefix, so every tool it advertises must be
named `<prefix>_<tool>` -- a tool name missing the prefix is unreachable,
and it is hidden from `tools/list` unless its name happens to match another
service's prefix (in which case it is attributed to that service instead).

`false` is only safe when no other configured service can advertise an
overlapping tool name — with one rucio site configured, that holds. It
stops holding the moment a second self-prefixed service enters the picture:
configuring both an ATLAS and an ESCAPE rucio site as separate services
(see the shipped `services.yaml` comment) means both would advertise the
same un-namespaced `rucio_*` names, and fastmcp resolves un-namespaced
mounts in registration order — the second one silently shadows the first
instead of failing loudly. The accepted fix for that case is to set
`apply_namespace: true` on both site entries and accept the resulting
double-prefixed names (`rucio_atlas_rucio_whoami`, `rucio_escape_rucio_whoami`)
— ugly, but unambiguous and requires no upstream rucio-mcp change. See
maniaclab/af-mcp-platform#113 for the
full tradeoff discussion.

#### `apply_namespace: false` couples `prefix` to the backend's tool names

With `apply_namespace: false`, `prefix` is no longer a name the broker
chooses: it has to match the prefix the backend puts on its own tool
names. The same goes for every per-tool `required_permission` key and
every `exclude_tools` entry, since those are written with the backend's
names too. Routing, entitlement and audit all find a tool's service from
`<prefix>_`. A tool without that prefix belongs to no service, so callers
never see it.

So a backend-side rename breaks the service even though the broker config
never changed. When atlas-search-mcp-bridge renamed `atlas_opensearch_*` to
`aos_*` while the deployment still had `prefix: atlas_opensearch`, all of
the service's tools disappeared for every caller. This happened twice. Each
time the backend was reachable and listed its tools without error, so
nothing looked broken. The fix is config-only: set `prefix` to the
backend's new prefix (`aos`) and rename the `required_permission` and
`exclude_tools` keys to match. Upgrade the backend and the service entry in
the same change.

The broker reports the mismatch in the following places, as of the last
time any caller listed the service's tools:

- **Tool mapping drift** (`GET /v1/admin/tool-mapping-drift`, also the
  portal Admin page): the service appears with its expected `prefix`,
  `routable` / `advertised` counts, and an **unroutable** list of the
  backend's offending tool names. A dict-form `required_permission` also
  shows every old key as **stale**.
- **Service status**: if the backend advertises tools and none of them can
  be routed, `GET /v1/catalog` and `af_list_mcp_servers` report the service
  as `misconfigured` ("No routable tools ...") rather than `available`.
- **Metrics**: `af_mcp_service_tools_advertised` and
  `af_mcp_service_tools_routable` (gauges, by `service`), and
  `af_mcp_tool_mapping_drift_total{kind="unroutable"}`. The chart's optional
  `prometheusRule` (`prometheusRule.enabled: true`) alerts as
  `AfMcpServiceNoRoutableTools` once routable stays at 0 with advertised
  above 0 for 15 minutes.
- **Logs**: one `aggregator.tool_prefix_mismatch` warning per upstream
  listing per service, carrying `service`, `prefix`, `count` and a `sample`
  of the offending names.

If only some of the tools are unroutable, the service stays `available`
(the rest still work), but drift still lists the unroutable ones.

Whatever you choose, the deployed tool names are what callers actually see
via `tools/list` on `/mcp` — confirm the names you expect show up there (see
Verification below) rather than assuming from the config alone. `GET
/v1/catalog` and the portal's Services page show the service itself (name,
permission, auth type); the individual tool names live one level down at
`GET /v1/catalog/{service}/tools`, which the portal fetches when a server
card's Tools section is expanded.

### `exclude_tools` — hiding backend tools entirely

`exclude_tools` is a list of native (pre-namespace) tool names a backend
should never be exposed for, at all — not "gated behind a permission", but
absent from `tools/list` and refused on `tools/call` exactly as if the
backend never advertised them:

```yaml
- name: condor_service
  prefix: condor
  url: "http://condor-mcp:8000/mcp"
  required_permission: manage_jobs
  exclude_tools: ["advertise_to_collector"]
```

Use this for a backend tool that's infrastructure-facing with no user story
behind the broker (condor-mcp's `advertise_to_collector`, the shipped
example), not for something you merely want fewer callers to reach — that's
what per-tool `required_permission` (Step 2 below) is for. Names are
whatever the provider itself sees, which follows `apply_namespace` the same
way `required_permission`'s dict keys do: the backend's own name for the
(default) namespaced case, or the raw name including its self-declared
prefix when `apply_namespace: false`. A name that never appears in the
backend's own listing logs a one-time `aggregator.exclude_tools_not_found`
warning — almost always a typo.

### `docs_url` — linking to where the service is described

`docs_url` is an optional link, so an existing registry keeps working
unchanged:

```yaml
- name: rucio-mcp
  prefix: rucio
  url: "http://rucio-mcp:8000/mcp"
  required_permission: read_data
  docs_url: "https://docs.example.org/rucio"
```

It must be an absolute `https` URL; `http` is accepted only for `localhost`,
`127.0.0.1` and `::1` (a local dev docs server). Anything else (a relative
path, a bare host name, `javascript:`, an empty string) stops the broker at
startup naming the service and the field.

The portal shows it on the service's card as "About this service" for every
status, and as the call to action on an "Access required" card. `GET
/v1/catalog` and `af_list_mcp_servers` return it as `docs_url` for every
status (`null` when unset).

**Granting groups.** When a caller lacks a service's permission, the broker
also names the Keycloak groups whose membership grants it, computed from
`policy.yaml`'s `group_permissions` and the service's `required_permission`.
The catalog and `af_list_mcp_servers` return them as `granting_groups`, the
portal lists them ("Granted by membership in: ..."), and the permission-denied
tool error appends them, so a user learns *which* group to ask to join. The
rules:

- `__authenticated__` is never listed. Every caller already has it, so it is
  not a membership anyone can request.
- For a single `required_permission`, the groups are those granting it.
- For a per-tool `required_permission` map, the catalog entry lists the union
  of the groups granting any of the tools' permissions. The service reads as
  "access required" only when the caller holds none of them, so any listed
  group unlocks at least one tool. A permission-denied tool error is narrower:
  it names only the groups granting the permission of the tool that was
  called.
- A tool no group can reach (a per-tool map with no entry for it and no
  `__default__`) gets no groups, since no membership would help.

`granting_groups` is non-empty only while the caller lacks the permission
(`status: permission_required`). Group names are only returned to
authenticated callers.

### Naming conventions

New services are named `<backend>_service` per the Elwood v5 glossary (e.g.
`rucio_service`). Methods (MCP "tools") use `verb_noun` naming (e.g.
`list_dids`, `submit_job`). This documents the convention for new services —
it renames nothing that already exists.

**`name` is the registry identity, not the wire audience.** For AF-native
(x509/broker-issued) services, the broker mints an AF Broker Identity Token
whose `aud` each backend validates. That `aud` is the service's `audience`
field, defaulting to `name` — so set an explicit `audience` and you can adopt
the `<backend>_service` name (registry key, catalog, audit label) while the
backend keeps validating its historical audience. Renaming `name` *without* an
explicit `audience` silently re-points the contract and 401s the backend
(learned the hard way, 2026-08-26 — see docs/auth.md's "AF Broker Identity
Token"). A rename is: `name: <backend>_service` + `audience: <old-name>`, with
the identity-provider `targets` updated to the new name in lockstep.

**Reserved: the `af` prefix and the builtin gateway service name.** The
registry always carries a builtin gateway service (issue maniaclab/af-mcp-platform#240) — the
gateway's own identity, catalog, and usage methods (`af_whoami`,
`af_list_identities`, `af_list_mcp_servers`, `af_link_identity`, `af_usage`,
`af_search_tools`, `af_rate_limits`),
served by the aggregator itself rather than proxied to any backend. Its name
defaults to `gateway_service` and is deployment-configurable
(`broker.builtinServiceName` / `BUILTIN_SERVICE_NAME`); the reserved `af`
prefix is fixed, since the method wire-names are built from it. It is not a
`services.yaml` entry and cannot be one: an entry claiming the `af` prefix or
the configured builtin name fails registration with a clear error, since
either would let a configured service shadow (or replace) the methods a caller
relies on precisely when everything else is broken.

---

## Step 2 — Pick (or reuse) a permission for the service

`required_permission` in `services.yaml` (Step 1 above) is the **sole**
declaration of what a service target requires — the service registry, not
`policy.yaml`, is authoritative here (see issue maniaclab/af-mcp-platform#60). `policy.yaml`'s only
remaining job is mapping permissions to Keycloak groups via
`group_permissions` (Step 3 below).

`required_permission` has four forms:

- **A permission name** (e.g. `read_data`) — the caller must hold that
  permission, granted via `group_permissions`, for every tool this service
  exposes.
- **`__none__`** — open to any authenticated user; no permission needed.
  Use this only as a deliberate, explicit opt-in.
- **Omitted entirely** — no permission gate; the credential layer becomes
  the gate instead (the caller must have a linked identity / mintable
  credential for this target, which is itself the authorization). The
  broker **refuses to start** if a service omits `required_permission` and
  no credential provider resolves for its target either (e.g. `auth_type:
  bearer` with no `identity_providers` entry naming it, or `auth_type: none`
  with nothing registered) — that combination would mean the service has no
  gate at all, neither a permission nor a credential requirement.
- **A dict, keyed by tool name** — different tools of the same service can
  require different permissions:

  ```yaml
  required_permission:
    __default__: manage_jobs     # optional -- see below
    query_jobs: read_monitoring
    query_history_db: read_monitoring
  ```

  Keys are the tool's **native** name — the name the backend itself
  advertises, before the aggregator's `<prefix>_` namespacing is applied (or
  the raw name, unchanged, if `apply_namespace: false`) — so the same key
  works regardless of that choice. `__default__` is the permission any tool
  *not* listed as its own key falls back to, and it's **optional, not
  required**: if you omit it, an unlisted tool is disabled outright (nobody
  can call it, regardless of what they hold) rather than silently inheriting
  some other tool's permission or falling open. This is deliberate —
  per-tool gating is opt-in, so a new tool a backend adds later can never
  slip through under a permission nobody meant to grant it. Give every tool
  you want reachable its own key, or set `__default__` to whatever you want
  the safe fallback to be — usually the service's *most* privileged
  permission, with only the genuinely read-only tools de-escalated by their
  own key, exactly as the example above does for `query_jobs`/
  `query_history_db`. A service can appear as a target under more than one
  permission's "your access" grants (`GET /v1/permissions`) when it uses
  this form, and
  `GET /v1/catalog/{service}/tools` reports each visible tool's own resolved
  permission — `GET /v1/catalog`'s single `permission` field is `null` for a
  dict form with no `__default__`, since there's no one value to summarize.

  If a backend renames or adds tools, the dict and the backend's listing
  drift apart: **unmapped** tools (advertised, no key, no `__default__`) are
  silently disabled, and **stale** keys map nothing (for an
  `apply_namespace: false` service a rename can also make the tools
  **unroutable** — see the `apply_namespace` section above). The broker logs
  `entitlement.tool_mapping_drift` once per change, counts them in
  `af_mcp_tool_mapping_drift_total`, and lists them at
  `GET /v1/admin/tool-mapping-drift` (the portal's admin page), as observed
  when a caller lists the service's tools.

**Permission names must be built-in or declared.** Besides the built-in
permissions (`read_data`, `submit_jobs`, ... see `PERMISSIONS` in
`authorization/base.py`), a site can invent its own, but it must declare the
permission's action type (`read` or `state_change`) so the catalog and audit
labels are right:

```yaml
entitlements:
  custom_permissions:
    exec_jobs: state_change
```

The broker **refuses to start** if a service requires a permission that is
neither built-in nor listed in `custom_permissions` (an unknown name could
otherwise only be labelled `read`). Declaring it does not grant it to anyone;
Step 3 still applies.

**Overriding a tool's action type.** A tool's `action_type` (`read` or
`state_change`) comes from its permission. To override it for specific tools,
use `entitlements.target_action_types`. Keys are **service names** (the
`name` in `services.yaml`, not the `prefix`), and the globs match the **wire
tool name** a caller sees, including the `<prefix>_` namespace unless the
service sets `apply_namespace: false`:

```yaml
entitlements:
  target_action_types:
    condor_service:
      "condor_exec_*": state_change
```

A key naming no registered service, or a glob matching no tool, silently
overrides nothing. A value other than `read` or `state_change` is a boot
error, naming the service, glob and value.

If an existing permission already covers the new service (e.g. a generic
`read_metadata` that several services already require), reuse it and skip to
Step 4 — no policy change needed. Only continue to Step 3 if you're
introducing a genuinely new permission name.

---

## Step 3 — Map the permission to Keycloak groups (if new)

If you added a new permission in Step 2, map it to one or more AF Keycloak groups
in the HelmRelease values:

```yaml
values:
  entitlements:
    # my-new-service:use is not a built-in permission, so declare its
    # action type (Step 2) or the broker refuses to start
    custom_permissions:
      my-new-service:use: read
    group_permissions:
      # existing mappings omitted
      af-my-new-service-users:
        - my-new-service:use
```

Principals in the `af-my-new-service-users` Keycloak group will be granted
`my-new-service:use`. If you forget this step (or typo the permission name),
the broker **refuses to start**, naming both the service and the permission
it can't reach — see docs/auth.md's "Group-to-Permission Mapping Example".

---

## Step 4 — Declare the pods behind the service for the NetworkPolicy

The chart generates the broker's egress NetworkPolicy from the URLs already in
your values: every `aggregator.services[].url`, plus `broker.oidc.internalUrl`
(`oidc.issuer` when that is empty), the Vault `addr`, each identity provider's
`serviceUrl` / `tokenEndpoint` / `revocationEndpoint`,
`broker.credmon.htcondorApiUrl`, and `broker.otlp.endpoint` while an OTLP
signal is on. What each URL becomes:

- **In-cluster host.** `http://svc:8080` is a Service in the release
  namespace; `<service>.<namespace>.svc[.cluster.local]` names its namespace.
  The rule pairs that namespace with the pods behind the Service, on the URL's
  port (80 for `http://`, 443 for `https://` when the URL has none).
- **External host.** A NetworkPolicy cannot select a DNS name, so every
  external host shares one rule to public addresses on port 443 and the port
  of each external URL. Pods are dual-stack, so the rule has one `ipBlock`
  per family in `networkPolicy.ipFamilies` (default `[IPv4, IPv6]`): without
  the `::/0` block IPv6 egress is dropped and clients that try IPv6 first
  stall until they fall back. A single-stack cluster lists one family. RFC-1918, IPv6 ULA (`fc00::/7`, which
  includes the pod range), link-local and the cloud metadata address
  `169.254.169.254/32` are always excluded; list the facility's own node
  ranges (kubelet, sshd and the Kubernetes API live there) in
  `networkPolicy.egress.external.exceptCidrs`, IPv4 and IPv6 together.

A URL cannot name the pods, so **every in-cluster host needs an entry under
`networkPolicy.egress.endpoints`**, keyed by the host part of the URL. The render
fails naming the host if it is missing, so a rule never opens a whole
namespace by accident.

- `podSelector` (required): `matchLabels` of the pods behind the Service.
  Take the Service's own selector (`kubectl get svc <svc> -o
  jsonpath='{.spec.selector}'`), leaving out labels that change at runtime
  (OpenBao's `openbao-active`). `{}` opts into every pod in the namespace.
- `targetPort`: a NetworkPolicy matches the **pod's** port, not the
  Service's. A Service on port 80 that forwards to a pod listening on 9000
  needs `targetPort: 9000`, or the rule opens port 80 and the connection
  hangs. `kubectl get endpointslice -n <ns> -l kubernetes.io/service-name=<svc>`
  shows the pod port.
- `namespace`: declares a host that is not a `*.svc` name as served by pods
  in that namespace; see below.

```yaml
values:
  networkPolicy:
    egress:
      endpoints:
        rucio-mcp.mcp.svc.cluster.local:
          targetPort: 9000
          podSelector:
            app.kubernetes.io/instance: rucio-mcp
            app.kubernetes.io/name: rucio-mcp
      external:
        exceptCidrs: [192.0.2.0/23, 2001:db8:10:200a::/64]
```

### A public hostname that is served in the same cluster

A public hostname resolves to a load balancer IP, which kube-proxy rewrites to
the ingress controller's (or Gateway's) private pod IPs *before* NetworkPolicy
is evaluated. The destination is then a private pod IP, so the public rule
never matches it, and the broker hangs on a URL that works from a laptop.
Either point the URL at the in-cluster Service (the usual fix, e.g.
`broker.oidc.internalUrl`, while `oidc.issuer` stays the public name that
appears in tokens), or declare the host as served by those pods:

```yaml
values:
  networkPolicy:
    egress:
      endpoints:
        hub.example.org:
          namespace: envoy-gateway-system
          targetPort: 10443        # the Gateway pods' port, not the Service's 443
          podSelector:
            gateway.envoyproxy.io/owning-gateway-name: public
```

Destinations no URL names (a public hostname whose URL is not in the values,
such as client metadata documents fetched from user hostnames; a node
service such as an S3 NodePort or XCache) go in `networkPolicy.egress.extraEgress`,
a list of NetworkPolicy egress rules appended verbatim. An `ipBlock` there
covers one address family: add an IPv6 twin next to each IPv4 block.

### Switches, ingress, and extending the policies

- `networkPolicy.enabled: false` renders no NetworkPolicy objects at all; it
  is the full opt-out.
- `networkPolicy.egress.generate: false` keeps the broker's ingress rules
  and drops every URL-derived egress rule (the public-internet rule, the
  in-cluster rules, and the Postgres and shared-state store rules). The
  broker policy then allows DNS and `networkPolicy.egress.extraEgress` only,
  so something must allow the rest: your own NetworkPolicies, or
  `extraEgress`.
- Ingress sources are `networkPolicy.ingress.broker.sources` (API and MCP on
  8080, metrics on 9090; the in-cluster JWKS clients are generated, see below) and `networkPolicy.ingress.portal.sources` (8081):
  lists of `{namespaceSelector, podSelector, ports}`, with at least one
  selector. The defaults are the stock `ingress-nginx` and a `monitoring`
  namespace; a list you set replaces the default. `extraIngress` appends raw
  rules. The chart's own helm-test pod is always allowed on 8080.
- The chart renders no CNI-specific objects. NetworkPolicies are additive,
  so a site that needs more adds NetworkPolicies of its own next to the
  chart's, selecting the broker pods by their labels, as a facility's
  supplemental policies do. Another set of rules is never a patch to these.

### The backends' way back: the JWKS ingress rule

A client that verifies a broker-signed token fetches the broker's
`/.well-known/jwks.json`, so it must reach the broker's API port (8080). Those
clients are the token services (the `serviceUrl` of a `condor-token`,
`krb5-token`, `servicex-token` or `x509` identity provider) and the backends
that authenticate with an AF Broker Identity Token: a service with `auth_type`
`x509`, `krb5` or `servicex`, or one that a `broker-issued` entry targets. A
backend that holds only an upstream token (an `oauth21-direct` or
`keycloak-brokered` target, a `condor-token` target, `auth_type` `bearer` or
`none`) never reads the JWKS and is not a source, because the rule opens the
whole API port. The chart generates the rule from the same URLs and the same
`networkPolicy.egress.endpoints` entries as the egress rules: each client that
names an in-cluster host becomes a peer selecting the pods behind it (their
namespace and `podSelector`; `targetPort` does not apply, since the client
connects to the broker's port, not its own). So Step 4's `endpoints` entry for a
new backend covers both directions.

- External hosts are skipped: a NetworkPolicy cannot select a DNS name, so
  their access comes through `networkPolicy.ingress.broker.sources` (the
  ingress controller) or `extraIngress`. A host declared through
  `endpoints.<host>.namespace` as served by an ingress controller or Gateway
  selects that controller's pods, not the backend's; the backend's own pods
  need an `extraIngress` rule in that case.
- With no in-cluster client the rule is omitted: an empty `from` would
  allow every source.
- The peers are selectors, so `networkPolicy.ipFamilies` does not change the
  rule.
- `networkPolicy.ingress.broker.jwks.generate: false` drops the rule, for a
  site that manages the clients' access itself. The rule does not depend on
  `networkPolicy.egress.generate`: with it on, every in-cluster client URL
  needs its `endpoints` entry even while `egress.generate` is false.
  `extraIngress` still appends raw rules.

### Stores whose URL lives in a Secret

The Postgres usage store and the shared state store (Redis or a compatible
server) are reached through URLs held in Secrets, so no URL names their pods.
Each declares its peer in the shape of an `endpoints` entry, minus the host:

```yaml
values:
  broker:
    usage:
      postgres:
        networkPolicy:
          namespace: database         # empty = the release namespace
          port: 5432                  # the default
          podSelector:                # required; `{}` allows the whole namespace
            postgres-operator.crunchydata.com/cluster: example-usage
            postgres-operator.crunchydata.com/data: postgres
    sharedState:
      networkPolicy:
        namespace: cache
        port: 6379                    # the default
        podSelector:
          app.kubernetes.io/name: redis
        # cidr: 203.0.113.0/24        # a managed instance outside the cluster
        #                             # replaces namespace and podSelector
```

Like an `endpoints` entry, `podSelector` is required (the render fails naming
the key), so a rule never opens a whole namespace by accident. The rules are
rendered only while the store is configured and, like every egress rule,
dropped by `networkPolicy.egress.generate: false`.

Inspect the result with
`helm template ... | yq 'select(.kind == "NetworkPolicy")'`; a backend that
times out on the first call usually has a wrong `targetPort`.

---

## Step 5 — Redeploy

```bash
flux reconcile helmrelease af-mcp-platform --namespace flux-system --with-source
```

Flux will render the new HelmRelease values, update the aggregator ConfigMap, and
roll the broker pods. The new service appears as its own entry in
`GET /v1/catalog` once the pods are healthy; its individual tool names show up
in `tools/list` over `/mcp` (see Verification below).

---

## Tool-authoring conventions

Steps 1–5 wire a service in with no code. The tools the backend itself
advertises are a separate matter: the aggregator forwards them verbatim, so the
quality of each tool's description, schema, annotations and error text is set
at the source. The portal's Services page renders service and tool descriptions
as Markdown, sanitized: raw HTML is shown as text, images are replaced by their alt text, and only
`http(s)` and `mailto:` links are kept. Those conventions, and the rest of what a backend must do to fit
the platform (transport, authentication, size limits), are the
[MCP Design Guide](mcp-design.md), a MUST/SHOULD checklist with a way to verify
each item. Two of its items are service-entry fields you set alongside the
Step 1 entry and are documented in the guide: [`agent_policy`](mcp-design.md#p2-write-an-agent_policy-for-the-service)
and [`trust_tier`](mcp-design.md#p3-declare-a-trust_tier).

---

## Verification

`/v1/catalog` needs a Keycloak access token (`aud=mcp-gateway`, e.g. copied
out of a logged-in portal session); `/v1` refuses a PAT.

```bash
read -s -p "Keycloak access token: " KEYCLOAK_TOKEN
export KEYCLOAK_TOKEN

# Check the broker sees the new service as a catalog entry
curl -fsS -H "Authorization: Bearer $KEYCLOAK_TOKEN" \
  https://mcp.example.org/v1/catalog | jq '.servers[].name'

# Confirm the new service's entry has the fields you expect
curl -fsS -H "Authorization: Bearer $KEYCLOAK_TOKEN" \
  https://mcp.example.org/v1/catalog | jq '.servers[] | select(.name=="my-new-service")'
```

`/v1/catalog` reports one entry per service, not per tool — per-tool
enumeration lives at `GET /v1/catalog/{service}/tools` (namespaced the same
way `/mcp` namespaces them). To confirm the actual tool names callers will
see end-to-end, talk to the aggregator's MCP protocol surface directly:

```bash
read -s -p "Bearer token: " MCP_BEARER_TOKEN
export MCP_BEARER_TOKEN
E2E_BROKER_URL=https://mcp.example.org pixi run test-e2e
```

This is the same check [Connecting a Client](connecting-a-client.md)
recommends for sanity-checking a token — it asserts the tools visible to the
caller (`pytest -rA` with `-k tools_list` shows the failing list in full)
and calls one of them.

---

## Worked example: one rucio-mcp per site

rucio-mcp fronts more than one Rucio VO/instance (ATLAS, ESCAPE, ...), and
each site is its own OAuth 2.1 authorization surface — rucio-mcp acts as an
OAuth 2.1 AS proxy per site, not one shared AS for all of them. This page is
the operator procedure for wiring up one additional site, using the
`oauth21-direct` identity-provider type (see below).

Each site is both an [Adding a Service](adding-a-service.md) case (a new
`aggregator.services` entry) and an identity-provider case (a new
`broker.identityProviders` entry) — this page is the concrete, two-site
worked example; read the rest of this page and
[Identity provider types](auth.md#identity-provider-types) first for what each field means in
general.

### The shape: `oauth21-direct`, not `keycloak-brokered`

rucio-mcp is itself an OAuth 2.1 authorization server, so it's wired up the
same way any `oauth21-direct` backend is (see
[auth.md's identity provider types](auth.md#identity-provider-types) and
[architecture.md's CIMD section](architecture.md#client-id-metadata-document-cimd)):
the broker acts as a direct OAuth 2.1 client to each site's authorize/token
endpoints, identifying itself via its own CIMD document
(`GET /.well-known/cimd`) instead of registering per site through Dynamic
Client Registration. **No Keycloak Identity Provider is created for rucio-mcp
at all** — an earlier design (maniaclab/af-mcp-platform#62)
proposed one per site, but it was never built; `oauth21-direct` is what
shipped.

This is a different shape from the `atlas-oidc` `keycloak-brokered` provider
that services PanDA and AMI: that one *is* a Keycloak Identity Provider (the
user links their CERN account, Keycloak stores the resulting token, and the
broker retrieves it via `GET /realms/<realm>/broker/atlas-oidc/token`). Rucio
sites don't use that path or its prerequisites — no "Store Tokens" IdP
config, no `read-token` client role (see
[auth.md's `read-token` role section](auth.md#required-keycloak-role-brokers-read-token))
— because there is no Keycloak IdP in the loop for them.


### Per-site endpoint pattern

rucio-mcp serves each site's OAuth 2.1 surface under `/site/{site}`, not a
shared path:

| Purpose | URL |
|---|---|
| Authorize | `https://rucio-mcp.example.org/site/<site>/authorize` |
| Token | `https://rucio-mcp.example.org/site/<site>/token` |
| Issuer | `https://rucio-mcp.example.org/site/<site>` |
| MCP endpoint (aggregator backend `url`) | `https://rucio-mcp.example.org/site/<site>` |

`<site>` is the Rucio VO/instance name (`atlas`, `escape`, ...). Everything
below is per-site: adding a third site means repeating both config blocks
with a new `<site>` value, not editing the existing entries.


### What to configure per site

Two config additions, both in the deploying HelmRelease's `values`, no chart
template edits:

**1. `broker.identityProviders` — an `oauth21-direct` entry.**

```yaml
broker:
  publicOrigin: "https://mcp-portal.example.org"  # see below — must be the portal's origin
  identityProviders:
    - type: oauth21-direct
      alias: rucio-mcp-<site>
      targets: ["rucio-mcp-<site>"]
      authorizationEndpoint: "https://rucio-mcp.example.org/site/<site>/authorize"
      tokenEndpoint: "https://rucio-mcp.example.org/site/<site>/token"
      issuer: "https://rucio-mcp.example.org/site/<site>"
      displayName: "Rucio MCP for <Site>"
      enables: "Access to rucio-mcp for <site> on your behalf"
```

`alias` and the single entry in `targets` both follow `rucio-mcp-<site>` —
this is convention, not a requirement, but it's what the deployed config
uses and keeps the identity-provider alias, its target, and the matching
`aggregator.services` entry (below) trivially traceable to each other.

**2. `aggregator.services` — a matching service entry.**

```yaml
aggregator:
  services:
    - name: rucio-mcp-<site>
      prefix: rucio-<site>
      url: "http://rucio-mcp.<namespace>.svc.cluster.local:80/site/<site>"
      transport: http
      required_permission: read_data
      auth_type: bearer
```

`name` must match the `targets` entry above — that's how
`CredentialRegistry` (see [adding-a-service.md](adding-a-service.md)) knows
which identity provider services this backend's credential. `prefix` is
distinct per site (`rucio-atlas`, `rucio-escape`, ...) so the aggregator can
tell the sites' tools apart; `url` is the in-cluster Service address rather
than the public hostname used for the authorize/token endpoints above, since
tool calls stay inside the cluster.

`required_permission: read_data` is the same permission across every site —
reuse it (see [adding-a-service.md's Step
2](adding-a-service.md#step-2-pick-or-reuse-a-permission-for-the-service)),
no new `policy.yaml` entry needed as long as the groups you want to grant
Rucio access already map to `read_data` (see
[auth.md's Group-to-Permission Mapping Example](auth.md#group-to-permission-mapping-example)).

#### Why `broker.publicOrigin` must be the portal's origin

`broker.publicOrigin` is what every `redirect_uri` the broker constructs for
*any* `oauth21-direct` provider is built from — not just rucio-mcp's, but
every site's. It must be the exact origin the portal SPA is served from
because the linking flow's nonce cookie is host-only: the portal's own
same-origin fetch to `/v1/oauth/authorize/{alias}` sets the cookie on
whichever host received that call, and the authorization server's redirect
back to `<publicOrigin>/v1/oauth/callback/{alias}` only carries that cookie
if it lands on the same host. This is a broker-wide setting, not a per-site
one — see
[architecture.md's CIMD section](architecture.md#client-id-metadata-document-cimd)
for the full mechanics, and set it once regardless of how many rucio-mcp
sites (or other `oauth21-direct` backends) you configure.

#### The CIMD client-id mechanism, concretely for rucio-mcp

The broker's `GET /.well-known/cimd` document (served on the broker's own
host, e.g. `https://mcp.example.org/.well-known/cimd`) is a
self-describing client registration: its `client_id` is the literal URL used
to fetch it, and its `redirect_uris` list one entry per configured
`oauth21-direct` provider — so adding a second rucio-mcp site adds a second
`redirect_uris` entry automatically, no separate registration step.

This is a two-sided fit, not just the broker being economical about
registration: rucio-mcp itself (`rucio_mcp/server.py`) deliberately disables
Dynamic Client Registration and authenticates clients solely via CIMD,
advertising `client_id_metadata_document_supported: true` in its OAuth 2.1
authorization server metadata for every site. That's why `OAUTH21_CLIENT_ID`
(the chart's `ingress.mcpHost`-derived CIMD URL) is what identifies the
broker to rucio-mcp, rather than a client id issued through a registration
step — rucio-mcp has no `/register` endpoint or per-client registry to
register against in the first place.


### The linking flow the user experiences

1. On the portal's Identities page, the user clicks **Link** next to "Rucio
   MCP for ATLAS" (or whichever site's `displayName`).
2. The portal SPA calls `GET /v1/oauth/authorize/rucio-mcp-atlas` with its
   own bearer token and `Accept: application/json`, gets back an
   `authorize_url`, and navigates the browser there. The broker sets an
   HttpOnly nonce cookie on this call.
3. The browser lands on rucio-mcp's `/site/atlas/authorize` — rucio-mcp
   handles whatever authentication that site requires on its own; the broker
   is not involved in that step.
4. rucio-mcp redirects the browser back to the broker's
   `<publicOrigin>/v1/oauth/callback/rucio-mcp-atlas` with an authorization
   code (or an error, per OAuth 2.1 §4.1.2.1 — the broker surfaces either
   case, see `broker/src/af_mcp_broker/api/oauth21.py`'s `callback` route).
5. The broker validates the returned `state` and nonce cookie, exchanges the
   code for a token at rucio-mcp's `/site/atlas/token` endpoint, and stores
   the result in its own OAuth 2.1 `TokenStore` — Vault/OpenBao-backed in
   production (`broker.oauth21.tokenStore.backend: vault`), keyed by
   `(subject, alias)`. **This token lives in the broker's own store, not
   Keycloak** — unlike the `atlas-oidc` path, there's no Keycloak
   stored-broker-token involved anywhere in this flow.
6. The portal redirects back to the Identities page with a confirmation that
   `rucio-mcp-atlas` is now linked.

From here, a tool call against a rucio-mcp-backed tool the caller's
permissions allow (`read_data`) has the broker fetch (and refresh, near
expiry) this stored token and forward it as the tool call's bearer
credential — the same `auth_type: bearer` path any other backend uses.


### Naming consequence: double-prefixed tool names

rucio-mcp's tools are already self-prefixed at the source (`rucio_whoami`,
`rucio_list_dids`, ...). With two sites configured, each as its own
`aggregator.services` entry, `apply_namespace` is left at its default
(`true`) rather than set to `false` — a single un-namespaced `rucio_*` mount
would be ambiguous once a second site can advertise the same tool names (see
[adding-a-service.md's `apply_namespace`
section](adding-a-service.md#apply_namespace-tool-naming) for the full
tradeoff and why `false` only stays safe for exactly one rucio-mcp backend).
The result callers actually see is double-prefixed tool names —
`rucio-atlas_rucio_whoami`, `rucio-escape_rucio_whoami` — ugly, but
unambiguous. This isn't a per-site config knob; it falls directly out of
`apply_namespace`'s default once more than one self-prefixed backend is
configured, and applies equally to a third or fourth site.

---

## Worked example: an x509 backend (ami-mcp)

What an operator (the deployment's GitOps side) needs in place for an x509 backend —
ami-mcp is the first — to work end-to-end over `/mcp`. Code references:
`mcp/aggregator.py`'s x509 branch, `api/credentials.py`'s redeem endpoint,
`credentials/voms_service.py` + `credentials/x509_vault.py` (the
voms-token-service mint path), and the
[af-credentials](https://github.com/maniaclab/af-credentials) client
library (its own repository and PyPI package).

### The chain

```
user (portal LINK, one-time passphrase entry)
  → broker mints VOMS proxy via voms-token-service
  → broker stores passphrase + proxy in Vault/OpenBao (VaultX509Store)
LLM client → mcp.example.org /mcp
  → aggregator mints AF Broker Identity Token (aud=ami) per call
  → ami-mcp verifies it against the broker JWKS (af-credentials)
  → ami-mcp redeems the proxy: POST /v1/credentials/x509/redeem
      (expired? broker re-mints hands-free with the stored passphrase)
  → ami-mcp runs the AMI call with the proxy, deletes it immediately
```

The broker never mounts user homes: minting happens in voms-token-service,
named by the `serviceUrl` of the x509 identity-provider entry. There is no
synthesized fallback for an entry-less `auth_type: x509` backend, so every
such backend needs an explicit `identityProviders` entry (step 3 below).


### Broker side (this chart)

1. **Signing key** — `broker.identityToken.existingSigningKeySecret` must be
   set (same key the broker-issued / condor-token providers use). Required
   at boot whenever an x509 entry exists: the broker refuses to start,
   naming the affected services, when it is missing.
2. **Service entry** — `aggregator.services` gets ami with
   `auth_type: x509`. That flag drives aggregator identity-JWT injection
   and the redeem endpoint's audience gate.

   ```yaml
   aggregator:
     services:
       - name: ami
         prefix: ami
         url: http://ami-mcp.<namespace>.svc.cluster.local:8000/mcp
         auth_type: x509
         required_permission: read_metadata   # or as policy dictates
   ```

3. **Identity-provider entry** — `broker.identityProviders` gets a
   `type: x509` entry targeting the backend. The broker refuses to start
   when an `auth_type: x509` backend and the x509 entries' `targets` drift
   in either direction, including the entry-less case — there is no
   synthesized fallback, so every x509 backend needs an explicit entry.

   ```yaml
   broker:
     identityProviders:
       - type: x509
         alias: x509
         displayName: "Grid certificate (x509)"
         enables: "VOMS proxy minting for x509-authenticated backends"
         targets: ["ami"]
         serviceUrl: "http://voms-token-service.<namespace>.svc.cluster.local:8080"
         voms: "atlas"      # required: the experiment's VOMS attribute set
         valid: "192:00"    # optional, default
   ```

   Multiple entries with different `serviceUrl`/`voms` values are supported
   (e.g. a second VO minting at its own voms-token-service).

4. **Proxy minting prerequisites** — a running voms-token-service (see
   below). The broker needs no home-directory mount. Until a user has
   linked, redeem returns the actionable 404 and ami-mcp surfaces "mint one
   at the AF portal".


### voms-token-service

The service lives in its own repository
([maniaclab/voms-token-service](https://github.com/maniaclab/voms-token-service);
repo shape mirrors condor-token-service). Flux entries mirror
the deployment's GitOps repository's condor-token-service set:

- Deployment + Service from `charts/voms-token-service`; the **homes PVC
  mounts on this pod only** (read-only), never on the broker.
- Service values: `brokerJwksUrl`, `brokerIssuer`, audience
  `voms-token-service`, `HOME_ROOT` (the `.globus` parent directory root on
  the mounted PVC — configurable, default `/home`).
- NetworkPolicy: broker → voms-token-service egress only; the service needs
  no egress beyond VOMS servers (plus the broker JWKS endpoint).

#### Broker settings (per x509 identityProviders entry / chart values)

| Setting | Meaning |
| --- | --- |
| entry `serviceUrl` | Base URL of the service (no path). Required. |
| entry `audience` | `aud` minted into the mint call's AF Broker Identity Token; must match the service's `EXPECTED_AUDIENCE` (default `voms-token-service`). |
| entry `voms` / `valid` | `voms`/`valid` forwarded on every mint (`voms` is required; `valid` defaults to `192:00`). |
| `VAULT_KV_ROOT` | Root path under the KV mount (chart: `broker.vault.kvRoot`); the per-subject records live under `{VAULT_KV_ROOT}/x509`, shared by every x509 entry — one link record per user, not per service. **Required** whenever any Vault-backed store is configured. |
| `VAULT_ADDR`, `VAULT_AUTH_MOUNT`, `VAULT_AUTH_ROLE`, `VAULT_KV_MOUNT`, `VAULT_SA_TOKEN_PATH` | The same shared Vault connection the other Vault-backed stores use (chart: `broker.oauth21.tokenStore.vault`). **Required** whenever an x509 entry exists (startup validation refuses a half-configured broker). |
| `BROKER_SIGNING_KEY_FILE` | **Required** whenever an x509 entry exists — the aggregator's identity JWTs, the redeem endpoint, and the mint call are all authenticated by broker-signed identity tokens (fail-closed at boot, naming the affected services). |


### Verification

1. `curl -s https://mcp.example.org/.well-known/jwks.json | jq .keys`
   — non-empty.
2. Portal → mint a proxy (unlock flow), then from a pod with a broker-issued
   test token: `curl -s -X POST -H "Authorization: Bearer $TOK" \
   https://<broker>/v1/credentials/x509/redeem | jq .dn,.remaining_seconds`.
3. `claude mcp add --transport http atlas-af https://mcp.example.org/mcp`
   and run `ami_execute` with a trivial `SearchQuery` as a real user; check
   the broker audit log for the paired `x509_proxy_release` record.
