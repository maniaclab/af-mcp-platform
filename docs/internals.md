# Internals

This page is for contributors changing the broker. It describes how the
broker's modules are layered and started, how the aggregator attaches
credentials to backend requests, and how the Vault-backed stores, personal
access tokens (PATs), the `/v1/rate-limits` route and the x509 unlock limit are
implemented. What the gateway guarantees, and why, is in
[Architecture](architecture.md); how a caller is identified and how each kind
of credential reaches a backend is in [Authentication](auth.md). Facility
users connecting a client start at
[Connecting a Client](connecting-a-client.md), and readers without a
computing background at the [Overview](overview.md). Module paths below are
relative to `broker/src/af_mcp_broker/`.

## 📋 Import layers

The broker's top-level modules sit in fixed layers, declared highest first in
the `[tool.importlinter]` contracts of `broker/pyproject.toml`:

- A module imports only from layers below its own. `if TYPE_CHECKING:` imports
  count the same as runtime imports.
- Modules in the same layer are independent: none imports another from its own
  layer, directly or transitively. A second contract states this separately for
  `api` and `mcp`.
- The layer contract is exhaustive: a new top-level module fails the check
  until it is placed in a layer.

`pixi run -e dev lint-imports` runs the contracts. `pixi run -e dev lint-all`,
which the CI lint job runs, includes it.

Each band below is a layer and each box a module, highest layer first. An arrow
means "may import from". Imports may skip layers downward; they never point up.

```mermaid
flowchart TB
    subgraph appL["App: the FastAPI app, lifespan and entry points"]
        direction LR
        m_app["app"]
        m_token_sweep["token_sweep"]
        m_main["__main__"]
        m_app ~~~ m_token_sweep ~~~ m_main
    end
    subgraph wiring["Wiring: the builders the lifespan calls"]
        direction LR
        m_wiring["wiring"]
    end
    subgraph edges["Edges: /v1 routers and the /mcp aggregator, independent of each other"]
        direction LR
        m_api["api"]
        m_mcp["mcp"]
        m_api ~~~ m_mcp
    end
    subgraph tokenid["Token identity: PAT to Principal"]
        direction LR
        m_pat_auth["pat_auth"]
    end
    subgraph ident["Identity: Keycloak JWT validation"]
        direction LR
        m_identity["identity"]
    end
    subgraph stateL["Broker state: the typed state the lifespan stores on app.state"]
        direction LR
        m_broker_state["broker_state"]
    end
    subgraph features["Features: services the edges share"]
        direction LR
        m_credmon["credmon"]
        m_backend_client["backend_client"]
        m_service_status["service_status"]
        m_lint_observations["lint_observations"]
        m_maintenance["maintenance"]
        m_user_search["user_search"]
        m_credmon ~~~ m_backend_client ~~~ m_service_status ~~~ m_lint_observations ~~~ m_maintenance ~~~ m_user_search
    end
    subgraph providers["Providers: credential providers and the service registry"]
        direction LR
        m_credentials["credentials"]
        m_service_registry["service_registry"]
        m_credentials ~~~ m_service_registry
    end
    subgraph meteringL["Metering: tool-call audit, usage and metrics pipeline"]
        direction LR
        m_metering["metering"]
    end
    subgraph otelL["OTel metrics"]
        direction LR
        m_otel_metrics["otel_metrics"]
    end
    subgraph usageL["Usage store"]
        direction LR
        m_usage["usage"]
    end
    subgraph auditL["Audit: record, writer, result measurement"]
        direction LR
        m_audit["audit"]
    end
    subgraph platform["Platform: caches, entitlement policy, tracing"]
        direction LR
        m_tracing["tracing"]
        m_principal_cache["principal_cache"]
        m_mcp_auth_codes["mcp_auth_codes"]
        m_authorization["authorization"]
        m_tracing ~~~ m_principal_cache ~~~ m_mcp_auth_codes ~~~ m_authorization
    end
    subgraph stores["Stores: directory client and PAT registry"]
        direction LR
        m_principal_directory["principal_directory"]
        m_token_registry["token_registry"]
        m_principal_directory ~~~ m_token_registry
    end
    subgraph settings["Settings and infrastructure clients"]
        direction LR
        m_config["config"]
        m_otel_resource["otel_resource"]
        m_vault_kv["vault_kv"]
        m_shared_state["shared_state"]
        m_oauth_state["oauth_state"]
        m_cimd_client["cimd_client"]
        m_backend_errors["backend_errors"]
        m_config ~~~ m_otel_resource ~~~ m_vault_kv ~~~ m_shared_state ~~~ m_oauth_state ~~~ m_cimd_client ~~~ m_backend_errors
    end
    subgraph leaf["Leaf: no first-party imports"]
        direction LR
        m_errors["errors"]
        m_constants["constants"]
        m_principal["principal"]
        m_logging["logging"]
        m_metrics["metrics"]
        m_version["_version"]
        m_pat["pat"]
        m_retry_after["retry_after"]
        m_vault_config["vault_config"]
        m_errors ~~~ m_constants ~~~ m_principal ~~~ m_logging ~~~ m_metrics ~~~ m_version ~~~ m_pat ~~~ m_retry_after ~~~ m_vault_config
    end
    appL --> wiring --> edges --> tokenid --> ident --> stateL --> features --> providers --> meteringL --> otelL --> usageL --> auditL --> platform --> stores --> settings --> leaf
```

