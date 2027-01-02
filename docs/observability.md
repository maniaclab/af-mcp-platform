# Observability

This page is for operators. It lists what the broker measures and records
for each tool call, the settings of the usage store, the Prometheus metrics,
the OpenTelemetry (OTel) signals and how to export them, and the names and
fields of the audit line and the other log lines. The design behind them
(why metering is asynchronous, why no metric carries a user, how spans join
audit lines) is in
[Architecture: Audit, metering and tracing](architecture.md#audit-metering-and-tracing).
Users read their own usage as described in
[Connecting a Client: Your usage](connecting-a-client.md#your-usage).

## 📋 What gets measured per tool call

The metering worker adds these fields to each `success` and `error` audit
record, and the usage store sums them:

| Field | What it is |
|---|---|
| `duration_ms` | Wall time of the downstream tool call: credential resolution plus the backend call. |
| `result_bytes` | Wire size of the whole tool result: the sum of the per-content-type bytes in `result_content`. |
| `result_tokens_est` | An estimate of what the result adds to the LLM client's context: the sum of the per-content-type token estimates. `null` when token estimation is off. |
| `result_content` | The breakdown behind the two totals, keyed by MCP content type. |

`result_content` maps a content type to `{blocks, bytes, tokens_est}`. The key
is the MCP block's own `type` (`text`, `image`, `audio`, `resource`,
`resource_link`, and any other) plus `structured` for the result's
`structuredContent`. The set is open: a new MCP content type appears as a new
key with no schema change. A block type the broker does not recognize is
measured under its own type string (bytes are its serialized JSON, tokens 0)
and logged once per call as `measure.unknown_content_type`.

- **Bytes** are the wire size as sent: text is its UTF-8 length; base64
  payloads (image and audio `data`, a blob resource's `blob`) count at their
  base64 length; a `resource_link` or an unknown block is its serialized JSON.
- **Tokens** follow the rules in
  [How token counts are estimated](#how-token-counts-are-estimated). An empty
  `TOKEN_ESTIMATE_ENCODING` turns token estimation off; the chart has no value
  for it, so set it through `broker.env`. An image
  whose dimensions cannot be read is logged as
  `measure.image_dimensions_unreadable`.

A record whose measurement failed, or that was written by the queue-overflow
fallback, is still written and still counts as a call. Its measurement fields
are `null` and add 0 to usage sums.

## 📋 What a tool call's record says of the backend

Each tool call's audit record and usage row carry three more fields, each
`null` when the call has no such value. The fields name no argument and no
result text.

| Field | What it is |
|---|---|
| `status_code` | The status the broker refused the call with: `403` for `denied`, `429` for `rate_limited`, the status the same refusal has on `/v1`. A tool call on `/mcp` has no HTTP status of its own (the answer is a tool result or error inside HTTP 200), so every other outcome leaves it `null`, a backend failure included. |
| `upstream_status` | The HTTP status (400 or above) the backend answered a failed JSON-RPC request of the call with. `null` when the backend answered none with a failure status: the connection never completed, the tool reports failure in its result (`error_class=tool_reported`), or the call did not fail. |
| `backend_version` | The `serverInfo.version` the backend reported when the call's connection was initialized. `null` when the service reports none. |

The broker reads the version from the initialize result the call's connection
already received, and `upstream_status` from the response the connection
already got, so neither costs a request. The
[feedback inbox](admin.md) copies all three onto the call a report cites.

## 📋 How token counts are estimated

Every token figure the broker reports (`result_tokens_est` in usage,
`af_usage`, OTel, and the portal's Usage page) is an estimate of what a tool
result adds to the LLM client's context. It is not usage reported by a model
provider, and it covers only tool results: the broker cannot see prompts or
the model's own output. The broker attaches no monetary figure to it. The
portal shows these rules in a tooltip next to its token figures.

| Content | Tokens |
|---|---|
| Text (and the text of an embedded `resource`) | Counted with [tiktoken](https://github.com/openai/tiktoken) using the `o200k_base` encoding (`TOKEN_ESTIMATE_ENCODING`). |
| Image | One token per 28x28 px patch: `ceil(width/28) x ceil(height/28)`, after downscaling to the high-resolution tier's limits: 2,576 px long edge and at most 4,784 tokens per image. A 640x480 image is 23 x 18 = 414 tokens. An image whose size cannot be read is charged the 4,784 maximum, never 0. |
| Audio, binary blob resources, resource links, unknown types | Bytes are recorded; tokens are 0, because the model does not consume them as tokens. |
| Structured content | Counted (as text) only when the result has no text block, since backends commonly put the same data in both. |

The image rule follows the vision limits of Anthropic's Claude models; models
from other providers count images differently. It assumes Claude's
high-resolution tier, and this is not a setting. A standard-resolution model
limits an image to 1,568 px and 1,568 tokens, so for a large image the
estimate can be higher than what such a model counts; the 640x480 example costs
the same on both tiers. The reason is in
[Why the token estimate assumes the high-resolution tier](#why-the-token-estimate-assumes-the-high-resolution-tier).

When token estimation is off (an empty `TOKEN_ESTIMATE_ENCODING`), every
`tokens_est` is 0, `result_tokens_est` is `null`, and only bytes are counted.

## Usage store

The usage store holds the per-user aggregates behind `GET /v1/usage`,
`af_usage` and the portal's Usage page; the audit log stays authoritative.

### 📋 Usage store settings

| Setting | Chart value | Default | Meaning |
|---|---|---|---|
| `USAGE_STORE_BACKEND` | `broker.usage.backend` | `in_memory` (chart: `in-memory`) | `in_memory`: one replica, lost on restart. `postgres`: one raw row per tool-call audit record, through asyncpg. |
| `POSTGRES_DSN` | `broker.postgres.existingSecret.name`, `.key` | key `uri` | The asyncpg DSN of the platform's Postgres database, read from that Secret key. Required for `postgres`. |
| `POSTGRES_POOL_MAX_SIZE` | `broker.postgres.pool.maxSize` | `10` | The most connections one process opens to that database; every Postgres-backed feature in the process shares the pool. At least 1. |
| none | `broker.postgres.networkPolicy.podSelector`, `.namespace`, `.port` | port `5432` | The Postgres pods for the broker's NetworkPolicy egress rule. `networkPolicy.enabled` defaults to `true`, and then the chart refuses to render `broker.postgres.existingSecret.name` without `podSelector`. |
| `USAGE_BATCH_MAX` | `broker.usage.batchMax` | `100` | Write a batch as soon as this many records are buffered. |
| `USAGE_BATCH_INTERVAL_MS` | `broker.usage.batchIntervalMs` | `1000` | Write a batch once its oldest record has waited this long, even if the batch is not full. |
| `USAGE_RETENTION_DAYS` | `broker.usage.retentionDays` | `365` | Postgres only: raw rows older than this many UTC days are rolled up and deleted. `0` keeps raw rows forever and runs no job. |
| none | `broker.usage.rollupSchedule` | `30 0 * * *` | Cron schedule (UTC) of the usage-rollup CronJob. The chart renders the CronJob only with the `postgres` backend and `retentionDays` above `0`. |

The batch settings must be at least 1. The chart consumes an existing
Postgres; it does not deploy one. Deploying one with Crunchy PGO is in
[Deployment Runbook: Postgres via Crunchy PGO](deployment-runbook.md#postgres-via-crunchy-pgo).

**Batched writes.** The metering worker buffers usage records and hands the
store one batch (the Postgres store runs one `executemany` of an idempotent
insert), so the database sees one round trip per batch. The audit line of a
record is always written before the record is buffered, and the buffer is
written on graceful shutdown.

- A hard crash (SIGKILL, OOM) can lose the buffered rows: at most
  `USAGE_BATCH_MAX` records, or `USAGE_BATCH_INTERVAL_MS` of usage. Their
  audit lines were already written, so the rows can be rebuilt from the audit
  log.
- A batch that fails to write is logged as `usage.record_batch_failed` with
  `batch_size` and the `audit_ids`, and counted on
  `af_mcp_metering_worker_errors_total` once per record. A Postgres batch is
  all-or-nothing, so one rejected row fails the whole batch; the logged
  `audit_ids` name the rows to rebuild. A failed write never affects the tool
  call or the audit write.
- The queue-overflow fallback, and the inline path used when no pipeline is
  running, write each record at once.
- `GET /v1/usage` can lag a call by up to `USAGE_BATCH_INTERVAL_MS`.

**Retention and daily rollup (Postgres).** The broker moves raw rows older
than the retention window into `af_mcp_usage_daily`, keyed `(day, subject,
service, method, outcome)` with summed calls, duration, bytes and tokens, and
deletes them in the same statement. Their per-content-type rows go into
`af_mcp_usage_daily_content`, keyed the same plus `content_type`.

- `GET /v1/usage` and `af_usage` sum raw and rollup rows, so a window returns
  the same totals before and after a row moves. What ages out is per-call
  detail (`audit_id`, `token_id`, `trace_id`); the audit log keeps it.
- The chart's usage-rollup CronJob runs the job as `af-mcp-broker usage
  rollup`, on `broker.usage.rollupSchedule`; the broker replicas do not run
  it. The command exits `0` when the pass completed or another run held the
  lock, `1` when it failed (`usage.rollup_failed`), and `2` when the broker's
  settings have no Postgres store or no retention (`usage.rollup_refused`).
- A Postgres advisory lock (`pg_try_advisory_xact_lock`) lets one run proceed
  and the rest skip (`usage.rollup_skipped`), for example a Job started by
  hand while the scheduled one runs. The `DELETE ... RETURNING` that feeds the
  rollup is one statement, so two runs that both proceeded would still count
  each row once.
- The first run on a large table moves every row older than the window in one
  statement; expect one burst of Postgres work.

### 📋 Usage store schema

The broker creates four tables at startup with idempotent DDL
(`CREATE ... IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`); replicas that start
together are safe, and there is no migration framework. The DSN's role must be
able to create tables in its schema, or startup fails
([Deployment Runbook: Postgres via Crunchy PGO](deployment-runbook.md#postgres-via-crunchy-pgo)).

| Table | Key | Contents |
|---|---|---|
| `af_mcp_usage_events` | `audit_id` | One raw row per call: `request_id`, `subject`, `service`, `method`, `action_type`, `outcome`, `ts`, `duration_ms`, `result_bytes`, `result_tokens_est`, `token_id`, `trace_id`, `status_code`, `upstream_status`, `backend_version`, `error_class`, `error`. Indexed on `(subject, ts)` and `ts`. |
| `af_mcp_usage_event_content` | `(audit_id, content_type)` | One row per content type of a raw row: `blocks`, `bytes`, `tokens_est`. Deleted with its parent (`ON DELETE CASCADE`). |
| `af_mcp_usage_daily` | `(day, subject, service, method, outcome)` | The daily rollup. |
| `af_mcp_usage_daily_content` | `(day, subject, service, method, outcome, content_type)` | The per-content-type daily rollup. |

- A parent row's `result_bytes` and `result_tokens_est` are the totals over its
  content rows; parent and content rows are written in one transaction.
- The primary key on `audit_id` also serves the per-call lookup that the
  [feedback inbox](admin.md) uses to attach a cited call's fields to a report.
- Inserts use `ON CONFLICT (audit_id) DO NOTHING`, so a record delivered twice
  is stored once.
- `token_id` is the calling PAT's `lookup_id` (`NULL` for a session JWT) and
  `trace_id` the OTel trace (`NULL` when the call was not traced). Use them to
  join usage to a token or a trace in SQL. They are not indexed.
- `status_code`, `upstream_status` and `backend_version` are `NULL` where the
  call has none (see
  [What a tool call's record says of the backend](#what-a-tool-calls-record-says-of-the-backend))
  and on rows written before the columns existed. They are not indexed.
- `error_class` and `error` are the audit record's, with `error` cut to its
  first 500 characters; both are `NULL` on a success and on rows written
  before the columns existed. They keep a failure's reason after its audit
  line is gone (a broker restart, with no log store), for
  [Tool-call outcomes](#tool-call-outcomes). Not indexed.

### 📋 Platform-wide usage summary

`GET /v1/admin/usage/summary` returns the number of distinct accounts
(Keycloak subjects) with recorded tool calls, and the calls and distinct
accounts per service, with no per-user data, so the response can be copied into
a report. Every window ends today (UTC), so record the date of the query with a
copied figure. The route requires the `platform:usage:read` permission
([Grant the admin permission](admin.md#grant-the-admin-permission)); until a
group holds it, the route answers 403 to everyone. Prometheus cannot
answer this question, because no metric carries a subject. The response is
`{"first_day": ..., "windows": [...], "all_records": {...}}`; the admin page's
**Usage across users** panel shows it above the user picker. Accounts are not
excluded by kind: test and service accounts count like any other subject.

| Field | Meaning |
|---|---|
| `first_day` | The earliest UTC day with a recorded call, as `YYYY-MM-DD`; `null` while there is none. |
| `all_records` | A window in the shape below that spans every record, from `first_day` through today; `null` while there is none. Usage folded into the daily rollup is kept past `USAGE_RETENTION_DAYS`, so it can be longer than the retention window. |

Each window has these fields:

| Field | Meaning |
|---|---|
| `windows` | One entry per trailing window: 7, 30 and 90 UTC calendar days (today included), plus `USAGE_RETENTION_DAYS` when it is not 0 and not one of those. |
| `days` | The window length. |
| `active_subjects` | Distinct subjects with at least one recorded tool call in the window. |
| `total_calls` | Recorded calls (success and error) over all services. |
| `calls_by_service` | Recorded calls (success and error) per service; a service with no calls is absent. |
| `users_by_service` | Distinct subjects per service; a subject that used several services counts once in each, so the values can sum to more than `active_subjects`. |

Counts come from the usage store, raw and rollup rows together, so they cover
calls recorded since the store was created; the `in_memory` store loses them on
restart. Denied calls are not usage and are not counted.

### 📋 Tool-call outcomes

`GET /v1/admin/usage/outcomes`, and the gateway tool `af_admin_tool_outcomes`
with the same parameters and response, break down every user's tool calls
over a window: which services and tools fail, for whom, since when, and why.
Both require `platform:usage:read`; a caller without it does not see the tool.
Grouped by subject, the answer names users, so it is not for a report.

| Parameter | Meaning |
|---|---|
| `since`, `until` | The half-open window `[since, until)`, ISO 8601; a time without a zone is UTC. `until` defaults to now, `since` to 24 hours before `until`. At most 31 days; a backwards or wider window is a 422 (a tool error over MCP). |
| `group_by` | `service`, `method` (default), `subject`, `hour` (the UTC hour, as `YYYY-MM-DDTHH:00:00Z`) or `error_class` (a success groups under `success`, an error recorded without a class under `unclassified`: rows written before the usage store kept the class). |
| `service`, `method`, `subject` | Narrow the window to exact matches. |
| `error_limit` | The most `top_errors` entries, 1 to 100 (default 20). |
| `include_error_free` | `true` lists the groups without an error too; by default they are left out, except with `group_by=hour`, which lists every hour. `totals` counts every call either way. |

The response echoes the window and filters, with `totals` (`calls`, `errors`)
and:

| Field | Meaning |
|---|---|
| `groups` | One entry per group with at least one error (every group with `include_error_free` or `group_by=hour`): `key`, `calls`, `errors`, `error_rate`, `subjects` (distinct callers) and `p50_duration_ms`, `p95_duration_ms`, `max_duration_ms` over the calls that measured a duration (`null` when none did). Ordered by most errors, then most calls; `hour` groups are chronological. |
| `top_errors` | The most frequent failures: error calls sharing `service`, `method`, `error_class` and `fingerprint`. Most calls first, ties most recent first. Fields below. |

Each `top_errors` entry has these fields:

| Field | Meaning |
|---|---|
| `service`, `method`, `error_class` | What failed, and the failure's class (`null` for an error recorded without one). |
| `fingerprint` | The error text with its variable parts replaced by placeholders, so failures that differ only in them are one entry: `<addr>` for an HTCondor address (`<1.2.3.4:9618?...>`), a host:port or an IPv4 address; `<str>` for a single-, double- or backtick-quoted string; `<uuid>`; `<hex>` for a `0x` number or 8 or more hex digits mixing letters and digits; `<num>` for any other number, except an HTTP status code after `HTTP` or a `status` word (`HTTP 400`, `upstream_status=502`), which is kept. An address or a quoted string that the 500-character cut of the stored text leaves open at its end is replaced too, so where the cut falls does not change the fingerprint. `Event 999999999 not found` becomes `Event <num> not found`. `null` when the error has no text. |
| `error` | The most recent call's error text, cut to its first 500 characters. |
| `audit_id` | The most recent call's audit id: search the broker log for it to find that call's audit line and log lines. |
| `calls` | Error calls in the window. |
| `subjects` | Distinct callers. A failure across many callers points at the platform or the service; one caller's at that caller's use of the tool. |
| `first_seen`, `last_seen` | The first and last of those calls in the window. |
| `recurring` | `true` when the same failure (same `service`, `method`, `error_class` and `fingerprint`) was recorded in the window of equal length that ends at `since`; `false` when it is new in this window. |

Only raw rows are read: calls older than `USAGE_RETENTION_DAYS` are folded into
the daily rollup, which keeps no times or errors, and the `in_memory` store
answers from its most recent 10,000 calls. The same applies to `recurring`: a
failure whose earlier calls are already rolled up, or past the in-memory
bound, reads as new. Durations are the broker's, from
the call's start to the backend's answer, so a backend that queues calls shows
here as long durations even when its own logs show short ones.

## 📋 Prometheus metrics

Prometheus metrics are served on a dedicated port, 9090 (`METRICS_PORT`), so
the chart's NetworkPolicy can allow scraping without opening the API port; the
API port has no `/metrics`. The chart values involved are
`networkPolicy.ingress.broker.sources` (the default allows the `monitoring`
namespace on 9090), `serviceMonitor.enabled` (a Prometheus Operator
ServiceMonitor) and `prometheusRule.enabled` (the alert below). Besides the
generic HTTP metrics from `prometheus-fastapi-instrumentator`, the broker
defines these in `broker/src/af_mcp_broker/metrics.py`:

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `af_mcp_tool_invocations_total` | counter | `service`, `tool`, `action_type` | Tool calls attempted through `/mcp`, once per call whatever the outcome. |
| `af_mcp_tool_invocations_denied_total` | counter | `service`, `action_type` | Calls denied by authorization for a known service, including calls of a tool in its `exclude_tools`. |
| `af_mcp_tool_invocations_rate_limited_total` | counter | `service`, `action_type` | Calls refused by a `rate_limits` rule in `policy.yaml` ([Authentication: Tool rate limits](auth.md#tool-rate-limits)). Also counted in `af_mcp_tool_invocations_total`. |
| `af_mcp_component_reads_total` | counter | `service`, `method`, `outcome` | `resources/read` and `prompts/get` requests for a backend's resource, resource template or prompt. `method` is `resources/read` or `prompts/get`; `outcome` is `success`, `input_required` (the backend asked the user for input), `denied` or `error`. The URI and prompt name are never labels. A request no service resolves, or that more than one service resolves, is not counted. |
| `af_mcp_tool_invocations_unmapped_total` | counter | none | Tool names that match no registered service prefix. The name comes from the client, so it is never a label. |
| `af_mcp_tool_duration_seconds` | histogram | `service`, `tool`, `action_type`, `outcome` | Wall time of the downstream call (credential resolution plus backend call). Buckets reach 300 s, for calls that mint credentials through Kubernetes Jobs. `outcome` is `success` or `error`; denied and rate-limited calls never run and are not observed, and neither is a call answered with `input_required`. |
| `af_mcp_tool_invocation_errors_total` | counter | `service`, `error_class` | Calls whose audit record has `outcome=error`, by `error_class`: `tool_reported` (the result set `isError: true`, or a gateway `af_*` tool refused the call, for example a bad argument), `transient_connection` (the connection to the backend failed) or `backend_error` (any other exception). |
| `af_mcp_metering_queue_overflow_total` | counter | none | Records that found the metering queue full and were written in the request without measurement. |
| `af_mcp_metering_queue_depth` | gauge | none | Records waiting in the metering queue. |
| `af_mcp_metering_queue_delay_seconds` | gauge | none | Time in the queue of the most recently dequeued record. |
| `af_mcp_metering_worker_processed_total` | counter | none | Records the metering worker finished, measured or not. |
| `af_mcp_metering_worker_errors_total` | counter | none | Measurement, audit-write and usage-store write failures in the pipeline, once per record (every record of a failed batch). |
| `af_mcp_metering_records_missing_measurements_total` | counter | none | Records with a result that were written without measurements (overflow fallback or a failed measurement). |
| `af_mcp_credential_cache_hits_total`, `af_mcp_credential_cache_misses_total` | counter | `target` | Credential cache lookups that did, or did not, find a valid cached credential. |
| `af_mcp_x509_proxy_mints_total` | counter | none | Successful x509/VOMS proxy mints. |
| `af_mcp_broker_identity_tokens_issued_total` | counter | `target` | Broker identity tokens minted; cache hits are not counted. |
| `af_mcp_condor_tokens_issued_total` | counter | `target` | HTCondor IDTOKENs obtained from condor-token-service; cache hits are not counted. |
| `af_mcp_krb5_tickets_issued_total` | counter | `target` | Kerberos tickets obtained from krb5-token-service; cache hits are not counted. |
| `af_mcp_maintenance_store_unavailable_total` | counter | none | Requests let through because the maintenance-mode store could not be reached. The gate fails open, so a nonzero rate means maintenance mode is not being enforced. |
| `af_mcp_annotation_policy_mismatches_total` | counter | `service`, `tool` | A tool's `read_only_hint` disagreed with the `action_type` that `policy.yaml` resolves; `policy.yaml` still decides. Counted once per newly observed disagreement; `GET /v1/admin/annotation-mismatches` lists the current set. |
| `af_mcp_tool_mapping_drift_total` | counter | `service`, `kind` | Tools where a dict-form `required_permission` and the backend's advertised tools disagree. `kind` is `unmapped` (advertised, no key and no `__default__`, so disabled), `stale` (a mapped key the backend does not advertise) or `unroutable` (advertised without the service's prefix by an `apply_namespace: false` backend). Counted once per newly observed tool; `GET /v1/admin/tool-mapping-drift` lists the current set. |
| `af_mcp_service_tools_advertised` | gauge | `service` | Tools the backend advertised on its last successful upstream `tools/list`, after `exclude_tools`. |
| `af_mcp_service_tools_routable` | gauge | `service` | Of those, the tools that carry the service's prefix and can be routed. `0` with `advertised > 0` means callers see none of the service's tools; the chart's optional `prometheusRule` alerts on it (`AfMcpServiceNoRoutableTools`). See [Adding a Service](adding-a-service.md). |
| `af_mcp_service_tools_unmapped` | gauge | `service` | Routable tools disabled by a dict-form `required_permission` with no key and no `__default__`, as of the last listing. |
| `af_mcp_credmon_sync_runs_total` | counter | `outcome`, `trigger` | Credmon sync cycles this process attempted. The scheduled cycles run in the credmon-sync CronJob, which is not scraped, so on a broker replica this counts manual runs. `outcome` is `success`, `partial`, `failed` or `skipped_lease`; `trigger` is `timer` or `manual`. See [Credmon](credmon.md). |
| `af_mcp_credmon_sync_last_success_timestamp_seconds` | gauge | none | Unix time the last `success` or `partial` cycle finished, by whichever process ran it. Each replica reads it from the credmon status record in Vault every minute. Alert on the maximum across replicas; the chart's `broker.credmon.prometheusRule.enabled` adds such an alert. |
| `af_mcp_credmon_sync_last_cycle_users` | gauge | `kind`, `outcome` | Per-user outcomes of the last finished cycle, read from the same status record: `kind` as below, `outcome` `stored`, `failed`, `not_linked`, `no_posix`, `not_entitled` or `removed`. |
| `af_mcp_credmon_sync_credentials_total` | counter | `kind`, `outcome` | Per-user sync outcomes of the cycles this process ran by credential kind (`x509`, `krb5`, `servicex`) and `outcome` (`stored`, `failed`, `not_linked`, `no_posix`, `not_entitled`, `removed`). `not_entitled` counts users outside `ACCESS_GROUPS` or without a permission the kind's service requires; `removed` counts credentials removed from credd because their user stopped qualifying. |
| `af_mcp_credmon_sync_duration_seconds` | histogram | none | Duration of the credmon sync cycles this process ran. |

Error rate per service:

```text
sum by (service) (rate(af_mcp_tool_invocation_errors_total[5m]))
  / sum by (service) (rate(af_mcp_tool_invocations_total[5m]))
```

A backend that reports a failure only in text, without `isError: true`, is
recorded as `outcome=success`. When such a backend starts setting `isError`
([MCP Design Guide: E1](mcp-design.md#e1-report-tool-failures-with-iserror-true)),
its error rate rises: the calls failed before and are now counted.

The `af_mcp_metering_*` metrics show the health of the metering pipeline. A
rising `af_mcp_metering_queue_depth`, `af_mcp_metering_queue_delay_seconds` or
`af_mcp_metering_queue_overflow_total` means the worker is falling behind and
tool calls are again paying for audit writes. `METERING_BACKEND` (chart:
`broker.metering.backend`) selects the transport: `in_process` (default; chart:
`in-process`) or `inline`; the broker refuses to start with any other value.

No metric carries a per-user label, a raw token, a `jti`, a request ID or a
tool argument; per-user questions are answered from the audit log.

## 📋 Which signal carries what

| Signal | Carries identity | Attributes | Cardinality |
|---|---|---|---|
| Prometheus metrics (port 9090) | No | `service`, `tool`, `action_type`, `outcome`, `error_class`, `target` (per metric) | Bounded by `services.yaml` and `policy.yaml` |
| OTel metrics (OTLP) | No | `service`, `method`, `action_type`, `outcome`; plus `content_type` on the two size counters | Same bound; `content_type` is MCP's small type set, other types become `other` |
| Audit log (JSON lines) | Yes: `subject`, `token_id`, `request_id`, `audit_id`, `trace_id` | One record per tool call | Unbounded; authoritative, behind access control |
| OTel usage events (OTLP logs, opt-in) | Yes: `subject`, `token_id`, `audit_id`, `trace_id` | See [OTel usage events](#otel-usage-events); never arguments or results | One per tool call; access control is the log backend's |
| Spans (OTLP, sampled) | Yes: `user.id` | Identity, outcome and timing; never arguments or results | Sampled; joins the audit log by `trace_id` |

A question about a user is answered from the audit log (or a trace); a
question about the facility is answered from metrics.

## OpenTelemetry

The broker can export traces, OTel metrics and per-call usage events over
OTLP/HTTP to a collector you run; all three are off by default, and the broker
ships no collector or backend.

### 🔧 Export OpenTelemetry signals

1. Set the collector once under `broker.otlp`. The chart renders `endpoint` as
    `OTEL_EXPORTER_OTLP_ENDPOINT`, and each signal appends its own
    `/v1/<signal>` path.

    ```yaml
    broker:
      otlp:
        endpoint: "http://otel-collector.observability.svc:4318"
        headers:
          existingSecret: { name: otlp-collector-auth, key: headers }
    ```

    `headers` renders `OTEL_EXPORTER_OTLP_HEADERS` (`k1=v1,k2=v2`) for every
    signal. `existingSecret` takes the whole string from a Secret, so
    credentials never sit in values; `value` is a literal for non-secret
    headers, such as `x-mlflow-experiment-id=3`. Set at most one of the two.

2. Turn on each signal you want. The endpoint is transport only: it turns
    nothing on, and one signal does not turn on another.

    ```yaml
    broker:
      tracing:
        enabled: true        # TRACING_ENABLED
        sampleRatio: ""      # empty keeps every trace
      metrics:
        otlp:
          enabled: true      # OTEL_METRICS_ENABLED
      usageEvents:
        otlp:
          enabled: true      # USAGE_EVENTS_OTLP_ENABLED
    ```

3. For an in-cluster collector, use the `<service>.<namespace>.svc` host form
   and add a `networkPolicy.egress.endpoints.<host>.podSelector` naming its
   pods. While any signal is on, the chart's NetworkPolicy allows egress to
   `endpoint`, as for every other URL in the values
   ([Adding a Service, Step 4](adding-a-service.md#step-4-declare-the-pods-behind-the-service-for-the-networkpolicy)).

4. Restrict access to the backends that receive spans and usage events. Both
   carry the caller's identity (`user.id` on spans; `subject` and `token_id` on
   events), so they hold per-user data. Tool arguments and results are never
   included.

With a signal on and no endpoint, the chart refuses to render
(`broker.otlp.endpoint is required when broker.tracing.enabled,
broker.metrics.otlp.enabled or broker.usageEvents.otlp.enabled is true`), and
the broker refuses to start with an error naming the signal's setting. An
unreachable collector never fails startup or a tool call; export runs in the
background.

### 📋 OTel metric instruments

| Metric | Type | Unit | Meaning |
|---|---|---|---|
| `af_mcp.tool.calls` | counter | `{call}` | Tool calls that reached a backend. |
| `af_mcp.tool.errors` | counter | `{call}` | Of those, the ones that ended in error. |
| `af_mcp.tool.duration` | histogram | `s` | Wall time of the downstream call; same buckets as `af_mcp_tool_duration_seconds`. |
| `af_mcp.tool.result_bytes` | counter | `By` | Wire size of tool results, per `content_type`. |
| `af_mcp.tool.result_tokens_est` | counter | `{token}` | Estimated tokens of those results, per `content_type`. |

Every instrument carries exactly `service`, `method`, `action_type` and
`outcome`. The two size counters also carry `content_type`: one of `text`,
`structured`, `image`, `audio`, `resource`, `resource_link`, or `other` for any
other type (the usage store and the audit log keep the real string). These
cover `success` and `error` calls only; denied and unmapped calls never reach
the metering worker.

### 📋 OTel usage events

With usage events on, the broker emits one OTel log record with event name
`af_mcp.usage` for each usage record, beside the usage store. The attributes
are exactly `audit_id`, `trace_id`, `subject`, `token_id`, `service`, `method`,
`outcome`, `duration_ms`, `result_bytes` and `result_tokens_est`; a measured
call also carries `result_content.<content_type>.blocks`, `.bytes` and
`.tokens_est` for each content type, with the real type string. Unset values
(no token for a session JWT, no trace, nothing measured) are omitted.

- Emission wraps the usage store, so every record path (batched, overflow,
  inline) emits, and it adds no Postgres load.
- The emitter only enqueues onto the SDK's batch processor, which exports on
  its own thread and drops records when full. Events are emitted even when the
  Postgres write fails.
- Delivery is at least once: a record delivered twice to the store is emitted
  twice, so receivers deduplicate on `audit_id`.
- The usage store and the audit log stay authoritative.

### 📋 Trace spans and sampling

| Setting | Chart value | Meaning |
|---|---|---|
| `TRACING_ENABLED` | `broker.tracing.enabled` | Off: no tracer provider is installed and every OTel call, FastMCP's spans included, does nothing, even when `OTEL_EXPORTER_OTLP_ENDPOINT` is set for another signal. |
| `OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG` | `broker.tracing.sampleRatio` | A head-sampling ratio in `[0, 1]`, rendered as `parentbased_traceidratio` with that ratio. Empty means the SDK default, `parentbased_always_on`: every trace. |

Each tool-call span carries `user.id`, the caller's Keycloak subject. Every
audit record carries the span's `trace_id` (32 hex characters, `null` when
tracing is off): given a trace ID from a user's report or from the collector,
the audit log's `trace_id` field finds the calls and their measurements, which
are never on spans. The span attributes are listed in
[Architecture: Distributed tracing](architecture.md#distributed-tracing-opentelemetry).
Users join their own traces to the broker's as described in
[Connecting a Client: Join your own traces](connecting-a-client.md#join-your-own-traces).

## Logs

Every line a broker pod writes is one JSON object; query on the event names and
fields below, which change only with a release note.

### 📋 Audit log line shape

Audit records are written through structlog, so an audit line has the same
shape as every other broker log line. Each is one JSON object with
`event: "audit"`:

| Field | Meaning |
|---|---|
| `timestamp` | ISO 8601 UTC time the line was written. |
| `level` | Always `info`. |
| `logger` | `af_mcp_broker.audit.logger`. |
| `recorded_at` | ISO 8601 UTC time the record was created; earlier than `timestamp` for a record the metering worker wrote later. |
| `request_id`, `subject` | The request's id and the caller (for an admin action, the actor). A queued tool-call record carries the request that submitted it, so the audit, `http.request.*` and usage lines of one call share one id. |
| `outcome` | On a tool call: `success`; `error` (see `error_class`); `denied` (the caller lacks the permission, or the tool is in the service's `exclude_tools`); `rate_limited`; or `input_required`, when the call was answered by asking the user for input (a portal link, or a confirmation such as `af_report_feedback`'s) and did nothing else. An `input_required` call is not metered and has no usage row; the call that carries the user's answer has its own record. |
| everything else | The `AuditRecord` fields: `audit_id`, `uid`, `permission`, `permission_grant`, `target`, `action`, `action_type`, `args_summary`, `error`, `error_class`, `status_code`, `upstream_status`, `backend_version`, `token_id`, `jti`, `trace_id`, and the measurements in [What gets measured per tool call](#what-gets-measured-per-tool-call). |

A `token.minted` record's `args_summary` is
`lookup_id=<id> name=<name> never_expires=<bool> expires_at=<time> permissions=<grant> via=<path>`.
`expires_at` is the minted PAT's expiry as an ISO 8601 UTC time, or `none`
for a PAT without expiry. `permissions` is the minted PAT's own grant: the
permission names, sorted and joined by commas, for a permission PAT; `none`
for a permission PAT granted no permission; `all` for an identity PAT, which
has no restriction. The record's `permission_grant` field stays `null` on a
mint, because it is the calling PAT's restriction and a mint has no calling
PAT. `via` is `api` for `POST /v1/tokens` and `oauth_bootstrap` for a PAT
minted by the MCP OAuth sign-in (`POST /v1/oauth/token`), whose record has no
`uid` and ends in ` client_id=<client_id>`, the MCP client the PAT was minted
for. Revoking an
approved client writes one `token.revoked` record for each PAT it revokes.

The feedback inbox writes one record per state change, on `/v1` and `/mcp`
alike, with `action_type` `state_change`; reads write none. `action` is
`feedback.submitted`, `feedback.followup_added` or `feedback.triage_updated`,
and `subject` is the reporter or the feedback manager. The `args_summary` is
`report_id=<id>` plus `category=` and `service=` for a submission, or
`changed=<fields> status=<status> service=<name>` for a triage update (the
fields among `status`, `classification`, `service`, `link`, `note`, `reply`;
`service=none` when a manager clears it), then `via=agent` for a call through
`/mcp` or `via=human` for the portal. It never holds text a reporter or
manager wrote, so the `audit_id` a record carries can be followed without
exposing a report. A refused or repeated request writes none.

A `tools/call` record's `action` is the tool name. A `resources/read` or
`prompts/get` record's `action` is that method name, with `action_type` `read`:
the resource URI is never recorded, because a templated URI carries argument
values, and a prompt record's `args_summary` lists argument names only. These
records reach the usage store with the method name in its `method` column; the
metering worker does not measure their results. A read the backend answers by
asking the user for input has `outcome` `input_required` and, as for a tool
call, no usage row. A resource or prompt that more
than one service serves is denied with `permission` `__ambiguous__` and the
services in `target`, and the broker logs `mcp.component_owner_ambiguous` at
`warning` with `services` and `method`. The refused read is also recorded in
the `component_conflicts` list of `GET /v1/admin/tool-mapping-drift`
([Tool-mapping drift](adding-a-service.md#tool-mapping-drift)).

`AUDIT_LOG_FILE` is `-` (stdout, the default) or a file path opened for
appending. The chart has no value for it: set it through `broker.env`, and
mount a writable volume for a file path. Either way the line is written
through the audit handler, not the root handler, so the audit destination does
not change other log lines.

A failure to write an audit line raises to the code that produced the record:
the denial path, the inline fallback (no pipeline running, or a full metering
queue) and the credential and token endpoints all return it to the request.
The metering worker has no caller to raise to, so it logs
`metering.audit_write_failed` at `error` with the traceback and the lost
record's `audit_id`, `subject`, `target`, `action` and `outcome`, increments
`af_mcp_metering_worker_errors_total`, and continues.

The [offboarding sweep](deployment-runbook.md#offboarding-sweep) writes one
record per departed user whose grace window has run out, with `subject` the
departed user, `uid` null, `action_type` `state_change` and `action`
`offboarding.removed`, or `offboarding.removal_planned` in a dry run, when
nothing was removed. Its `args_summary` is
`stores=<store,...> reason=<reason> gone_since=<ISO time> dry_run=<bool>`,
where the stores are those the user held something in (`tokens/<alias>`,
`x509`, `krb5`, `servicex`, `token-registry`, `client-authorizations`,
`principal-cache`) and
`reason` is why the directory counts them gone (`not_found`, `disabled` or
`not_in_access_groups`). A user whose removal failed gets no record.

Turning maintenance mode on or off writes a `maintenance_enable` or
`maintenance_disable` record (caller, new state, reason) and logs
`maintenance.mode_changed` at `info`. A request that loses the compare-and-set
race changed nothing and writes neither.

### 📋 Log event names and fields

Every broker log line's `event` is a dotted `component.action` name
(`jwks.fetch_failed`, `token_registry.minted`, `http.request.finished`); audit
lines keep `event` `audit`. A name ending in `failed` is logged at `warning` or
above. The same field names appear in audit records, usage rows and `/v1`
error bodies.

| Field | Meaning |
|---|---|
| `subject` | The user's Keycloak `sub`. |
| `target` | A credential target (the service or identity a credential is for). |
| `service` | A backend service name. |
| `reason` | Short machine-readable cause. |
| `error` | The exception message, `str(exc)`. A `.exception(...)` line carries the traceback, which holds the message, and does not repeat it as `error`. |
| `detail` | A human-readable explanation. |
| `status_code`, `upstream_status` | The HTTP status the broker answered, and the status a dependency (token service, backend) answered. On a tool call's audit record and usage row, [what each holds](#what-a-tool-calls-record-says-of-the-backend). |
| `duration_ms`, `exc_type` | Elapsed milliseconds; exception class name. |
| `request_id` | The request's id; see [Following one call end to end](#following-one-call-end-to-end). |
| `jti`, `token_id` | A broker identity token's id (RFC 7519 `jti`), and a PAT's `lookup_id`. Never in `request_id`. |
| `audit_id` | The audit record's id. |
| `lookup_id` | A personal access token's lookup id on token lines such as `token_registry.minted`, `token_registry.deleted` and `mcp_oauth.pat_minted`. Audit records and usage rows carry the same value as `token_id`. |
| `uid`, `unixname` | POSIX identity. |
| `client_id`, `permission_count`, `expires_in_days`, `revoked_token_count` | The MCP OAuth sign-in's consent lines: `mcp_oauth.consent.approved` (with the number of permissions granted and the PAT lifetime chosen), `mcp_oauth.consent.denied`, `mcp_oauth.consent.name_conflict` (an approval refused with a 409 because one of the user's live PATs already has the chosen token name), `mcp_oauth.client_refused` (a `client_id` not in `broker.mcpOAuth.allowedClientIds`) and `client_authorization.revoked` (with the number of PATs revoked), all at `info`, and `mcp_oauth.pat_minted`. `mcp_oauth.consent_refused_shared_state_unavailable` (`warning`) means a consent decision was refused with a 503 because the shared state store, which keeps each consent ticket single use, was unreachable. |
| `grant_type`, `client_id` | The OAuth grant an MCP client requested and its client id, on `mcp_oauth.token.rejected`; `reason` there holds the RFC 6749 error code the client got, and `detail` the specific cause (for example `missing parameter: code` or `code_verifier does not match the code_challenge`). |
| `unverified_iss`, `unverified_typ`, `unverified_alg`, `unverified_claims`, `unverified_parse_error` | Only on `mcp_oauth.token.rejected` for a `jwt-bearer` or `token-exchange` grant, to show which issuer sent the assertion: its `iss`, the header's `typ` and `alg`, and the sorted claim names (no values), all truncated, or the parse failure (an exception class name, or `missing`). Read from a token whose signature is not checked: never treat them as identity. |
| `channel`, `source`, `attempts` | On `notifications.*` lines: the notification channel's name, the event that caused the message (`feedback.submitted`), and how many sends it has taken. A `notifications.delivery_abandoned` line for a Mailgun answer that a retry cannot fix (such as 401) also has a `detail` naming what to check. A Mailgun channel's API key and email addresses are never logged. See [Notification channels](admin.md#notification-channels). |
| `day`, `channels`, `skipped`, `forced`, `unavailable`, `section` | On `report.daily.*` lines: the report's UTC date, the channels a message was added for, the channels that already had today's report, whether `--force` was given, the report sections that could not be read, and the section a `report.daily.section_failed` or `report.daily.section_unavailable` line is about (`detail` on the latter is the sentence the report shows). See [Daily status report](admin.md#daily-status-report). |
| `trigger` | On `credmon_sync.*` lines: what started the cycle, `timer` (the credmon-sync CronJob, `af-mcp-broker credmon sync`) or `manual` (**Run sync now**). See [Credmon](credmon.md). |
| `retention_days` | On `usage.rollup_completed`: the retention window the pass used. The `usage.rollup_*` lines come from the usage-rollup CronJob (`af-mcp-broker usage rollup`); see [Retention and daily rollup](#usage-store-settings). |
| `stores`, `gone_since`, `dry_run` | On `offboarding.removed` and `offboarding.removal_planned` (`info`), one line per departed user past the grace window, and `offboarding.remove_failed` (`warning`): the stores the user held something in, the epoch time they were first seen gone, and whether the run was a dry run. `reason` there is `not_found`, `disabled` or `not_in_access_groups`. `offboarding.directory_unavailable` (`warning`, with `error` and `exc_type`) means Keycloak gave no answer for `subject`, who is kept. See [Offboarding sweep](deployment-runbook.md#offboarding-sweep). |
| `grace_days`, `candidates`, `present`, `gone`, `unknown`, `due`, `removed`, `failed` | On `offboarding.completed`, the summary of one sweep run, with `dry_run`: the grace window, how many users hold something, how many the directory reported present, gone, or gave no answer for, how many are past the window, and how many were removed or failed. `offboarding.refused` (`error`, exit code 2) has a `reason` of `vault_not_configured` or `directory_not_configured`; `offboarding.store_skipped` (`info`) names a `store` kept in memory, which the job cannot reach. |
| `draft_id` | On `feedback.draft_discarded`: the id of the feedback draft the user discarded. The draft's text is never logged. |
| `alias` | An `identity_providers` entry's alias, for example on `oauth21.callback.linked` and on `x509_store.legacy_record.migrated` (`info`): the x509 entry that adopted a user's record stored before records were kept per entry. See [Upgrades](deployment-runbook.md#x509-records-are-kept-per-entry). |
| `claimed_subject` | A `sub` read from a token whose signature was not verified (`jwt.expired`, `jwt.audience_mismatch`). The caller controls it, so it is never in `subject`. |

Never logged: tokens (JWT, PAT, access, refresh), passphrases, passwords,
keytabs, proxies, private keys, `Authorization` and cookie headers, request or
response bodies, query strings, and tool argument values. Personal data (a
certificate DN, an email, a display name) appears only on `debug` lines, such as
`x509.proxy_dn`. A person is identified by `subject`; no line carries their
[display name](auth.md#display-names-a-label-not-an-identity).

### 📋 HTTP request lines

Every request except the kubelet probes (`/v1/healthz`, `/v1/readyz`) logs one
`http.request.received` and one `http.request.finished` line under one
`request_id`, on `/mcp` and on `/v1`.

| Field | On | Meaning |
|---|---|---|
| `method`, `path` | `received`, `finished` | HTTP method and path, never the query string. On `finished` each matched path parameter is shown as `{name}` (`/v1/admin/tokens/{lookup_id}`), so lines group by endpoint. |
| `status_code`, `duration_ms`, `exc_type` | `finished` | Response status (`500` when an exception escaped before a response was sent; `null` when the client disconnected first), wall time since `received`, and the class of an escaped exception. A request that raised logs `finished` at `error`; others at `info`. |
| `subject` | `finished` | The caller, once known. A backend credential redeem (`/v1/credentials/*/redeem`) carries the `sub` of the broker-issued token it presented. |
| `parent_request_id` | `finished` | Only on a backend credential redeem whose token was minted for a tool call: that call's `request_id`. |
| `client_request_id` | both, `/mcp` only | The `X-Request-ID` the client sent, truncated to 128 characters, on every line of the request. It is never used as the broker's id and never forwarded. |

### 📋 `/v1` error responses in the log

Each error response from `/v1` logs one `http.exception` line with
`status_code`, `detail` and `path`. A 5xx logs at `error`, so an alert on
error-level lines sees a `/v1` outage; a 4xx (authentication, validation, rate
limit, conflict) logs at `info`. 5xx bodies carry `request_id`, as does the
ServiceX link rejection (400); other 4xx bodies do not.

### 📋 Process and portal log lines

uvicorn's lifecycle lines (`Started server process`,
`Application startup complete.`, `Uvicorn running on ...`, and their shutdown
counterparts) are JSON `event` lines on logger `uvicorn.error` at `info`. The
image starts uvicorn with `--log-config
broker/src/af_mcp_broker/uvicorn_log_config.json` (`Containerfile.broker`), and
`python -m af_mcp_broker` loads the same file. `pixi run -e dev broker` does
not, and keeps uvicorn's plain-text lines
([Local development](local-development.md#uvicorn-lifecycle-lines)).
`uvicorn.access` stays at `warning`; the `http.request.*` lines cover every
request.

FastMCP's own lines are JSON lines on loggers under `fastmcp`. Its
`Error calling tool`, `Error reading resource` and `Error rendering prompt`
lines on `fastmcp.server.server` appear only for an unexpected exception, at
`error` with the traceback. A tool, resource or prompt that fails on purpose
(not found, not linked, refused) logs no such line; its `audit` line records
the failure with `outcome=error`.

The portal's nginx writes its access log in nginx's `combined` layout, with
the query string removed from the request path and from the Referer: the OIDC
callback's `code` and `state`, and `/v1/oauth/authorize`'s `state` and
`code_challenge`, are not in the access log. Parsers written for `combined`
read it unchanged. nginx's error log has a fixed format: its `request:` and
`referrer:` fields still carry the full query string. An asset that fails to
load from the callback page (for example, an `open() failed` 404 after a
deploy) logs the callback URL with its `code` and `state` as `referrer:`, so a
log shipper still redacts the error log. Two kinds of line are left out: a
successful kubelet probe (user agent `kube-probe/*` answered 2xx or 3xx; a
failing probe is still logged), and the `[error] open() failed` line for the favicon the portal does
not ship (the request is still answered 404 and access-logged).

### 🔧 Finding rate-limit refusals

Search `event=rate_limit.exceeded`. Every 429, on `/v1` and on `/mcp`, logs one
such line at `info`. On `/v1` it comes beside the `http.exception` line; on
`/mcp` it and the audit record are the only lines for the refusal.

| Field | Value |
|---|---|
| `subject` | The caller, or `null` when no identity was bound yet. |
| `limiter` | `x509_unlock` (too many failed passphrase attempts), `pat_mint` (PAT mint budget, on `POST /v1/tokens` and `POST /v1/oauth/token`; the second has no `http.exception` line), `krb5_service` (krb5-token-service answered 429), `credential_service` (another credential service, such as condor-token-service, answered 429), `tool_rate_limit` (a `rate_limits` rule in `policy.yaml`), `feedback_submit` (the feedback inbox's submission limit), `mcp_oauth_authorize` (MCP OAuth authorization requests for one `client_id` host, 60 a minute; per replica while the shared state store is unreachable, logged as `mcp_oauth.shared_state_unavailable`). |
| `rule` | For `tool_rate_limit`, the exceeded rule as `<limit>/<window_seconds>s`; `null` otherwise. |
| `retry_after_seconds` | The wait returned to the caller, the same value as the `Retry-After` header. |

### 🔧 Following one call end to end

Every `/v1` and `/mcp` request gets a `request_id` that the broker generates; a
client cannot choose it. The same id appears here:

| Where | Field | Value |
|---|---|---|
| Broker request lines and every other broker line of the request | `request_id` | The request's id. |
| Audit record | `request_id` | The same id; `audit_id` is unique to the record. |
| Usage row (`af_mcp_usage_events`) | `request_id` | The same id. |
| Backend MCP server | `X-Request-ID` request header | The same id, on every HTTP request the broker makes to the backend for the call. |
| Token services (servicex, voms, krb5, condor) | `X-Request-ID` request header | The same id. |
| Broker identity token minted for the call | `rid` claim | The same id ([MCP Design Guide: The token format](mcp-design.md#the-token-format-an-internal-protocol)). |
| Credential release when the backend redeems (`krb5_ticket_release`, and the x509 and servicex equivalents) | `parent_request_id` | The token's `rid`, so the release joins the tool call. The same line's `request_id` and `jti` identify the redeem request and the token. |

1. Get the call's `request_id`: from a 5xx or error body, from an audit line,
   or from the client's own `X-Request-ID` through `client_request_id`. A
   failed tool call names its audit record as `(audit_id: <id>)` at the end of
   the error; search `audit_id=<id>` in the audit log, and that record's
   `request_id` is the call's.
2. Search `request_id=<id>` in the broker logs: the request lines, the audit
   record and every other broker line of the call.
3. Query `request_id = '<id>'` in `af_mcp_usage_events` for its usage row.
4. Search `parent_request_id=<id>` for each credential release the backend
   redeemed for the call. One call can produce several, one per backend HTTP
   request that redeems, each with its own `audit_id`.
5. Search the backend's logs for the id, where the backend logs `X-Request-ID`
   ([MCP Design Guide: L1](mcp-design.md#l1-log-the-brokers-request-id)).

When tracing is on, `trace_id` joins the same lines to a trace. The W3C
`traceparent` travels in the MCP request's `_meta`, not in an HTTP header, so
it and `X-Request-ID` do not interact
([MCP Design Guide: L4](mcp-design.md#l4-emit-opentelemetry-spans-where-they-help)).

## Design notes

### 📖 Why the broker meters usage itself

The broker does not use an external tracking server such as
[MLflow](https://mlflow.org/) as its metering system:

- **The audit log is authoritative.** Each call produces one audit record with
  identity attached, written where authorization is decided. The usage store,
  `GET /v1/usage`, `af_usage` and the portal's Usage page are derived from
  those records.
- **The broker sits at the trust boundary.** It sees every call, denied and
  rate-limited ones included, and knows the caller from the validated token and
  the directory. Telemetry from an agent-side library is reported by the
  client, so it can be missing, partial or wrong; it cannot be the record of
  what a user was allowed to do.
- **What is measured differs.** The broker measures tool results; it cannot see
  prompts or model output, so it does not report LLM spend. An agent-side
  tracer sees the model calls but not the broker's authorization decisions.
- **Dependency direction.** The audit and usage path works with no tracking
  server. MLflow's OTLP trace ingest needs a SQL-based backend store
  ([ingest docs](https://mlflow.org/docs/latest/genai/tracing/opentelemetry/ingest/)),
  so making it the record would tie every tool-call record to an external
  service.

MLflow can still receive the broker's traces through the OTLP export above, to
show them next to agent-side traces.

### 📖 Why the token estimate assumes the high-resolution tier

The image rule uses the vision limits that Anthropic publishes for Claude
models; models from other providers count images differently, so the image
figure is an estimate for Claude. Claude's image cost depends on the model:
standard-resolution models limit an image to 1,568 px and 1,568 tokens, newer
models to 2,576 px and 4,784 tokens
([Vision](https://platform.claude.com/docs/en/build-with-claude/vision)). The
broker serves many clients and cannot know which model each one runs, so it
assumes the high-resolution tier. For a large image, the estimate is then
higher than what a standard-resolution model counts, rather than lower than
what a high-resolution model counts.

### 📖 Why `subject` and `request_id`

One name per concept across logs, audit records, usage rows and `/v1` bodies
lets one query find a user or a request on every surface:

- **`subject`** is the OIDC `sub` claim
  ([RFC 7519 section 4.1.2](https://www.rfc-editor.org/rfc/rfc7519#section-4.1.2)),
  the claim the broker reads it from.
- **`request_id`** is the request's identifier. Elastic Common Schema defines
  `http.request.id` as "a unique identifier for each HTTP request to correlate
  logs between clients and servers in transactions", carried in a header "such
  as `X-Request-ID` or `X-Correlation-ID`"
  ([ECS HTTP fields](https://www.elastic.co/guide/en/ecs/current/ecs-http.html)).
  OpenTelemetry's semantic conventions have no request-id attribute;
  `trace_id` is the separate trace join. The broker's header is `X-Request-ID`,
  and the [MCP Design Guide](mcp-design.md#l1-log-the-brokers-request-id)
  tells backends to log it as `request_id`.
- **`jti`** is the JWT ID
  ([RFC 7519 section 4.1.7](https://www.rfc-editor.org/rfc/rfc7519#section-4.1.7)),
  a token's identifier. A credential-release record names its redeem request in
  `request_id` and the broker identity token in `jti`.
- **`uid`** is the user's POSIX uid, with `unixname`.
- **`permission_grant`** is a PAT's permission scope, the name the token API
  (`/v1/tokens`) uses.

Fields renamed in earlier releases are listed in
[Deployment Runbook: Renamed log and audit fields](deployment-runbook.md#renamed-log-and-audit-fields).

## 📋 See also

- [Architecture: Audit, metering and tracing](architecture.md#audit-metering-and-tracing):
  the design of the metering pipeline, the cardinality policy and tracing.
- [Connecting a Client: Your usage](connecting-a-client.md#your-usage): what
  users see of their own usage.
- [Credmon](credmon.md): the credmon sync that the `af_mcp_credmon_sync_*`
  metrics describe.
