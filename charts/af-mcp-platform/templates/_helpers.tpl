{{/*
Expand the name of the chart.
*/}}
{{- define "af-mcp-platform.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "af-mcp-platform.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "af-mcp-platform.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels applied to every resource in this chart.
*/}}
{{- define "af-mcp-platform.labels" -}}
helm.sh/chart: {{ include "af-mcp-platform.chart" . }}
{{ include "af-mcp-platform.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/part-of: af-mcp-platform
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels (stable — used in matchLabels; do not add mutable fields here).
*/}}
{{- define "af-mcp-platform.selectorLabels" -}}
app.kubernetes.io/name: {{ include "af-mcp-platform.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
ServiceAccount name.
*/}}
{{- define "af-mcp-platform.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "af-mcp-platform.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Broker-specific fully qualified name.
*/}}
{{- define "af-mcp-platform.broker.fullname" -}}
{{- printf "%s-broker" (include "af-mcp-platform.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Broker common labels (includes component label).
*/}}
{{- define "af-mcp-platform.broker.labels" -}}
{{ include "af-mcp-platform.labels" . }}
app.kubernetes.io/component: broker
{{- end }}

{{/*
Broker selector labels (includes component label).
*/}}
{{- define "af-mcp-platform.broker.selectorLabels" -}}
{{ include "af-mcp-platform.selectorLabels" . }}
app.kubernetes.io/component: broker
{{- end }}

{{/*
Portal-specific fully qualified name.
*/}}
{{- define "af-mcp-platform.portal.fullname" -}}
{{- printf "%s-portal" (include "af-mcp-platform.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Portal common labels (includes component label).
*/}}
{{- define "af-mcp-platform.portal.labels" -}}
{{ include "af-mcp-platform.labels" . }}
app.kubernetes.io/component: portal
{{- end }}

{{/*
Portal selector labels (includes component label).
*/}}
{{- define "af-mcp-platform.portal.selectorLabels" -}}
{{ include "af-mcp-platform.selectorLabels" . }}
app.kubernetes.io/component: portal
{{- end }}

{{/*
Image reference of one of the chart's images, from a dict: root (the chart's
root context) and image (its image.broker or image.portal values). A digest
pins the image and replaces the tag.
*/}}
{{- define "af-mcp-platform.image" -}}
{{- $image := .image -}}
{{- if $image.digest }}
{{- printf "%s/%s@%s" .root.Values.image.registry $image.repository $image.digest }}
{{- else }}
{{- printf "%s/%s:%s" .root.Values.image.registry $image.repository ($image.tag | default .root.Chart.AppVersion) }}
{{- end }}
{{- end }}

{{/*
Broker image reference.
*/}}
{{- define "af-mcp-platform.broker.image" -}}
{{- include "af-mcp-platform.image" (dict "root" . "image" .Values.image.broker) }}
{{- end }}

{{/*
Portal image reference.
*/}}
{{- define "af-mcp-platform.portal.image" -}}
{{- include "af-mcp-platform.image" (dict "root" . "image" .Values.image.portal) }}
{{- end }}

{{/*
Origin (scheme + host, no path) of the shared OIDC issuer — derived rather
than duplicated in values, so the portal's nginx CSP connect-src always
matches whatever `oidc.issuer` points at. Used to render the OIDC_ORIGIN env
var consumed by nginx.conf.template's envsubst.
*/}}
{{- define "af-mcp-platform.portal.oidcOrigin" -}}
{{- $issuer := required "oidc.issuer must be set (e.g. via your deploying HelmRelease values)" .Values.oidc.issuer -}}
{{- $u := urlParse $issuer -}}
{{- printf "%s://%s" $u.scheme $u.host -}}
{{- end }}

{{/*
Strict-Transport-Security header value the portal's nginx sends
(portal.hsts), or nothing when it is disabled.
*/}}
{{- define "af-mcp-platform.portal.hsts" -}}
{{- with .Values.portal.hsts -}}
{{- if .enabled -}}
{{- printf "max-age=%d" (int .maxAge) -}}
{{- if .includeSubDomains }}; includeSubDomains{{ end -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
JSON-serialized IDENTITY_PROVIDERS env var value, converting
`broker.identityProviders`' camelCase chart-value keys into the snake_case
field names `IdentityProviderConfig` (broker/src/af_mcp_broker/config.py)
parses from JSON. Every entry carries alias/type/targets/displayName/enables;
oauth21-direct entries additionally carry the endpoint/issuer/scope fields
plus clientId and `confidential` (true iff existingClientSecretSecret is set
-- the secret itself is rendered separately as an env var by
af-mcp-platform.oauth21ClientSecretEnv, never into this JSON),
broker-issued entries carry nothing more -- each target's aud/POSIX options
live on the service entry (aggregator.services' audience/requires_posix,
issue #257), condor-token entries their serviceUrl/audience (issue #169),
krb5-token entries their serviceUrl/audience (issue #274), x509 entries
their serviceUrl (required)/voms/valid/audience (every
auth_type: x509 backend needs an explicit entry, there is no synthesized
fallback), and
servicex-token entries their serviceUrl/audience/externalLoginUrl (issue
#295; externalLoginUrl is the portal's ServiceXIdentityCard "Get your
ServiceX token" link, optional).
*/}}
{{- define "af-mcp-platform.identityProviders" -}}
{{- $providers := list -}}
{{- range .Values.broker.identityProviders -}}
{{- if eq .type "oauth21-direct" -}}
{{- $providers = append $providers (dict
      "type" .type
      "alias" .alias
      "targets" (.targets | default (list))
      "display_name" (.displayName | default "")
      "enables" (.enables | default "")
      "authorization_endpoint" .authorizationEndpoint
      "token_endpoint" .tokenEndpoint
      "revocation_endpoint" (.revocationEndpoint | default nil)
      "issuer" .issuer
      "scope" (.scope | default "openid profile email")
      "client_id" (.clientId | default nil)
      "confidential" (not (empty .existingClientSecretSecret))
    ) -}}
{{- else if eq .type "broker-issued" -}}
{{- $providers = append $providers (dict
      "type" .type
      "alias" .alias
      "targets" (.targets | default (list))
      "display_name" (.displayName | default "")
      "enables" (.enables | default "")
    ) -}}
{{- else if eq .type "condor-token" -}}
{{- $providers = append $providers (dict
      "type" .type
      "alias" .alias
      "targets" (.targets | default (list))
      "display_name" (.displayName | default "")
      "enables" (.enables | default "")
      "service_url" .serviceUrl
      "audience" (.audience | default "condor-token-service")
    ) -}}
{{- else if eq .type "krb5-token" -}}
{{- $providers = append $providers (dict
      "type" .type
      "alias" .alias
      "targets" (.targets | default (list))
      "display_name" (.displayName | default "")
      "enables" (.enables | default "")
      "service_url" .serviceUrl
      "audience" (.audience | default "krb5-token-service")
    ) -}}
{{- else if eq .type "x509" -}}
{{- $providers = append $providers (dict
      "type" .type
      "alias" .alias
      "targets" (.targets | default (list))
      "display_name" (.displayName | default "")
      "enables" (.enables | default "")
      "service_url" (required "an x509 identityProviders entry needs serviceUrl (the voms-token-service base URL)" .serviceUrl)
      "voms" (required "an x509 identityProviders entry needs voms (the VOMS attribute set, e.g. the experiment name)" .voms)
      "valid" (.valid | default "192:00")
      "audience" (.audience | default "voms-token-service")
    ) -}}
{{- else if eq .type "servicex-token" -}}
{{- $providers = append $providers (dict
      "type" .type
      "alias" .alias
      "targets" (.targets | default (list))
      "display_name" (.displayName | default "")
      "enables" (.enables | default "")
      "service_url" .serviceUrl
      "audience" (.audience | default "servicex-token-service")
      "external_login_url" (.externalLoginUrl | default nil)
    ) -}}
{{- else -}}
{{- $providers = append $providers (dict
      "type" .type
      "alias" .alias
      "targets" (.targets | default (list))
      "display_name" (.displayName | default "")
      "enables" (.enables | default "")
    ) -}}
{{- end -}}
{{- end -}}
{{- $providers | toJson -}}
{{- end }}

{{/*
One OAUTH21_CLIENT_SECRET_<ALIAS> env var per oauth21-direct
broker.identityProviders entry with existingClientSecretSecret set, read from
that Secret's `client-secret` key. <ALIAS> is the alias uppercased with every
non-alphanumeric character replaced by "_" -- it must stay in lockstep with
OAuth21DirectProviderConfig.client_secret_env_var (broker config.py), which
reads it back. Part of the shared broker env (not deployment-only like
MCP_OAUTH_ALLOWED_CLIENT_IDS) because every pod that parses IDENTITY_PROVIDERS
runs the same startup validation, which refuses a confidential provider
whose secret is missing.
*/}}
{{- define "af-mcp-platform.oauth21ClientSecretEnv" -}}
{{- range .Values.broker.identityProviders -}}
{{- if and (eq .type "oauth21-direct") .existingClientSecretSecret }}
- name: {{ printf "OAUTH21_CLIENT_SECRET_%s" (regexReplaceAll "[^A-Za-z0-9]" .alias "_" | upper) }}
  valueFrom:
    secretKeyRef:
      name: {{ .existingClientSecretSecret | quote }}
      key: client-secret
{{- end -}}
{{- end -}}
{{- end }}

{{/*
OAUTH21_CLIENT_ID, the broker's CIMD URL, when an identityProviders entry is
oauth21-direct: an entry without its own client_id identifies the broker by
it on every token and revocation request. Part of af-mcp-platform.broker.env,
and the offboarding job's env (it revokes oauth21-direct links).
*/}}
{{- define "af-mcp-platform.oauth21ClientIdEnv" -}}
{{- if eq (include "af-mcp-platform.hasOAuth21Provider" .) "true" }}
- name: OAUTH21_CLIENT_ID
  value: {{ printf "https://%s/.well-known/cimd" .Values.hosts.mcp | quote }}
{{- end }}
{{- end }}

{{/*
True when at least one broker.identityProviders entry is type
"oauth21-direct" — gates OAUTH21_CLIENT_ID/OAUTH21_STATE_ISSUER env wiring,
which only matters for that provider type. BROKER_STATE_KEY is NOT gated on
this (see its own site below) — it also encrypts the MCP OAuth bootstrap
flow's consent tickets and codes, and setting it turns that flow on,
independent of identityProviders.
*/}}
{{- define "af-mcp-platform.hasOAuth21Provider" -}}
{{- $has := false -}}
{{- range .Values.broker.identityProviders -}}
{{- if eq .type "oauth21-direct" -}}
{{- $has = true -}}
{{- end -}}
{{- end -}}
{{- $has -}}
{{- end }}

{{/*
True when at least one broker.identityProviders entry requires the Vault
connection settings independent of oauth21.tokenStore/tokenRegistry/
principalCache.backend being "vault" — mirrors config.py's
_validate_vault_config: x509, krb5-token, and servicex-token entries
always imply their own Vault store (no in-memory fallback for any of them).
Used to gate VAULT_ADDR/etc. rendering below alongside the backend checks
(af-mcp-platform.needsVault).
*/}}
{{- define "af-mcp-platform.identityProvidersNeedVault" -}}
{{- $needs := false -}}
{{- range .Values.broker.identityProviders -}}
{{- if eq .type "x509" -}}
{{- $needs = true -}}
{{- end -}}
{{- if eq .type "krb5-token" -}}
{{- $needs = true -}}
{{- end -}}
{{- if eq .type "servicex-token" -}}
{{- $needs = true -}}
{{- end -}}
{{- end -}}
{{- $needs -}}
{{- end }}

{{/*
"true" when any Vault-capable store is selected, so the shared Vault
connection env (VAULT_*) must be rendered. Mirrors config.py's
_validate_vault_config: every `backend: vault` selector in the list below,
plus the identityProviders entries that imply a Vault store (see
af-mcp-platform.identityProvidersNeedVault). A new Vault-capable backend
belongs in that list.
*/}}
{{- define "af-mcp-platform.needsVault" -}}
{{- $needs := eq (include "af-mcp-platform.identityProvidersNeedVault" .) "true" -}}
{{- range list .Values.broker.oauth21.tokenStore.backend .Values.broker.tokenRegistry.backend .Values.broker.principalCache.backend .Values.broker.maintenanceMode.backend -}}
{{- if eq . "vault" -}}
{{- $needs = true -}}
{{- end -}}
{{- end -}}
{{- $needs -}}
{{- end }}

{{/*
Broker container environment variables, for the broker Deployment
(broker-deployment.yaml). The CronJobs (af-mcp-platform.broker.cronJob) get
only the settings their command reads, built from the same pieces (the
*Env helpers this env includes) so a job sees the values the replicas see:
af-mcp-platform.broker.credmonSyncEnv, dailyReportEnv, tokenSweepEnv and
usageRollupEnv. What only the server reads -- the oauth21-direct client
secrets, BROKER_STATE_KEY, each notification channel's credential -- reaches
the Deployment alone; the broker refuses to start without it
(Settings.validate_server_settings, called by app.py's lifespan), while the
jobs' Settings never require it (issue #753). Callers pipe this through
`nindent` at whatever depth their container's `env:` list sits at.
*/}}
{{/*
Whether a shared cross-replica state store is configured (url or secret).
Renders "true" or nothing, for use in `if`.
*/}}
{{- define "af-mcp-platform.sharedState.configured" -}}
{{- if or .Values.broker.sharedState.url .Values.broker.sharedState.existingSecret.name -}}true{{- end -}}
{{- end }}

{{/*
Refuse to render more than one broker replica without a shared state store,
unless the operator opted into per-replica state. Mirrors the broker's own
startup refusal (Settings._validate_replica_state_config) for the chart path.
*/}}
{{- define "af-mcp-platform.sharedState.validate" -}}
{{- if and .Values.broker.sharedState.url .Values.broker.sharedState.existingSecret.name -}}
{{- fail "broker.sharedState.url and broker.sharedState.existingSecret.name are mutually exclusive; set only one." -}}
{{- end -}}
{{- if and (gt (.Values.broker.replicaCount | int) 1) (not (include "af-mcp-platform.sharedState.configured" .)) (not .Values.broker.sharedState.allowPerReplicaState) -}}
{{- fail "broker.replicaCount > 1 requires broker.sharedState.url (or broker.sharedState.existingSecret.name): the unlock brute-force limiter and other replica state must agree across replicas. Point it at a Redis instance (Valkey also works), or set broker.sharedState.allowPerReplicaState=true to accept per-replica state (see docs/architecture.md, Replica consistency)." -}}
{{- end -}}
{{- end }}

{{- define "af-mcp-platform.broker.env" -}}
# OIDC settings — names must match broker Settings fields. The issuer and
# back-channel URL are part of the directory settings below; audience is
# broker-specific.
- name: OIDC_AUDIENCE
  value: {{ .Values.broker.oidc.audience | quote }}
{{- include "af-mcp-platform.broker.directoryEnv" . }}
# Portal base URL for unlock hints and identity-linking redirects
- name: PORTAL_URL
  value: {{ printf "https://%s" .Values.hosts.portal | quote }}
# /mcp aggregator transport mode (issue #128) -- always set, same
# visibility rationale as TOKEN_STORE_BACKEND below. MCP_REPLICA_COUNT is
# not a knob of its own; it's this same replicaCount value, passed through
# purely so the broker's own startup check can warn when mcpStatelessHttp
# is disabled at more than one replica (see docs/architecture.md).
- name: MCP_STATELESS_HTTP
  value: {{ .Values.broker.mcpStatelessHttp | quote }}
- name: MCP_REPLICA_COUNT
  value: {{ .Values.broker.replicaCount | quote }}
{{- include "af-mcp-platform.broker.sharedStateEnv" . }}
{{- if .Values.broker.sharedState.allowPerReplicaState }}
- name: ALLOW_PER_REPLICA_STATE
  value: "true"
{{- end }}
# CIMD (/.well-known/cimd) settings — omitted when empty so the
# broker's pydantic defaults apply.
{{- if .Values.broker.cimd.clientName }}
- name: CIMD_CLIENT_NAME
  value: {{ .Values.broker.cimd.clientName | quote }}
{{- end }}
# Canonical origin for every OAuth 2.1 URL the broker constructs
# itself (redirect_uri, CIMD redirect_uris) — omitted when empty
# so the broker's pydantic default applies; the broker's own
# startup validation rejects an empty value when identityProviders
# has an oauth21-direct entry.
{{- if .Values.broker.publicOrigin }}
- name: BROKER_PUBLIC_ORIGIN
  value: {{ .Values.broker.publicOrigin | quote }}
{{- end }}
# Peers whose X-Forwarded-* headers the broker believes (uvicorn's
# ProxyHeadersMiddleware); the broker refuses to start on a malformed entry.
- name: TRUSTED_PROXY_IPS
  value: {{ join "," .Values.broker.trustedProxyIps | quote }}
# FastAPI's /docs, /redoc and /openapi.json; off unless enabled.
- name: EXPOSE_API_DOCS
  value: {{ .Values.broker.exposeApiDocs | quote }}
{{- include "af-mcp-platform.broker.catalogEnv" . }}
# Confidential oauth21-direct client secrets, one env var per provider with
# existingClientSecretSecret set (see af-mcp-platform.oauth21ClientSecretEnv).
{{- include "af-mcp-platform.oauth21ClientSecretEnv" . }}
# OAuth 2.1 direct-linking-flow infrastructure — only needed when at
# least one identityProviders entry is oauth21-direct.
{{- include "af-mcp-platform.oauth21ClientIdEnv" . }}
{{- if and (eq (include "af-mcp-platform.hasOAuth21Provider" .) "true") .Values.broker.oauth21.stateIssuer }}
- name: OAUTH21_STATE_ISSUER
  value: {{ .Values.broker.oauth21.stateIssuer | quote }}
{{- end }}
# BROKER_STATE_KEY protects both the oauth21-direct linking flow's state
# AND the MCP OAuth bootstrap flow's consent tickets and codes (the broker
# serves that flow whenever the key is set, not only when an oauth21-direct
# provider is present) — rendered independently of hasOAuth21Provider above.
{{- if .Values.broker.oauth21.existingStateKeySecret }}
- name: BROKER_STATE_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.broker.oauth21.existingStateKeySecret | quote }}
      key: broker-state-key
{{- end }}
# OAuth 2.1 TokenStore backend — always set (pydantic default is
# "in_memory" so an unset value here is equivalent, but the env
# var is rendered unconditionally to make the active backend
# visible in `kubectl describe pod`/manifests).
- name: TOKEN_STORE_BACKEND
  value: {{ .Values.broker.oauth21.tokenStore.backend | replace "-" "_" | quote }}
# Token registry backend (issue #115) — durable storage for manually-minted
# bearer tokens (POST/GET/DELETE /v1/tokens). Always set, same visibility
# rationale as TOKEN_STORE_BACKEND above.
- name: TOKEN_REGISTRY_BACKEND
  value: {{ .Values.broker.tokenRegistry.backend | replace "-" "_" | quote }}
# Principal cache persistence backend (issue #144 step 2b) -- durable
# storage for identity-PAT-authenticated principals' last-known
# groups/uid/gid/unixname/email, so a broker restart during a Keycloak
# outage doesn't fail closed for them. Always set, same visibility
# rationale as TOKEN_STORE_BACKEND above.
- name: PRINCIPAL_CACHE_BACKEND
  value: {{ .Values.broker.principalCache.backend | replace "-" "_" | quote }}
# Metering pipeline backend (metering.py) -- transport for
# success/error audit records between the tool-call hot path and the
# worker that measures and writes them. "in-process" and "inline" exist;
# the broker fails closed at startup on any unknown value. Always set,
# same visibility rationale as TOKEN_STORE_BACKEND above.
- name: METERING_BACKEND
  value: {{ .Values.broker.metering.backend | replace "-" "_" | quote }}
# Usage store backend (broker usage/) -- per-user usage accounting behind
# GET /v1/usage. Always set, same visibility rationale as
# TOKEN_STORE_BACKEND above.
- name: USAGE_STORE_BACKEND
  value: {{ .Values.broker.usage.backend | replace "-" "_" | quote }}
# Usage write batching (see broker.usage.batchMax in values.yaml). Always
# set so the effective values are visible on the pod.
- name: USAGE_BATCH_MAX
  value: {{ .Values.broker.usage.batchMax | quote }}
- name: USAGE_BATCH_INTERVAL_MS
  value: {{ .Values.broker.usage.batchIntervalMs | quote }}
# Usage retention (see broker.usage.retentionDays in values.yaml), read by
# the usage-rollup CronJob and the usage summaries. Always set so the
# effective value is visible on the pod.
- name: USAGE_RETENTION_DAYS
  value: {{ .Values.broker.usage.retentionDays | quote }}
{{- include "af-mcp-platform.broker.postgresEnv" . }}
# Maintenance-mode backend -- always set, same visibility rationale as
# TOKEN_STORE_BACKEND above.
- name: MAINTENANCE_MODE_BACKEND
  value: {{ .Values.broker.maintenanceMode.backend | replace "-" "_" | quote }}
- name: MAINTENANCE_MODE_CACHE_TTL_SECONDS
  value: {{ .Values.broker.maintenanceMode.cacheTtlSeconds | quote }}
- name: FEEDBACK_ENABLED
  value: {{ .Values.broker.feedback.enabled | quote }}
{{- if .Values.broker.feedback.enabled }}
- name: FEEDBACK_SUBMIT_INTERVAL_SECONDS
  value: {{ .Values.broker.feedback.submitIntervalSeconds | quote }}
- name: FEEDBACK_NOTIFY_CHANNELS
  value: {{ join "," .Values.broker.feedback.notify.channels | quote }}
- name: FEEDBACK_NOTIFY_EVENTS
  value: {{ join "," .Values.broker.feedback.notify.events | quote }}
- name: FEEDBACK_NOTIFY_INCLUDE_REPORTER
  value: {{ .Values.broker.feedback.notify.includeReporter | quote }}
{{- end }}
{{- include "af-mcp-platform.broker.notificationChannelsEnv" . }}
{{- with .Values.broker.notifications.channels }}
{{- range . }}
{{- $suffix := .name | replace "-" "_" | upper }}
{{- if eq .type "mailgun" }}
- name: {{ printf "NOTIFICATION_MAILGUN_API_KEY_%s" $suffix }}
  valueFrom:
    secretKeyRef:
      name: {{ .apiKeySecret.name | quote }}
      key: {{ .apiKeySecret.key | quote }}
{{- else }}
- name: {{ printf "NOTIFICATION_WEBHOOK_URL_%s" $suffix }}
  valueFrom:
    secretKeyRef:
      name: {{ .webhookSecret.name | quote }}
      key: {{ .webhookSecret.key | quote }}
{{- end }}
{{- end }}
{{- end }}
{{- include "af-mcp-platform.broker.reportDailyEnv" . }}
{{- include "af-mcp-platform.broker.accessGroupsEnv" . }}
# The support contact user-facing "Contact ..." messages name (support.*) --
# always set, so the rendered env shows when it is unset.
- name: SUPPORT_NAME
  value: {{ .Values.support.name | default "" | quote }}
- name: SUPPORT_URL
  value: {{ .Values.support.url | default "" | quote }}
{{- include "af-mcp-platform.validateOtlp" . }}
{{- if or .Values.broker.tracing.enabled .Values.broker.metrics.otlp.enabled .Values.broker.usageEvents.otlp.enabled }}
# OTLP transport (broker.otlp), rendered once for every enabled OpenTelemetry
# signal: the standard OTel env vars, read natively by the SDK's OTLP/HTTP
# exporters, which append each signal's /v1/<signal> path. The endpoint is
# transport only; each signal has its own on/off setting below.
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ .Values.broker.otlp.endpoint | quote }}
{{- if .Values.broker.otlp.headers.existingSecret.name }}
# Collector request headers from a Secret so credentials never sit in values.
- name: OTEL_EXPORTER_OTLP_HEADERS
  valueFrom:
    secretKeyRef:
      name: {{ .Values.broker.otlp.headers.existingSecret.name | quote }}
      key: {{ .Values.broker.otlp.headers.existingSecret.key | quote }}
{{- else if .Values.broker.otlp.headers.value }}
- name: OTEL_EXPORTER_OTLP_HEADERS
  value: {{ .Values.broker.otlp.headers.value | quote }}
{{- end }}
{{- end }}
{{- if .Values.broker.tracing.enabled }}
# OpenTelemetry trace emission (broker tracing.py). Rendered only when
# tracing is enabled so a disabled deployment carries no tracing
# configuration at all.
- name: TRACING_ENABLED
  value: "true"
{{- if .Values.broker.tracing.sampleRatio }}
# Head sampling: honor an inbound sampled flag, otherwise keep this ratio of
# new traces. Unset (SDK default parentbased_always_on) keeps every trace.
- name: OTEL_TRACES_SAMPLER
  value: "parentbased_traceidratio"
- name: OTEL_TRACES_SAMPLER_ARG
  value: {{ .Values.broker.tracing.sampleRatio | quote }}
{{- end }}
{{- end }}
{{- if .Values.broker.metrics.otlp.enabled }}
# OpenTelemetry aggregate metrics (broker otel_metrics.py).
- name: OTEL_METRICS_ENABLED
  value: "true"
{{- end }}
{{- if .Values.broker.usageEvents.otlp.enabled }}
# Per-call usage as OTel log records (broker usage/otel_events.py). The
# collector is the shared broker.otlp transport rendered above.
- name: USAGE_EVENTS_OTLP_ENABLED
  value: "true"
{{- end }}
{{- include "af-mcp-platform.broker.vaultEnv" . }}
{{- include "af-mcp-platform.broker.extraEnv" . }}
{{- end }}

{{/*
The Keycloak directory the broker resolves a user's groups, POSIX identity
and display name from: the realm (OIDC_ISSUER, OIDC_INTERNAL_URL), the admin
service account and the user-profile attributes it reads. Part of
af-mcp-platform.broker.env, the credmon-sync job's env (the storer resolves
each user's unixname from it), the offboarding job's env (it sees who has
left) and, when it names users (broker.reports.daily.includeUsers), the
daily-report job's env.
*/}}
{{- define "af-mcp-platform.broker.directoryEnv" }}
# Issuer is the shared top-level `oidc.issuer` (also consumed by the portal).
- name: OIDC_ISSUER
  value: {{ .Values.oidc.issuer | quote }}
# Omitted when empty so the broker's back-channel calls use OIDC_ISSUER
# instead (see broker.oidc.internalUrl comment in values.yaml).
{{- if .Values.broker.oidc.internalUrl }}
- name: OIDC_INTERNAL_URL
  value: {{ .Values.broker.oidc.internalUrl | quote }}
{{- end }}
# Keycloak admin service account (issue #144) -- resolves every
# authenticated request's current groups/uid/gid/unixname via the Admin REST
# API. Required: values.schema.json enforces both keys, and the broker
# refuses to start without them outside local development -- see
# docs/auth.md's "Operator setup: the Keycloak admin service account".
{{- if .Values.broker.keycloakAdmin.clientId }}
- name: KEYCLOAK_ADMIN_CLIENT_ID
  value: {{ .Values.broker.keycloakAdmin.clientId | quote }}
{{- end }}
{{- if .Values.broker.keycloakAdmin.existingClientSecretSecret }}
- name: KEYCLOAK_ADMIN_CLIENT_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ .Values.broker.keycloakAdmin.existingClientSecretSecret | quote }}
      key: keycloak-admin-client-secret
{{- end }}
# Keycloak user-profile attribute keys for the PAT path's POSIX identity
# resolution (issue #148) -- always set, same visibility rationale as
# TOKEN_STORE_BACKEND, since a misconfigured value here is exactly the
# kind of thing an operator needs visible in `kubectl describe pod`.
- name: POSIX_UID_ATTRIBUTE
  value: {{ .Values.broker.posixAttributes.uid | quote }}
