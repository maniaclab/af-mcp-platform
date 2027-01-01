{{/*
Pieces of the broker's pod spec shared by the broker Deployment and the
CronJobs that run a broker command (af-mcp-broker <command>) with the
broker's image and the settings and Secrets the command reads, so a job
always sees the configuration the replicas see.
*/}}

{{/*
Pod-level security context.
*/}}
{{- define "af-mcp-platform.broker.podSecurityContext" -}}
runAsNonRoot: true
# Matches the numeric uid/gid the af-mcp user is created with in
# Containerfile.broker (kubelet requires numeric ids, not names).
runAsUser: 1000
runAsGroup: 1000
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{/*
Container-level security context.
*/}}
{{- define "af-mcp-platform.broker.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop:
    - ALL
{{- end }}

{{/*
HTCondor credmon storer settings (docs/credmon.md). The credmon-sync job and
a manual sync on the Deployment run the storer; the other jobs read the
storer's status record with the same settings. The token file is mounted
only where the storer runs (credmonVolumeMounts): Settings needs its path,
and only the storer reads it.
*/}}
{{- define "af-mcp-platform.broker.credmonEnv" -}}
{{- if .Values.broker.credmon.enabled -}}
- name: CREDMON_ENABLED
  value: "true"
- name: CREDMON_HTCONDOR_API_URL
  value: {{ required "broker.credmon.htcondorApiUrl is required when broker.credmon.enabled" .Values.broker.credmon.htcondorApiUrl | quote }}
- name: CREDMON_USER_DOMAIN
  value: {{ required "broker.credmon.userDomain is required when broker.credmon.enabled" .Values.broker.credmon.userDomain | quote }}
- name: CREDMON_HTCONDOR_API_TOKEN_FILE
  value: "/etc/af-mcp/credmon/token"
{{- with .Values.broker.credmon.servicePrefix }}
- name: CREDMON_SERVICE_PREFIX
  value: {{ . | quote }}
{{- end }}
{{- with .Values.broker.credmon.kinds }}
- name: CREDMON_KINDS
  value: {{ toJson . | quote }}
{{- end }}
{{- with .Values.broker.credmon.topTokenTtlSeconds }}
- name: CREDMON_TOP_TOKEN_TTL_SECONDS
  value: {{ . | quote }}
{{- end }}
{{- with .Values.broker.credmon.syncIntervalSeconds }}
- name: CREDMON_SYNC_INTERVAL_SECONDS
  value: {{ . | quote }}
{{- end }}
{{- end }}
{{- end }}

{{/*
The htcondor-api token the credmon storer authenticates with, mounted where
the storer runs: the broker container (a manual sync) and the credmon-sync
job.
*/}}
{{- define "af-mcp-platform.broker.credmonVolumeMounts" -}}
{{- if .Values.broker.credmon.enabled -}}
- name: credmon-htcondor-api-token
  mountPath: /etc/af-mcp/credmon
  readOnly: true
{{- end }}
{{- end }}

{{- define "af-mcp-platform.broker.credmonVolumes" -}}
{{- if .Values.broker.credmon.enabled -}}
- name: credmon-htcondor-api-token
  secret:
    secretName: {{ required "broker.credmon.existingHtcondorApiTokenSecret is required when broker.credmon.enabled" .Values.broker.credmon.existingHtcondorApiTokenSecret | quote }}
    items:
      - key: token
        path: token
{{- end }}
{{- end }}

{{/*
AF Broker Identity Token signing (issue #162): the signing key and any
additional verification keys, mounted from
broker.identityToken.existingSigningKeySecret and
existingAdditionalPublicKeysSecret and pointed at through file-path env vars
(never an inline env value), and the issuer and lifetime of the tokens. Used
where tokens are signed: the broker container and the credmon-sync job, whose
top tokens are identity tokens. The broker's own startup check refuses to
boot when identityProviders has a broker-issued entry and the key is unset.
*/}}
{{- define "af-mcp-platform.broker.identityTokenEnv" -}}
{{- if .Values.broker.identityToken.existingSigningKeySecret }}
- name: BROKER_SIGNING_KEY_FILE
  value: "/etc/af-mcp/identity-token/signing-key.pem"
{{- end }}
{{- if .Values.broker.identityToken.existingAdditionalPublicKeysSecret }}
- name: BROKER_ADDITIONAL_PUBLIC_KEYS_DIR
  value: "/etc/af-mcp/identity-token-public-keys"
{{- end }}
{{- /*
Consumers verify the `iss` against the origin that serves the
broker's JWKS (/.well-known/jwks.json), the MCP host, so that is
the default; broker.publicOrigin can be the portal origin and is
not a safe fallback. hosts.mcp is always set (values.schema.json), so
the default holds whether or not the Ingress objects render.
*/}}
{{- $issuer := .Values.broker.identityToken.issuer | default (printf "https://%s" .Values.hosts.mcp) }}
- name: BROKER_TOKEN_ISSUER
  value: {{ $issuer | quote }}
{{- if .Values.broker.identityToken.ttlSeconds }}
- name: BROKER_TOKEN_TTL_SECONDS
  value: {{ .Values.broker.identityToken.ttlSeconds | quote }}
{{- end }}
{{- end }}

{{- define "af-mcp-platform.broker.identityTokenVolumeMounts" -}}
{{- if .Values.broker.identityToken.existingSigningKeySecret }}
- name: identity-token-signing-key
  mountPath: /etc/af-mcp/identity-token
  readOnly: true
{{- end }}
{{- if .Values.broker.identityToken.existingAdditionalPublicKeysSecret }}
- name: identity-token-public-keys
  mountPath: /etc/af-mcp/identity-token-public-keys
  readOnly: true
{{- end }}
{{- end }}

{{- define "af-mcp-platform.broker.identityTokenVolumes" -}}
{{- if .Values.broker.identityToken.existingSigningKeySecret }}
- name: identity-token-signing-key
  secret:
    secretName: {{ .Values.broker.identityToken.existingSigningKeySecret | quote }}
{{- end }}
{{- if .Values.broker.identityToken.existingAdditionalPublicKeysSecret }}
- name: identity-token-public-keys
  secret:
    secretName: {{ .Values.broker.identityToken.existingAdditionalPublicKeysSecret | quote }}
{{- end }}
{{- end }}

{{/*
The policy and service registry files, from the chart's ConfigMaps: the
volume mounts of the broker container and the volumes of its pod.
*/}}
{{- define "af-mcp-platform.broker.configVolumeMounts" -}}
- name: policy
  mountPath: /etc/af-mcp/policy.yaml
  subPath: policy.yaml
  readOnly: true
- name: services
  mountPath: /etc/af-mcp/services.yaml
  subPath: services.yaml
  readOnly: true
{{- end }}

{{- define "af-mcp-platform.broker.configVolumes" -}}
- name: policy
  configMap:
    name: {{ include "af-mcp-platform.fullname" . }}-policy
- name: services
  configMap:
    name: {{ include "af-mcp-platform.fullname" . }}-services
{{- end }}

{{/*
Selector labels of the pods of the broker's jobs. They differ from the
broker's own (component broker-job, not broker), so the broker Service never
sends a request to a job pod; the job NetworkPolicy (networkpolicy.yaml)
selects them.
*/}}
{{- define "af-mcp-platform.broker.jobSelectorLabels" -}}
{{ include "af-mcp-platform.selectorLabels" . }}
app.kubernetes.io/component: broker-job
{{- end }}

{{/*
"true" when the usage-rollup CronJob renders: only the Postgres usage store
keeps raw rows, and retentionDays 0 keeps them forever.
*/}}
{{- define "af-mcp-platform.broker.usageRollupEnabled" -}}
{{- and (eq (.Values.broker.usage.backend | replace "-" "_") "postgres") (gt (int .Values.broker.usage.retentionDays) 0) -}}
{{- end }}

{{/*
"true" when any of the broker's CronJobs renders, so their pods need the job
NetworkPolicy (networkpolicy.yaml).
*/}}
{{- define "af-mcp-platform.broker.jobsEnabled" -}}
{{- or .Values.broker.reports.daily.enabled .Values.broker.credmon.enabled .Values.tokenSweep.enabled .Values.broker.offboarding.enabled (eq (include "af-mcp-platform.broker.usageRollupEnabled" .) "true") -}}
{{- end }}

{{/*
The usage-rollup job's whole env: the usage store, its retention and the
platform database (usage/rollup.py reads nothing else).
*/}}
{{- define "af-mcp-platform.broker.usageRollupEnv" -}}
- name: USAGE_STORE_BACKEND
  value: {{ .Values.broker.usage.backend | replace "-" "_" | quote }}
- name: USAGE_RETENTION_DAYS
  value: {{ .Values.broker.usage.retentionDays | quote }}
{{- include "af-mcp-platform.broker.postgresEnv" . }}
{{- end }}

{{/*
The token-sweep job's whole env: the token registry backend, the Vault
connection it lives behind and the sweep's grace window (token_sweep.py
reads nothing else).
*/}}
{{- define "af-mcp-platform.broker.tokenSweepEnv" -}}
- name: TOKEN_REGISTRY_BACKEND
  value: {{ .Values.broker.tokenRegistry.backend | replace "-" "_" | quote }}
{{- include "af-mcp-platform.broker.vaultEnv" . }}
{{- if .Values.tokenSweep.graceSeconds }}
- name: TOKEN_SWEEP_GRACE_SECONDS
  value: {{ .Values.tokenSweep.graceSeconds | toString | quote }}
{{- end }}
{{- end }}

{{/*
What a job's Settings decide Vault use from (Settings.uses_vault, mirrored by
af-mcp-platform.needsVault): the selectors of the stores these jobs read,
beside IDENTITY_PROVIDERS (af-mcp-platform.broker.catalogEnv), and the Vault
connection when it is used. Part of the credmon-sync, daily-report and
offboarding jobs' env, so they reach the Vault the replicas use.
MAINTENANCE_MODE_BACKEND is not here: only the daily report reads maintenance
mode, and a job given it must also get what that store needs at Settings
load (POSTGRES_DSN for postgres), which credmon-sync and offboarding never use.
*/}}
{{- define "af-mcp-platform.broker.jobVaultEnv" }}
- name: TOKEN_STORE_BACKEND
  value: {{ .Values.broker.oauth21.tokenStore.backend | replace "-" "_" | quote }}
- name: TOKEN_REGISTRY_BACKEND
  value: {{ .Values.broker.tokenRegistry.backend | replace "-" "_" | quote }}
- name: PRINCIPAL_CACHE_BACKEND
  value: {{ .Values.broker.principalCache.backend | replace "-" "_" | quote }}
{{- include "af-mcp-platform.broker.vaultEnv" . }}
{{- end }}

{{/*
The credmon-sync job's whole env (wiring/credmon_job.py reads nothing else):
the service catalog and identity providers, the access groups, Vault, the
directory, the credmon settings and the identity-token signing settings. No
oauth21-direct client secret, state key, notification credential or
Postgres DSN: the storer builds only the credmon kinds' providers and never
delivers a notification.
*/}}
{{- define "af-mcp-platform.broker.credmonSyncEnv" -}}
{{- include "af-mcp-platform.broker.catalogEnv" . }}
{{- include "af-mcp-platform.broker.accessGroupsEnv" . }}
{{- include "af-mcp-platform.broker.jobVaultEnv" . }}
{{- include "af-mcp-platform.broker.directoryEnv" . }}
{{- with include "af-mcp-platform.broker.credmonEnv" . }}
{{ . }}
{{- end }}
{{- include "af-mcp-platform.broker.identityTokenEnv" . }}
{{- end }}

{{/*
The daily-report job's whole env (reports/run.py and reports/sources.py read
nothing else): the report's settings, the channels it enqueues to, the
platform database, the stores it reads (usage, feedback, maintenance mode,
the shared state store, Vault) and the service registry; the directory only
when the report names users, and the credmon settings only when credmon is
on. No channel credential: the replicas deliver what the report enqueues.
*/}}
{{- define "af-mcp-platform.broker.dailyReportEnv" -}}
{{- include "af-mcp-platform.broker.reportDailyEnv" . }}
{{- include "af-mcp-platform.broker.notificationChannelsEnv" . }}
{{- include "af-mcp-platform.broker.postgresEnv" . }}
- name: USAGE_STORE_BACKEND
  value: {{ .Values.broker.usage.backend | replace "-" "_" | quote }}
- name: FEEDBACK_ENABLED
  value: {{ .Values.broker.feedback.enabled | quote }}
- name: MAINTENANCE_MODE_BACKEND
  value: {{ .Values.broker.maintenanceMode.backend | replace "-" "_" | quote }}
- name: MAINTENANCE_MODE_CACHE_TTL_SECONDS
  value: {{ .Values.broker.maintenanceMode.cacheTtlSeconds | quote }}
{{- include "af-mcp-platform.broker.sharedStateEnv" . }}
{{- include "af-mcp-platform.broker.catalogEnv" . }}
{{- include "af-mcp-platform.broker.jobVaultEnv" . }}
{{- if .Values.broker.reports.daily.includeUsers }}
{{- include "af-mcp-platform.broker.directoryEnv" . }}
{{- end }}
{{- with include "af-mcp-platform.broker.credmonEnv" . }}
{{ . }}
{{- end }}
{{- end }}

{{/*
The offboarding job's whole env (wiring/offboarding_job.py reads nothing
else): the Keycloak directory and the access groups (who has left), the
identity_providers entries (which stores exist) with what revoking an
oauth21-direct link sends (the client id and, for a confidential client, its
secret), the store backends and the Vault connection, and the sweep's own
settings. No state key or public origin: only the server's linking flow
reads them (Settings.validate_server_settings).
*/}}
{{- define "af-mcp-platform.broker.offboardingEnv" -}}
{{- include "af-mcp-platform.broker.directoryEnv" . }}
{{- include "af-mcp-platform.broker.accessGroupsEnv" . }}
{{- include "af-mcp-platform.broker.catalogEnv" . }}
{{- include "af-mcp-platform.oauth21ClientSecretEnv" . }}
{{- include "af-mcp-platform.oauth21ClientIdEnv" . }}
{{- include "af-mcp-platform.broker.jobVaultEnv" . }}
- name: OFFBOARDING_GRACE_DAYS
  value: {{ .Values.broker.offboarding.graceDays | toString | quote }}
- name: OFFBOARDING_DRY_RUN
  value: {{ .Values.broker.offboarding.dryRun | toString | quote }}
{{- end }}

{{/*
A CronJob that runs one broker command in the broker's image, with the
broker's settings and Secrets (or, with onlyEnv, the ones it reads), service
account, configuration files and egress.
The service account's token is mounted only when a Vault-backed store is
selected: Vault's Kubernetes auth is its one reader. Takes a dict:

  root      the chart's root context ($)
  name      the CronJob's name suffix and container name, e.g. daily-report
  schedule  its cron schedule, evaluated in UTC
  args      the command's arguments after af-mcp-broker, e.g. (list "report" "daily")

and, optionally:

  env                    more env entries for the container (a YAML list)
  onlyEnv                true: the container gets only `env` and broker.env's
                         extra entries, not the broker's settings and Secrets,
                         for a command that reads only some of them
  serviceAccountToken    false: never mount the service account's token, for
                         a command that does not log in to Vault
  volumeMounts           more volume mounts for the container (a YAML list)
  volumes                the volumes those mounts name (a YAML list)
  activeDeadlineSeconds  how long one run may take (default 600)

A run that is still going when the next is due is left alone
(concurrencyPolicy: Forbid); a failed run is retried twice, so the command
must be safe to repeat.
*/}}
{{- define "af-mcp-platform.broker.cronJob" -}}
{{- $root := .root -}}
apiVersion: batch/v1
kind: CronJob
metadata:
  name: {{ include "af-mcp-platform.broker.fullname" $root }}-{{ .name }}
  labels:
    {{- include "af-mcp-platform.labels" $root | nindent 4 }}
    app.kubernetes.io/component: broker-job
spec:
  schedule: {{ .schedule | quote }}
  timeZone: Etc/UTC
  concurrencyPolicy: Forbid
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 3
  jobTemplate:
    spec:
      activeDeadlineSeconds: {{ .activeDeadlineSeconds | default 600 }}
      backoffLimit: 2
      template:
        metadata:
          labels:
            {{- include "af-mcp-platform.broker.jobSelectorLabels" $root | nindent 12 }}
        spec:
          restartPolicy: Never
          {{- with $root.Values.imagePullSecrets }}
          imagePullSecrets:
            {{- toYaml . | nindent 12 }}
          {{- end }}
          serviceAccountName: {{ include "af-mcp-platform.serviceAccountName" $root }}
          automountServiceAccountToken: {{ and (eq (include "af-mcp-platform.needsVault" $root) "true") (dig "serviceAccountToken" true .) }}
          securityContext:
            {{- include "af-mcp-platform.broker.podSecurityContext" $root | nindent 12 }}
          containers:
            - name: {{ .name }}
              image: {{ include "af-mcp-platform.broker.image" $root | quote }}
              imagePullPolicy: {{ $root.Values.image.broker.pullPolicy }}
              securityContext:
                {{- include "af-mcp-platform.broker.containerSecurityContext" $root | nindent 16 }}
              # args, not command: the image's entrypoint activates the pixi
              # environment, then runs the command.
              args:
                {{- toYaml (prepend .args "af-mcp-broker") | nindent 16 }}
              env:
                {{- if .onlyEnv }}
                {{- .env | trim | nindent 16 }}
                {{- with include "af-mcp-platform.broker.extraEnv" $root | trim }}
                {{- . | nindent 16 }}
                {{- end }}
                {{- else }}
                {{- include "af-mcp-platform.broker.env" $root | nindent 16 }}
                {{- with include "af-mcp-platform.broker.credmonEnv" $root | trim }}
                {{- . | nindent 16 }}
                {{- end }}
                {{- with .env }}
                {{- . | trim | nindent 16 }}
                {{- end }}
                {{- end }}
              resources:
                requests:
                  cpu: 50m
                  memory: 128Mi
                limits:
                  cpu: 500m
                  memory: 512Mi
              volumeMounts:
                {{- include "af-mcp-platform.broker.configVolumeMounts" $root | nindent 16 }}
                {{- with .volumeMounts }}
                {{- . | trim | nindent 16 }}
                {{- end }}
          volumes:
            {{- include "af-mcp-platform.broker.configVolumes" $root | nindent 12 }}
            {{- with .volumes }}
            {{- . | trim | nindent 12 }}
            {{- end }}
{{- end }}
