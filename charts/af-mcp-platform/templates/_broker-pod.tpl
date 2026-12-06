{{/*
Pieces of the broker's pod spec shared by the broker Deployment and the
CronJobs that run a broker command (af-mcp-broker <command>) with the
broker's image, settings and Secrets, so a job always sees the configuration
the replicas see.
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
HTCondor credmon storer settings (docs/credmon.md). The Deployment runs the
storer; a job reads the storer's status record with the same settings. The
token file is mounted only on the Deployment: Settings needs its path, and
only the storer reads it.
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
A CronJob that runs one broker command in the broker's image, with the
broker's settings, Secrets, service account, configuration files and egress.
Takes a dict:

  root      the chart's root context ($)
  name      the CronJob's name suffix and container name, e.g. daily-report
  schedule  its cron schedule, evaluated in UTC
  args      the command's arguments after af-mcp-broker, e.g. (list "report" "daily")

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
      activeDeadlineSeconds: 600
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
                {{- include "af-mcp-platform.broker.env" $root | nindent 16 }}
                {{- include "af-mcp-platform.broker.credmonEnv" $root | nindent 16 }}
              resources:
                requests:
                  cpu: 50m
                  memory: 128Mi
                limits:
                  cpu: 500m
                  memory: 512Mi
              volumeMounts:
                {{- include "af-mcp-platform.broker.configVolumeMounts" $root | nindent 16 }}
          volumes:
            {{- include "af-mcp-platform.broker.configVolumes" $root | nindent 12 }}
{{- end }}
