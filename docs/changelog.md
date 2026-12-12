# Changelog

This page is for operators who upgrade a deployment, and for anyone who wants
to know what changed in a release. It lists the notable changes in every
tagged release of the broker, the portal and the Helm chart, newest first,
each linked to the pull request that made it. The steps for an upgrade are in
[Upgrades](deployment-runbook.md#upgrades); renamed log and audit fields are
listed in
[Renamed log and audit fields](deployment-runbook.md#renamed-log-and-audit-fields).

The format is based on [Keep a Changelog](https://keepachangelog.com/), and
the project follows [Semantic Versioning](https://semver.org/). Before 1.0.0,
a minor release can contain breaking changes; each one is marked
**BREAKING**.

## 📋 Release history

For operators: one section per release, with its changes grouped as Added,
Changed, Deprecated, Removed, Fixed and Security.

<!-- releases -->

### [0.0.20](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.19...v0.0.20) - 2026-08-05

#### Added

- Add broker-issued personal access tokens (PATs, `mcp_pat_...`) for
  `/mcp` clients. `POST /v1/tokens` now returns a PAT that expires after 90
  days by default, instead of a token from RFC 8693 token exchange (!147)
- Persist the principal cache across broker restarts (Vault-backed, with
  `PRINCIPAL_CACHE_BACKEND`, `PRINCIPAL_CACHE_KV_PATH_PREFIX` and
  `PRINCIPAL_CACHE_HEARTBEAT_SECONDS`), so a restart during a Keycloak outage
  does not lock out principals the broker already knows (!150)
- Add settings for the Keycloak attribute names of the POSIX identity
  (`posix_uid_attribute`, `posix_gid_attribute`, `posix_unixname_attribute`)
  and for matching groups by full path (`principal_directory_group_full_path`)
  (!149)

#### Changed

- **BREAKING**: Resolve groups only from the principal directory (Keycloak
  Admin API), never from the token `groups` claim, for both JWTs and PATs.
  The Keycloak admin service account is now required for all
  authentication. During a Keycloak outage, a principal the broker has never
  resolved gets HTTP 503 instead of authenticating (!151)
- **BREAKING**: Make the POSIX identity (uid, gid, unixname) optional. Tokens
  and users without it now authenticate. Only x509 backends require it, and
  they fail with an error that names the missing attribute (!149)
- **BREAKING**: Replace RFC 8693 token exchange in `POST /v1/tokens` with PAT
  issuance. The token-mint client settings (`TOKEN_MINT_CLIENT_ID`,
  `TOKEN_MINT_CLIENT_SECRET`) are no longer used to mint tokens (!147)

#### Fixed

- Return a real HTTP 401 for unauthenticated requests to `/mcp` (!145)
- Fix credentials cached per uid being shared between principals that have no
  POSIX identity. The credential cache is now keyed by subject (!149)

### [0.0.19](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.18...v0.0.19) - 2026-08-04

#### Added

- Add chart values `broker.tokenMint.clientId` and
  `broker.tokenMint.existingClientSecretSecret` so the token mint endpoint
  (`POST /v1/tokens`) works in Helm deployments. Before this it always
  returned 503 (!142)

#### Changed

- **BREAKING**: Replace `portal.oidc.issuer` and `broker.oidc.issuer` with one
  top-level chart value `oidc.issuer`, used by both the broker and the portal.
  The broker no longer has a built-in default issuer, so set `oidc.issuer`
  explicitly (!142)

#### Fixed

- Fix Prometheus metrics that used per-user labels. Metrics no longer carry
  user identifiers (!133)

### [0.0.18](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.17...v0.0.18) - 2026-08-04

#### Added

- Show per-backend availability in the portal, with the reason a backend is
  unavailable and what to do about it (!136)
- Pin inline scripts by hash in the portal Content-Security-Policy (!134)
- Add a guide for per-site identity provider brokering setup and correct the
  adding-a-backend guide (!132)

#### Changed

- Run the `/mcp` aggregator in stateless HTTP mode by default, so broker
  replicas no longer need session affinity (!135)
- Label the ATLAS `group_capabilities` default as site-specific, and fail at
  startup when a configured capability is unreachable (!130)

### [0.0.17](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.16...v0.0.17) - 2026-08-04

#### Added

- Add command-line snippets to the portal tokens page for minting and using
  broker tokens (!124)
- Document `apply_namespace` semantics and defaults for backends (!120)

#### Changed

- **BREAKING**: Make the backend registry (`backends.yaml`) the only source of
  the capability a target requires. Remove `target_capabilities` from
  `policy.yaml` and the chart values. Declare `required_capability` on the
  backend instead. If it is omitted, the broker only checks that the caller
  has a linked credential for the target, and it refuses to start if no
  credential provider exists for that target (!127)

#### Fixed

- Fix auth-gated backends missing from the `tools/list` response, by minting
  per-user credentials for `tools/list` (!126)

### [0.0.16](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.15...v0.0.16) - 2026-08-03

#### Added

- Add the FastMCP aggregator at `/mcp`. It injects per-user credentials,
  applies authorization and audit, supports per-backend timeouts, maps
  upstream failures to errors, and passes notifications through (!108, !109,
  !110)
- Add an end-to-end verification script and a client connection guide for
  `/mcp` (!111)
- Add a portal `/tokens` page and broker endpoints to create and manage
  bearer tokens by hand (!28)
- Add a token registry backed by OpenBao or Vault, with enforced revocation
  of tokens (!116)
- Add a Kubernetes CronJob that removes expired tokens (!118)
- Add token revocation for `oauth21-direct` identity providers. The portal
  has an Unlink button, and `DELETE /v1/identities/link/{provider}` returns
  204. When the provider sets `revocation_endpoint`, the broker also revokes
  the token upstream (RFC 7009) (!105)
- Add a sign-out control to the portal (!100)

#### Changed

- **BREAKING**: Restructure `GET /v1/catalog` around MCP servers. The `tools`
  list is now `servers`, and each entry has `display_name`, `description`,
  `capability`, `auth_type`, `action_type`, `credential_provider` and
  `tools`. The `action_type` now reports `state_change` when any per-tool
  override changes state (!106)
- Issue concurrent credential requests for the same user and target once,
  instead of once per request (!107)
- Show identity-link banners in the portal only for known providers (!102)

#### Fixed

- Fix `refresh_token` grants for OAuth 2.1 providers by including
  `client_id` (!99)
- Fix x509 harvest failures counting as bad-passphrase attempts (!103)
- Fix plain credential cache misses counting against the unlock rate limit
  (!104)

### [0.0.15](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.14...v0.0.15) - 2026-07-29

#### Fixed

- Fix the portal identity-link flow to use `max_age=600` instead of
  `prompt=login`, so users who signed in recently are not asked to log in
  again (!82)
- Fix the local development bypass principal to use the `atlas` group, so the
  catalog is not empty (!80)

### [0.0.14](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.13...v0.0.14) - 2026-07-29

#### Fixed

- Fix the chart policy ConfigMap, which used keys and capability names the
  broker never read. Every deployed policy was empty, so `/v1/catalog` showed
  no tools to anyone. The chart now uses the broker's own policy vocabulary,
  and `entitlements.*` values use snake_case keys (!78)
- Log an error at startup when `group_capabilities` is empty but a backend
  requires a capability (!78)
- Document the Keycloak `groups` claim mapper and the Token Claim Name pitfall
  (!79)

#### Removed

- **BREAKING**: Remove the unused `entitlement_groups` field from backend
  entries. The broker never enforced it, so delete it from `backends.yaml`
  (!78)

### [0.0.13](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.12...v0.0.13) - 2026-07-24

#### Added

- Add chart value `networkPolicy.broker.backendPorts` (default 8000 and 8080)
  to set which in-cluster backend ports the broker may reach. Before this,
  backends on other ports, such as 9000, timed out (!77)

#### Fixed

- Fix OAuth 2.1 callback errors. The broker now handles them and shows a
  clear error instead of failing (!76)

### [0.0.12](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.11...v0.0.12) - 2026-07-23

#### Fixed

- Fix the OAuth 2.1 authorize endpoint to respond according to the client's
  `Accept` header, and use one canonical broker public origin when it builds
  URLs (!75)

### [0.0.11](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.10...v0.0.11) - 2026-07-23

#### Added

- Add an OAuth 2.1 credential provider (`oauth21-direct`) with an in-memory
  token store (!67)
- Add a Vault-backed OAuth 2.1 token store that authenticates with Kubernetes
  auth (!71)
- Add provider linking for OAuth 2.1 identities in the portal (!69)

#### Changed

- **BREAKING**: Replace the four identity provider settings
  (`oidc.idpAlias`, `oauth21.providers`, `cimd.idpAliases`,
  `identitiesLinkClientId`) with one list, chart value
  `broker.identityProviders` (env var `IDENTITY_PROVIDERS`). Each entry has a
  `type` of `keycloak-brokered` or `oauth21-direct`, and its `alias` is also
  the provider id on `GET /v1/identities`. Move your existing settings into
  this list (!72)

### [0.0.10](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.9...v0.0.10) - 2026-07-23

#### Fixed

- Fix the CIMD `client_id` reporting `http` instead of `https` when the broker
  runs behind a TLS-terminating proxy; the broker now trusts
  `X-Forwarded-Proto` (!65)

### [0.0.9](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.8...v0.0.9) - 2026-07-23

#### Fixed

- Fix `/.well-known/cimd` not being routed on the MCP host ingress (!64)

### [0.0.8](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.7...v0.0.8) - 2026-07-23

#### Added

- Add the `/.well-known/cimd` endpoint, which serves the broker's client ID
  metadata document (!63)

### [0.0.7](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.6...v0.0.7) - 2026-07-23

#### Added

- Add a Reconnect button to the portal identities page (!56)
- Cache the `/v1/identities` response in the portal session for 5 minutes
  (!55)

#### Fixed

- Fix the portal link button building an authorize URL with the wrong client;
  the portal now builds the link URL itself with its own OIDC client (!56)
- Fix the portal sign-in splash overlay not covering the page (!56)

### [0.0.6](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.5...v0.0.6) - 2026-07-23

#### Changed

- Detect whether a user has linked an account by asking each credential
  provider, not by reading claims from the token. `POST /v1/credential` now
  returns 404 when the target is not linked, and `GET /v1/identities` reports
  linked accounts correctly (!53)

#### Fixed

- Fix the portal exposing the internal `:8081` port in the OAuth callback and
  showing a flash of content before the OIDC redirect (!48)
- Document the `posix` claim requirement, the IdP mapping, and the Keycloak
  `broker.read-token` role needed for stored IdP tokens (!49, !51, !52)

### [0.0.5](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.4...v0.0.5) - 2026-07-23

#### Added

- Add a portal OIDC public client: the portal runs Authorization Code with
  PKCE against the identity provider and sends its own Bearer token to the
  broker. Its OIDC settings come from the new `portal.oidc.*` and
  `portal.brokerOrigin` chart values, so one image works with any realm (!44)

#### Changed

- **BREAKING**: Rename the chart block `broker.keycloak` to `broker.oidc`
  (`issuer`, `audience`, `idpAlias`). The environment variables
  `KEYCLOAK_ISSUER`, `KEYCLOAK_AUDIENCE`, `ATLAS_IAM_BROKER_ALIAS` and
  `KEYCLOAK_JWKS_URI` become `OIDC_ISSUER`, `OIDC_AUDIENCE`, `OIDC_IDP_ALIAS`
  and `OIDC_JWKS_URI`. Move any `broker.keycloak.*` values to `broker.oidc.*`
  (!47)
- Split the portal ingress so `/v1` and `/mcp` on the portal host, and the
  whole MCP host, bypass oauth2-proxy (!43, !44)

#### Fixed

- Fix the oauth2-proxy sign-in redirect missing the request origin (!41)

### [0.0.4](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.3...v0.0.4) - 2026-07-23

#### Fixed

- Fix `/v1` and `/mcp` not being routed on the portal host (!38)

### [0.0.3](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.2...v0.0.3) - 2026-07-23

#### Changed

- Report the real release tag as the version in container images (!36)

#### Fixed

- Fix portal navigation leaking the internal `:8081` port by using
  trailing-slash links (!31)
- Fix `/readyz` failing when the backend list is empty (!32)
- Fix the portal content security policy blocking the inline scripts that
  Astro hydration needs (!34)

### [0.0.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.1...v0.0.2) - 2026-07-22

#### Fixed

- Fix the broker container failing to start because of a wrong exec path, and
  the portal container failing on a read-only root filesystem (7dcb821,
  29a2e08)

### [0.0.1](https://github.com/maniaclab/af-mcp-platform/releases/tag/v0.0.1) - 2026-07-22

Initial release.

#### Added

- Add the broker, a FastAPI service that validates Keycloak JWTs, checks
  group-based authorization from a declarative policy, brokers per-user
  credentials (stored IdP tokens, x509 proxies, service credentials), and
  forwards tool calls to backend MCP servers
- Add a user-facing portal (Astro, Vue, Tailwind) for the service catalog,
  linked identities and proxy status
- Add a Helm chart that deploys the broker and portal
- Add Prometheus metrics on a dedicated port, separate from the API port (!12)
- Add rate-limit settings for credential unlock and map rate-limit errors to
  HTTP 429 with a `Retry-After` header (!23, !27)
- Add the `BROKER_DEV_INSECURE_PRINCIPAL` setting for local UI development
  without a real identity provider (!17)
- Add documentation built with zensical and published to GitHub Pages (!15)
- Version the broker and container images from git tags

#### Fixed

- Fix several bugs found before release in JWT and settings handling, the
  x509 proxy minting path on Kubernetes, the portal client and cookie
  authentication, and the Helm chart (!5, !7, !8, !10)
