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