### Where shared code lives

- `Principal` and `PosixPrincipal` live in the leaf module `principal.py`, so
  authorization, credentials and maintenance use them without depending on
  the HTTP layer. `PosixPrincipal.from_principal` returns `None` unless `uid`,
  `gid` and `unixname` are all present; code that needs a POSIX identity
  takes a `PosixPrincipal`. Constants such as `BUILTIN_SERVICE_NAME` live in
  `constants.py`, so `config` imports only leaf modules.
- `identity` answers "who is this?" and nothing else. The maintenance gate is a
  separate step after it: on `/v1` the dependency
  `api/maintenance_gate.py`'s `require_not_in_maintenance`, on `/mcp`
  `AsgiMaintenanceMiddleware`, which `mcp.aggregator.build_asgi_middleware`
  installs inside `AsgiAuthMiddleware`. A caller who cannot be authenticated
  gets a 401 before the gate is consulted.
- What `api` and `mcp` both need lives below them under public names:
  `service_status` (whether a service is available to a caller),
  `backend_client` (building a backend client and listing a service's tools),
  `backend_errors`, `service_registry` and `lint_observations`.
- Only `api`, `mcp` and `app.py` produce HTTP errors. Every other module raises
  a `BrokerError` subclass (`errors.py`) owned by its subsystem: for example
  the `CredentialError` family in `credentials/errors.py`, `IdentityError` in
  `identity.py`, `maintenance.MaintenanceModeError`. On `/v1` the exception
  handlers in `app.py` choose the status code and headers; on `/mcp` the same
  errors become a tool error (`mcp.aggregator`) or an ASGI error response
  (`mcp.middleware`). Ruff's banned-API rule (`TID251`, configured in
  `broker/pyproject.toml`) rejects an import of `HTTPException` from FastAPI
  or Starlette anywhere else.
- A module does not import another module's `_private` name; anything shared
  is public in the module that owns it.

## 📖 Startup: builders and teardown

`app.lifespan` is a sequence of calls, in dependency order, into builders:
plain functions with explicit, typed inputs and a typed result. A builder that
needs only one subsystem lives beside it (`maintenance.build_maintenance_store`,
`token_registry.build_token_registry_backend`,
`credentials.stores.build_token_store`); glue that needs several subsystems
lives in the `wiring` package (`wiring/services.py`, `wiring/credentials.py`,
`wiring/identity.py`, `wiring/vault.py`, `wiring/aggregator.py`,
`wiring/lifecycle.py`). `wiring.state.build_broker_state` assembles the built
subsystems into the `BrokerState` that the lifespan stores as
`app.state.broker`.

**One outbound HTTP client.** `wiring.http_client.build_http_client` builds
one pooled `httpx2.AsyncClient` before any other resource. Builders receive it
as an argument and pass it to every component that calls out: credential
providers and token-service clients, the Vault transport, the principal
directory, the JSON Web Key Set (JWKS) fetch. Routes read it from
`BrokerState.http_client`. No module creates a client of its own, and Ruff's
banned-API list in `broker/pyproject.toml` rejects importing `httpx` in place
of `httpx2`.

