# Changelog

This page is for operators who upgrade a deployment and for developers who
build on the platform. It lists the notable changes in every tagged release of
the broker, the portal and the Helm chart, newest first, each linked to the
pull request that made it. The steps for an upgrade are in
[Upgrades](deployment-runbook.md#upgrades); renamed log and audit fields are
listed in
[Renamed log and audit fields](deployment-runbook.md#renamed-log-and-audit-fields).

The format is based on [Keep a Changelog](https://keepachangelog.com/), and
the project follows [Semantic Versioning](https://semver.org/). Before 1.0.0,
a minor release can contain breaking changes; each one is marked
**BREAKING**.

## [0.24.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.24.0...v0.24.1) - 2027-01-01

### Security

- Keep query strings out of the portal's nginx access log. The OIDC
  callback's `code` and `state`, and `/v1/oauth/authorize`'s `state` and
  `code_challenge`, no longer reach the request path or Referer fields; the
  line keeps the `combined` field layout, so existing parsers still read it.
  The nginx error log still carries them, so a log shipper has to redact
  error lines; see
  [Process and portal log lines](observability.md#process-and-portal-log-lines)
  (!792)

## [0.24.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.23.0...v0.24.0) - 2027-01-01

### Added

- Add an offboarding sweep CronJob (`broker.offboarding`, off by default and
  in dry-run mode when on). For each user the directory has reported
  disabled, deleted or outside `broker.accessGroups` for
  `broker.offboarding.graceDays` (default 14) without a break, it does what
  the user's own unlink does (upstream revocation where the provider supports
  it, deletion of each stored credential), revokes their PATs and MCP client
  approvals, and deletes their principal cache record. A directory error
  never removes anyone. Each removal, or planned removal in a dry run, is
  logged and audited as `offboarding.removed` or
  `offboarding.removal_planned`. The sweep needs extra Vault grants; see
  [Offboarding sweep](deployment-runbook.md#offboarding-sweep) (!779)
- Let the user name the PAT and add a note on the MCP OAuth consent page.
  `POST /v1/oauth/consent` takes optional `name` and `note`, and answers 409
  when the name is already used by one of the user's PATs (!772)
- Record a minted PAT's permissions and expiry in the `token.minted` audit
  record's `args_summary` (`permissions=`, `expires_at=`) (!769)
- Add `broker.exposeApiDocs` (`EXPOSE_API_DOCS`) to serve `/docs`, `/redoc`
  and `/openapi.json` (!777)
- Attach an SBOM attestation to the broker and portal images (!775)

### Changed

- **BREAKING**: Refuse an identity-provider `alias` that is not lowercase
  letters and digits in words joined by `-` or by `_` (never both), and two
  entries with the same alias, in the chart and at broker startup. A
  `keycloak-brokered` alias must still equal the realm's identity-provider
  alias. See
  [Identity-provider aliases follow one pattern](deployment-runbook.md#identity-provider-aliases-follow-one-pattern)
  (!770)
- Keep one Vault record per `x509` identity-provider entry, at
  `<kvRoot>/x509/<subject>/x509/<alias>`. The default entry moves an existing
  record on first read; other entries start unlinked. A rollback to an
  earlier release means linking again. See
  [x509 records are kept per entry](deployment-runbook.md#x509-records-are-kept-per-entry)
  (!782)
- Turn off the broker's `/docs`, `/redoc` and `/openapi.json` by default
  (!777)
- Give the credmon-sync and daily-report jobs only the settings they read:
  no OAuth 2.1 client secrets, state key or notification credentials. The
  server still refuses to start without them (!780)
- Admit metrics scrapes from the Prometheus pods
  (`app.kubernetes.io/name: prometheus`) in the `monitoring` namespace by
  default, instead of every pod there, and deny all egress from the portal
  pod. See
  [Metrics ingress selects the Prometheus pods](deployment-runbook.md#metrics-ingress-selects-the-prometheus-pods)
  (!776)
- Stop tagging the broker and portal images `latest`; use a version tag or
  digest (!775)

### Fixed

- Refuse to start when two `services.yaml` entries share a `name` (!767)
- Keep each `x509` identity-provider entry's record separate; two entries
  overwrote each other's (!782)
- Cache a brokered Keycloak token until its own expiry instead of a flat
  hour (!774)
- Build the OAuth 2.1 link URL from `BROKER_PUBLIC_ORIGIN`, not the
  request's `Host` or forwarded headers (!778)
- Keep a successfully refreshed OAuth 2.1 link when a concurrent refresh
  that lost the rotation race marked it rejected (!785)
- Drop a revoked credential from every replica's cache, not only the one
  that served the request: unlink, proxy revocation (!786) and
  `DELETE /v1/credential`, which now drops every target the user has cached
  on any replica (!788)

### Security

- Send the portal's login token only to the broker's own origin when
  starting an identity link (!778)
- Mount no ServiceAccount token in the `helm test` pod (!768)

## [0.23.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.22.2...v0.23.0) - 2026-12-31

### Added

- Ask the user before an MCP client receives a PAT through OAuth discovery.
  `GET /v1/oauth/authorize` sends the browser to the portal's `/authorize/`
  page, which shows the client's host, its self-declared name and the host the
  browser returns to, and lets the user choose the PAT's permissions and
  lifetime (up to `pat_default_expiry_days`, never unlimited) or deny it. The
  PAT is a permission PAT with exactly the chosen permissions. Each approval
  is stored per user and client and fills in the form the next time that
  client signs in; the page is shown every time. See
  [Authentication](auth.md#getting-a-pat-through-mcp-oauth-discovery)
  (!746)
- Add a "Connected apps" section to the portal's Tokens page, backed by
  `GET /v1/oauth/authorizations` and
  `DELETE /v1/oauth/authorizations/{client_id}` (and admin equivalents under
  `/v1/admin/oauth/authorizations`). Revoking an app deletes its approval and
  revokes every PAT minted for it. `GET /v1/tokens` gains `client_id`, and the
  token list shows which app minted a token (!746)
- Add `broker.mcpOAuth.allowedClientIds` to limit which MCP clients (by their
  client ID metadata document URL) may start OAuth sign-in. Empty, the
  default, allows any client (!746)
- Log `mcp_oauth.consent.approved`, `mcp_oauth.consent.denied` and
  `client_authorization.revoked`, and add `client_id` to `mcp_oauth.pat_minted`
  and to the `token.minted` audit record (!746)
- Add `broker.trustedProxyIps`, the addresses whose `X-Forwarded-Proto` and
  `X-Forwarded-For` the broker trusts (default `["*"]`, unchanged
  behavior) (!742)
- Send `Strict-Transport-Security` from the portal (`portal.hsts`, on by
  default with a one-day `maxAge`), and allow pinning each image by digest
  (`image.broker.digest`, `image.portal.digest`) (!743)

### Changed

- **BREAKING**: Require `broker.accessGroups` to list at least one group, or
  `broker.openToAllUsers: true` to open the platform to every user of the
  realm. An empty list without the flag fails the render. See
  [Access groups are required](deployment-runbook.md#access-groups-are-required)
  (!743)
- **BREAKING**: Refuse an `http://` `serviceUrl` for the `condor-token`,
  `krb5-token`, `x509` and `servicex-token` identity providers unless
  `broker.tokenServices.allowPlaintextHttp: true` is set, which is meant only
  for traffic encrypted below HTTP (an encrypting pod network or a service
  mesh). See
  [Token-service URLs must be https](deployment-runbook.md#token-service-urls-must-be-https)
  (!743)
- Re-check at `POST /v1/credentials/{x509,krb5,servicex}/redeem` that the
  token's user is still enabled and still a platform member. A disabled or
  deleted user gets 401, a user outside `broker.accessGroups` gets 403 with
  the platform-wide `not_a_platform_member` body, so an HTCondor credential
  monitor top token stops redeeming within one principal cache refresh (!740)
- Run the portal without the chart's ServiceAccount and without a mounted
  ServiceAccount token, mount the token in broker pods and jobs only when a
  Vault-backed store is selected, and give the usage-rollup and token-sweep
  jobs only the settings they read (!743)
- Refuse to start when two services in the registry share an identity-token
  audience (!742)

### Removed

- **BREAKING**: Remove the broker's own Keycloak login from MCP OAuth sign-in:
  `broker.tokenMint` (`TOKEN_MINT_CLIENT_ID`, `TOKEN_MINT_CLIENT_SECRET`) and
  `GET /v1/oauth/keycloak-login/callback`. The portal's login and the consent
  page replace it, and the flow is on whenever
  `broker.oauth21.existingStateKeySecret` is set. Remove `broker.tokenMint`
  from your values, then delete the Keycloak client it named and its Secret.
  PATs minted before the upgrade keep working. The removed log events are
  listed in
  [Renamed log and audit fields](deployment-runbook.md#renamed-log-and-audit-fields);
  see
  [MCP OAuth sign-in asks for the user's consent](deployment-runbook.md#mcp-oauth-sign-in-asks-for-the-users-consent)
  (!746)

### Fixed

- Keep the portal's post-login return path on the portal's own origin
  (!746)
- Answer a Vault path segment that is not a safe identifier (for example one
  containing `/` or `..`) with 400 before any Vault request, and refuse a PAT
  whose lookup ID is not one the broker mints (!742)

### Security

- Fetch an MCP client's metadata document from the address that passed the
  public-address check, stop reading past 64 KB, cache it for five minutes,
  and limit `GET /v1/oauth/authorize` to 60 requests a minute per client
  host (!746)
- Log only the location, type and message of an internal validation error,
  never its input value (!742)
- Update pyjwt to 2.15.1, cryptography to 50.0.2, urllib3 to 2.8.0, h2 to
  4.4.1, dnspython to 2.9.2 and opentelemetry to 1.45.2 for published
  advisories (!741)
- Update the portal's npm dependencies, including DOMPurify 3.5.3 and Vue
  3.5.48, for published advisories (!738)

## [0.22.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.22.1...v0.22.2) - 2026-12-30

### Fixed

- Detect a shared-state store that stops answering without closing the
  connection, for example when its node dies. The list-cache invalidation
  subscriber sends a PING after 30 s with no traffic and, if nothing arrives
  within another 30 s, logs its usual warning and resubscribes. Before this
  fix, a replica in that state stopped receiving list-cache invalidations
  without any log line (!734)
- Log the authorization server's HTTP status on `oauth21.refresh_rejected` as
  `upstream_status` instead of `status_code`, which is reserved for the
  broker's own response. Update log queries that read `status_code` on this
  event; the rename is listed in
  [Renamed log and audit fields](deployment-runbook.md#renamed-log-and-audit-fields)
  (!737)

## [0.22.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.22.0...v0.22.1) - 2026-12-15

### Fixed

- Report an `oauth21-direct` link that ran out (an expired access token and no
  usable refresh token) as expired instead of never linked. `/v1/catalog` and
  `af_list_mcp_servers` give `link_state: "expired"`, `/v1/identities` and
  `af_list_identities` give `expired: true`, a tool call says the link expired
  and how to re-link it, and the portal's identity and service cards show
  "Link expired" with the re-link action (!731)
- Count expired links apart from accounts never linked in the portal's service
  summaries, with a warning banner and the re-link action, and stop showing
  "Link expired" after an unlink (!732)
- Give a service's tool listing in `/v1` and the
  `aggregator.service_list_failed` log line the reason `expired` instead of
  `not_linked` for a caller whose link ran out. Include `expired` in any log
  query that counts these callers under `not_linked` (!732)

## [0.22.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.21.1...v0.22.0) - 2026-12-13

### Added

- Log `oauth21.revoke.upstream_revoked` (info) when an `oauth21-direct`
  provider's revocation endpoint accepts the revocation on unlink, so an
  operator can confirm a token was revoked upstream and not only deleted
  from the broker (!729)

## [0.21.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.21.0...v0.21.1) - 2026-12-13

### Fixed

- Give a failure one `top_errors` fingerprint wherever its stored error text
  is cut. The text is kept to 500 characters, and a cut inside an HTCondor
  address or a quoted name used to change the fingerprint, so the same
  failure could appear as several entries (!726)

## [0.21.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.20.1...v0.21.0) - 2026-12-13

### Added

- Add `fingerprint`, a sample `audit_id` and `recurring` to each
  `top_errors` entry of `af_admin_tool_outcomes` and
  `GET /v1/admin/usage/outcomes`. The fingerprint is the error text with
  numbers, ids, addresses and quoted names replaced by placeholders; an HTTP
  status code is kept. `recurring` says whether the same failure occurred in
  the window of equal length before `since`. The new `include_error_free`
  parameter lists the groups without an error too (!720)
- Add two sections to the daily report: "Top error signatures", the five most
  frequent failures by service, tool and error class with their error and
  user counts and whether they recur (counts only, no error text), and a
  short prompt to hand to an agent connected to the gateway to investigate
  them (!722)
- Add `SERVICE_LIST_FAILURE_TTL_SECONDS` (default 3600): how long a backend's
  failed tool listing keeps it reported unavailable when no later listing
  succeeds (!721)

### Changed

- **BREAKING**: Group the `top_errors` of `af_admin_tool_outcomes` and
  `GET /v1/admin/usage/outcomes` by fingerprint instead of identical text, so
  `error` is now one example text, the most recent call's. Leave out the
  groups without an error unless `include_error_free` is true (`group_by=hour`
  still lists every hour), and group an error recorded without a class under
  `unclassified` instead of `error`. Update any script that reads these
  fields (!720)
- Share a backend's service-wide tool-listing failure between broker replicas
  through the shared state store, so `af_list_mcp_servers` and `/v1/catalog`
  report the same status on every replica (!721)
- Show in the daily report's Services section the status
  `af_list_mcp_servers` shows (`available`, `unavailable` or
  `unavailable (timeout)`), read from the shared state store, instead of
  probing each backend from the report's job pod. Without a shared state store
  the section says it is not available. If a network policy guards the store,
  let the broker's CronJob pods (`app.kubernetes.io/component: broker-job`)
  reach it too (!721)

## [0.20.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.20.0...v0.20.1) - 2026-12-13

### Fixed

- Record a call that a builtin `af_*` tool refuses, such as
  `af_admin_tool_outcomes` with an invalid window, as `tool_reported` instead
  of `backend_error`. Caller mistakes no longer count as gateway failures in
  the outcome breakdown or in `af_mcp_tool_invocation_errors_total` (!717)

## [0.20.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.19.2...v0.20.0) - 2026-12-12

### Added

- Add `GET /v1/admin/usage/outcomes` and the gateway tool
  `af_admin_tool_outcomes` for holders of `platform:usage:read`. They group
  every user's tool calls over a window by service, method, subject, hour or
  error class, with error rates, durations and the most frequent identical
  failures (!713)
- Keep the reason for a failed tool call in the usage rows: the new
  `error_class` and `error` columns of `af_mcp_usage_events`, which the broker
  adds at startup. A failure's reason now survives a broker restart (!713)

## [0.19.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.19.1...v0.19.2) - 2026-12-10

### Added

- Add the unverified issuer to the log line for a rejected assertion grant,
  so operators can see which identity provider sent it (!712)

### Fixed

- Fix the `af-mcp-builder` example server so it binds `request_id` before it
  verifies the token (!711)

## [0.19.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.19.0...v0.19.1) - 2026-12-10

### Changed

- Return RFC 6749 error bodies from the OAuth token endpoint, so standard
  OAuth clients can read the error (!705)

### Fixed

- Fix a linked OAuth credential being unlinked while its refresh token still
  works (!702)
- Refuse to boot when two entries in `IDENTITY_PROVIDERS` list the same
  service in `targets`. Before, the later entry silently replaced the earlier
  one. The error names each duplicated target and the aliases that claim it
  (!708)

## [0.19.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.18.2...v0.19.0) - 2026-12-10

### Changed

- **BREAKING**: Move the public hostnames from `ingress.mcpHost` and
  `ingress.portalHost` to the top-level chart values `hosts.mcp` and
  `hosts.portal`. The schema rejects the old keys and requires the new ones.
  The chart now uses these hostnames everywhere it needs one, so a deployment
  that serves the broker through Gateway API routes no longer keeps values
  under `ingress.*`. The default for `broker.identityToken.issuer` is now
  `https://<hosts.mcp>` whether or not `ingress.enabled` is true. An explicit
  `broker.identityToken.issuer` still takes precedence (!700)

## [0.18.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.18.1...v0.18.2) - 2026-12-10

### Added

- Add `DELETE /v1/x509/passphrase` and a "Forget passphrase" button on the
  portal x509 card. A user who chose to remember the Globus passphrase can now
  withdraw that choice without linking again. A proxy that is still valid keeps
  working until it expires (!694)

### Fixed

- Fix OAuth 2.1 link failures. A failure at the provider's token endpoint now
  sends the user back to the portal with an error, and the broker logs the
  provider's error (!693, !696)
- Fix the portal "linked error" banner disappearing before the user closes it
  (!698)

## [0.18.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.18.0...v0.18.1) - 2026-12-10

### Fixed

- Fix permission labels overlapping in the portal token (PAT) picker (!691)

## [0.18.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.17.0...v0.18.0) - 2026-12-08

### Added

- Record `status_code`, `upstream_status` and the backend version for each
  tool call in the audit line and the usage events. `status_code` is set only
  for refusals (403 `denied`, 429 `rate_limited`). The usage events table
  gains three nullable columns, which the broker adds at startup (!690)

## [0.17.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.16.0...v0.17.0) - 2026-12-08

### Added

- Add the platform permissions `platform:usage:read`,
  `platform:diagnostics:read`, `platform:users:read`, `platform:tokens:revoke`,
  `platform:maintenance:write` and `platform:credmon:write`. Each gates one
  group of `/v1/admin` routes, so an operations agent no longer needs full
  admin. The portal Admin page shows each panel only to a holder of its
  permission. The broker refuses to start when `group_permissions` contains an
  unknown `platform:` name (!686)
- Add a platform-wide usage overview to the portal Admin page: distinct users
  and calls for 7, 30 and 90 days and for all records, and a per-service
  table. It shows counts only (!684)
- Attach the recorded fields of the cited calls to a feedback report (!685)
- Record every feedback state change in the audit log, on both the MCP and
  the `/v1` surfaces (!682)
- Tell agents that an explicit allowance for the current task counts as the
  user's confirmation for a state-changing call, and that an implied request
  does not (!680)

### Changed

- **BREAKING**: Holding `admin` no longer grants the `platform:*` permissions.
  `admin` keeps the maintenance bypass and nothing else. Grant each
  `platform:*` permission that a group needs in `group_permissions`.
  `POST /v1/admin/credmon/sync` now requires `platform:credmon:write` (!686)
- Show a no-access screen and a sign-out button in the portal to a signed-in
  user who is not a member of the platform (!681)
- Document that backend ingress policies must admit the broker CronJob pods
  (!675)

### Fixed

- Fix a Kerberos unlink during credential renewal being undone. The unlink now
  takes effect and is audited (!678)

## [0.16.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.15.1...v0.16.0) - 2026-12-06

### Added

- Add a daily status report that the broker sends to notification channels,
  with the command `af-mcp-broker report daily`. Enable it with
  `broker.reports.daily.enabled`. Names of users appear only when
  `REPORT_DAILY_INCLUDE_USERS` is set (!665)
- Let a user list their saved feedback drafts and discard one. Drafts now
  live in the feedback database (!664)

### Changed

- **BREAKING**: Replace `USAGE_POSTGRES_DSN`, `MAINTENANCE_MODE_POSTGRES_DSN`
  and `FEEDBACK_POSTGRES_DSN` with one `POSTGRES_DSN`. The broker refuses to
  start while an old variable is set. In the chart, move
  `broker.usage.postgres.{existingSecret,networkPolicy}` to `broker.postgres`
  and delete `broker.maintenanceMode.postgres` and `broker.feedback.postgres`.
  The three boot-time log events `config.usage_store_invalid`,
  `config.maintenance_mode_invalid` and `config.feedback_invalid` are now the
  single event `config.postgres_invalid` (!668)
- **BREAKING**: Run the credmon sync and the usage rollup as chart CronJobs
  instead of timers in each broker replica. Set the schedules with
  `broker.credmon.syncSchedule` (default `0 */4 * * *`) and
  `broker.usage.rollupSchedule` (default `30 0 * * *`, UTC). Remove
  `broker.usage.rollupIntervalSeconds` and `USAGE_ROLLUP_INTERVAL_SECONDS`;
  the schema and the broker reject them. The rollup now runs once a day, not
  every hour. When you change `syncSchedule`, set
  `broker.credmon.syncIntervalSeconds` to the longest gap between two runs.
  The log event `credmon_sync.tick_failed` is now `credmon_sync.publish_failed`
  (a replica) or `credmon_sync.failed` (the job) (!671)
- **BREAKING**: Notification channels no longer depend on the feedback inbox.
  A deployment that defines `broker.notifications.channels` must set
  `broker.postgres.existingSecret.name`, and the daily report no longer needs
  `broker.feedback.enabled`. Messages that wait in the outbox are kept (!669)
- Use one shared Postgres connection pool for each broker process (!672)

### Fixed

- Fix the portal credmon sync button disappearing when the sync status cannot
  be loaded (!659)

## [0.15.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.15.0...v0.15.1) - 2026-12-06

### Fixed

- Keep saved feedback drafts for 7 days instead of 1 hour (!657)
- Save a feedback draft when the user does not answer the confirmation,
  instead of dropping the report (!655)
- Fix credmon storing credentials for users who no longer qualify, and refuse
  a delete request with an empty service (!654)

## [0.15.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.14.0...v0.15.0) - 2026-12-06

### Added

- Add `agent_policy` for each service to the output of `af_list_mcp_servers`
  (!652)
- Add the `support.name` and `support.url` chart values (`SUPPORT_NAME` and
  `SUPPORT_URL`), an `https://` URL or a `mailto:` address. Every user-facing
  "Contact ..." message now names this support contact (!649)
- Add the caller's POSIX identity to the output of `af_whoami` (!646)
- Mark every feedback report, follow-up and change as written by an agent or
  by a human (`via`) (!639)

### Changed

- **BREAKING**: `exclude_tools` in `services.yaml` and in
  `aggregator.services[]` chart values is now a map from the native tool name
  to a reason, for example `tool_name: reason`. The list form is a boot error
  and fails chart schema validation. Callers who may see the service now see
  each excluded tool with its reason in `af_list_mcp_servers` and
  `af_search_tools`, and a call to an excluded tool returns that reason (!650)
- **BREAKING**: `via` is required on every feedback report, follow-up and
  history entry. A deployment with an existing feedback database must add the
  column, set existing rows to `agent`, and add `NOT NULL` and the `CHECK`
  constraint only after every replica runs this release. The deployment
  runbook gives the order (!645)
- Put the job-credential guidance before the per-service policies in the
  gateway instructions (!647)

### Fixed

- Log a redeem that unlinked the identity as `reason=unlinked` at `warning`
  (!642)
- Stop logging FastMCP's own error line for tool errors that the broker raises
  on purpose (!641)

## [0.14.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.13.0...v0.14.0) - 2026-12-06

### Added

- Add a configurable display name for people with `DISPLAY_NAME_ATTRIBUTES`
  (chart value `broker.displayNameAttributes`). `af_whoami` returns
  `display_name`, and `GET /v1/admin/maintenance` returns
  `enabled_by_display_name` to admins (!623)
- Add Mailgun as an email notification channel (!624)
- Send feedback notifications to Slack as Block Kit messages (!615)
- Add the keys `__resource__` and `__prompt__` to a service permission map,
  and an admin view of component name conflicts (!625)
- Let a feedback report be sent at once or reviewed in the portal, and audit
  tool calls that wait for user input (!619)
- Show one page per feedback report, with its conversation and the names of
  the people involved, on the portal Triage page. Add a readable Triage list
  and a way to correct the service of a report (!617, !627)

### Changed

- **BREAKING**: Rename the setting `ADMIN_USER_DISPLAY_NAME_ATTRIBUTES` to
  `DISPLAY_NAME_ATTRIBUTES`, and the chart value
  `broker.admin.userDisplayName.attributes` to `broker.displayNameAttributes`. The broker refuses to start while the old
  variable is set, and the schema rejects the old chart key (!623)

### Fixed

- Fix `resources/read` and `prompts/get` skipping the permission check and the
  audit log. They now follow the same rules as `tools/call` (!616)
- Audit and rate-limit the PATs that the MCP OAuth bootstrap creates. At the
  limit the token endpoint answers 429 (!636)
- Renew a stored credential that is close to expiry when a backend redeems it
  (!634)
- Remove a credmon credential when its user no longer qualifies (!633)
- Never send a PAT to the Keycloak brokered-token endpoint (!620)
- Fix the per-user tool list cache sharing entries between credential kinds
  (!626)
- Accept `broker.usage.retentionDays: 0` in the chart schema (!618)
- Require a feedback report summary to be one line (!622)
- Keep the Updated column of the portal Triage list inside the table (!628)

## [0.13.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.12.2...v0.13.0) - 2026-12-05

### Added

- Add the feedback inbox. Users report a problem with the platform through the
  `af_report_feedback` tool, and feedback managers triage it. Enable it with
  `FEEDBACK_ENABLED` (chart value `broker.feedback.enabled`) and grant the
  `report_feedback` and `manage_feedback` permissions to groups (!603, !604)
- Add the portal Feedback and Triage pages (!610)
- Add paging, an open or closed state, and refusal of stale changes to the
  feedback inbox (!611)
- Let clients that cannot ask the user to confirm save a feedback report as a
  draft. The tool returns a `review_url` in the portal when `PORTAL_URL` is
  set (!607)
- Add named notification channels (Slack and Mattermost), set with
  `NOTIFICATION_CHANNELS`, that announce new feedback. The broker keeps each
  message until it is delivered (!605)
- Add the call's `audit_id` to the end of tool-call errors, so a user can cite
  it in a report (!602)
- Show link and unlock prompts as MCP multi-round-trip results to clients that
  support them. Other clients get the same plain error as before (!409)
- Add an admin endpoint that reports active-user counts, without naming any
  user (!542)
- Add a stakeholder overview page to the documentation (!548)

### Changed

- **BREAKING**: Admin access is now the `admin` permission, granted to groups
  in `policy.yaml` or `broker.entitlements`. `ADMIN_GROUP` and
  `broker.adminGroup` are removed. The broker refuses to start while
  `ADMIN_GROUP` is set, and the schema rejects `broker.adminGroup`. A refusal
  names the groups that grant `admin`. `/v1/identities` no longer returns
  `is_admin`; read `GET /v1/permissions` instead (!612)
- Update `fastmcp` to 4.2 and `mcp` to 2.3, which removes the tool list request
  to every backend on each call (!406)
- Show the maintenance status's `enabled_by_*` fields only to admins (!570)
- Point the credential-unlock error at the portal Identities page (!555)
- Rewrite the documentation by reader and add Mermaid diagrams (!550, !549)

### Removed

- **BREAKING**: Remove `POST /v1/authorize`. It now answers 404. Use
  `GET /v1/catalog` or `GET /v1/catalog/{service}/tools` to see what a caller
  may use. Decisions for `/mcp` calls are in the audit line with outcome
  `denied`. The `authorization.decision` log event is removed with it (!598)
- **BREAKING**: Remove `POST /v1/credential`. It now answers 405. MCP clients
  call tools on `/mcp`, and backends redeem through
  `/v1/credentials/{kind}/redeem`. `DELETE /v1/credential` is unchanged (!597)
- **BREAKING**: Remove the chart value `broker.existingServiceTokenSecret`.
  It had no effect, and the schema now rejects it. Delete it from your values
  (!567)

### Fixed

- Refuse the development auth bypass inside a Kubernetes cluster. The broker
  now refuses to boot when `BROKER_DEV_INSECURE_PRINCIPAL` is set in a pod
  (!577)
- Report a backend timeout as `timeout` again in the catalog (!591, !593)
- Count `__none__` tools when the catalog decides whether a service is
  reachable (!595)
- Add full descriptions and entry-field rows to the chart values reference
  (!539)

## [0.12.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.12.1...v0.12.2) - 2026-11-16

### Fixed

- Fail policy loading with the target, glob and allowed values when
  `target_action_types` contains an unknown action type. Before, a typo
  silently fell back to the default at call time (!524)
- Stack token rows on narrow screens in the portal and hide the expiry of a
  revoked token (!523)
- Fail at startup when `prometheus-fastapi-instrumentator` is missing. Before,
  the broker started without HTTP metrics (!520)

## [0.12.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.12.0...v0.12.1) - 2026-11-16

### Added

- Add `ACCESS_GROUPS` (chart value `broker.accessGroups`). A user must hold at
  least one listed group to use the platform at all. A user outside these
  groups gets a 403 on `/v1` and `/mcp`, and the portal shows a no-access
  page. An empty list keeps the earlier behavior, where every realm account is
  accepted (!517)
- Add admin user search in the portal and `GET /v1/admin/users?search=`, which
  matches name, username or email among users the platform has seen. Set the
  display name attributes with `broker.admin.userDisplayName.attributes`
  (`ADMIN_USER_DISPLAY_NAME_ATTRIBUTES`) (!518)
- Add a "User tokens" panel to the portal Admin page. An admin can list a
  user's tokens and revoke one or all active tokens after a confirmation
  (!518)

### Removed

- **BREAKING**: Remove `GET /v1/usage/subjects`. Use `GET /v1/admin/users`
  instead (!518)

## [0.12.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.11.0...v0.12.0) - 2026-11-16

### Added

- Add `portal.branding.facilityUrl`. When set to an http or https URL, the
  portal footer links the facility name to it. Other URL schemes are refused
  (!501)
- Add a portal favicon (!505)
- Publish the Helm chart to the `ghcr.io` OCI registry on each release, and
  attest build provenance for the broker and portal images and for the chart.
  Verify with `gh attestation verify` (!486, !499)
- Add an ordered operator runbook (`docs/deployment-runbook.md`) and a
  generated chart values reference (`docs/values-reference.md`) (!483)
- Add the logging conventions guide and a test that enforces it (!498)

### Changed

- **BREAKING**: Rename log events and log fields to follow the logging
  conventions. Event names are now dotted `component.action` names, for
  example `jwks_fetch_failed` becomes `jwks.fetch_failed`,
  `usage_record_failed` becomes `usage.record_failed`, `http_exception`
  becomes `http.exception` and `rate_limit_exceeded` becomes
  `rate_limit.exceeded`. In fields, `principal_id` becomes `subject`,
  `message` becomes `detail`, and `user` on credd store events becomes
  `credd_user`. A subject read from an unverified token is logged as
  `claimed_subject`. Update dashboards, alerts and log queries. The `audit`
  line keeps its name (!502)
- **BREAKING**: Stop logging the certificate DN on `x509.linked` and
  `x509.proxy_minted`. The DN is now on one `x509.proxy_dn` debug line (!502)
- **BREAKING**: Use one name for the user, the request and the token across
  logs, audit records, usage events and `/v1` error bodies. `principal_sub`
  becomes `subject`. `correlation_id` becomes `request_id` (log lines, `/v1`
  5xx and link-rejection bodies, and the portal). Credential-release audit
  records move the token id from `request_id` to `jti`, and PAT management
  records use `token_id`. The `principal_sub` column of the usage tables is
  renamed to `subject` at startup and keeps all rows. A replica of the
  previous release fails its usage inserts until it is replaced (!504)
- **BREAKING**: Rename audit fields `principal_uid` to `uid` and
  `principal_permission_grant` to `permission_grant` (!508)
- **BREAKING**: Fail the chart render when a selected Vault, Postgres,
  OAuth 2.1, token-mint, credmon, OTLP or broker-signed-token feature lacks
  its required values. Before, the broker crash-looped at boot. The error
  names every missing key (!487)
- **BREAKING**: Default `broker.identityToken.issuer` to
  `https://<ingress.mcpHost>` instead of `broker.publicOrigin`, and require it
  when the ingress is disabled and a signing key is set. Tokens minted by a
  deployment that left it empty now carry the new `iss` value (!487)
- **BREAKING**: Require `broker.keycloakAdmin` `clientId` and Secret name in
  the chart schema. Also report `replicaCount` above 1 without shared state
  together with the other schema errors (!488)
- Cap the tools listed per rule in `GET /v1/rate-limits` (the same cap as
  `af_rate_limits`) and return `tool_count`. The portal rate-limits table
  shows "and N more" when the list is cut (!480)

### Removed

- **BREAKING**: Remove the `broker.tracing.endpoint` and
  `broker.tracing.networkPolicy` chart keys. The schema now rejects them. Use
  `broker.otlp.endpoint` (!490)

### Fixed

- Fix duplicate reporting of exceptions: the traceback is kept and the
  repeated `error` field is dropped on `jwks.fetch_failed`,
  `maintenance.store_unavailable` and `mcp.principal_directory_unavailable`
  (!507)
- Accept only SemVer release candidates (`-rc.N`) as release tags, because
  Helm rejects other forms. Reword two runtime strings to describe current
  behavior (!492)

## [0.11.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.10.0...v0.11.0) - 2026-11-15

### Added

- Add `tools` and `unlisted_services` to `GET /v1/rate-limits`, so each rule
  lists the tools it matches. The portal and `af_rate_limits` use the same
  matcher (!476)
- Generate the ingress NetworkPolicy for `/.well-known/jwks.json` from the
  chart values. It allows in-cluster clients that verify broker-signed
  tokens. Turn it off with `networkPolicy.ingress.broker.jwks.generate=false`
  (!475)

### Changed

- **BREAKING**: Change the Postgres and shared-state NetworkPolicy values to
  the same peer shape as an endpoint entry. Remove
  `broker.usage.postgres.networkPolicy.clusterName` and write its labels under
  `podSelector` (`postgres-operator.crunchydata.com/cluster: <clusterName>`
  and `postgres-operator.crunchydata.com/data: postgres`). Replace
  `broker.sharedState.networkPolicy.namespaceSelector` with `namespace`.
  `podSelector` is now required unless `cidr` is set, and both stores accept
  `port` (defaults 5432 and 6379). Every in-cluster JWKS client now needs a
  `networkPolicy.egress.endpoints` entry (!475)
- **BREAKING**: Remove the `voms` and `valid` body fields of
  `POST /v1/x509/proxy`. The VO and the proxy lifetime come from the x509
  identity provider entry. Clients that still send the fields are not
  affected. In the portal API client, `requestProxy` no longer takes `voms`
  or `valid` (!469)
- Use neutral facility fallbacks in the portal: the default facility name is
  "Analysis Facility", the footer no longer links a fixed facility, and the
  `claude mcp add` snippet uses a neutral server name (!478)
- Keep the chart free of facility names and of public IP addresses. The
  example values file is now `examples/example-values.yaml` (!468)
- Describe per-content-type token estimates in `af_usage` and `/v1/usage`
  (!467)

### Fixed

- Fix `GET /openapi.json` returning 500, which also stopped `/docs` from
  loading (!477)
- Log an unhandled request exception on `http.request.finished` at error level
  with status 500. Before, it was logged at info with no status (!479)
- Fix the documented local development modes failing to boot. The dev service
  registry no longer holds an x509 entry, and `POLICY_FILE`, `SERVICES_FILE`
  and `OIDC_ISSUER` keep a value already set in the shell (!473)
- Fix a race that could pair a service token with the expiry of another
  refresh (!472)

## [0.10.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.9.0...v0.10.0) - 2026-11-15

### Added

- Show usage per content type and add a token-counting explanation to the
  portal usage views (!465)

### Changed

- **BREAKING**: Generate the broker NetworkPolicies from the configured URLs
  (OIDC, Vault, aggregator services, identity providers, credmon, OTLP).
  Remove `networkPolicy.broker.servicePorts` and `broker.otlp.networkPolicy`.
  The ingress rules for ingress-nginx and monitoring are now
  `networkPolicy.ingress.*.sources`. Every in-cluster URL needs a
  `networkPolicy.egress.endpoints.<host>` entry with a `podSelector`. An
  in-cluster OTLP endpoint must use the `<service>.<namespace>.svc` host form.
  Set `networkPolicy.egress.generate: false` to render only DNS and
  `egress.extraEgress` (!463)
- **BREAKING**: Replace all Vault KV prefix settings with one `VAULT_KV_ROOT`
  (chart: `broker.vault.kvRoot`, required with Vault). Remove
  `VAULT_KV_PATH_PREFIX`, `TOKEN_REGISTRY_KV_PATH_PREFIX`,
  `PRINCIPAL_CACHE_KV_PATH_PREFIX`, `MAINTENANCE_MODE_KV_PATH_PREFIX`,
  `X509_KV_PATH_PREFIX`, `KRB5_KV_PATH_PREFIX`, `SERVICEX_KV_PATH_PREFIX` and
  `CREDMON_STATE_KV_PATH_PREFIX`, and the matching chart keys
  (`broker.vault.{x509,krb5,servicex,credmon}KvPathPrefix`,
  `broker.oauth21.tokenStore.vault.kvPathPrefix`,
  `broker.{tokenRegistry,principalCache,maintenanceMode}.kvPathPrefix`).
  With roots `mcp` and `mcp-ops` the derived paths match the earlier
  defaults, so no stored records move (!466)
- **BREAKING**: Remove the reference deployment's defaults from the broker and
  chart. Set `OIDC_ISSUER` (the broker refuses to boot without it), `voms` on
  every x509 identity provider entry, `ingress.mcpHost` and
  `ingress.portalHost`, and `entitlements.group_permissions`. Set
  `serviceMonitor.enabled`, `grafanaDashboard.enabled` and
  `grafanaDashboard.namespace`, and the cert-manager issuer annotation, where
  the cluster uses them. `portal_url` now defaults to empty (!464)

### Fixed

- Fix service-tier tokens ignoring `min_remaining_seconds`, and treating a
  static token as valid for 3600 seconds. A JWT service token now expires at
  its `exp` claim, and an expired one fails issuance (!462)

## [0.9.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.8.0...v0.9.0) - 2026-11-15

### Added

- Validate chart values with `values.schema.json`. `helm install`, `upgrade`,
  `template` and `lint` now reject misspelt keys, wrong types, unsupported
  backends and missing required values, and report all violations in one
  error (!453)

### Fixed

- Measure every content type in tool results for usage records, including
  images, with a per-type breakdown (`by_content_type`). Before, an image
  result was counted as a few bytes (!459)

## [0.8.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.7.2...v0.8.0) - 2026-11-15

### Added

- Send the broker request id to backend MCP servers as `X-Request-ID`. Broker
  identity tokens carry it, and credential redemptions log it as
  `parent_request_id`, so each redemption joins the tool call that caused it
  (!441, !448)
- Add an `outcome` label (`success` or `error`) to
  `af_mcp_tool_duration_seconds` and an
  `af_mcp_tool_invocation_errors_total{service,error_class}` counter (!439)
- Add the backend observability contract and a tested reference MCP server
  (`shelf_mcp`) to the `af-mcp-builder` skill. The contract uses `success` or
  `error` for tool-call outcomes (!444, !449)

### Changed

- Give every `/v1` 429 one response shape with a `Retry-After` header and
  `retry_after_seconds` and `retry_at` in the body. A backend 429 without a
  usable `Retry-After` gets a 60 second default. `/v1` responses with status
  5xx are now logged at error level (!442)
- Log one `rate_limit_exceeded` event for every 429 (!446)
- Log uvicorn lifecycle lines as JSON, including with
  `python -m af_mcp_broker`. Drop favicon error lines and successful probe
  access lines from the portal log (!443, !447)

### Fixed

- Fix `/mcp` requests producing two request line pairs under two request ids.
  Now each request has one pair and one id, and `/v1` finished lines carry the
  subject (!440)

## [0.7.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.7.1...v0.7.2) - 2026-11-15

### Changed

- Speed up proxied tool calls by forwarding `tools/call` without listing the
  backend's tools first (!436)

## [0.7.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.7.0...v0.7.1) - 2026-11-15

### Fixed

- Keep the local-development `POLICY_FILE` and `SERVICES_FILE` values out of
  the container image environment (!435)

## [0.7.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.6.0...v0.7.0) - 2026-11-15

### Changed

- **BREAKING**: Refuse to boot when `POLICY_FILE` is missing, unreadable or
  grants no permission, including under the development bypass. The error
  names the path and the setting (!431)
- **BREAKING**: Refuse to boot when `SERVICES_FILE` is missing, invalid or
  defines no service. `/readyz` no longer reports `services_loaded`. Make sure
  both files exist and are not empty before upgrading (!433)

## [0.6.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.5.6...v0.6.0) - 2026-11-14

### Added

- Render service and tool descriptions as sanitized Markdown in the portal
  (!421)
- Add `SHARED_STATE_KEY_PREFIX` (chart: `broker.sharedState.keyPrefix`, which
  defaults to the release name), so releases that share one Redis no longer
  receive each other's cache invalidations (!420)

### Changed

- **BREAKING**: Remove the legacy x509 mode in which the broker minted proxies
  itself with Kubernetes Jobs. Every x509 identity provider entry now needs a
  `service_url` for voms-token-service, and proxies and passphrases persist in
  Vault. Any entry that needs broker-signed identity tokens, x509 included,
  now fails boot without `BROKER_SIGNING_KEY_FILE`. `HOME_ROOT` and
  `PROXY_DIR` are no longer read, `POST /v1/credential` responses no longer
  carry `proxy_path`, and `/v1/x509/preflight` no longer returns 501. The
  chart no longer renders the home directory mount, proxy tmpfs or Job RBAC
  (!425)
- **BREAKING**: Remove token cost estimates. `GET /v1/usage` and `af_usage` no
  longer return `estimated_cost_usd` or `cost_model` and no longer accept
  `model`. `COST_REFERENCE_MODEL` is no longer read. Token counts remain.
  The portal usage views no longer show costs (!417)
- Record the audit trail through the structured logger with the request id,
  and write an audit record and a log line when an admin toggles maintenance
  mode (!419)
- Quiet per-request INFO lines of the HTTP client library in the logs (!422)

### Fixed

- Skip backends that a caller is not entitled to before contacting them when
  listing tools. This removes spurious `aggregator.service_list_failed`
  warnings and 401 errors from backends such as krb5 services (!423)
- Fix per-user tool listings staying stale after a link, unlink or credential
  revocation (!416)
- Render the Vault connection settings when any Vault-backed subsystem is
  selected, for example `broker.maintenanceMode.backend=vault`, and render the
  `revocationEndpoint` of `oauth21-direct` identity providers (!415)
- Keep the correlation id in every portal error message, including maintenance
  mode errors (!412)

## [0.5.6](https://github.com/maniaclab/af-mcp-platform/compare/v0.5.5...v0.5.6) - 2026-11-14

### Added

- Show the configured rate limits and the caller's usage of each window on the
  Entitlements page, through `GET /v1/rate-limits`, and through the new
  `af_rate_limits` tool (!410)
- Link each service's description and name the groups that grant access to it
  in the portal. A service can declare `access_url` and `docs_url` in
  `services.yaml`, and `ACCESS_REQUEST_URL` sets a facility-wide fallback for
  where to request access (!403)

## [0.5.5](https://github.com/maniaclab/af-mcp-platform/compare/v0.5.4...v0.5.5) - 2026-11-14

### Added

- Add the `af_search_tools` tool, a keyword search over the tools the caller is
  entitled to, so an agent does not need to load every tool schema (!399)
- Add opt-in OpenTelemetry metrics for tool calls (`OTEL_METRICS_ENABLED`) and
  opt-in per-call usage records as OpenTelemetry log events
  (`USAGE_EVENTS_OTLP_ENABLED`, chart key `broker.usageEvents.otlp.enabled`).
  The chart key `broker.otlp.headers` sets the exporter headers (!402, !407)
- Record `token_id` and `trace_id` on usage events. Add `USAGE_RETENTION_DAYS`
  (default 90, `0` keeps rows forever) and `USAGE_ROLLUP_INTERVAL_SECONDS`
  (default 3600) to move old raw usage rows into a daily rollup, so the usage
  table no longer grows without bound (!400)

### Changed

- **BREAKING**: Require `TRACING_ENABLED=true` to turn tracing on. Setting
  `OTEL_EXPORTER_OTLP_ENDPOINT` alone no longer enables it. An enabled signal
  with no endpoint now stops the broker at startup (!407)
- Share the PAT mint rate window, the admin lint tables, and the listing
  cache invalidation after a link or revoke across broker replicas through
  `SHARED_STATE_URL` (!398, !405, !408)

## [0.5.4](https://github.com/maniaclab/af-mcp-platform/compare/v0.5.3...v0.5.4) - 2026-11-13

### Changed

- Improve the portal: show the three connect steps first on Overview, show
  permissions as readable labels, set the default content width to 960 px,
  keep the layout stable while a section loads, and move the theme toggle
  under the brand (!396)

## [0.5.3](https://github.com/maniaclab/af-mcp-platform/compare/v0.5.2...v0.5.3) - 2026-11-13

### Added

- Add optional `rate_limits` rules to `policy.yaml` (chart key
  `entitlements.rate_limits`). A rule caps calls per user in a fixed window,
  matched by action type and/or tool glob. A refused call returns a tool error
  with the retry time and is counted in
  `af_mcp_tool_invocations_rate_limited_total` (!388)

### Fixed

- Fix MCP authorization codes failing when the redeem request reached a
  different replica than the one that issued the code. Codes are now
  single-use across replicas through shared state (!392)
- Stop a warning for each caller who has not linked a credential for a service
  during tool listing. The expected case is still logged at `info` (!394)

## [0.5.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.5.1...v0.5.2) - 2026-11-13

### Added

- Add `SHARED_STATE_URL` (`redis://` or `rediss://`), a store that keeps state
  consistent across broker replicas. The x509 unlock failure limit now uses
  it (!384)
- Let admins list and revoke any user's PATs with `GET /v1/admin/tokens`,
  `DELETE /v1/admin/tokens/{lookup_id}` and `DELETE /v1/admin/tokens`. Let
  owners delete their revoked and expired token rows with
  `DELETE /v1/tokens/{lookup_id}/record` and `DELETE /v1/tokens?inactive=true`
  (!381)
- Add the MCP design guide and an installable `af-mcp-builder` skill for
  people who write backend MCP servers (!385)

### Changed

- **BREAKING**: Refuse to start with `MCP_REPLICA_COUNT` above 1 and no
  `SHARED_STATE_URL`. Set `SHARED_STATE_URL`, or set `ALLOW_PER_REPLICA_STATE`
  to accept per-replica state on purpose (!384)
- Speed up metering and maintenance checks: batch usage inserts and cache the
  maintenance-mode flag for a short time in each process (!380, !379)

### Removed

- Remove the SSE transport for backend MCP servers. Use streamable HTTP (!390)
- Remove the JWT `jti` revocation denylist and the
  `revoked_jti_cache_refresh_seconds` setting. Nothing wrote to the denylist.
  PAT revocation is unchanged and takes effect at once (!381, !391)

### Fixed

- Fix a hung backend holding a tool call or listing far past the service
  `timeout_seconds`. The initialize step and SSE reads now use the same limit
  (!387)
- Fix a failed `auth_type: none` service showing as available in
  `/v1/catalog` and `af_list_mcp_servers` (!370)

## [0.5.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.5.0...v0.5.1) - 2026-11-12

### Added

- Show a rejected OAuth 2.1 credential. `GET /v1/identities` and
  `af_list_identities` return a `rejected` flag, the Identities page shows it,
  and a tool call refused for this reason tells the user to link again (!363)
- Serve the portal design language reference at `/design/` (!360)

### Changed

- Bound each backend's `tools/list` with a broker-wide deadline,
  `MCP_LIST_TIMEOUT_SECONDS` (default 10 seconds), so one slow backend no
  longer hides the tools of every service (!361)

### Fixed

- Fix OAuth 2.1 servers that issue non-expiring tokens without `expires_in`
  (for example Indico). The broker no longer assumes a short expiry and asks
  the user to link again every few minutes (!345)
- Fix a user disabled or deleted in Keycloak keeping access with a PAT or JWT
  for up to six hours (!359)
- Fix a caller seeing no tools for up to 30 seconds after linking an identity
  (!358)
- Fix a service that needs a linked credential listing its tools for callers
  who have not linked it (!364)
- Fix ServiceX link rejections giving no way to trace them. The 400 response
  now carries a correlation ID, and the broker sends it to the token services
  as `X-Request-ID` (!357)
- Name and log a backend reply that cannot be parsed, without logging its body
  (!362)
- Show the required x509 file modes in the portal checklist (!368)

## [0.5.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.4.4...v0.5.0) - 2026-11-11

### Added

- Rebuild the portal on a documented design contract and Basecoat. Pages use
  one shared layout, the usage page names services, the unlinked and rejected
  states are shown separately, and a deployment can set an optional accent
  colour. `GET /v1/entitlements` also returns the permission catalog, and
  catalog entries gain `link_state` (!350)
- Tell agents how to use linked credentials in HTCondor jobs. Each identity
  returned by `af_list_identities` carries a `job_credential` entry with the
  file format and the environment variable to set (!349)

### Fixed

- Fix every caller's catalog showing "Your linked credential was rejected" for
  a service where only one user's credential had failed (!352)

## [0.4.4](https://github.com/maniaclab/af-mcp-platform/compare/v0.4.3...v0.4.4) - 2026-11-10

### Fixed

- Fix the first live credmon deployment: store credentials for
  `user@domain`, release the cycle lease when a cycle ends, handle failed
  cycles, and re-read the token. Add the required setting
  `CREDMON_USER_DOMAIN`, the HTCondor pool's `UID_DOMAIN` (!347)

## [0.4.3](https://github.com/maniaclab/af-mcp-platform/compare/v0.4.2...v0.4.3) - 2026-11-06

### Fixed

- Show a backend that renames its tools away from its configured prefix as
  misconfigured in the admin drift view and the service status, instead of
  "Available" with no tools (!343)

## [0.4.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.4.1...v0.4.2) - 2026-11-04

### Fixed

- Fix every OAuth 2.1 account link failing with "Not authenticated". The
  `/v1/oauth/callback/{alias}` redirect from a backend authorization server
  is no longer blocked by the maintenance gate (!340)

## [0.4.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.4.0...v0.4.1) - 2026-11-04

### Added

- Let an `oauth21-direct` identity provider use its own pre-registered
  `client_id` and, with `confidential: true`, authenticate with a client
  secret. The secret is read from `OAUTH21_CLIENT_SECRET_<ALIAS>`, and the
  broker refuses to start if it is missing (!339)

## [0.4.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.4.0rc0...v0.4.0) - 2026-10-07

No user-facing changes since 0.4.0rc0.

## [0.4.0rc0](https://github.com/maniaclab/af-mcp-platform/compare/v0.3.5...v0.4.0rc0) - 2026-10-07

### Added

- Add the broker-backed HTCondor credmon integration, enabled with
  `CREDMON_ENABLED`. The broker mints long-lived tokens for the credmon on an
  access point. The credmon exchanges them at the credential redeem endpoints
  for the user's credential, which HTCondor ships to the job as
  `$_CONDOR_CREDS/af_<kind>.use` (!334)

## [0.3.5](https://github.com/maniaclab/af-mcp-platform/compare/v0.3.4...v0.3.5) - 2026-10-01

### Changed

- **BREAKING**: Require a custom permission to declare its action type in
  `entitlements.custom_permissions` (`read` or `state_change`). The broker
  refuses to start when a service requires a permission that is neither
  built-in nor declared. Before, an unknown permission was treated as `read`
  (!331)

### Fixed

- Report tool-mapping drift and unknown permissions in the admin lint (!331)

## [0.3.4](https://github.com/maniaclab/af-mcp-platform/compare/v0.3.3...v0.3.4) - 2026-09-23

### Added

- Add `exclude_tools` to a service in `services.yaml`. The listed backend
  tools are absent from the catalog and refused on call (!327)
- Log `http.request.received` and `http.request.finished` at the `/v1` and
  `/mcp` entry points, so a stalled request leaves a trace (!326)

### Fixed

- Fix tool listings being dropped from the cache when a cached credential
  merely expires. Resource and prompt listings are now cached per user and
  service too (!325)
- Fix a broker pod crash loop on startup with too many Postgres connections,
  by bounding the pool sizes of the usage and maintenance stores (!318)

## [0.3.3](https://github.com/maniaclab/af-mcp-platform/compare/v0.3.2...v0.3.3) - 2026-09-22

### Changed

- Cache `tools/list` per user and service in the aggregator. Before, every
  tool call with arguments fanned out an uncached listing to every backend
  (!323)

## [0.3.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.3.1...v0.3.2) - 2026-09-22

### Fixed

- Fix a tool call to an un-namespaced service (`apply_namespace: false`)
  listing the tools of every other un-namespaced backend. Such calls now route
  by tool prefix (!321)

## [0.3.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.3.0...v0.3.1) - 2026-09-19

### Added

- Add light mode to the portal and begin using Basecoat for portal components
  (!319)

## [0.3.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.2.0...v0.3.0) - 2026-09-18

### Added

- Declare read-only annotations on the `af_*` built-in tools (!306)
- Carry tool annotations and output schema presence on `/v1`, so the portal
  can show read and write badges (!307)
- Warn, and show on the admin page, when a backend's `readOnlyHint` disagrees
  with the action type in `policy.yaml` (!308)

### Changed

- Upgrade to fastmcp v4 and the MCP SDK v2. Error classification and stream
  handling were adapted for them (!302, !304, !305)

### Fixed

- Fix a failure on the first tool call after the tool schema cache was cold or
  expired (!317)

## [0.2.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.28...v0.2.0) - 2026-09-15

### Fixed

- Fix RFC 9728 discovery failing for clients that connect through the MCP
  host. The `resource` in the protected-resource metadata and in the `/mcp`
  401 `WWW-Authenticate` header now follows the request host (!300)
- Fix Kerberos credentials showing as not linked on a replica that did not
  mint the ticket, when the KDC granted no renewable ticket (!299)

## [0.1.28](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.27...v0.1.28) - 2026-09-10

### Added

- Add a separate identity card in the portal for the `servicex-token` identity
  provider (!298)

## [0.1.27](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.26...v0.1.27) - 2026-09-10

### Fixed

- Fix the chart not rendering `service_url` and `audience` for a
  `servicex-token` entry in `identityProviders` (!297)

## [0.1.26](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.25...v0.1.26) - 2026-09-09

### Added

- Add the `servicex-token` identity provider type, which lets the broker
  provide ServiceX access tokens to users (!296)

## [0.1.25](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.24...v0.1.25) - 2026-09-09

### Changed

- Change 5xx credential errors to carry a correlation ID and a specific
  reason, in the `/v1` API and in the portal (!291)
- Distinguish a backend that timed out from a backend that is unreachable in
  credential errors, in the broker and in the portal (!293)

## [0.1.24](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.23...v0.1.24) - 2026-09-08

### Fixed

- Fix `portalHost` not routing the broker's `/.well-known/*` discovery
  documents to the broker, which broke OAuth autodiscovery for MCP clients
  that start from the portal origin (!290)
- Fix krb5 redeem and refresh never attempting hands-free renewal or a new
  mint of the ticket (!289)

## [0.1.23](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.22...v0.1.23) - 2026-09-05

### Fixed

- Fix the MCP OAuth routes being blocked during maintenance mode (!285)

## [0.1.22](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.21...v0.1.22) - 2026-09-04

### Added

- Add `portal.oidc.extraAuthorizeParams` chart value (default `{}`) to pass
  static parameters, such as `kc_idp_hint`, to the Keycloak authorize endpoint
  (!284)
- Add `subject` and `correlation_id` to every broker log line (!282)

### Removed

- **BREAKING**: Remove the oauth2-proxy gate in front of the authenticated
  portal pages. The portal already redirects unauthenticated visitors to
  Keycloak itself, so no replacement is needed. Remove any matching
  oauth2-proxy configuration from your deployment (!284)

### Fixed

- Fix krb5 ticket refresh in the portal: show a keytab badge and retry
  without user action (!283)

## [0.1.21](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.20...v0.1.21) - 2026-09-04

### Changed

- **BREAKING**: Replace the krb5 keytab auto-bootstrap with a keytab that the
  user uploads. The broker validates the keytab by minting a ticket before it
  stores the keytab, and the `remember` option no longer creates a keytab.
  Users must upload a keytab to enable hands-free ticket renewal (!278)

### Fixed

- Fix the header height and background clipping of the entitlements matrix in
  the portal (!279)

## [0.1.20](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.19...v0.1.20) - 2026-09-03

### Added

- Add the `krb5-token` identity provider type for krb5-token-service (!275)
- Add `POST /v1/credentials/krb5/redeem` and `auth_type: krb5` for services
  that need a Kerberos ticket. Each redemption is written to the audit log
  (!277)

### Fixed

- Fix the widths of the angled column headers in the portal entitlements
  matrix (!276)

## [0.1.19](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.18...v0.1.19) - 2026-09-03

### Fixed

- Fix usability problems in the portal entitlements matrix and the service
  catalog (!273)

## [0.1.18](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.17...v0.1.18) - 2026-09-03

### Added

- Add per-tool `required_permission` in `services.yaml`. The value can be a
  map from tool name to permission, with an optional `__default__` entry. A
  tool that has no entry and no default is disabled for everyone (!272)

### Changed

- Redesign the portal entitlements page as a matrix of groups and
  permissions. A "You" row shows the permissions that apply to the caller,
  including the narrower set of a scoped PAT (!272)

## [0.1.17](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.16...v0.1.17) - 2026-09-02

### Changed

- Change the `mcp-gateway` audience so that it no longer depends on the
  `read-token` role. Authorization for the gateway now comes only from the
  group-permission table (!271)

### Fixed

- Fix users who linked an account but lack `read-token` seeing "not linked".
  `/v1/identities` now returns `link_permission_denied`, and the portal shows
  an "access required" state (!271)

## [0.1.16](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.15...v0.1.16) - 2026-09-02

### Added

- Add the `portal.branding.shortName`, `portal.branding.fullName` and
  `portal.branding.facilityName` chart values to set the names that the
  portal shows (!270)
- Add `GET /v1/entitlements`, which returns the group-permission table, and a
  portal Entitlements page. `GET /v1/permissions` now also returns the
  caller's groups (!270)

### Changed

- Change the audience-mismatch log line to include `actual_audience` and
  `expected_audience` (!270)

## [0.1.15](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.14...v0.1.15) - 2026-09-01

### Fixed

- Fix tool results that set `isError` being audited as `success`. The audit
  record now shows `outcome=error` (!267)
- Fix the chart not setting `BROKER_STATE_KEY` when `existingStateKeySecret`
  is set and no `oauth21-direct` provider exists. The broker crashed at
  startup in that case (d85ead61ba8aa42e1ab9a7e643e204066c727126)

## [0.1.14](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.13...v0.1.14) - 2026-09-01

### Fixed

- Fix `/credentials/x509/redeem` being blocked during maintenance mode (!266)

## [0.1.13](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.12...v0.1.13) - 2026-09-01

### Changed

- Log a `broker_token_issuer.verify_failed` warning, with the reason, when the
  broker rejects a broker-issued token (863d85d8584a215e0de9de579be53e3c48cb8fa3)

## [0.1.12](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.11...v0.1.12) - 2026-08-31

### Fixed

- Fix the maintenance mode `enabled_by` field to show the unixname or email
  of the admin instead of a raw identifier (!264)

## [0.1.11](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.10...v0.1.11) - 2026-08-31

### Added

- Add admin features: an admin group set by `admin_group` (empty by
  default, so no admin surface is available until an operator sets it), usage
  reports for other users, and a maintenance mode that applies to `/v1` and
  `/mcp` for both JWT and PAT callers (!263)

### Changed

- Change how portal tooltips are drawn (!262)

## [0.1.10](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.9...v0.1.10) - 2026-08-26

### Added

- Add the `broker.builtinServiceName` chart value and the
  `BUILTIN_SERVICE_NAME` environment variable to set the name of the service
  that provides the `af_*` methods. The default is `gateway_service`, and new
  usage rows for the `af_*` methods use this name (!260)

### Changed

- **BREAKING**: Rename the built-in service for the `af_*` methods from
  `af-mcp` to `gateway_service`. Usage rows that were recorded as `af-mcp`
  are not renamed. Set `BUILTIN_SERVICE_NAME=af-mcp` to keep the old name
  (!260)

## [0.1.9](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.8...v0.1.9) - 2026-08-26

### Fixed

- Fix the x509 proxy redeem endpoint so that it maps the token `aud` claim to
  the x509 target (!259)

## [0.1.8](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.7...v0.1.8) - 2026-08-26

### Added

- Add `audience` and `requires_posix` to the service entry in `services.yaml`.
  `audience` is the exact `aud` claim of the identity token that the broker
  issues for the service, and it defaults to the service name. A rename of a
  service no longer changes this claim (!258)

### Changed

- **BREAKING**: Move `requires_posix` from the `targetOptions` of the
  broker-issued provider to the service entry in `services.yaml`. Set it
  there instead (!258)

## [0.1.7](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.6...v0.1.7) - 2026-08-26

### Added

- Add the optional `agent_policy` field to a service in `services.yaml`. It is
  guidance for the LLM client about which operations are safe reads and which
  change state. The broker sends it to MCP clients in the instructions of the
  `initialize` response. It does not grant or deny access (!255)

### Fixed

- Fix the service card badge tooltip in the portal being hidden behind the
  next card (!256)

## [0.1.6](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.5...v0.1.6) - 2026-08-26

### Added

- Add the `trust_tier` field to a service in `services.yaml`. The allowed
  values are `user-tier`, `service-tier` and `infrastructure-tier`. The
  `/v1/catalog` response includes the value (!253)
- Add tool-authoring conventions for MCP server developers: declare an
  `outputSchema`, and classify transient backend failures. The audit log
  has a new optional `error_class` field, with the values
  `transient_connection` and `backend_error` (!252)
- Add the resolved VOMS nickname to the audit record of an x509 proxy
  release (!251)

### Changed

- **BREAKING**: Change the MCP output of `af_list_identities` and
  `af_list_mcp_servers` from `{"result": [...]}` to `{"identities": [...]}`
  and `{"servers": [...]}`. Update clients that read the `result` key. The
  `/v1` API is unchanged (!252)

## [0.1.5](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.4...v0.1.5) - 2026-08-26

### Added

- Add the `token_id` field to every audit record. For a PAT call it holds the
  public lookup ID of the token, so activity from one token can be separated
  from the other activity of its owner. It is empty for JWT calls (!248)

### Changed

- Change the broker's `af_*` methods to a built-in service that appears in
  the catalog and goes through the normal authorization path. Calls to
  `af_*` methods are now audited and metered. Every authenticated user can
  still call them (!249)

### Fixed

- Fix the OAuth bootstrap so that it mints a PAT only when the token has the
  `mcp-gateway` audience (!250)

## [0.1.4](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.3...v0.1.4) - 2026-08-26

### Added

- Add the `af_usage` method and a portal `/usage` page for usage by method
  (!243)

### Changed

- **BREAKING**: Rename the `tool` column of the usage store to `method`. The
  database migrates itself at startup. During a rolling deploy, replicas that
  still run the old version can fail to record usage for a short time (!246)

### Fixed

- Fix usage being counted twice when text is repeated in structured content
  (!242)

## [0.1.3](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.2...v0.1.3) - 2026-08-26

### Added

- Add per-tool-call metering. It runs in the background and does not delay
  tool calls (!233)
- Add per-user usage accounting, `GET /v1/usage` with cost estimates, and a
  usage card in the portal (!234)
- Add OpenTelemetry trace output, enabled by environment variables, and a
  `trace_id` field in audit records that joins an audit record to its trace
  (!235)
- Add an operator and user guide for metering, usage and tracing in
  `docs/observability.md` (!239)

### Fixed

- Fix the chart so that the `af_mcp_http_*` HTTP metrics are emitted, and
  repair the dashboard panel queries (!232)

## [0.1.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.1...v0.1.2) - 2026-08-25

### Changed

- **BREAKING**: Rename "capability" to "permission". Use `GET /v1/permissions`
  instead of `GET /v1/capabilities`. Use `group_permissions` instead of
  `group_capabilities` in `policy.yaml`, and `required_permission` instead of
  `required_capability` in `services.yaml`. In PAT creation, use the request
  field `permissions`. The response and record field is now
  `permission_grant`. The status `capability_required` is now
  `permission_required`. In audit records, `capability` is now `permission`
  and `principal_capability_grant` is now `principal_permission_grant`. The
  log event `policy.group_capabilities_loaded` is now
  `policy.group_permissions_loaded`. The permission values do not change.
  The portal also uses the word "Services" in more places (!230)

## [0.1.1](https://github.com/maniaclab/af-mcp-platform/compare/v0.1.0...v0.1.1) - 2026-08-25

No user-facing changes.

## [0.1.0](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.40...v0.1.0) - 2026-08-25

### Changed

- **BREAKING**: Rename the backend registry concept to "service". Use the
  environment variable `SERVICES_FILE` instead of `BACKENDS_FILE`. Use the
  file `mcp/services.yaml` with the top-level key `services:` instead of
  `mcp/backends.yaml` with `backends:`. In `/v1/readyz`, `backends_loaded` and
  `backends_count` are now `services_loaded` and `services_count`. The
  Prometheus label `backend` is now `service` on
  `af_mcp_tool_invocations_total` and
  `af_mcp_tool_invocations_denied_total`. The audit field `mcp_backend` is
  now `mcp_service`. Several log events are renamed (for example
  `backends_file_not_found` is now `services_file_not_found`, and
  `no_backends_configured` is now `no_services_configured`). There are no
  compatibility aliases (!223)

## [0.0.40](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.39...v0.0.40) - 2026-08-24

### Fixed

- Fix a backend's `tools/list` failure reason staying visible after the
  backend recovers (!222)

## [0.0.39](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.38...v0.0.39) - 2026-08-24

### Fixed

- Fix the portal showing a stale-session message when the broker rejects a
  token for the wrong audience; the two cases now show different messages
  (!221)

## [0.0.38](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.37...v0.0.38) - 2026-08-22

### Fixed

- Fix the public landing page being blocked by `oauth2-proxy`; it is now
  reachable without logging in (!220)

## [0.0.37](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.36...v0.0.37) - 2026-08-22

### Added

- Add a public portal landing page with an animated gateway diagram. The
  signed-in dashboard moves to `/overview` (!217, !219)
- Add an ecosystem page to the docs that lists the components behind the
  reference deployment (!210)
- Add an MIT `LICENSE` file and a copyright footer to the portal (!209)

### Changed

- Rewrite the portal Overview page for readers who do not know the auth
  model, and show what each identity powers inside its own card (!215, !213)
- Use plain-language text, consistent PAT wording, and a tighter table on the
  portal Tokens page. The note on the automatically created PAT is now
  readable (!212, !211, !218)
- Show each backend name once on the MCP Servers page, restructure tool
  descriptions, and cap the tool list height (!214)
- Replace reference-deployment branding in the broker and portal with generic
  text, and reorganize `docs/auth.md` for readability (!205, !204, !203)

### Fixed

- Fix stale claims in the broker and portal text that named one facility as
  the default (!205)

## [0.0.36](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.35...v0.0.36) - 2026-08-20

### Changed

- **BREAKING**: Rename the `jupyterlab` backend tool prefix to `jlab`, for
  example `jupyterlab_create_jupyter_server` becomes
  `jlab_create_jupyter_server`. Update any saved tool names, allow lists, or
  policy entries that use the old prefix (!202)

## [0.0.35](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.34...v0.0.35) - 2026-08-20

### Added

- Add the `af-jupyterlab-mcp` and `af-filesystem-mcp` backends. The
  filesystem backend is gated by a new `read_files` capability, granted by
  default to the groups that already hold `read_data`. The JupyterLab backend
  replaces the `jupyter-control` placeholder (!200)

### Fixed

- Fix a stale hint in `scripts/verify-mcp-flow.py` that said x509 backends are
  unsupported (!198)

## [0.0.34](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.33...v0.0.34) - 2026-08-19

### Changed

- Show the resolved VOMS nickname on the portal and remove the unparsed
  `voms_attributes` row (!197)

## [0.0.33](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.32...v0.0.33) - 2026-08-19

### Added

- Add the `af_link_identity` tool. It returns the portal link, and the current
  linked status, for one identity provider alias. Not-linked errors now point
  to this tool, and each identity card on the portal has a stable anchor for
  deep links (!192)
- Ask the user to link an identity from inside the MCP client when a call
  needs an identity that is not linked. This works when the client supports
  form elicitation. Other clients get the plain not-linked error (!195)
- Pass the VOMS nickname through the x509 proxy redeem path (!193)

### Changed

- Check that an identity is linked before an x509 tool call, so an unlinked
  user gets a clear not-linked error instead of a generic backend error
  (!192)

## [0.0.32](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.31...v0.0.32) - 2026-08-19

### Added

- List each backend's tools on the portal MCP Servers page (!187)

## [0.0.31](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.30...v0.0.31) - 2026-08-19

### Fixed

- Fix the VOMS proxy details accordion on the portal changing the proxy status
  each time it was opened or closed (!185)

## [0.0.30](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.29...v0.0.30) - 2026-08-19

### Changed

- Improve the portal x509 credential flow with a preflight checklist, a
  consent step about custody of the passphrase, and clearer naming (!183)

### Fixed

- Fix the broker identity token issuer not reaching the aggregator, so
  `BROKER_TOKEN_ISSUER` is now honored for backend tokens (!184)

## [0.0.29](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.28...v0.0.29) - 2026-08-18

### Added

- Add `x509` as an ordinary `identity_providers` type. Each entry has its own
  `service_url`, VO, validity, and audience, so several x509 services can be
  configured at once. The `/v1` unlock, revoke, and redeem endpoints now pick
  the provider by the requested target (!182)

### Changed

- **BREAKING**: Boot now fails when `identity_providers` x509 entries and
  `auth_type: x509` backends do not match in either direction. Add or remove
  entries so that they agree (!182)

### Deprecated

- Deprecate the global `VOMS_TOKEN_SERVICE_URL` environment variable. A
  deployment that sets only this variable still works and logs a deprecation
  warning. Use an `x509` entry in `identity_providers` instead (!182)

## [0.0.28](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.27...v0.0.28) - 2026-08-18

### Added

- Add Vault-backed x509 linking. The broker stores the user's link and VOMS
  proxy in Vault and renews the proxy without user action, using
  `voms-token-service` (!178)
- Add `POST /v1/credentials/x509/redeem`. An x509 backend presents the broker
  identity token and receives the caller's cached VOMS proxy. The aggregator
  now injects broker identity tokens for `auth_type: x509` backends (!177)
- Show the x509 linked state on the portal Identities page (!181)

## [0.0.27](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.26...v0.0.27) - 2026-08-07

### Added

- Add the `OIDC_INTERNAL_URL` setting and the `broker.oidc.internalUrl` chart
  value. When set, all server-to-server Keycloak calls (JWKS, token endpoint,
  Admin REST API, brokered-token fetch, MCP OAuth code exchange) use this URL.
  `oidc.issuer` is used only for `iss` validation and browser redirects (!175)

### Removed

- **BREAKING**: Remove the `broker.oidc.jwksUri` override added in the
  previous release. Use `broker.oidc.internalUrl` instead (!175)

## [0.0.26](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.25...v0.0.26) - 2026-08-06

### Added

- Add a JWKS fetch URL override separate from `oidc.issuer`, so a broker in
  the same cluster as Keycloak can fetch keys without going through the public
  ingress (!174)

## [0.0.25](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.24...v0.0.25) - 2026-08-05

### Added

- Add an HTCondor IDTOKEN provider (`condor-token` identity provider type).
  The broker exchanges a broker identity token with `condor-token-service` and
  caches the result. Each entry needs `service_url`, and boot requires the
  signing key. The provider is always linked and needs POSIX identity (!171)

## [0.0.24](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.23...v0.0.24) - 2026-08-05

### Changed

- Redesign the portal shell with a sidebar, navigation groups, and badges
  (!167)

### Fixed

- Document that the `identityToken.issuer` fallback origin may not serve the
  JWKS (9c035be50aa12cf68f30750fffb745a612f88784)

## [0.0.23](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.22...v0.0.23) - 2026-08-05

### Added

- Add the AF Broker Identity Token: a broker-signed JWT for AF-native
  backends. A `broker-issued` identity provider type sets the audience and
  optional POSIX claims per target. New settings are `BROKER_SIGNING_KEY_FILE`,
  `BROKER_ADDITIONAL_PUBLIC_KEYS_DIR` (key rotation overlap),
  `BROKER_TOKEN_ISSUER`, and `BROKER_TOKEN_TTL_SECONDS` (default 600). Boot
  fails without the signing key (!170)
- Add accessibility lint for portal `.vue` templates, and fix onboarding,
  token revoke safety, and low-contrast text on the portal (!161,
  5339ce4929d98a8bdf54a7b209a0bd23fc877a2c)

## [0.0.22](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.21...v0.0.22) - 2026-08-05

### Added

- Add capability PATs. A PAT can carry a set of capabilities that limits what
  it may do. The limit is intersected with the owner's current capabilities
  on every request, so removing the owner from a group also removes the
  access. `POST /v1/tokens` accepts an optional `capabilities` field, and the
  portal mint dialog and token list show the scope (!157)
- Add OAuth discovery for MCP clients. A client with no credential can find
  `/v1/oauth/authorize` and `/v1/oauth/token` through the
  `/.well-known/oauth-protected-resource` and
  `/.well-known/oauth-authorization-server` metadata, log in through Keycloak,
  and receive a PAT. The `/mcp` 401 response now includes a
  `WWW-Authenticate` header with `resource_metadata`. The existing
  `TOKEN_MINT_CLIENT_ID` and `TOKEN_MINT_CLIENT_SECRET` settings now configure
  the broker's own Keycloak login (!158)
- Add the `af_whoami`, `af_list_identities`, and `af_list_mcp_servers` tools,
  so a model can explain why a backend's tools are missing or a call failed.
  The `af` backend prefix is now reserved (!156)

### Changed

- Show centered dialogs, a narrower note column, and a `claude mcp add`
  snippet on the portal Tokens page (!155)

### Fixed

- Fix the aggregator dropping locally registered tools when it rebuilt its
  backend list (!156)

## [0.0.21](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.20...v0.0.21) - 2026-08-05

### Changed

- **BREAKING**: Read POSIX identity (uid, gid, unixname) only from the
  principal directory, for JWT and PAT callers alike. The broker no longer
  reads a `posix` claim from tokens, so the Keycloak POSIX attribute mappers
  can be removed. A Keycloak outage can now block authentication for a user
  the broker has not resolved before (!154)

## [0.0.20](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.19...v0.0.20) - 2026-08-05

### Added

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

### Changed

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

### Fixed

- Return a real HTTP 401 for unauthenticated requests to `/mcp` (!145)
- Fix credentials cached per uid being shared between principals that have no
  POSIX identity. The credential cache is now keyed by subject (!149)

## [0.0.19](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.18...v0.0.19) - 2026-08-04

### Added

- Add chart values `broker.tokenMint.clientId` and
  `broker.tokenMint.existingClientSecretSecret` so the token mint endpoint
  (`POST /v1/tokens`) works in Helm deployments. Before this it always
  returned 503 (!142)

### Changed

- **BREAKING**: Replace `portal.oidc.issuer` and `broker.oidc.issuer` with one
  top-level chart value `oidc.issuer`, used by both the broker and the portal.
  The broker no longer has a built-in default issuer, so set `oidc.issuer`
  explicitly (!142)

### Fixed

- Fix Prometheus metrics that used per-user labels. Metrics no longer carry
  user identifiers (!133)

## [0.0.18](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.17...v0.0.18) - 2026-08-04

### Added

- Show per-backend availability in the portal, with the reason a backend is
  unavailable and what to do about it (!136)
- Pin inline scripts by hash in the portal Content-Security-Policy (!134)
- Add a guide for per-site identity provider brokering setup and correct the
  adding-a-backend guide (!132)

### Changed

- Run the `/mcp` aggregator in stateless HTTP mode by default, so broker
  replicas no longer need session affinity (!135)
- Label the ATLAS `group_capabilities` default as site-specific, and fail at
  startup when a configured capability is unreachable (!130)

## [0.0.17](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.16...v0.0.17) - 2026-08-04

### Added

- Add command-line snippets to the portal tokens page for minting and using
  broker tokens (!124)
- Document `apply_namespace` semantics and defaults for backends (!120)

### Changed

- **BREAKING**: Make the backend registry (`backends.yaml`) the only source of
  the capability a target requires. Remove `target_capabilities` from
  `policy.yaml` and the chart values. Declare `required_capability` on the
  backend instead. If it is omitted, the broker only checks that the caller
  has a linked credential for the target, and it refuses to start if no
  credential provider exists for that target (!127)

### Fixed

- Fix auth-gated backends missing from the `tools/list` response, by minting
  per-user credentials for `tools/list` (!126)

## [0.0.16](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.15...v0.0.16) - 2026-08-03

### Added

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
  has an Unlink button, and `DELETE /v1/identities/link/{provider}`
  returns 204. When the provider sets `revocation_endpoint`, the broker also revokes
  the token upstream (RFC 7009) (!105)
- Add a sign-out control to the portal (!100)

### Changed

- **BREAKING**: Restructure `GET /v1/catalog` around MCP servers. The `tools`
  list is now `servers`, and each entry has `display_name`, `description`,
  `capability`, `auth_type`, `action_type`, `credential_provider` and
  `tools`. The `action_type` now reports `state_change` when any per-tool
  override changes state (!106)
- Issue concurrent credential requests for the same user and target once,
  instead of once per request (!107)
- Show identity-link banners in the portal only for known providers (!102)

### Fixed

- Fix `refresh_token` grants for OAuth 2.1 providers by including
  `client_id` (!99)
- Fix x509 harvest failures counting as bad-passphrase attempts (!103)
- Fix plain credential cache misses counting against the unlock rate limit
  (!104)

## [0.0.15](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.14...v0.0.15) - 2026-07-29

### Fixed

- Fix the portal identity-link flow to use `max_age=600` instead of
  `prompt=login`, so users who signed in recently are not asked to log in
  again (!82)
- Fix the local development bypass principal to use the `atlas` group, so the
  catalog is not empty (!80)

## [0.0.14](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.13...v0.0.14) - 2026-07-29

### Fixed

- Fix the chart policy ConfigMap, which used keys and capability names the
  broker never read. Every deployed policy was empty, so `/v1/catalog` showed
  no tools to anyone. The chart now uses the broker's own policy vocabulary,
  and `entitlements.*` values use snake_case keys (!78)
- Log an error at startup when `group_capabilities` is empty but a backend
  requires a capability (!78)
- Document the Keycloak `groups` claim mapper and the Token Claim Name pitfall
  (!79)

### Removed

- **BREAKING**: Remove the unused `entitlement_groups` field from backend
  entries. The broker never enforced it, so delete it from `backends.yaml`
  (!78)

## [0.0.13](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.12...v0.0.13) - 2026-07-24

### Added

- Add chart value `networkPolicy.broker.backendPorts` (default 8000 and 8080)
  to set which in-cluster backend ports the broker may reach. Before this,
  backends on other ports, such as 9000, timed out (!77)

### Fixed

- Fix OAuth 2.1 callback errors. The broker now handles them and shows a
  clear error instead of failing (!76)

## [0.0.12](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.11...v0.0.12) - 2026-07-23

### Fixed

- Fix the OAuth 2.1 authorize endpoint to respond according to the client's
  `Accept` header, and use one canonical broker public origin when it builds
  URLs (!75)

## [0.0.11](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.10...v0.0.11) - 2026-07-23

### Added

- Add an OAuth 2.1 credential provider (`oauth21-direct`) with an in-memory
  token store (!67)
- Add a Vault-backed OAuth 2.1 token store that authenticates with Kubernetes
  auth (!71)
- Add provider linking for OAuth 2.1 identities in the portal (!69)

### Changed

- **BREAKING**: Replace the four identity provider settings
  (`oidc.idpAlias`, `oauth21.providers`, `cimd.idpAliases`,
  `identitiesLinkClientId`) with one list, chart value
  `broker.identityProviders` (env var `IDENTITY_PROVIDERS`). Each entry has a
  `type` of `keycloak-brokered` or `oauth21-direct`, and its `alias` is also
  the provider id on `GET /v1/identities`. Move your existing settings into
  this list (!72)

## [0.0.10](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.9...v0.0.10) - 2026-07-23

### Fixed

- Fix the CIMD `client_id` reporting `http` instead of `https` when the broker
  runs behind a TLS-terminating proxy; the broker now trusts
  `X-Forwarded-Proto` (!65)

## [0.0.9](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.8...v0.0.9) - 2026-07-23

### Fixed

- Fix `/.well-known/cimd` not being routed on the MCP host ingress (!64)

## [0.0.8](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.7...v0.0.8) - 2026-07-23

### Added

- Add the `/.well-known/cimd` endpoint, which serves the broker's client ID
  metadata document (!63)

## [0.0.7](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.6...v0.0.7) - 2026-07-23

### Added

- Add a Reconnect button to the portal identities page (!56)
- Cache the `/v1/identities` response in the portal session for 5 minutes
  (!55)

### Fixed

- Fix the portal link button building an authorize URL with the wrong client;
  the portal now builds the link URL itself with its own OIDC client (!56)
- Fix the portal sign-in splash overlay not covering the page (!56)

## [0.0.6](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.5...v0.0.6) - 2026-07-23

### Changed

- Detect whether a user has linked an account by asking each credential
  provider, not by reading claims from the token. `POST /v1/credential` now
  returns 404 when the target is not linked, and `GET /v1/identities` reports
  linked accounts correctly (!53)

### Fixed

- Fix the portal exposing the internal `:8081` port in the OAuth callback and
  showing a flash of content before the OIDC redirect (!48)
- Document the `posix` claim requirement, the IdP mapping, and the Keycloak
  `broker.read-token` role needed for stored IdP tokens (!49, !51, !52)

## [0.0.5](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.4...v0.0.5) - 2026-07-23

### Added

- Add a portal OIDC public client: the portal runs Authorization Code with
  PKCE against the identity provider and sends its own Bearer token to the
  broker. Its OIDC settings come from the new `portal.oidc.*` and
  `portal.brokerOrigin` chart values, so one image works with any realm (!44)

### Changed

- **BREAKING**: Rename the chart block `broker.keycloak` to `broker.oidc`
  (`issuer`, `audience`, `idpAlias`). The environment variables
  `KEYCLOAK_ISSUER`, `KEYCLOAK_AUDIENCE`, `ATLAS_IAM_BROKER_ALIAS` and
  `KEYCLOAK_JWKS_URI` become `OIDC_ISSUER`, `OIDC_AUDIENCE`, `OIDC_IDP_ALIAS`
  and `OIDC_JWKS_URI`. Move any `broker.keycloak.*` values to `broker.oidc.*`
  (!47)
- Split the portal ingress so `/v1` and `/mcp` on the portal host, and the
  whole MCP host, bypass oauth2-proxy (!43, !44)

### Fixed

- Fix the oauth2-proxy sign-in redirect missing the request origin (!41)

## [0.0.4](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.3...v0.0.4) - 2026-07-23

### Fixed

- Fix `/v1` and `/mcp` not being routed on the portal host (!38)

## [0.0.3](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.2...v0.0.3) - 2026-07-23

### Changed

- Report the real release tag as the version in container images (!36)

### Fixed

- Fix portal navigation leaking the internal `:8081` port by using
  trailing-slash links (!31)
- Fix `/readyz` failing when the backend list is empty (!32)
- Fix the portal content security policy blocking the inline scripts that
  Astro hydration needs (!34)

## [0.0.2](https://github.com/maniaclab/af-mcp-platform/compare/v0.0.1...v0.0.2) - 2026-07-22

### Fixed

- Fix the broker container failing to start because of a wrong exec path, and
  the portal container failing on a read-only root filesystem (7dcb8218eda3361893d32aede9a7e8eb67ba3a43,
  29a2e0875550480c39fd1879165ead84287b1c50)

## [0.0.1](https://github.com/maniaclab/af-mcp-platform/releases/tag/v0.0.1) - 2026-07-22

Initial release.

### Added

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

### Fixed

- Fix several bugs found before release in JWT and settings handling, the
  x509 proxy minting path on Kubernetes, the portal client and cookie
  authentication, and the Helm chart (!5, !7, !8, !10)