- name: POSIX_GID_ATTRIBUTE
  value: {{ .Values.broker.posixAttributes.gid | quote }}
- name: POSIX_UNIXNAME_ATTRIBUTE
  value: {{ .Values.broker.posixAttributes.unixname | quote }}
# Whether the PAT path matches a Keycloak group by full path instead of bare
# name (issue #148) -- always set, same rationale as above.
- name: PRINCIPAL_DIRECTORY_GROUP_FULL_PATH
  value: {{ .Values.broker.groupFullPath | quote }}
# Keycloak user fields the platform joins into a person's display name --
# always set, same visibility rationale as POSIX_UID_ATTRIBUTE above.
- name: DISPLAY_NAME_ATTRIBUTES
  value: {{ join "," .Values.broker.displayNameAttributes | quote }}
{{- end }}

{{/*
The shared cross-replica state store (SHARED_STATE_URL,
SHARED_STATE_KEY_PREFIX), when one is configured. Part of
af-mcp-platform.broker.env, and the daily-report job's env: the report reads
each service's status from it.
*/}}
{{- define "af-mcp-platform.broker.sharedStateEnv" }}
# Shared cross-replica state store (see broker.sharedState in values.yaml).
{{- if .Values.broker.sharedState.existingSecret.name }}
- name: SHARED_STATE_URL
  valueFrom:
    secretKeyRef:
      name: {{ .Values.broker.sharedState.existingSecret.name | quote }}
      key: {{ .Values.broker.sharedState.existingSecret.key | quote }}
{{- else if .Values.broker.sharedState.url }}
- name: SHARED_STATE_URL
  value: {{ .Values.broker.sharedState.url | quote }}
{{- end }}
{{- if include "af-mcp-platform.sharedState.configured" . }}
# Namespace of every key and pub/sub channel on the store; defaults to the
# release name so releases sharing one store never see each other's state.
- name: SHARED_STATE_KEY_PREFIX
  value: {{ .Values.broker.sharedState.keyPrefix | default (printf "%s:" .Release.Name) | quote }}
{{- end }}
{{- end }}

