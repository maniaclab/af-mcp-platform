# Internals

This page is for contributors changing the broker: how its modules are layered and started, how the aggregator dispatches credentials, and how the Vault-backed stores are built.

## Import layers

The broker's modules sit in fixed layers. A module imports only from layers
below its own, and `if TYPE_CHECKING:` imports count the same as runtime ones.
`import-linter` enforces this: the contracts live in `[tool.importlinter]` in
`broker/pyproject.toml`, `pixi run -e dev lint-imports` runs them, and
`lint-all` (the CI lint job) includes that task. The layer contract is
exhaustive, so a new top-level module fails the check until it is placed in a
layer on purpose.

Highest layer first. Each band is a layer and each box in it is a module; a
module may import only from the layers below its own. Modules in the same band
are independent: none imports another from its own band, directly or
transitively (so, for example, `api` and `mcp` never import each other).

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
    subgraph ident["Identity: Keycloak JWT validation, the FastAPI auth dependency"]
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
        m_credmon ~~~ m_backend_client ~~~ m_service_status ~~~ m_lint_observations ~~~ m_maintenance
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
        m_vault_config["vault_config"]
        m_errors ~~~ m_constants ~~~ m_principal ~~~ m_logging ~~~ m_metrics ~~~ m_version ~~~ m_pat ~~~ m_vault_config
    end
    appL --> wiring --> edges --> tokenid --> ident --> stateL --> features --> providers --> meteringL --> otelL --> usageL --> auditL --> platform --> stores --> settings --> leaf
```

An arrow means "may import from". Imports may skip layers downward; they may
never point up.

What the layering means in practice:

- `Principal` and `PosixPrincipal` (a `Principal` whose `uid`, `gid` and
  `unixname` are all present, built once by `PosixPrincipal.from_principal`)
  live in `principal.py`, so authorization, credentials and maintenance use
  them without depending on the HTTP layer. Constants such as
  `BUILTIN_SERVICE_NAME` live in `constants.py`, so `config` depends on no
  other first-party module.
- `identity` answers "who is this?" and nothing else. The maintenance gate
  runs after it, as its own step: the `/v1` dependency is
  `api/maintenance_gate.py`'s `require_not_in_maintenance`, and on `/mcp` it is
  `AsgiMaintenanceMiddleware`, installed inside `AsgiAuthMiddleware` by
  `mcp.aggregator.build_asgi_middleware`. A caller who cannot be authenticated
  gets a 401 before the gate is consulted.
- What `api` and `mcp` both need lives below them under public names:
  `service_status` (per-caller availability of a service), `backend_client`
  (building the backend client and listing a service's tools),
  `backend_errors`, `service_registry` and `lint_observations`.
- `broker_state` holds the `BrokerState` dataclass the lifespan stores once on
  `app.state.broker`, and the accessors that read it back:
  `get_broker_state(request)` for `/v1` routes and `identity`,
  `get_state_settings(request)` for the `Settings` the lifespan loaded
  (`BrokerState.settings`, the only settings source in the running app), and
  `broker_state_of(app)` for code that holds the app. `get_settings()` (an
  `lru_cache`) is read only where no app exists: the tracing instrumentation
  at import time. It sits below
  `identity` (which reads the principal cache and the dev-bypass principal
  from it) and above every subsystem it holds, so `api`, `mcp` and `identity`
  can all import it while construction stays in `wiring`. A component a
  deployment may lack is an explicit `X | None` field and each consumer decides
  what absence means; every other field is required, so a state missing one
  cannot be built. A request reaching an app with no state stored fails with
  a `RuntimeError` rather than falling back to defaults. The aggregator and its
  `/mcp` ASGI app are built by the lifespan from the loaded registry, policy,
  settings and stores, passed as constructor arguments, and published on the
  state as `mcp_aggregator` and `mcp_app`; `app.py` mounts a thin ASGI
  callable that serves `mcp_app` from the state.
- Only `api`, `mcp` and `app.py` speak HTTP errors. Everything below raises a
  `BrokerError` subclass from its subsystem (`credentials/errors.py`'s
  `CredentialError` family, `identity.py`'s `IdentityError` family,
  `maintenance.MaintenanceModeError`); the status code and headers live in
  `app.py`'s exception handlers for `/v1`, and `/mcp` turns the same errors
  into a tool error (`mcp.aggregator`) or an ASGI error response
  (`mcp.middleware`). Ruff's banned-api rule (`TID251` in
  `broker/pyproject.toml`) rejects an import of `HTTPException` outside those
  packages.
- By convention a module does not import another module's `_private` name;
  anything shared is public in the module that owns it.

### Startup: builders and teardown

`app.lifespan` is a short sequence of calls, in dependency order, into
builders: plain functions with explicit, typed inputs and a typed result.
A builder that needs one subsystem lives beside it (for example
`maintenance.build_maintenance_store`, `token_registry.
build_token_registry_backend`, `credentials.stores.build_vault_link_stores`);
glue that needs several subsystems lives in the `wiring` package (service
catalog and identity targets, the shared outbound HTTP client, the Vault
client, the credential cache and providers, the principal cache and token registry, the lifetime resources,
the aggregator and its ASGI app). `wiring.state.build_broker_state` assembles the built
subsystems into the `BrokerState` the lifespan stores as `app.state.broker`.

The one pooled outbound `httpx2.AsyncClient` (`wiring.http_client.build_http_client`)
is built first and stored as `BrokerState.http_client`. Builders receive it as
an explicit argument and pass it to the components that call out (credential
providers and token-service clients, the Vault transport, the principal
directory, the JWKS fetch); routes read it from the state. No module holds a
client of its own.

Every resource with a close registers it on one `contextlib.AsyncExitStack`
when it is built, so shutdown closes in reverse build order and a builder that
raises partway through startup still closes everything built before it.

A backend selected by a `Literal` setting (`token_store_backend`,
`token_registry_backend`, `principal_cache_backend`, `metering_backend`) is
built by a `build_*` function that `match`es on the setting and ends in
`assert_never`, so mypy fails when a backend name is added to the `Literal`
without a branch. `usage_store_backend` and `maintenance_mode_backend` select
through `Settings.usage_store` and `Settings.maintenance_store`, unions of
typed configs whose Postgres variant carries its DSN, so the builder matches on
the config class and receives the DSN non-Optional. `shared_state` is chosen by
the URL scheme of `SHARED_STATE_URL`, not by a `Literal`, and keeps its own
`build_shared_state`.

`Settings` keeps the flat, env-var-shaped fields operators set. Feature
settings that must be present together are also exposed as typed sub-configs
built from them (`Settings.vault`, `Settings.credmon_api`, and the two store
unions above); the model validators still raise the same errors at startup, and
a sub-config can only be constructed with every field present.

An `Optional` runtime handle whose presence mirrors the configuration (the
Vault client when `Settings.uses_vault`, the signing-key issuer when an entry
needs it, the per-kind Vault link stores) is narrowed with `errors.require`,
which raises `RuntimeError` with a message, not an `assert`. The Vault stores return typed
link, ticket and proxy records (`X509Link`, `X509Proxy`, `Krb5Link`,
`Krb5Ticket`, `ServiceXLink`, `ServiceXToken`) whose required fields are
non-Optional, validated once when the record is read.

---

## Aggregator credential dispatch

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
reaches the backend. `wiring/credentials.py` wires both hooks to `ListCacheInvalidator`, which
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

## Vault storage layering

Two independent pieces of state persist to Vault/OpenBao KV-v2: the
oauth21-direct `TokenStore` above, and the manual bearer-token registry (see
"Programmatic client bootstrap" in `docs/auth.md`). Both compose the same
`VaultKV` (`vault_kv.py`) rather than each re-implementing Kubernetes auth
and the KV-v2 verbs:

```
VaultKV (auth, get/write_cas/list/delete_metadata)
  ├── VaultTokenStore        (credentials/vault.py)  -- oauth21 credentials
  └── VaultTokenRegistryBackend (token_registry.py)   -- token inventory
