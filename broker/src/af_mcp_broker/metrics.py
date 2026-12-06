"""Custom Prometheus metrics for the broker.

All custom metrics are defined here, once, against ``prometheus_client``'s
default registry -- the same registry ``app.py``'s lifespan serves via
``start_http_server()`` on ``METRICS_PORT`` (see ``app.py``). Defining
``Counter``/``Histogram``/``Gauge`` instances anywhere else risks
double-registration on module re-import (``prometheus_client`` raises
``ValueError`` the second time the same name is registered against the
same registry), so every call site imports the module-level instances below
rather than constructing its own.

Cardinality policy -- read this before adding a label or a new metric:

- No metric here may carry a per-user label (username, unixname, subject,
  or any other user identifier) -- not because the set is unbounded, but
  because the audit log (``audit/logger.py``) already records every
  invocation with the caller's identity attached, at full fidelity and
  behind access control, while these Prometheus series are long-retained
  and broadly readable via Grafana. A per-user label here would duplicate
  the audit log at worse fidelity while adding storage cost and a privacy
  surface. Per-identity questions are answered from the audit log, never
  from these counters.
- NEVER label a metric with a raw token, jti, request ID, or tool argument
  either -- those are attacker-influenced or session-scoped and unbounded,
  and will exhaust Prometheus memory.
- ``service`` and ``action_type`` are drawn from the operator-configured
  ``services.yaml`` / ``policy.yaml`` (single/low-digit cardinality at
  facility scale) -- safe on every counter that carries them.
- ``tool`` is also configuration-bound (a service's own fixed schema, on
  the order of dozens of names) -- safe on ``tool_invocations_total``.
- ``outcome`` (``success`` or ``error`` on the latency histogram) and
  ``error_class`` (``transient_connection``, ``backend_error``,
  ``tool_reported``) are the audit record's own fixed vocabularies, so
  ``service`` x ``outcome`` and ``service`` x ``error_class`` stay bounded.
- ``target`` on the credential-cache counters is the configured service
  target set (``services.yaml``), not user input.
- A tool call whose name matches no registered service prefix is audited
  (see ``audit/logger.py``) but deliberately NOT counted by tool name here
  -- an unmapped tool name is client-supplied and unbounded (a buggy or
  hostile client can send an arbitrary string per call).
  ``tool_invocations_unmapped_total`` carries no labels at all, so a burst
  of these is still visible without any cardinality risk.

Which signal carries what (the same policy across every telemetry path):

====================  ========  =========================================  =====================
Signal                Identity  Attributes                                 Cardinality
====================  ========  =========================================  =====================
Prometheus (:9090)    no        service, tool, action_type, outcome,       bounded by config
                                error_class, target
OTel metrics (OTLP)   no        service, method, action_type, outcome      bounded by config
                                (+ content_type on the size counters)
Audit log (JSON)      yes       subject, token_id, request_id,       unbounded by design,
                                audit_id, trace_id, per-call               access-controlled
OTel usage events     yes       audit_id, trace_id, subject,         one per call (opt-in);
                                token_id, service, method, outcome,        access-controlled
                                duration_ms, result_bytes,                 by the log backend
                                result_tokens_est,
                                result_content.<type>.*
Spans (OTLP)          yes       user.id, outcome, timing; never args       sampled; joins audit
                                or results                                 by trace_id
====================  ========  =========================================  =====================

The OTel aggregate metrics (``otel_metrics.py``) obey this module's policy
exactly: their attribute names are ``otel_metrics.METRIC_ATTRIBUTES`` and a
test fails if one gains an identity attribute.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

tool_invocations_total = Counter(
    "af_mcp_tool_invocations_total",
    "Tool invocations attempted via the /mcp aggregator, by service, tool, "
    "and action_type. Incremented once per call regardless of outcome "
    "(success, denied, or error) -- see tool_invocations_denied_total to "
    "isolate denials. No identity label -- see module docstring.",
    ["service", "tool", "action_type"],
)

tool_invocations_denied_total = Counter(
    "af_mcp_tool_invocations_denied_total",
    "Tool invocations denied by AuthorizationMiddleware for a known service.",
    ["service", "action_type"],
)

tool_invocations_rate_limited_total = Counter(
    "af_mcp_tool_invocations_rate_limited_total",
    "Tool invocations refused by a policy.yaml rate_limits rule, by service "
    "and action_type. No identity label -- see module docstring.",
    ["service", "action_type"],
)

tool_duration_seconds = Histogram(
    "af_mcp_tool_duration_seconds",
    "Wall time of the downstream tool call (credential resolution plus the "
    "backend call itself), by service, tool, action_type, and outcome "
    "('success' or 'error' -- the audit record's outcome vocabulary; denied "
    "and rate_limited calls never execute, so they are never observed). "
    "No identity label -- see module docstring. Buckets are sized for tool calls that can "
    "include credential minting at voms-token-service (tens of seconds "
    "to minutes), not just fast HTTP proxying.",
    ["service", "tool", "action_type", "outcome"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0),
)

tool_invocation_errors_total = Counter(
    "af_mcp_tool_invocation_errors_total",
    "Tool invocations that ended with outcome='error' in the audit log, by "
    "service and error_class -- the audit record's own failure "
    "classification ('transient_connection', 'backend_error' or "
    "'tool_reported'; see backend_errors.py). No identity label -- see "
    "module docstring.",
    ["service", "error_class"],
)

component_reads_total = Counter(
    "af_mcp_component_reads_total",
    "resources/read and prompts/get requests for a backend's resource, "
    "resource template or prompt, by service, method ('resources/read' or "
    "'prompts/get') and outcome ('success', 'input_required', 'denied' or "
    "'error'). No URI or prompt-name label: a templated URI carries argument "
    "values. No identity label -- see module docstring.",
    ["service", "method", "outcome"],
)

tool_invocations_unmapped_total = Counter(
    "af_mcp_tool_invocations_unmapped_total",
    "Tool invocations whose name matched no registered service prefix. "
    "No labels -- see module docstring.",
)

metering_queue_overflow_total = Counter(
    "af_mcp_metering_queue_overflow_total",
    "Audit records that found the metering pipeline's queue full and were "
    "written inline without measurement instead (metering.py) -- "
    "nothing is dropped, but a nonzero rate means tool calls are paying "
    "for audit I/O again. No labels -- see module docstring.",
)

metering_queue_depth = Gauge(
    "af_mcp_metering_queue_depth",
    "Audit records currently waiting in the metering pipeline's queue "
    "(metering.py), updated after every enqueue and dequeue. No "
    "labels -- see module docstring.",
)

metering_queue_delay_seconds = Gauge(
    "af_mcp_metering_queue_delay_seconds",
    "Time-in-queue (seconds) of the item the metering worker most recently "
    "dequeued. A rising value means the worker is falling behind the "
    "enqueue rate; together with metering_queue_depth and "
    "metering_queue_overflow_total this is the empirical trigger for "
    "introducing a distributed metering backend (metering.py's "
    "MeteringBackend seam). No labels -- see module docstring.",
)

metering_worker_processed_total = Counter(
    "af_mcp_metering_worker_processed_total",
    "Audit records fully processed by the metering worker -- written, "
    "measured or not. No labels -- see module docstring.",
)

metering_worker_errors_total = Counter(
    "af_mcp_metering_worker_errors_total",
    "Measurement or audit-write failures in the metering pipeline's "
    "processing path (metering.py's warning sites) -- the record is "
    "still written unmeasured where possible, never dropped. No labels -- "
    "see module docstring.",
)

metering_records_missing_measurements_total = Counter(
    "af_mcp_metering_records_missing_measurements_total",
    "Success-path audit records written WITHOUT result measurements even "
    "though a result was present to measure: the queue-overflow inline "
    "fallback and the measurement-failure path (metering.py). No "
    "labels -- see module docstring.",
)

credential_cache_hits_total = Counter(
    "af_mcp_credential_cache_hits_total",
    "Credential cache lookups that returned a still-valid cached credential.",
    ["target"],
)

credential_cache_misses_total = Counter(
    "af_mcp_credential_cache_misses_total",
    "Credential cache lookups that found no valid cached credential.",
    ["target"],
)

x509_proxy_mints_total = Counter(
    "af_mcp_x509_proxy_mints_total",
    "Successful x509/VOMS proxy mints. No labels -- see module docstring.",
)

broker_identity_tokens_issued_total = Counter(
    "af_mcp_broker_identity_tokens_issued_total",
    "AF Broker Identity Tokens actually minted (issue #162) -- cache hits "
    "are not counted (see credential_cache_hits_total). `target` is the "
    "configured service target set, not user input; no identity label -- "
    "see module docstring.",
    ["target"],
)

condor_tokens_issued_total = Counter(
    "af_mcp_condor_tokens_issued_total",
    "HTCondor IDTOKENs actually obtained from condor-token-service (issue "
    "#169) -- cache hits are not counted (see credential_cache_hits_total). "
    "`target` is the configured service target set, not user input; no "
    "identity label -- see module docstring.",
    ["target"],
)

krb5_tickets_issued_total = Counter(
    "af_mcp_krb5_tickets_issued_total",
    "Kerberos tickets actually obtained from krb5-token-service (issue "
    "#274; cache hits not counted).",
    ["target"],
)

maintenance_store_unavailable_total = Counter(
    "af_mcp_maintenance_store_unavailable_total",
    "require_not_in_maintenance (api/maintenance_gate.py, /v1) or "
    "AsgiMaintenanceMiddleware (mcp/middleware/maintenance_mw.py, /mcp) "
    "failed to reach the maintenance-mode store and fell open, letting the non-admin request "
    "through as if maintenance mode were disabled -- see either call site's "
    "docstring for why this fails open rather than closed, and for the "
    "resulting limitation: maintenance mode cannot be relied on as an "
    "incident-containment control if the store itself is within the "
    "incident's blast radius. A nonzero rate means maintenance mode has "
    "silently stopped enforcing and needs operator attention. No labels "
    "-- see module docstring.",
)

tool_mapping_drift_total = Counter(
    "af_mcp_tool_mapping_drift_total",
    "Tools whose backend listing and services.yaml's dict-form "
    "required_permission disagree, by service and kind ('unmapped': "
    "advertised but implicitly disabled; 'stale': a mapped key the backend "
    "does not advertise; 'unroutable': advertised without the service's "
    "prefix, so unreachable whatever required_permission's form) -- see GET "
    "/v1/admin/tool-mapping-drift for the "
    "current set. Incremented once per newly observed tool, not once per "
    "tools/list request that re-observes it.",
    ["service", "kind"],
)

service_tools_advertised = Gauge(
    "af_mcp_service_tools_advertised",
    "Tools the service's backend advertised on its last successful upstream "
    "tools/list (after exclude_tools), by service. Set by aggregator.py's "
    "_ObservableProxyProvider on every uncached listing.",
    ["service"],
)

service_tools_routable = Gauge(
    "af_mcp_service_tools_routable",
    "Of af_mcp_service_tools_advertised, the tools whose names carry the "
    "service's prefix and so can actually be routed to it, by service. "
    "Below advertised only for an apply_namespace: false service whose "
    "backend renamed its tools; routable == 0 with advertised > 0 means "
    "callers see none of the service's tools (see GET "
    "/v1/admin/tool-mapping-drift's 'unroutable').",
    ["service"],
)

service_tools_unmapped = Gauge(
    "af_mcp_service_tools_unmapped",
    "Routable tools implicitly disabled because the service's dict-form "
    "required_permission has no entry for them and no __default__, as of "
    "the last tools/list EntitlementMiddleware observed listing the "
    "service, by service. The current-state counterpart of "
    "af_mcp_tool_mapping_drift_total{kind='unmapped'}.",
    ["service"],
)

annotation_policy_mismatches_total = Counter(
    "af_mcp_annotation_policy_mismatches_total",
    "A tool's declared read_only_hint annotation disagreed with policy.yaml's "
    "resolved action_type, by service and tool (issue #238 B.8's "
    "'forward + lint' decision -- visibility only, policy.yaml stays "
    "authoritative for enforcement; see GET /v1/admin/annotation-mismatches "
    "for the current set). Incremented once per newly observed disagreement, "
    "not once per tools/list request that re-observes an already-known one.",
    ["service", "tool"],
)

credmon_sync_runs_total = Counter(
    "af_mcp_credmon_sync_runs_total",
    "HTCondor credmon sync cycles attempted by this process, by outcome "
    "('success', 'partial' -- some users stored and some failed, "
    "'failed' -- the cycle raised, or stored nothing while some users "
    "failed, 'skipped_lease' -- another run "
    "holds the cycle lease) and trigger ('timer' -- the credmon-sync job, "
    "or 'manual'). A replica counts its manual runs; the job's pod is not "
    "scraped. See "
    "GET /v1/admin/credmon for the last cycle's detail (docs/credmon.md).",
    ["outcome", "trigger"],
)

credmon_sync_last_success_timestamp_seconds = Gauge(
    "af_mcp_credmon_sync_last_success_timestamp_seconds",
    "Unix time the last 'success' or 'partial' credmon sync cycle "
    "finished, read by every replica from the shared status record (or "
    "set by a cycle this process ran). Alert on the max across replicas: "
    "time() - max(...) > 2x the sync interval means no "
    "sync is pushing top tokens to credd. No labels.",
)

credmon_sync_last_cycle_users = Gauge(
    "af_mcp_credmon_sync_last_cycle_users",
    "Users per credential kind and outcome in the last credmon sync cycle "
    "(the outcomes of af_mcp_credmon_sync_credentials_total), read by every "
    "replica from the shared status record. Every replica reports the same "
    "values, so take the max across replicas.",
    ["kind", "outcome"],
)

credmon_sync_credentials_total = Counter(
    "af_mcp_credmon_sync_credentials_total",
    "Per-user credmon sync outcomes, by credential kind (x509/krb5/servicex "
    "-- configuration-bound) and outcome ('stored', 'failed', 'not_linked', "
    "'no_posix', 'not_entitled' -- not a platform member or without a "
    "permission the kind's service requires, 'removed' -- a credential "
    "removed from credd because its "
    "user stopped qualifying). Per-user detail lives in the audit log, never here -- see "
    "module docstring.",
    ["kind", "outcome"],
)

credmon_sync_duration_seconds = Histogram(
    "af_mcp_credmon_sync_duration_seconds",
    "Wall-clock duration of credmon sync cycles this process ran.",
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1800),
)