{{/*
The service catalog's settings: the builtin service's name and the identity
providers (BUILTIN_SERVICE_NAME, IDENTITY_PROVIDERS). Plain values, no
Secret: an oauth21-direct entry's client secret is rendered separately
(af-mcp-platform.oauth21ClientSecretEnv). Part of af-mcp-platform.broker.env,
and the credmon-sync, daily-report and offboarding jobs' env.
*/}}
{{- define "af-mcp-platform.broker.catalogEnv" }}
# Name of the builtin gateway service (issue #240) -- the broker's own af_*
# methods' catalog/audit identity. Omitted so the broker's pydantic default
# (gateway_service) applies unless a facility overrides it.
{{- if .Values.broker.builtinServiceName }}
- name: BUILTIN_SERVICE_NAME
  value: {{ .Values.broker.builtinServiceName | quote }}
{{- end }}
# Identity providers (issue #66 PR4) — one entry per
# keycloak-brokered or oauth21-direct provider the broker can
# link a user's account to. Omitted entirely when none are
# configured so the broker's pydantic default (empty list,
# degraded but valid) applies.
{{- if .Values.broker.identityProviders }}
- name: IDENTITY_PROVIDERS
  value: {{ include "af-mcp-platform.identityProviders" . | quote }}
{{- end }}
{{- end }}