**Teardown.** Every resource with a close registers it on one
`contextlib.AsyncExitStack` when it is built. Shutdown closes resources in
reverse build order, and a builder that raises partway through startup still
closes everything built before it.

**Choosing a backend.** A setting that selects a backend is exposed as a typed
config (or, for metering, read as its `Literal`). Its builder `match`es on it
and ends in `assert_never`, so mypy fails when a backend is added without a
branch:

| Setting | Selected through | Builder |
|---|---|---|
| `token_store_backend` | `Settings.token_store`: `InMemoryBackendConfig` or `VaultBackendConfig` (which carries its `VaultConfig`) | `credentials.stores.build_token_store` |
| `token_registry_backend` | `Settings.token_registry` (same union) | `token_registry.build_token_registry_backend` |
| `principal_cache_backend` | `Settings.principal_cache` (same union) | `principal_cache.build_principal_cache_backend` |
| `usage_store_backend` | `Settings.usage_store`; the Postgres variant carries its DSN, so the builder receives it non-optional | `usage.build_usage_store` |
| `maintenance_mode_backend` | `Settings.maintenance_store`; the same for its Postgres variant | `maintenance.build_maintenance_store` |
| `metering_backend` | the `Literal` itself | `metering.build_metering_backend` |

The shared state store is the exception: `shared_state.build_shared_state`
chooses by the scheme of `SHARED_STATE_URL` (in-memory when it is empty, Redis
for `redis://` or `rediss://`) and raises `ValueError` for any other scheme.

**Typed settings and handles.** `Settings` keeps the flat fields that map to
environment variables. Settings that must be present together are also exposed
as typed sub-configs (`Settings.vault`, `Settings.credmon_api`, and the backend
configs above); the model validators raise at startup, and a sub-config can
only be built with every field present. An optional runtime handle whose
presence follows from the configuration (the Vault client when
`Settings.uses_vault`, the signing-key issuer when an entry needs it) is
narrowed with `errors.require`, which raises `RuntimeError` with a message
instead of using `assert`. The Vault link stores return typed records
(`X509Link`, `X509Proxy`, `Krb5Link`, `Krb5Ticket`, `ServiceXLink`,
`ServiceXToken`) whose required fields are non-optional and validated once
when the record is read.

**Reading the state.** `broker_state.py` holds the `BrokerState` dataclass and
its accessors: `get_broker_state(request)` for `/v1` routes and `identity`,
`get_state_settings(request)` for the `Settings` the lifespan loaded (the only
settings source in the running app), and `broker_state_of(app)` for code that
holds the app. A component a deployment may lack is an explicit `X | None`
field and each consumer decides what absence means; every other field is
required. A request that reaches the app before the lifespan stored the state
fails with `RuntimeError` instead of falling back to defaults. The cached
`config.get_settings()` is read only where no app exists yet: the tracing
instrumentation when `app.py` is imported. The aggregator and its `/mcp` ASGI
app are built in the lifespan and stored as `BrokerState.mcp_aggregator` and
`BrokerState.mcp_app`; `app.py` mounts a small ASGI callable at `/mcp` that
serves `mcp_app` from the state.

## 📖 Aggregator credential dispatch