```

`VaultKV` is transport only — Kubernetes auth (with the re-authentication
caching/safety-margin/single-flight-lock behavior), the four KV-v2 verbs,
and error taxonomy (`VaultError`, `CasConflictError`). It has no opinion on path
layout, record shape, or retry policy: each consumer above owns its own
(de)serialization and CAS retry loop, and takes its KV path prefix from
`VaultKvPaths` (`config.py`), which derives every store's prefix as a fixed
suffix of the one `vault_kv_root` setting (chart: `broker.vault.kvRoot`). `VaultConnections` (`vault_kv.py`)
holds one `VaultKV` per distinct Vault config (one Kubernetes auth login, shared by
whichever of the two consumers is configured to use Vault) and passes it to
each. A future Vault-backed store should compose the same `VaultKV` rather
than re-implementing this transport.

Neither consumer's Vault entries are pruned by the running broker process
itself. `VaultTokenStore` leans on Vault's own credential lifetime; the token
registry needs an external janitor instead, since a revoked or expired token
record otherwise persists forever — see [Deletion and sweep](#deletion-and-sweep)
below for `token_sweep.py` and the `tokenSweep` CronJob.

## Personal access tokens

How the broker mints, stores and revokes PATs. The endpoints and fields a
user sees are in [Connecting a Client](connecting-a-client.md#token-endpoints).

### Minting and storage

`POST /v1/tokens` generates a 256-bit random secret and a non-secret
`lookup_id`, formatted `mcp_pat_<lookup_id>_<secret>` (`pat.mint_pat`). No
identity-provider round trip is involved in minting — the broker is the sole
issuer. Only the SHA-256 hash of the secret is ever persisted
(`pat.hash_secret`; see that module for why plain SHA-256 is correct for a
256-bit random secret, unlike a slow KDF meant for low-entropy human
passwords); the plain token value is shown exactly once, in the mint
response — the portal never displays it again, and the broker never persists
it. The registry stores only metadata (`lookup_id`, `secret_hash`, the owning
principal id, an optional user-supplied name or a server-generated
`mcp-YYYYMMDD-<lookup_id prefix>` default, an optional free-text note,
created/expiry/last-used times, revocation state) — never anything the token
could be reconstructed from, and never any groups/permissions. `name` is a
unique-per-principal identifier, not free text: minting a second token whose
name matches an existing *live* one for the same principal
(case-insensitive) is rejected with 409. Live means neither revoked nor
expired (or never-expiring) — a name freed up by revocation or natural expiry
can be reused, since the dead token can no longer be mistaken for the new
one. `note`, unlike `name`, is purely self-descriptive free text that the
broker never inspects or acts on. Never-expiring is an explicit opt-in
(`never_expires: true` in the mint request), logged loudly
(`tokens.pat_minted_without_expiry`) and never the default.

### Registry durability and revocation

The registry is durable and HA-safe: it's backed by the same Vault/OpenBao
KV-v2 pattern `credentials/vault.py`'s `VaultTokenStore` uses (one entry per
principal, CAS writes), selected via `TOKEN_REGISTRY_BACKEND=vault` the same
way `TOKEN_STORE_BACKEND` selects the oauth21 token store — so a PAT minted on
one broker replica can be listed and revoked from another, and survives a pod
restart. Revocation (`DELETE /v1/tokens/{lookup_id}`) sets `revoked_at` on
the PAT's record with a single CAS write, and that field is what `/mcp`
enforces: validation reads the record from Vault on every request, so a
revoked PAT is rejected with 401 on its next request, on every replica, with
no cache window. Identity-provider JWTs are validated by signature and claims
alone; the registry is never read for them.

### Deletion and sweep

An admin can revoke but not delete another user's token; deletion is
owner-only. A never-expiring PAT (`expires_at` unset) is never touched by the
sweep (`token_sweep.py`, the `tokenSweep.*` chart values) — there is no
natural expiry to sweep against; once revoked, its row stays until its owner
deletes it.

### The portal's token page

The portal's mint dialog (`TokensPage.vue`) offers permission PATs as an
opt-in "Restrict permissions" checkbox that, when checked, lists the caller's
*current* permissions (`GET /v1/permissions`) as choices — never a static or
cached list, since a stale choice list would misrepresent what the resulting
grant could possibly enforce. The token list shows each row's scope via
`tokenDisplay.ts`'s `permissionGrantLabel()`: "Full account access" for an
identity PAT, or the comma-joined permission names for a permission PAT.

## The `/v1/rate-limits` route

`tools` in each rule is matched with `RateLimitRule.matches`, the matcher the
limiter counts calls with. The response is separate from
`GET /v1/entitlements`, which is static policy identical for every caller;
this response reads live per-caller counters. The counters are read with
`SharedState.get_window` under the same `tool_rate_limit_key` the limiter
writes, for the authenticated subject only. `tools` needs every service's
tool list, so with at least one rule the route lists each registered service
the way `GET /v1/catalog/{service}/tools` does (same credentials, same
per-service cache); with no rules it contacts no backend. Services are listed
concurrently on every request: a cached listing costs no backend call, while
a cold cache or a failed listing (failures are not cached) costs one, bounded
by `mcp_list_timeout_seconds`. A listing that raised is logged as
`rate_limits.service_tools_failed`.

If the shared state store is unreachable (or none is installed), the route
logs `rate_limits.shared_state_unavailable` and returns the rules with
`usage_available` false. The limits themselves still apply: enforcement
falls back to per-replica counting, so the visible count is deliberately not
that partial one.

## The x509 unlock limit

How the broker enforces the limit on failed x509 unlocks. Why the limit
exists and its settings are in
[Architecture](architecture.md#credentials-and-the-unlock-limit); the 429
response shape is under
[Rate-limit responses](architecture.md#rate-limit-responses).

`X509Provider` (`credentials/x509.py`) calls
`CredentialCache.check_unlock_rate_limit()` before it sends a passphrase to
voms-token-service, so a locked-out uid never reaches the service. When the
service rejects the passphrase (`VomsServiceBadPassphraseError`), the provider
calls `record_failed_unlock()`; that is the only call site, so a
voms-token-service failure of any other kind never counts. Both methods raise
`UnlockRateLimitError` once the uid's counter exceeds
`credential_unlock_max_failures` inside the window: with the default of 5, the
fifth failure is still allowed and the sixth attempt is refused.
`CredentialCache.get()` never raises it; a miss only returns `None`.

The counter is a window in the shared state store, keyed by uid
(`unlock_failures_key`), so the budget holds across replicas. The error's
`retry_after_seconds` is the time left on that window (its TTL in the store).
A global handler in `app.py` (`@app.exception_handler(UnlockRateLimitError)`)
maps the error to `429 Too Many Requests` with that value in the `Retry-After`
header and the response body, so it never reaches a client as a bare `500`.