{{/*
NOTIFICATION_CHANNELS, each channel's name, type and non-secret settings,
when channels are defined; each channel's credential is rendered beside it in
af-mcp-platform.broker.env. Part of that env, and the daily-report job's env:
the report enqueues to the channels, and only the replicas deliver.
*/}}
{{- define "af-mcp-platform.broker.notificationChannelsEnv" -}}
{{- with .Values.broker.notifications.channels }}
{{- /*
NOTIFICATION_CHANNELS carries each channel's name and type, and a mailgun
channel's non-secret settings; the credential is read from its own Secret:
a webhook URL into NOTIFICATION_WEBHOOK_URL_<NAME>, a Mailgun API key into
NOTIFICATION_MAILGUN_API_KEY_<NAME>. <NAME> is the name uppercased with "-"
replaced by "_" -- it must stay in lockstep with
NotificationChannelConfig.webhook_env_var and .api_key_env_var (broker
config.py). The mailgun default API base URL is Mailgun's US region, as
MAILGUN_US_API_BASE_URL is (broker config.py); the egress rule
(af-mcp-platform.netpol.urls) uses the same default.
*/}}
{{- $channels := list }}
{{- range . }}
{{- if eq .type "mailgun" }}
{{- $channels = append $channels (dict
      "name" .name
      "type" .type
      "mailgun" (dict
        "domain" .mailgun.domain
        "api_base_url" (.mailgun.apiBaseUrl | default "https://api.mailgun.net")
        "from" .mailgun.from
        "to" .mailgun.to
      )
    ) }}
{{- else }}
{{- $channels = append $channels (dict "name" .name "type" .type) }}
{{- end }}
{{- end }}
- name: NOTIFICATION_CHANNELS
  value: {{ toJson $channels | quote }}
{{- end }}
{{- end }}