`mcp/aggregator.py` registers one fastmcp `ProxyProvider` per service
(`_ObservableProxyProvider`), each with a client factory from
`_make_client_factory`. The factory builds the client for every request that
reaches the service, and the service's `auth_type` selects what that client
carries. Which credential path each `auth_type` stands for is in
[How credentials reach backends](auth.md#how-credentials-reach-backends).

| `auth_type` | Factory | `Authorization` header |
|---|---|---|
| `none` | plain client | none |
| `x509`, `krb5`, `servicex` | `_identity_token_factory` | an AF Broker Identity Token (`aud` = the service's `effective_audience`); the backend redeems the proxy, ticket or token itself at `POST /v1/credentials/{x509,krb5,servicex}/redeem` |
| `bearer` (default) | `_bearer_factory` | `Bearer` with a credential the service's provider mints for the caller, never the client's inbound token |

The broker never forwards the caller's inbound headers. The full set of
headers and `_meta` keys a backend receives is in
[Headers and `_meta` a backend receives](mcp-design.md#headers-and-_meta-a-backend-receives).

### Calls and listings

The same factory runs for a `tools/call` and for a listing (a `tools/list`, or
a stale-cache refresh inside `_get_tool()`), and cannot tell them apart from
the request. `AuthorizationMiddleware` therefore sets the request-scoped state
`authorized_call_target` to the service name just before an authorized call
proceeds; `_is_authorized_call` compares it with the factory's service.

**Authorized call.** `_LinkGate.authorize` resolves the caller and the
service's provider and calls `_require_linked` before anything is minted. For
an unlinked caller it raises `ActionRequiredError` (a `ToolError`) with a link
to the portal, which `AuthorizationMiddleware` turns into a prompt for a client
that can take one; see
[Portal prompts](auth.md#portal-prompts-through-multi-round-trip-results). Then an identity-token
service gets a freshly signed identity token, and a bearer service gets
`provider.issue()` through `_issue_call_credential`, which turns a provider
error into the tool error the caller sees.

**Listing.** Each step below stops before any credential is minted or any
request is sent:

1. `_require_entitled_list_principal` skips a caller who holds none of the
   permissions the service can require (`_might_be_entitled`), with
   `NotEntitledForListingError`. That caller would not see the service's tools
   anyway, and a direct call gets the permission denial.
2. A caller who has not linked the credential is skipped with
   `NotLinkedForListingError` (`require_linked_to_list` for identity-token
   services, `resolve_list_time_headers` for bearer services). A provider that
   needs no user action (`broker-issued`, `condor-token`) always reports
   `is_linked()` true.
3. An identity-token service gets a signed identity token. Signing is local,
   so it cannot fail on the network, and `provider.issue()` is never called at
   list time: minting a real credential is not something a listing may
   trigger.
4. A bearer service gets a best-effort mint (`resolve_list_time_headers`). If
   the provider does not resolve or the mint fails for an operational reason,
   the client connects without a credential and records the skip reason
   `unavailable`. Raising here instead would leave fastmcp's per-service tool
   cache unpopulated, so every later by-name lookup, including another
   caller's authorized call, would trigger a new listing and could end in a
   bare "Unknown tool".

A skipped service contributes no tools to that caller's list; the rest of the
list is unaffected. A direct `tools/call` of one of its tools still gets the
not-linked error instead of "Unknown tool": `_ObservableProxyProvider._get_tool`
resolves the name to a stand-in tool whose run reaches the authorized-call
branch above.

**Outcome, logging and caching.** A failed listing is classified and logged
as `aggregator.service_list_failed` with a `reason`. `_ObservableProxyProvider`
caches each caller's listing per (subject, service), a failure for
`_NEGATIVE_LIST_CACHE_TTL_SECONDS` (30 seconds); a service with
`tools_cache_ttl: 0` disables the cache. What each reason shows a user is in
[Catalog status and listing failures](architecture.md#catalog-status-and-listing-failures).

| Listing outcome | `reason` | Log level | Recorded for catalog status | Failure cached for the caller |
|---|---|---|---|---|
| caller holds none of the required permissions | `not_entitled` | `info` | no | no: the check costs no request, and a permission granted since must apply at once |
| caller has not linked | `not_linked` | `info` | yes | yes |
| caller's stored credential was rejected (turned away before any request) | `unauthorized` | `warning` | yes | yes |
| backend answered 401 to an injected credential | `unauthorized` | `warning` | yes | no: the provider has just refreshed or rejected that credential |
| any other failure | `unavailable` and others | `warning` | yes | yes |

**The portal's listing.** `GET /v1/catalog/{service}/tools`
(`api/catalog_tools.py`) uses `backend_client.resolve_list_time_credential`,
the same list-time logic, so the portal's tool list and a `tools/list` through
`/mcp` cannot disagree about what a backend receives. It does not share the
cache above: `ToolListingCache` (`backend_client.py`) keeps one successful
listing per service and replica, never a failure, and serves it only to a
caller whose credential resolved.

### When a new link shows up in `tools/list`

A caller who completes a link should not wait out a cached "no tools" entry.
The `/v1` routes that complete a link call
`api/credentials.py`'s `notify_identity_linked`, which calls
`CredentialCache.notify_linked(subject, target)` for every target of the
identity-provider entry: `is_linked` is per user, so a link made through one
target makes all the entry's targets usable. `notify_linked` is the
counterpart of `revoke()`, which calls its `on_revoke` hook.
`wiring.credentials.build_credential_cache` wires both hooks (`on_link` and
`on_revoke`) to `ListCacheInvalidator.invalidate`
(`mcp/cache_invalidation.py`).

The invalidation drops, for that caller only, the cached listing and the
caller's own failure record (`not_linked` or `unauthorized`) for those
services; it never touches another caller's entries or a service-wide
`unavailable` record. The handling replica drops its entries at once and
publishes the drop over the shared state store, so every other replica drops
its copy (see
[Replica consistency](architecture.md#replica-consistency-and-the-shared-state-store)).
A replica that reconnects to the store after an outage drops every cached
listing. Without `SHARED_STATE_URL` (each replica then has its own in-memory
store), or while the store is unreachable, other replicas keep their entries
until the time to live (TTL) expires.

| Entry type | Link event the broker sees | Listing cache after linking |
|---|---|---|
| `oauth21-direct` | `GET /v1/oauth/callback/{alias}` stores the token | dropped |
| `servicex-token` | `POST /v1/servicex/link` | dropped |
| `krb5-token` | `POST /v1/krb5/keytab` (keytab link) and `POST /v1/krb5/ticket` (ticket mint) | dropped |
| `x509` | `POST /v1/x509/proxy` (proxy mint) | dropped |
| `keycloak-brokered` | none: the link happens in Keycloak, and the broker fetches the brokered token later | not dropped; the 30-second failure TTL applies |
| `broker-issued`, `condor-token` | none: always linked | nothing to drop |

A credential that expires from the cache (the janitor's `_expire`) or is
refreshed (`CredentialCache.put`) is not a link or revoke event and
invalidates nothing.

## 📖 Vault storage layering

Every Vault-backed store persists to Vault or OpenBao KV version 2 (KV-v2)
through one transport, `VaultKV` (`vault_kv.py`), which each store holds as a
field instead of re-implementing Kubernetes auth and the KV-v2 verbs:

```text
VaultKV (Kubernetes auth; get, write_cas, list, delete_metadata)
  ├── VaultTokenStore             credentials/vault.py        OAuth 2.1 tokens
  ├── VaultX509Store              credentials/x509_vault.py   x509 links and proxies
  ├── Krb5VaultStore              credentials/krb5_vault.py   Kerberos links and tickets
  ├── VaultServiceXStore          credentials/servicex_vault.py  ServiceX links and tokens
  ├── VaultTokenRegistryBackend   token_registry.py           PAT records
  ├── VaultPrincipalCacheBackend  principal_cache.py          resolved principals
  ├── VaultMaintenanceModeStore   maintenance.py              maintenance flag
  ├── VaultSubjectSource, VaultCredmonSyncState  credmon/vault.py  credential monitor
  └── token_sweep.py (its own VaultKV)                            PAT sweep job
```

`VaultKV` is transport only: Kubernetes auth (with re-authentication ahead of
the lease expiry and a lock so concurrent callers log in once), the four KV-v2
verbs, and the errors `VaultError` and `CasConflictError`. It has no opinion
on path layout, record shape or retry policy. Each store owns its
serialization and its check-and-set (CAS) retry; the three per-user link stores
share `credentials/cas.py`'s `write_cas_retry`.

`VaultConnections` (`vault_kv.py`) holds one `VaultKV` per distinct
`VaultConfig`, so all stores of a broker process share one Kubernetes auth
login. `wiring.vault.build_vault_connections` creates `VaultConnections` and,
when `Settings.vault` is set, authenticates once at startup so a misconfigured
Vault stops the broker before it serves requests. `token_sweep.py` runs as a
separate job outside the broker process: it builds its own `VaultKV` from
`Settings` and logs in on its own. Each store takes its path prefix from
`VaultKvPaths` (`config.py`), a fixed suffix of the one `vault_kv_root` setting
(chart: `broker.vault.kvRoot`). A new Vault-backed store composes `VaultKV`
and gets a new `VaultKvPaths` property.

The running broker prunes none of these stores in the background; records are
removed when a user unlinks or deletes them. The token registry also keeps
revoked and expired PAT records, which an external job removes: see
[Deletion and sweep](#deletion-and-sweep).

## 📖 Personal access tokens

How the broker mints, stores, validates and revokes PATs. Why a PAT is
accepted only on `/mcp` is in
[Where PATs are accepted](auth.md#where-pats-are-accepted); how a permission
PAT narrows authority is in [Permission PATs](auth.md#permission-pats); the
endpoints and fields a user sees are in
[Token endpoints](connecting-a-client.md#token-endpoints).

### Minting and storage

`POST /v1/tokens` (`api/tokens.py`) calls `pat.mint_pat`, which generates a
random `lookup_id` and a 256-bit random secret and returns
`mcp_pat_<lookup_id>_<secret>`. The broker is the only issuer; minting involves
no identity-provider request. Only `pat.hash_secret(secret)`, a SHA-256 digest,
is stored. A slow key-derivation function is unnecessary for a 256-bit random
secret; `pat.py` explains why. The plain token appears once, in the mint
response, and is never stored or shown again.

The registry stores a `TokenRecord` (`token_registry.py`): `lookup_id`,
`principal_id` (the owner's subject), `secret_hash`, `name`, `created_at`,
`expires_at`, `revoked_at`, `last_used_at`, `note`, and `permission_grant`
(`None` for an identity PAT). It never stores groups or anything the token
could be rebuilt from. A token's name is unique among the owner's live tokens,
ignoring case; the check runs inside `TokenRegistryBackend.add()`, so it holds
when two replicas mint at once, and a conflict is a 409. A token minted with
`never_expires: true` logs `tokens.pat_minted_without_expiry`.

Before minting, the route calls `TokenRegistry.check_mint_rate_limit`, and
after a successful mint `record_mint`; both use a window in the shared state
store keyed by `pat_mint_key(subject)`, so the budget holds across replicas.
The limit is in
[Rate-limit responses](architecture.md#rate-limit-responses).

The Vault backend (`VaultTokenRegistryBackend`, selected by
`TOKEN_REGISTRY_BACKEND=vault`; chart: `broker.tokenRegistry.backend: vault`)
keeps one record per owner under
`by-principal/<principal_id>`, written with CAS, and an index
`lookup-owner/<lookup_id>` that maps a token to its owner. A PAT minted on one
replica can therefore be listed and revoked from another, and survives a
restart.

### Validation and revocation

On `/mcp`, `pat_auth.py` parses the token (`pat.parse_pat`), reads its record
by `lookup_id` from the registry on every request, and compares the secret in
constant time (`pat.verify_secret`). A revoked or expired token, an unknown
`lookup_id` and a wrong secret all get the same 401. The record says only who
the token represents: the owner's groups and permissions are resolved from the
principal cache on every request, and a `permission_grant` is intersected with
them.

Revocation (`DELETE /v1/tokens/{lookup_id}`) sets `revoked_at` with one CAS
write. Because validation reads the record on every request, a revoked PAT is
refused on its next request, on every replica, with no cache window.
Identity-provider JSON Web Tokens (JWTs) are validated by signature and claims
alone; the registry is never read for them.

### Deletion and sweep

An administrator can revoke another user's token (`api/admin_tokens.py`) but
not delete it; deleting a revoked or expired row is the owner's action
(`DELETE /v1/tokens/{lookup_id}/record`, or `DELETE /v1/tokens?inactive=true`
for all of them). `token_sweep.py` calls
`TokenRegistryBackend.sweep_expired()` to remove records whose `expires_at`
has passed by more than the grace period. The chart runs it as a CronJob only
when `tokenSweep.enabled` is `true` (default `false`). It refuses to run unless
`TOKEN_REGISTRY_BACKEND` is `vault` (chart: `broker.tokenRegistry.backend`);
the in-memory backend removes expired records itself. A never-expiring PAT
has nothing to sweep against: once revoked, its row stays until its owner
deletes it.

### The portal's token page

`TokensPage.vue` hosts the mint dialog (`MintTokenDialog.vue`) and the token
list (`TokenList.vue`). The dialog offers a permission PAT through an optional
"Restrict permissions" checkbox; its choices are the caller's current
permissions from `GET /v1/permissions`, fetched when the dialog opens, never a
static list, because a stale list would offer grants the token could not
enforce. The list shows each token's scope with `permissionGrantLabel()`
(`lib/tokenDisplay.ts`): "Full account access" for an identity PAT, "No
permissions" for an empty grant, otherwise the granted permissions' display
labels (`permissionLabel`), sorted by permission name.

## 📖 The `/v1/rate-limits` route

`GET /v1/rate-limits` (`api/rate_limits.py`) reports, for the authenticated
caller only, each tool rate-limit rule, the caller's usage, and the caller's
tools it covers. What the rules mean is in
[Tool rate limits](auth.md#tool-rate-limits); the response fields are in
[Your rate limits](connecting-a-client.md#your-rate-limits).

- **Usage.** `authorization.rate_limit.read_rate_limit_usage` reads each
  rule's counter with `SharedState.get_window` under the same
  `tool_rate_limit_key` the limiter writes, and counts nothing. It reads the
  store directly, never through the limiter's per-replica fallback. When the
  store is unreachable it logs `rate_limits.shared_state_unavailable` and the
  response has `usage_available: false`; the limits still apply, but one
  replica's partial count is not reported as the caller's usage.
- **Covered tools.** With no rules, the route contacts no backend. With at
  least one rule, it lists every registered service concurrently through
  `list_service_tools` (`api/catalog_tools.py`), the function behind
  `GET /v1/catalog/{service}/tools`, with the same credentials. That path does
  not use the aggregator's per-caller listing cache; it uses
  `ToolListingCache` (`backend_client.py`), one entry per service and replica,
  which keeps only successful listings for the service's `tools_cache_ttl`.
  A service the caller holds no permission for costs no backend call; a cached
  listing costs none; a cold cache or a failed listing costs one call, bounded
  by `mcp_list_timeout_seconds`. Each tool is matched with
  `RateLimitRule.matches`, the matcher the limiter counts with, and each
  rule's `tools` list is cut to
  `RATE_LIMIT_MAX_TOOLS` names (`tool_count` keeps the total).
- **Failures.** A listing that raises is logged as
  `rate_limits.service_tools_failed`; that service, and any service whose
  listing was not `ok`, is reported in `unlisted_services`.

This response differs from `GET /v1/entitlements`, which returns the static
policy, the same for every caller; `/v1/rate-limits` reads live per-caller
counters.

## 📖 The x509 unlock limit

How the broker enforces the limit on failed x509 unlocks. Why the limit exists
and its settings are in
[Credentials and the unlock limit](architecture.md#credentials-and-the-unlock-limit);
the 429 response is in
[Rate-limit responses](architecture.md#rate-limit-responses).

`X509Provider` (`credentials/x509.py`) calls
`CredentialCache.check_unlock_rate_limit(uid)` before it sends a passphrase to
voms-token-service, so a locked-out uid never reaches the service. When the
service rejects the passphrase (`VomsServiceBadPassphraseError`), the provider
calls `record_failed_unlock(uid)`. That is its only call site, so a
voms-token-service failure of any other kind never counts, and neither does a
cache miss: `CredentialCache.get()` only returns `None`.

Both methods raise `UnlockRateLimitError` once the uid's count exceeds
`credential_unlock_max_failures` (N) within the window: the Nth failure is
still allowed and the next attempt is refused. The counter is
a window in the shared state store keyed by `unlock_failures_key(uid)`, so the
budget holds across replicas. The error's `retry_after_seconds` is the time
left on that window (its TTL in the store). The handler
`@app.exception_handler(UnlockRateLimitError)` in `app.py` maps the error to
`429 Too Many Requests` with that value in the `Retry-After` header and the
body, so it never reaches a client as a `500`.