{{/*
The daily status report's settings (REPORT_DAILY_*, REPORT_GATEWAY_HOST),
when it is enabled. Part of af-mcp-platform.broker.env, and the daily-report
job's env.
*/}}
{{- define "af-mcp-platform.broker.reportDailyEnv" -}}
{{- with .Values.broker.reports.daily }}
{{- if .enabled }}
{{- /*
The broker refuses these at boot too (Settings._validate_notification_config);
failing the render says so before anything is deployed.
*/}}
{{- if not .channels }}
{{- fail "broker.reports.daily.channels must name at least one of broker.notifications.channels when broker.reports.daily.enabled is true" }}
{{- end }}
{{- $defined := list }}
{{- range $.Values.broker.notifications.channels }}
{{- $defined = append $defined .name }}
{{- end }}
{{- range .channels }}
{{- if not (has . $defined) }}
{{- fail (printf "broker.reports.daily.channels names %q, which is not defined in broker.notifications.channels" .) }}
{{- end }}
{{- end }}
# The daily status report (broker.reports.daily): its channels, whether it
# names the most active users, and the gateway host its subject names.
- name: REPORT_DAILY_CHANNELS
  value: {{ join "," .channels | quote }}
- name: REPORT_DAILY_INCLUDE_USERS
  value: {{ .includeUsers | quote }}
- name: REPORT_GATEWAY_HOST
  value: {{ $.Values.hosts.mcp | default "" | quote }}
{{- end }}
{{- end }}
{{- end }}

{{/*
The platform access groups (ACCESS_GROUPS), when any are set. Part of
af-mcp-platform.broker.env, and the credmon-sync job's env (the storer holds
a credential only for a platform member) and the offboarding job's env (a
user outside them has left).
*/}}
{{- define "af-mcp-platform.broker.accessGroupsEnv" -}}
{{- if .Values.broker.accessGroups }}
# Platform access groups -- a principal holding any of them is a member; the
# rest get a 403 on /v1 and /mcp. Only rendered when non-empty; unset admits
# every authenticated principal.
- name: ACCESS_GROUPS
  value: {{ join "," .Values.broker.accessGroups | quote }}
{{- end }}
{{- end }}

{{/*
The platform database's DSN and pool size (POSTGRES_DSN,
POSTGRES_POOL_MAX_SIZE), when broker.postgres.existingSecret is set. Part of
af-mcp-platform.broker.env, and the usage-rollup and daily-report jobs' own
env.
*/}}
{{- define "af-mcp-platform.broker.postgresEnv" -}}
{{- with .Values.broker.postgres.existingSecret }}
{{- if .name }}
# asyncpg DSN of the platform's one Postgres database, read by every feature
# that keeps state there -- with Crunchy PGO, typically the `uri` key of the
# operator-generated `<cluster>-pguser-<user>` secret (see
# broker.postgres.existingSecret in values.yaml). values.schema.json refuses
# a feature that needs it while it is unset.
- name: POSTGRES_DSN
  valueFrom:
    secretKeyRef:
      name: {{ .name | quote }}
      key: {{ .key | quote }}
# Most connections the process's one pool to that database opens (see
# broker.postgres.pool.maxSize in values.yaml).
- name: POSTGRES_POOL_MAX_SIZE
  value: {{ $.Values.broker.postgres.pool.maxSize | quote }}
{{- end }}
{{- end }}
{{- end }}

{{/*
The Vault connection (VAULT_*), when a Vault-backed store is selected. Part
of af-mcp-platform.broker.env, the token-sweep job's own env, and
af-mcp-platform.broker.jobVaultEnv.
*/}}
{{- define "af-mcp-platform.broker.vaultEnv" -}}
{{- /*
Vault connection settings are shared by all Vault-backed stores (one
VaultKV instance, per config.py/app.py) — rendered once whenever any of
them needs it, not duplicated per-backend. An x509 or
krb5-token identityProviders entry also implies a Vault-backed store (see
af-mcp-platform.identityProvidersNeedVault above) even when no backend
selector is "vault". The gate is af-mcp-platform.needsVault.
*/}}
{{- if eq (include "af-mcp-platform.needsVault" .) "true" }}
{{- if .Values.broker.oauth21.tokenStore.vault.addr }}
- name: VAULT_ADDR
  value: {{ .Values.broker.oauth21.tokenStore.vault.addr | quote }}
{{- end }}
{{- if .Values.broker.oauth21.tokenStore.vault.authMount }}
- name: VAULT_AUTH_MOUNT
  value: {{ .Values.broker.oauth21.tokenStore.vault.authMount | quote }}
{{- end }}
{{- if .Values.broker.oauth21.tokenStore.vault.authRole }}
- name: VAULT_AUTH_ROLE
  value: {{ .Values.broker.oauth21.tokenStore.vault.authRole | quote }}
{{- end }}
{{- if .Values.broker.oauth21.tokenStore.vault.kvMount }}
- name: VAULT_KV_MOUNT
  value: {{ .Values.broker.oauth21.tokenStore.vault.kvMount | quote }}
{{- end }}
# Root under the KV mount from which the broker derives every Vault-backed
# store's path prefix (broker VaultKvPaths). Required: two releases sharing one
# KV mount are told apart by it.
- name: VAULT_KV_ROOT
  value: {{ required "broker.vault.kvRoot is required when a Vault-backed store is configured" .Values.broker.vault.kvRoot | quote }}
{{- end }}
{{- end }}

{{/*
Extra env vars from values (broker.env, key: value pairs). Part of
af-mcp-platform.broker.env, and of every job's env.
*/}}
{{- define "af-mcp-platform.broker.extraEnv" -}}
{{- range $key, $val := .Values.broker.env }}
- name: {{ $key | quote }}
  value: {{ $val | quote }}
{{- end }}
{{- end }}

{{/*
Fails the render on OTLP configuration that cannot work: the
a signal enabled with no collector endpoint, or both a literal and a Secret
for the collector headers. Emits nothing.
*/}}
{{- define "af-mcp-platform.validateOtlp" -}}
{{- if and (or .Values.broker.tracing.enabled .Values.broker.metrics.otlp.enabled .Values.broker.usageEvents.otlp.enabled) (not .Values.broker.otlp.endpoint) }}
{{- fail "broker.otlp.endpoint is required when broker.tracing.enabled, broker.metrics.otlp.enabled or broker.usageEvents.otlp.enabled is true" }}
{{- end }}
{{- if and .Values.broker.otlp.headers.value .Values.broker.otlp.headers.existingSecret.name }}
{{- fail "set only one of broker.otlp.headers.value and broker.otlp.headers.existingSecret.name" }}
{{- end }}
{{- end }}
