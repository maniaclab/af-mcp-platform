# MCP Design Guide

This page is for developers of MCP (Model Context Protocol) servers. It is the
checklist a backend MCP server is held to before it sits behind the AF
(analysis facility) MCP platform; [Overview](overview.md) describes the
platform itself. The platform does nothing special for a backend: a server
fits if it follows the MCP specification and the conventions below. The broker
forwards what the backend advertises verbatim, so the quality of every tool
description, schema and error message is set at the source, and every agent
that calls the tool pays for a gap there.

The same checklist is available as an installable agent skill,
`af-mcp-builder`, which audits an MCP codebase against it and reports what has
to change. See [Auditing with the skill](#auditing-with-the-skill). Wiring a
server into a deployment (the `services.yaml` side) is a separate, config-only
procedure covered by [Adding a Service](adding-a-service.md).

The specification items follow the MCP specification. The platform items and
most of the agent-facing ones come from operating the reference deployment.
The talk
[The Facility Is the Context](https://kratsg.github.io/2026-10-01-htcondor-eu/)
presents the agent-facing lessons, with the evidence in its research notes
([`mcp-design-talk.md`](https://github.com/kratsg/2026-10-01-htcondor-eu/blob/main/mcp-design-talk.md)).

## 📋 Spec revision

The guide is written against MCP specification revision **2026-07-28**
([specification](https://modelcontextprotocol.io/specification/2026-07-28)).
That is the latest protocol version of the `mcp` SDK the broker pins
(`mcp` 2.3.0 via `fastmcp>=4.2.0,<5` in `pixi.toml`; `mcp.types.LATEST_PROTOCOL_VERSION`
is `2026-07-28`). Section links below point at that revision. Where a rule
exists only because of this platform and not the spec, the item says so.

## 📋 How to read the checklist

Each item has an ID, a level, and four parts.

- **MUST** items are required for a backend to be onboarded. A server that
  fails one either breaks callers, breaks the broker's routing or audit, or
  weakens the credential boundary.
- **SHOULD** items are expected. A deviation needs a stated reason in the
  server's own documentation.
- **MAY** items are optional. They say what a server can do where it helps, and
  a server that does not is not deviating.
- **Rule** is the requirement. **Why** is the agent-facing cost of skipping it.
  **Verify** is how to check it, mechanically where possible. **Spec** links the
  specification section, or says the item is platform-specific. **In this
  repo** gives the file or setting that implements or documents the rule.
- Anything the specification defines that the platform does not yet exercise
  is marked **Not exercised by the platform**.

| ID | Level | Rule |
|----|-------|------|
| [G1](#g1-build-a-server-only-where-it-fits) | SHOULD | Build a server only for a service assistants need repeatedly, with bounded output and recoverable errors, never one that hands the model a credential |
| [N1](#n1-tool-names-are-prefixed-stable-verb_noun-identifiers) | MUST | Tool names are `<prefix>_<verb_noun>`, stable, in the spec's character set |
| [N2](#n2-the-first-line-of-a-description-is-a-one-line-summary) | MUST | First line of each description is a one-line summary |
| [N3](#n3-descriptions-say-when-to-call-the-tool-and-what-it-needs) | SHOULD | Description adds arguments, caveats and when to call it |
| [N4](#n4-keep-the-tool-surface-proportional-and-split-along-observed-confusion) | SHOULD | The tool surface is small enough to choose from; split tools along observed confusion |
| [S1](#s1-every-tool-has-an-object-inputschema-with-described-properties) | MUST | `inputSchema` is an object schema, every property described |
| [S2](#s2-constrain-arguments-in-the-schema-not-in-prose) | SHOULD | Types, enums, bounds and defaults live in the schema |
| [O1](#o1-declare-an-object-outputschema-and-return-structuredcontent) | MUST | Object `outputSchema`, with matching `structuredContent` |
| [O2](#o2-send-a-text-block-with-the-same-information-as-structuredcontent) | SHOULD | `structuredContent` is the contract; a text block carries the same information |
| [O3](#o3-curate-results-for-the-model) | SHOULD | Curated fields, units converted in the open, duplicates removed, stable identifiers |
| [A1](#a1-declare-annotations-on-every-tool) | MUST | `readOnlyHint` set on every tool |
| [A2](#a2-state-destructive-idempotent-and-open-world-hints-for-writes) | SHOULD | Writes also state `destructiveHint`, `idempotentHint`, `openWorldHint` |
| [E1](#e1-report-tool-failures-with-iserror-true) | MUST | Tool failure sets `isError: true` |
| [E2](#e2-error-and-empty-results-name-the-next-step) | MUST | Error and empty results name a next step |
| [E3](#e3-classify-transient-errors-and-hint-at-a-retry) | SHOULD | Transient errors are classified and hinted, or retried boundedly |
| [E4](#e4-use-protocol-errors-only-for-protocol-problems) | MUST | JSON-RPC errors only for protocol problems |
| [B1](#b1-bound-every-result-and-paginate-listings) | MUST | Every result is bounded; listings take a limit and paginate |
| [B2](#b2-report-progress-and-honour-cancellation-on-long-calls) | SHOULD | Long calls report progress and honour cancellation |
| [B3](#b3-protect-shared-backends-from-one-caller) | SHOULD | Per-caller concurrency or rate bound in front of a shared backend |
| [X1](#x1-serve-streamable-http-statelessly) | MUST | Stateless streamable HTTP, no reliance on per-connection session state |
| [X2](#x2-reject-a-bad-bearer-with-http-401-at-the-transport) | MUST | A bad bearer gets HTTP 401 before any tool runs |
| [X3](#x3-answer-toolslist-without-a-downstream-call) | SHOULD | `tools/list` is answered from registration, with no downstream call |
| [X4](#x4-design-for-the-least-capable-client) | SHOULD | Standard transport and auth only; nothing client-specific |
| [X5](#x5-treat-downstream-endpoints-as-changing) | SHOULD | Explicit timeouts, endpoints re-resolved after failure, readiness reflects own health |
| [U1](#u1-trust-only-the-broker-identity-token) | MUST | Authenticate callers with the broker identity token only |
| [U2](#u2-validate-signature-issuer-audience-and-expiry) | MUST | Check signature, `iss`, `aud` and `exp`; reject any other `aud` |
| [U3](#u3-never-accept-raw-user-credentials-as-tool-arguments) | MUST | No credentials in tool arguments or results |
| [U4](#u4-redeem-credentials-through-the-broker) | MUST | Fetch x509, krb5 and ServiceX credentials from the broker's redeem routes |
| [U5](#u5-take-no-authorization-decision-from-the-token) | MUST | Read no permissions or groups from the token |
| [U6](#u6-identity-is-ambient-never-an-argument) | MUST | No tool takes a username, owner or privilege claim; derive the actor from the verified identity |
| [U7](#u7-cache-the-broker-jwks) | SHOULD | Cache the broker JWKS with a TTL; refetch early only on an unknown `kid` |
| [U8](#u8-treat-_meta-as-caller-supplied) | MUST | Take no identity or authorization from a request's `_meta` |
| [Z1](#z1-keep-gateway-and-downstream-authorization-separate) | MUST | Gateway permission and downstream authorization are separate decisions; neither replaces the other |
| [Z2](#z2-act-downstream-as-the-caller) | MUST | Call the downstream service with the caller's delegated credential, never a substituted service credential |
| [Z3](#z3-check-ownership-against-the-verified-identity) | MUST | Ownership checks use the verified identity; a target user is not the actor |
| [Z4](#z4-rely-on-gateway-authorization-only-behind-a-boundary-callers-cannot-bypass) | MUST | A backend whose authority exceeds the caller's own is reachable only through the broker |
| [Z5](#z5-fail-closed) | MUST | When an identity, credential or authorization decision cannot be established, refuse |
| [L1](#l1-log-the-brokers-request-id) | SHOULD | Log `X-Request-ID` as `request_id` on every line of the request |
| [L2](#l2-write-structured-json-logs-with-the-standard-fields) | SHOULD | One JSON object per line with `timestamp`, `level`, `logger`, `event`, `request_id`, `subject`, `tool`, `duration_ms`, `outcome` |
| [L3](#l3-write-no-access-log-line-for-health-probes) | SHOULD | No access-log line for a successful health or readiness probe; failures stay |
| [L4](#l4-emit-opentelemetry-spans-where-they-help) | MAY | OpenTelemetry spans, honouring the inbound trace context, configured by `OTEL_*` |
| [P1](#p1-the-prefix-rule) | MUST | Tool names carry the service prefix the registry routes on |
| [P2](#p2-write-an-agent_policy-for-the-service) | SHOULD | A service entry carries an `agent_policy` |
| [P3](#p3-declare-a-trust_tier) | MUST | A service entry declares `trust_tier` |
| [P4](#p4-hide-infrastructure-tools-with-exclude_tools) | SHOULD | Infrastructure-facing tools are excluded, not left reachable |
| [P5](#p5-offer-a-read-only-mode) | SHOULD | A server with write tools can be started read-only |
| [I1](#i1-wrap-the-client-library-not-the-cli) | SHOULD | Wrap the native client library; parse artifacts, never CLI prose |
| [T1](#t1-test-the-agent-facing-contract-against-the-live-service) | SHOULD | Descriptions, examples, caps and error strings are tested against the real service |

---

## 📋 Scope

### G1: Build a server only where it fits

**SHOULD.**

- **Rule.** Put a service behind an MCP server when assistants will need it
  repeatedly and from more than one client, scientists already use it, you want
  to control the context the agent is given, and you can bound its output (B1)
  and make its errors recoverable (E2). Do not build one for a one-off that a
  script covers, for a backend whose API is still churning, or when the honest
  implementation would hand the model a credential (U3): fix that boundary
  first.
- **Why.** The model experiences exactly two things directly, the size of
  results and the text of errors. A server that cannot control either gives the
  agent worse results than the script it replaced, and a tool that returns a
  credential has left the credential boundary.
- **Verify.** Reading, as a gate before onboarding: the server's README states
  the repeat use, the worst-case output of each tool, and what each error tells
  the caller to do next.
- **Spec.** Platform-specific.
- **In this repo.** The talk's "When is an MCP server appropriate?" slide. The
  brokered x509, krb5 and ServiceX redeem routes (U4) exist so that no tool has
  to return a proxy, ticket or token.

---

## 📋 Tools

### N1: Tool names are prefixed, stable `verb_noun` identifiers

**MUST.**

- **Rule.** Callers see each tool as `<prefix>_<verb_noun>` (`rucio_list_dids`,
  `jhub_create_jupyter_server`). With the default `apply_namespace: true` the
  backend advertises the bare `verb_noun` and the aggregator adds the prefix;
  with `apply_namespace: false` the backend advertises the prefixed name itself
  (P1). Use only letters, digits, `_`, `-` and `.`, stay at or under 128
  characters, and treat names as case-sensitive. Do not rename a published tool
  without changing the deployment in the same release.
- **Why.** The broker routes, authorizes and audits a call from the name's
  prefix. With `apply_namespace: false`, a tool advertised without the prefix
  belongs to no service: callers never see it, and the backend still looks
  healthy. A rename on the backend side alone
  removes every tool of the service from every caller, while the backend still
  answers `tools/list` without error.
- **Verify.** List tools with an MCP client and check each advertised name: the
  `verb_noun` part matches `^[a-z][a-z0-9_]*$` (this platform's convention,
  stricter than the specification's character set), and with
  `apply_namespace: false` the name also starts with `<prefix>_`. The skill's
  `audit_tools.py` checks the character set and length; pass
  `--prefix <prefix>` only for an `apply_namespace: false` backend, because the
  script then expects every name to start with the prefix. On a deployed
  gateway, the admin-only `GET /v1/admin/tool-mapping-drift` lists unroutable
  names; it answers only callers with the `platform:diagnostics:read` permission, and nobody holds
  it until `policy.yaml` grants it to a group.
- **Spec.** [Tool names](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#tool-names)
  (length and character set are SHOULD there; the prefix is a platform rule, see P1).
- **In this repo.** [Adding a Service](adding-a-service.md#apply_namespace-tool-naming)
  covers `apply_namespace` and the drift reporting.

### N2: The first line of a description is a one-line summary

**MUST.**

- **Rule.** Start each tool's `description` with a single line that says what
  the tool does, in the imperative ("Return the caller's own subject, groups,
  and effective permissions."). Put arguments, caveats and when to call it
  below that line.
- **Why.** Clients show the first line in a compact tool list and rank on it.
  Clients that move from loading every schema up front to progressive
  tool search see only summaries. A tool whose first line does not say what it
  does is never picked.
- **Verify.** Mechanical: the first line is non-empty, fits in about 120
  characters, and is not a bare restatement of the tool name. Reading is
  needed to judge whether it says what the tool does.
- **Spec.** The spec defines `description` as "human-readable description of
  functionality" ([Tool](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#tool)).
  The one-line-first rule is a platform convention.
- **In this repo.** `af_whoami` in `broker/src/af_mcp_broker/mcp/diagnostics.py`
  leads with its summary ahead of its usage notes.

### N3: Descriptions say when to call the tool and what it needs

**SHOULD.**

- **Rule.** After the summary, state each argument's meaning where the
  schema cannot, preconditions (a linked credential, a running server), and
  the tool to call instead when this one is the wrong choice.
  Call out the quirks of the domain the model cannot infer. In condor-mcp,
  `$(...)` in a job's `arguments` is expanded by HTCondor's submit parser before
  the shell sees it, and a system path as `executable` needs
  `transfer_executable = False`. Neither can be inferred from the schema.
- **Why.** An agent that guesses burns a diagnostic call or several.
- **Verify.** Reading. Mechanical proxy: descriptions with a single line and
  more than two parameters are flagged.
- **Spec.** [Tool](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#tool).
- **In this repo.** rucio-mcp's tools point container DIDs at
  `rucio_list_container_replicas` when a dataset query comes back empty.

### N4: Keep the tool surface proportional, and split along observed confusion

**SHOULD.**

- **Rule.** Expose the tools a caller would pick between without guessing, and
  no more. Split one tool into two when callers have been seen to confuse its
  cases (one replica tool became one per DID type, each redirecting to the
  other). Keep UI-plumbing, per-widget and infrastructure-facing operations out
  of the default server, or behind `exclude_tools` (P4). Past about 60 tools a
  server should say why, or offer a smaller default set.
- **Why.** Every tool's name, description and schema sits in the model's context
  for the whole session, and a long list makes the right tool harder to pick.
  Fewer tools with sharper boundaries beat many overlapping ones.
- **Verify.** Mechanical lead: `audit_tools.py` reports a tool count above 60.
  Reading for overlapping tools and for UI-only tools.
- **Spec.** Platform-specific.
- **In this repo.** rucio-mcp's replica tools, one per DID type. The gateway
  lists only the tools a
  caller may use, so a backend's surface is also bounded by `required_permission`
  and `exclude_tools`.

### S1: Every tool has an object `inputSchema` with described properties

**MUST.**

- **Rule.** Declare `inputSchema` as a JSON Schema object, even for a tool
  with no arguments (`{"type": "object", "additionalProperties": false}`).
  Give every property a `description`. Mark required properties in `required`.
- **Why.** The schema is what the model fills in. An undescribed property is
  filled by guesswork from its name.
- **Verify.** Mechanical: `type == "object"`, and every property has a
  non-empty `description`. `audit_tools.py` reports each undescribed property.
- **Spec.** [Tool](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#tool),
  [Tool with no parameters](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#tool-with-no-parameters).
- **In this repo.** SDK-derived schemas (fastmcp, the `mcp` SDK, mcp-go) take
  descriptions from docstrings, `Field(description=...)` or `WithDescription`.
  Check the generated schema, not the source.

### S2: Constrain arguments in the schema, not in prose

**SHOULD.**

- **Rule.** Use `enum` for closed sets, `minimum`/`maximum` for numeric
  bounds, `default` for optional values, and typed fields instead of free
  strings that carry a format.
- **Why.** The schema is validated before the tool runs. A constraint in prose
  is learned from a failed call.
- **Verify.** Mechanical for the presence of constraints on `limit`-like
  parameters (see B1); the rest by reading.
- **Spec.** [Tool](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#tool).
- **In this repo.** ami-mcp caps a batch with `_MAX_BATCH_DATASETS = 50`
  (`src/ami_mcp/tools/datasets.py`), a bound the schema could state as
  `maxItems`.

### O1: Declare an object `outputSchema` and return `structuredContent`

**MUST.**

- **Rule.** Give every tool an `outputSchema` that is a JSON *object*
  schema, and return `structuredContent` that validates against it. A tool that
  returns a list wraps it in an object with a named field
  (`ListIdentitiesResult.identities`).
- **Why.** Without it a client cannot type-check a result or compose one
  tool's output into another's input. It parses prose. A bare list gets no
  usable schema, or a synthetic wrapper with a meaningless field name.
- **Verify.** Mechanical: `outputSchema` present with `type == "object"`;
  with `--call`, the result's `structuredContent` validates against it.
- **Spec.** [Output schema](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#output-schema),
  [Structured content](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#structured-content).
- **In this repo.** All seven `gateway_service` tools declare one
  (`broker/src/af_mcp_broker/mcp/diagnostics.py`).

### O2: Send a text block with the same information as `structuredContent`

**SHOULD.**

- **Rule.** `structuredContent` is the contract (O1). Also return a text block
  that carries the same information: the serialized JSON, which is what the spec
  asks for and what the SDKs produce for a typed tool, or a readable rendering of
  the same fields. A text block must not drop data that is in
  `structuredContent`, and `structuredContent` must not be dropped to make room
  for prose.
- **Why.** Clients differ in which representation they feed the model, so each
  has to be complete on its own. The broker measures what a call puts in the
  model's context as the text blocks, falling back to the JSON of
  `structuredContent` only when there are none, because backends commonly mirror
  one into the other and counting both would count every typed tool twice. A
  server that returns only prose gives the platform nothing to type-check or
  compose.
- **Verify.** With `--call`, a tool that declares an `outputSchema` returns
  `structuredContent` and a non-empty text block. A text block identical to the
  JSON is conformant, not a finding.
- **Spec.** [Structured content](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#structured-content)
  (a tool that returns `structuredContent` SHOULD also return the serialized JSON
  in a text block).
- **In this repo.** The seven `gateway_service` tools return plain pydantic
  models, so fastmcp supplies both: `structuredContent` and a JSON text block
  (`broker/src/af_mcp_broker/mcp/diagnostics.py`). The talk's checklist says
  "`outputSchema` + serialized text". Backends that also want curated markdown
  with "Next steps" hints (E2) keep it in the text block beside the full
  `structuredContent`. In the Python `mcp` SDK, annotating a tool `-> MyModel`
  gives `outputSchema`, `structuredContent` and a JSON text block; to supply your
  own text, annotate `Annotated[CallToolResult, ResultModel]` and return a
  `CallToolResult` with your `TextContent` and
  `structured_content=payload.model_dump(mode="json")`. The SDK still publishes
  `ResultModel`'s schema and validates the payload; the annotation is metadata,
  never evaluated as the literal return type. `Context`, `CallToolResult`,
  `TextContent`, `ToolAnnotations` and every model used in a return annotation
  must be runtime imports, never `TYPE_CHECKING`-only: the SDK resolves live
  annotations with `inspect.signature(func, eval_str=True)`, and a
  `TYPE_CHECKING`-only name raises `InvalidSignature` at registration. ami-mcp
  uses this form (`src/ami_mcp/tools/datasets.py`).

### O3: Curate results for the model

**SHOULD.**

- **Rule.** A result carries the fields an analyst would pick, not the backend's
  full row: about fifteen, not a hundred. Convert units where the value is
  returned and say so in the field name or value (`729 pb`, not a bare `0.729`
  in nb), remove duplicate rows, and use the community's own identifiers (DIDs,
  dataset names, paths) verbatim, so that one tool's output is another's input.
  End a result with the follow-up tools to call when there is an obvious next
  step (E2).
- **Why.** An existing API is not an agent interface. A raw AMI row has about
  a hundred fields per dataset, cross-sections in nanobarn with no unit hint,
  and duplicate rows, multiplied by every dataset in the answer. The model cannot
  silently mix units it was never told differ, and it reads a hundred columns no
  better than fifteen.
- **Verify.** Mechanical lead: with `--call`, a result record with more than 30
  fields is reported. Reading for units, duplicates and identifiers.
- **Spec.** Platform-specific.
- **In this repo.** ami-mcp's dataset tools return curated fields; rucio-mcp's
  DIDs are returned in the form the next tool accepts.

### A1: Declare annotations on every tool

**MUST.**

- **Rule.** Set `ToolAnnotations` on every tool, with at least
  `readOnlyHint`. Set `readOnlyHint: true` for anything that only reads.
  Leave `destructiveHint` and `idempotentHint` unset on a read-only tool; they
  are meaningful only when `readOnlyHint` is false.
- **Why.** Clients use the hints to decide which tools are safe to call
  speculatively and which need confirmation, without guessing from the name.
- **Verify.** Mechanical: `annotations.readOnlyHint` is present on every
  listed tool. On a deployed gateway, a disagreement between a backend's
  `readOnlyHint` and `policy.yaml`'s action type shows at the admin-only
  `GET /v1/admin/annotation-mismatches` and in the
  `af_mcp_annotation_policy_mismatches_total` counter.
- **Spec.** [ToolAnnotations](https://modelcontextprotocol.io/specification/2026-07-28/schema#toolannotations).
  The spec treats annotations as untrusted hints from the server.
- **In this repo.** The broker forwards annotations verbatim and lints them
  against `policy.yaml`. A disagreement does
  not block anything: the gateway never takes an authorization decision from a
  backend's annotation, and `required_permission` stays authoritative. The seven
  `gateway_service` tools are all read-only, including `af_link_identity`, which
  returns a portal link but mutates nothing. golang-htcondor keeps the table in
  `webapi/mcpserver/annotations.go`.

### A2: State destructive, idempotent and open-world hints for writes

**SHOULD.**

- **Rule.** On a tool with `readOnlyHint: false`, set `destructiveHint`
  (true when it deletes or overwrites), `idempotentHint` (true when a repeat
  with the same arguments has no further effect) and `openWorldHint` (true when
  it reaches outside the server's own system), and set `title` for display.
- **Why.** The spec's defaults for an unset write tool are
  `destructiveHint: true`, `idempotentHint: false`, `openWorldHint: true`, the
  most cautious reading. Stating them lets a client confirm only what needs it.
- **Verify.** Mechanical: every tool with `readOnlyHint` false sets the other
  three explicitly.
- **Spec.** [ToolAnnotations](https://modelcontextprotocol.io/specification/2026-07-28/schema#toolannotations).
- **In this repo.** `title` is set on the `gateway_service` tools
  (`broker/src/af_mcp_broker/mcp/diagnostics.py`).

---

## 📋 Errors

### E1: Report tool failures with `isError: true`

**MUST.**

- **Rule.** When a tool call fails, return a result with `isError: true` (or
  raise your SDK's tool-error exception, which does the same). Do not return an
  error-shaped string as ordinary text.
- **Why.** A failure reported only in prose is indistinguishable from success to
  anything that reads the wire result. The broker's audit records a call as
  `outcome=error` with `error_class=tool_reported` only when the result has
  `isError`; a failure reported in prose is audited as a success. A backend that
  adopts this will show a step up in its error rate in dashboards the day it
  ships. That is the fix working.
- **Verify.** Call a tool with an input that must fail (a missing DID, an
  invalid path) and check `isError` on the result. `audit_tools.py --call`
  reports it.
- **Spec.** [Error handling](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#error-handling),
  [CallToolResult.isError](https://modelcontextprotocol.io/specification/2026-07-28/schema#calltoolresult-iserror).
- **In this repo.** [Observability](observability.md) describes the audit side.

### E2: Error and empty results name the next step

**MUST.**

- **Rule.** An empty result or an error says what to do next, naming the
  specific tool or argument when there is one. "No replicas found" is not
  enough: add "if this is a container DID, use `rucio_list_container_replicas`
  instead". Return it as a tool error (E1) with the hint in the message, not as
  raw backend exception text. Grade errors by audience: say what the caller can
  fix specifically, and keep security-adjacent detail (internal paths, hostnames,
  why an authorization check failed) in the server log. Give each error a stable
  category so that monitoring can chart which tools confuse the agent.
- **Why.** The model guesses otherwise, and usually spends a diagnostic call
  or several.
- **Verify.** Reading. Mechanical proxy: with `--call` on a failing input, the
  error text is not empty and does not contain a Python traceback or a Go panic
  trace. The same call reports a credential-shaped string in any result (U3).
- **Spec.** [Error handling](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#error-handling).
  The "next step" content is a platform convention.
- **In this repo.** rucio-mcp is the model. Several of its empty and error
  results end with a "Next steps" hint. ami-mcp builds the same through
  `append_next_actions` and `format_error` (`src/ami_mcp/tools/_helpers.py`).

### E3: Classify transient errors and hint at a retry

**SHOULD.**

- **Rule.** When a downstream call fails in a way that is likely to succeed on
  a repeat (connection reset, socket closed, connect timeout), say so in the
  error text and tell the caller it is safe to retry. If the tool is idempotent
  (A2), retry boundedly inside the server before failing: a fixed small number
  of attempts with backoff, and no retry of a non-idempotent write.
- **Why.** An agent cannot tell a flapping connection from a real failure
  without that sentence. It either gives up on a recoverable call or retries
  an unrecoverable one.
- **Verify.** Reading, plus a test that injects a connection failure into the
  server's downstream client and checks the result text and `isError`.
- **Spec.** Platform-specific. The spec leaves retry policy to implementations.
- **In this repo.** The broker classifies its own broker-to-backend dial
  failures as `error_class=transient_connection`
  (`broker/src/af_mcp_broker/backend_errors.py`), scoped to connect failures,
  mid-exchange socket errors and closed connections. An HTTP 5xx or a read
  timeout on an established connection stays `backend_error`. ami-mcp is an
  example of a bounded automatic retry; rucio-mcp and servicex-mcp classify the
  error and hint at a retry.

### E4: Use protocol errors only for protocol problems

**MUST.**

- **Rule.** Return a JSON-RPC error for an unknown tool or a malformed request.
  Return a tool result with `isError: true` for everything the tool itself can
  report: a failed lookup, a refused operation, a downstream outage, bad
  argument values that passed schema validation.
- **Why.** The spec's own split is that protocol errors are ones the model is
  unlikely to fix, and tool errors are ones it can act on. A JSON-RPC error for
  a recoverable failure hides the hint (E2) from the model, since clients
  surface it differently.
- **Verify.** Call a tool with a well-formed request that fails for a domain
  reason and confirm the response is a result, not a JSON-RPC `error`.
- **Spec.** [Error handling](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#error-handling).
- **In this repo.** No platform-specific implementation; the broker propagates
  both forms.

---

## 📋 Output size and long calls

### B1: Bound every result and paginate listings

**MUST.**

- **Rule.** A tool must have a ceiling on what it returns, whatever the
  caller asked for. A listing or search tool takes a `limit` (with a default
  and a maximum) and, where the result set can exceed it, a cursor or offset,
  and says in the result when it truncated and how to get the rest (`Showing 50
  results (offset=0). Pass offset=50 to see more.`). Cap the work as well as the
  output: paginate the upstream iterator, so that a 50-row page of a
  500,000-file container does not download the container. Enforce the cap in
  code and test it; a limit that is only documented is not a limit.
  `tools/list` itself paginates with `nextCursor` if the tool count warrants.
- **Why.** Truncation the model cannot see distorts what it believes;
  truncation it can see is the next tool call. Tool output goes into the model's
  context window, which is the real budget, not the server's willingness to send. An unbounded answer
  crowds out the reasoning that was meant to follow it, and the model reads a
  thousand rows no better than fifty. Past a few hundred rows the honest
  answer is a smaller question.
- **Verify.** Mechanical: tools whose names begin `list_`, `search_`,
  `query_` or `get_all` have a `limit`-like parameter (`limit`, `max_results`,
  `page_size`, `cursor`, `offset`). With `--call --max-bytes N`, the result
  size is checked. Reading for the truncation note.
- **Spec.** [Pagination](https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/pagination)
  covers `nextCursor` on list operations. A tool result ceiling is not
  specified.
- **In this repo.** ServiceX's facility-wide transform listing is the
  reference case: `GET /servicex/transformation` returns every user's full
  records with no pagination, so the reference deployment excludes the tool
  that wraps it at the gateway (see P4). golang-htcondor clamps every listing
  to a maximum in `webapi/mcpserver/tool_limits.go` and appends a truncation
  note. rucio-mcp's `paginate_iter` pages the upstream iterator, not only the
  output.

### B2: Report progress and honour cancellation on long calls

**SHOULD.**

- **Rule.** A call that can run for more than a few seconds sends progress
  notifications when the request carries a `progressToken`, stops work when a
  cancellation notification arrives, and does not leave a half-done
  side effect when cancelled. For work that outlives a request, return a handle
  from a start tool and accept it in a status tool, as `servicex_submit_query`
  and `servicex_get_transform_status` do.
- **Why.** A client with no progress cannot tell a slow call from a stuck one
  and will time out or retry. Work that keeps running after a cancel burns
  facility resources for a caller that has gone.
- **Verify.** Reading for the `progressToken` handling and the cancellation
  path. With a streaming client, call the slowest read-only tool and watch for
  progress.
- **Spec.** [Progress](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/progress),
  [Cancellation](https://modelcontextprotocol.io/specification/2026-07-28/basic/patterns/cancellation),
  [Stateful tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#stateful-tools)
  (non-normative guidance on explicit handles).
- **In this repo.** In stateless mode progress and log notifications sent
  during a tool call are still delivered on that call's own response stream
  (`docs/architecture.md`, "`/mcp` transport mode"). **Not exercised by the
  platform:** cancellation forwarding from client through the broker to a
  backend has no test in this repo, so a backend's cancel handling is verified
  against the backend alone.

### B3: Protect shared backends from one caller

**SHOULD.**

- **Rule.** Bound how much one caller can ask of a shared downstream system at
  once: a per-caller concurrency limit (a semaphore) or rate limit in front of
  anything whose latency or lockout counters other users share (NFS, a Kerberos
  KDC, a schedd, an upstream with account lockout). Answer a refused call with a
  tool error that says to retry later (E3).
- **Why.** Agents loop and fan out. One caller's burst against a shared
  filesystem or a third party's lockout counter is felt by every other user.
- **Verify.** Reading for the limit, and a test that issues more concurrent calls
  than the bound and checks the excess waits or is refused.
- **Spec.** Platform-specific.
- **In this repo.** af-filesystem-mcp's per-user semaphore protects other tenants'
  NFS latency; krb5-token-service's rate limiter protects the upstream Kerberos
  service's account-lockout counter, not itself.

---

## 📋 Transport

### X1: Serve streamable HTTP statelessly

**MUST.**

- **Rule.** Expose the MCP endpoint over streamable HTTP and make every request
  self-contained. The gateway reaches backends over streamable HTTP only: the
  deprecated HTTP+SSE transport (replaced by streamable HTTP in spec revision
  2025-03-26) is refused at broker startup, so a server that exposes only a
  legacy `/sse` endpoint does not fit. Do not rely on a session id, on the
  `initialize` call having reached this process, or on state held between
  calls in process memory. A
  cache of per-caller data (a client, a result) is keyed by the verified
  identity, never by a session or connection alone.
  Where a feature needs state across calls (a transform, a server), return an
  explicit handle from a creation tool and accept it as an argument, as
  `servicex_submit_query` and `servicex_get_transform_status` do.
- **Why.** Stateless backends simplify the platform's logic and its upkeep: no
  session routing, no affinity, no session-lifetime handling, and any replica can
  serve any call. The broker's own `/mcp` runs stateless by default
  (`broker.mcpStatelessHttp: true`), and its chart load-balances requests across
  replicas with no session pinning. A backend that keeps per-connection state
  fails when consecutive calls reach different replicas, or when a proxy opens a
  fresh connection per call: with the SDK's stateful default and two replicas,
  a call that reaches the other replica fails with "Session terminated" or
  HTTP 404. A client cache keyed by session can serve one user's client to
  another.
  The MCP 2026-07-28 revision removed protocol sessions, so stateless is also
  the spec's default. The standalone GET SSE stream named next is a different
  thing from the legacy transport: it is an SSE response stream inside
  streamable HTTP. In stateless mode that stream is not available, so
  `notifications/tools/list_changed` and server-initiated sampling or
  elicitation do not reach the client. A backend that needs them cannot be
  onboarded as it is; redesign the feature around an explicit handle.
- **Verify.** Run the server with the transport's stateless option (for the
  Python SDKs, `stateless_http=True`), or run two replicas, then send a bare
  `tools/call` with `curl` without a prior `initialize` or session header and
  confirm it succeeds. `audit_tools.py --url ... --check-stateless` sends a
  bare `tools/list` in the same way and reports a non-200 answer. With `--url`,
  the audit also reports an endpoint that speaks only the legacy HTTP+SSE
  transport. Reading for
  module-level dicts keyed by session or connection, and for a legacy SSE app
  (`sse_app()`, `transport="sse"`, a `/sse` route, mcp-go `NewSSEServer`).
- **Spec.** [Transports](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports),
  [2025-03-26 changelog](https://modelcontextprotocol.io/specification/2025-03-26/changelog)
  (streamable HTTP replaces HTTP+SSE),
  [Stateful tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#stateful-tools):
  at this revision the protocol has no session, so a server cannot rely on
  implicit per-connection state.
- **In this repo.** [Architecture](architecture.md) ("`/mcp` transport mode
  and replica safety") and `broker.mcpStatelessHttp` in
  `charts/af-mcp-platform/values.yaml`. The broker warns at startup on a stateful
  aggregator with more than one replica (`broker/src/af_mcp_broker/app.py`).

### X2: Reject a bad bearer with HTTP 401 at the transport

**MUST.**

- **Rule.** Verify the bearer on every request before any tool runs, and answer
  an invalid or revoked token with HTTP 401. Do not return a rejection as a tool
  error inside a 200 response.
- **Why.** The broker learns that an `oauth21-direct` token was revoked only from
  a 401. A rejection hidden in a 200 keeps the broker serving the token, and the
  caller's catalog entry never shows `link_state: "rejected"`.
- **Verify.** Send a `tools/list` with `Authorization: Bearer invalid` and
  check the status code is 401. `audit_tools.py --url ... --check-401` sends
  that request and reports the status.
- **Spec.** [Authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization#error-handling)
  (error handling).
- **In this repo.** [Why a backend must answer a bad bearer with HTTP 401](#why-a-backend-must-answer-a-bad-bearer-with-http-401)
  and [Rejected `oauth21-direct` tokens](identity-providers.md#rejected-oauth21-direct-tokens).
  af-jupyterhub-mcp's `HubTokenVerifier` is the worked example.

### X3: Answer `tools/list` without a downstream call

**SHOULD.**

- **Rule.** `tools/list` is answered from the server's own registration, needs
  nothing but the broker identity token, and does not call the downstream service
  or depend on the caller's linked credentials. The list does not vary with
  hidden state.
- **Why.** The gateway has to enumerate a backend's tools before any user call.
  A backend that needs a per-user credential just to list makes the gateway mint
  one for the listing, and a tool list that depends on the caller cannot be
  shared safely between callers. A backend that is down should disappear from
  the list at the gateway, not fail inside `tools/list`.
- **Verify.** Stop the downstream service and call `tools/list` with a valid
  broker token: it must still return the full list.
- **Spec.** [Listing tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#listing-tools).
- **In this repo.** The aggregator's per-(user, service) tool-list cache and its
  handling of an unavailable backend ([Architecture](architecture.md)).

### X4: Design for the least capable client

**SHOULD.**

- **Rule.** Use standard transports (stdio for local use, which the gateway cannot
  reach, and streamable HTTP for anything it fronts) and standard OAuth
  or bearer auth, with no behaviour that depends on one client or provider. Do
  not add a fallback that only one client needs, and remove one when a different
  client breaks on it.
- **Why.** Clients differ: some have no OAuth discovery, and a fallback added
  for one client can break another. A design that needs a particular client
  does not travel across providers or facilities.
- **Verify.** Run the audit script, then connect with at least one client other
  than the one you developed against and list and call a tool.
- **Spec.** [Transports](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports),
  [Authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization).
- **In this repo.** The gateway issues personal access tokens for clients
  without OAuth discovery, and serves no client-specific OAuth metadata
  fallback.

### X5: Treat downstream endpoints as changing

**SHOULD.**

- **Rule.** Set an explicit timeout on every downstream call. Re-resolve a
  downstream address after a connection failure rather than pinning the one
  found at startup, or fail the readiness probe so the orchestrator restarts the
  pod. Readiness reflects the server's own health, never the upstream's.
- **Why.** A server that resolves a downstream address once, at startup, fails
  every call after the downstream restarts on a new address, until its pod is
  restarted. An upstream outage that fails readiness takes the whole backend,
  including calls that still work, out of rotation.
- **Verify.** Restart the downstream service under a running server and check the
  next call succeeds without a pod restart.
- **Spec.** Platform-specific.
- **In this repo.** E3 covers what the caller sees; this item covers whether the
  server recovers by itself.

---

## What a backend receives and may trust

What the broker sends an AF-native backend, how the backend verifies it,
and how it redeems a credential through the broker.

### 📋 The token format — an internal protocol

Broker-issued JWTs are **identity assertions, nothing more** (in the style of
SPIFFE: one documented format that every AF-native backend consumes). RS256,
signed by the broker's own key. Lifetime: `BROKER_TOKEN_TTL_SECONDS` (chart
`broker.identityToken.ttlSeconds`), default 600 s. The broker accepts any value
of at least 1 s; keep it above 300 s, the minimum remaining lifetime the
credential cache requires before it serves a cached token, or every call mints
a new token.

| Claim      | Required | Value |
|------------|----------|-------|
| `iss`      | yes      | The broker issuer URL — `BROKER_TOKEN_ISSUER`. The chart sets it to `broker.identityToken.issuer`, or `https://<hosts.mcp>` when that is empty (the broker itself falls back to `BROKER_PUBLIC_ORIGIN`, which the chart never relies on). Consumers verify `iss` against the origin serving `/.well-known/jwks.json`, the MCP host. |
| `sub`      | yes      | The principal's subject (Keycloak `sub`) |
| `aud`      | yes      | The service's `effective_audience` — its `ServiceSpec.audience` if set, else its `name` — consumers **MUST reject** tokens whose `aud` is not exactly themselves |
| `exp` / `iat` | yes   | Mint time and mint time + TTL |
| `jti`      | yes      | Unique per token (uuid4) |
| `rid`      | optional | The `request_id` of the client request the token was minted for (tool calls and tool listings). A request identifier, not an authorization claim: the redeem call a backend later makes with this token is logged with it as `parent_request_id`. Verifiers may ignore it |
| `uid` / `gid` / `unixname` | optional | POSIX identity from the directory-backed `Principal` (the same source x509 minting uses — never a token claim), included **only** for services that set `requires_posix` |

**Deliberately absent: permissions, groups, or any authorization claim.**
Authorization is an attribute of the principal, decided per-call by the
broker's entitlement check (see
[Authorization is an attribute of the principal, not the token](auth.md#authorization-is-an-attribute-of-the-principal-not-the-token)
and U5). A backend uses the token to answer "who is this, as the broker
vouches", nothing else. The token does not show that the request came through
`/mcp`, or that the broker authorized a particular tool: see
[When gateway authorization is enough](#when-gateway-authorization-is-enough).

Consumers verify against the broker's JWKS at
`GET /.well-known/jwks.json` (public, unauthenticated, served next to the
other well-known documents and routed by the same ingress) with any
standard JWT library: select the key by the token header's `kid`, then
check signature, `iss`, `aud`, and `exp`. `kid` is the RFC 7638 JWK
thumbprint of the key, so it is stable across replicas and restarts with
no coordination. This also lets services like HTCondor trust the broker as
a token issuer directly via their native token auth (SCITOKENS issuer
config) — no Keycloak in the path.

For example,
[condor-token-service](https://github.com/maniaclab/condor-token-service)
verifies `aud=condor-token-service` against this JWKS.

### 📋 Headers and `_meta` a backend receives

Besides the MCP message itself (for a call, the tool name and its arguments)
and the headers of the streamable HTTP transport, a request from the gateway to
a backend carries the items below. No HTTP header of the client's request,
including its `Authorization` and `traceparent`, is forwarded.

| Item | Set by | Content |
|------|--------|---------|
| `Authorization: Bearer` | the broker | Depends on the service's `auth_type`. `x509`, `krb5`, `servicex`: a broker identity token for this service, which the backend redeems ([Redeeming credentials](#redeeming-credentials)). `bearer` (the default): the credential the broker minted for the service's target — a broker identity token for an AF-native backend, or a token the broker holds or obtains for the caller at an external system (never the client's own bearer). `none`: no `Authorization` header. |
| `X-Request-ID` | the broker | The broker's own `request_id` for the client request. It replaces any value set earlier, so it is never the client's (L1). |
| `_meta.traceparent`, `_meta.tracestate` | the broker, or the client | The broker's span when it traces the call. When it does not, the client's values, unchanged (L4). |
| every other `_meta` key | the client | Forwarded verbatim (for example `progressToken`). Only the keys that describe the client's own connection are dropped: protocol version, client information and client capabilities (U8). |

Only the token is an authentication input, and only after the checks in U2.

### 📖 Why a backend must answer a bad bearer with HTTP 401

The broker learns that an `oauth21-direct` token was revoked only when the
MCP server it was sent to answers **HTTP 401**. A rejection reported as a tool
error inside a 200 response is invisible to the broker, which then keeps
serving the token. So a backend verifies the bearer at the transport, before
any tool runs (X2): for example, it passes a `token_verifier` that checks the
token against the authorization server, the way af-jupyterhub-mcp's
`HubTokenVerifier` checks `/hub/api/user`.

This matters most for an authorization server whose tokens never expire and
that issues no refresh token, such as Indico or a GitHub OAuth App. Its token
response leaves out `expires_in`, and the broker serves the token until a
backend rejects it. The caller's catalog entry then reads `link_required` with
`link_state: "rejected"` until they re-link. See
[Rejected `oauth21-direct` tokens](identity-providers.md#rejected-oauth21-direct-tokens).

### 📋 Redeeming credentials

A backend with `auth_type` `x509`, `krb5` or `servicex` receives a broker
identity token, not the credential. It pulls the credential from the broker
with that token. The three routes share one contract (the routes are in
`broker/src/af_mcp_broker/api/credentials.py`, the redeem flows in
`broker/src/af_mcp_broker/credentials/redeem.py`):

- They are on the backend-facing router, not the Keycloak-gated one. The
  bearer is the broker identity token the backend received or, when credmon is
  enabled, a credmon top token ([The AP credmon](#the-ap-credmon)); never a
  Keycloak token.
- The token's subject is checked again at every redeem, never from the
  token's claims: the subject must still be enabled in Keycloak and still be a
  platform member (`broker.accessGroups`), resolved through the principal
  cache like every other request. A user who is disabled, deleted or removed
  from the access groups stops redeeming within one principal-cache refresh
  (`PRINCIPAL_CACHE_REFRESH_SECONDS`), even with a token that has not
  expired.
- The token's `aud` (the service's `effective_audience`) must map to a
  configured target of that kind. The map is by audience, so a service whose
  `audience` differs from its target name still resolves. A credmon top token's
  `aud` is `af-credmon/<kind>`, which maps to the first configured target of
  that kind.
- Every release, and every refusal for a wrong audience, writes an audit record
  that names the subject and target and never the credential. The redeem's log
  lines carry the minting call's id as `parent_request_id` (from the token's
  `rid`).
- A stored credential with less than 900 seconds (15 minutes) left is
  renewed before it is released: the x509 proxy is minted again with the stored
  passphrase, the Kerberos ticket is renewed or minted again from a linked
  keytab, and the ServiceX token is redeemed again from the stored refresh
  token. When that is not possible, the stored credential is released while it
  is still valid, and the broker logs `credential_redeem.stored_released` with a
  `reason`: `not_renewable` at `info` when there is nothing to renew from,
  `unlinked` at `warning` when the stored passphrase, refresh token or keytab
  was rejected and the identity was unlinked (the user must link it again
  before the released credential expires), and `renewal_failed` at `warning`
  for any other failure. A caller that keeps the credential, such as the AP
  credmon, therefore gets a fresh one before the old one expires.
- A credential is released once per request, over in-cluster TLS, to an
  authenticated backend target only. It is the one deliberate exception to
  "credentials never leave the broker". The backend keeps it for one call (U4).

| Route | Releases | Response fields | Audit action |
|-------|----------|-----------------|--------------|
| `POST /v1/credentials/x509/redeem` | The caller's VOMS proxy, minted by voms-token-service and stored in Vault | `pem`, `dn`, `voms_attributes`, `expires_at`, `remaining_seconds`, `nickname` | `x509_proxy_release` |
| `POST /v1/credentials/krb5/redeem` | The caller's Kerberos ticket; a ticket that cannot be renewed is released until it expires | `ccache_b64`, `principal`, `realm`, `expires_at`, `remaining_seconds`, `renew_until` (null when not renewable) | `krb5_ticket_release` |
| `POST /v1/credentials/servicex/redeem` | The caller's ServiceX access token, from Vault while it has at least 900 seconds left, otherwise redeemed from the stored refresh token | `access_token`, `expires_at`, `remaining_seconds` | `servicex_token_release` |

Responses a backend must handle:

| Status | Meaning |
|--------|---------|
| 401 | No bearer, the broker identity token is invalid or expired, or its subject is disabled or deleted in Keycloak. |
| 403 | The token's subject is not a platform member (`detail.error` is `not_a_platform_member`), or the token's `aud` is not a configured target of this kind (all three routes). A credmon top token gets 403 when credmon is not enabled. |
| 404 | The broker holds no credential to release for this caller; the detail says how the user links or renews it. |
| 422 | x509 only: voms-token-service rejected the automatic renewal of an expired proxy; the detail is relayed from it. |
| 502 | The broker could not renew or redeem the credential upstream (all three routes); retry later. |
| 503 | The broker has no identity-token signing key configured, or it cannot reach Keycloak to check the token's subject and has no recent answer cached; retry later. |

### 🔧 Example: the ami-mcp side of an x509 backend

Run ami-mcp in broker mode (its `broker` extra) against a service entry with
`auth_type: x509`, as in
[Worked example: an x509 backend (ami-mcp)](adding-a-service.md#worked-example-an-x509-backend-ami-mcp):

```bash
ami-mcp serve --transport http --auth broker \
    --broker-url   https://mcp.example.org \
    --audience     ami \
    --host 0.0.0.0 --port 8000
```

(`--broker-jwks-url` defaults to `BROKER_URL/.well-known/jwks.json`,
`--broker-issuer` to `BROKER_URL` — override if the issuer URL the broker
stamps differs from the URL ami-mcp reaches it at in-cluster.)

- Needs `af-credentials[mcp]` installed (the `broker` extra of ami-mcp).
- Holds NO credential of its own: no `X509_USER_PROXY`, no homes mount.
  `X509_CERT_DIR` is still required for pyAMI's TLS verification of
  atlas-ami.cern.ch (ship the grid CA bundle, e.g. conda-forge
  `ca-policy-lcg`).
- NetworkPolicy: ami-mcp needs egress to the broker (redeem + JWKS) and to
  atlas-ami.cern.ch:443; the broker's egress to ami-mcp is generated from the
  service `url` (declare the pods under `networkPolicy.egress.endpoints.<host>`,
  with `targetPort` when the Service port differs from the pod port).

### 📋 The AP credmon

The credmon is a long-running daemon on an HTCondor access point (AP), not an
MCP backend and not part of this repository. Its contract with the broker
(the top token, the redeem call and the `.use` files it writes) is in
[The AP credmon contract](credmon.md#the-ap-credmon-contract); the redeem
routes it calls are under [Redeeming credentials](#redeeming-credentials).

---

## 📋 Authentication and credentials

The platform's trust boundary: the broker authenticates the human, checks
authorization, and either forwards a credential for an external system or
issues an identity assertion for an AF-native backend. A backend is told who
the caller is, and nothing else. The full design is in
[Authentication](auth.md#federated-and-facility-native-backends); which
authorization decisions stay with the backend is in
[Authorization: three decisions](#authorization-three-decisions).

### U1: Trust only the broker identity token

**MUST.**

- **Rule.** An AF-native backend authenticates a caller only by the AF Broker
  Identity Token the broker sends in `Authorization: Bearer`. It does not
  accept a Keycloak JWT, a personal access token, a username or a shared secret
  from a caller it has not placed behind the broker. Never forward the received
  token to another service: exchange it for a credential minted for that
  service, or redeem one (U4).
- **Why.** The broker is where gateway authorization and audit happen. A
  second way in is a way around both (Z4), and the MCP specification forbids a
  server from passing the token it received on to a downstream API.
- **Verify.** Reading the auth wiring and every outbound HTTP call for the
  incoming `Authorization` header; then a request carrying a token signed by
  another key, or none, must fail with 401 (see X2).
- **Spec.** [Authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
  (the MCP server as an OAuth resource server).
- **In this repo.**
  [Federated and facility-native backends](auth.md#federated-and-facility-native-backends).
  A static shared secret gating the server (ami-mcp's `--auth shared-secret`)
  is for running the server outside the broker, not for a deployment behind
  it.

### U2: Validate signature, issuer, audience and expiry

**MUST.**

- **Rule.** Verify the token against the broker's JWKS at
  `GET /.well-known/jwks.json` (select the key by `kid`) and check signature,
  `iss`, `exp` and `aud`. Reject any token whose `aud` is not exactly this
  server's audience.
- **Why.** Without the `aud` check, a token minted for one backend is accepted
  by another. The `aud` is the service's `audience` field in `services.yaml`,
  which defaults to `name`. Renaming a service without setting `audience`
  changes the `aud`, and every backend that checks it then rejects the token.
- **Verify.** Present a validly signed token with a different `aud` and confirm
  HTTP 401. Present an expired one and confirm the same.
- **Spec.** [Token handling](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization#token-handling)
  and [Token requirements](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization#token-requirements)
  (a server MUST validate that a token was issued for it).
- **In this repo.** The claim table and the token lifetime setting are in
  [The token format](#the-token-format-an-internal-protocol).

### U3: Never accept raw user credentials as tool arguments

**MUST.**

- **Rule.** No tool takes a password, token, proxy or key as an argument,
  and no tool returns one in its result or in error text.
- **Why.** Tool arguments and results pass through the model, the client's
  logs and the audit trail. A credential there has left the credential boundary.
  LLM clients never hold raw credentials on this platform.
- **Verify.** Mechanical: flag parameters named like `password`, `token`,
  `secret`, `proxy`, `key`, `credential`; with `--call`, flag a result or error
  containing a PEM block or a JWT. Reading for the rest of the results.
- **Spec.** [Security considerations](https://modelcontextprotocol.io/specification/2026-07-28/server/tools#security-considerations)
  and [Token handling](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization#token-handling).
- **In this repo.** Users link credentials through the portal or
  `af_link_identity`, which returns a link and takes no secret. A tool that acts
  with the credential on the caller's behalf (brokered execution) is preferred
  to one that returns the credential, even redacted.

### U4: Redeem credentials through the broker

**MUST.**

- **Rule.** A backend that needs a grid or Kerberos credential on the caller's
  behalf calls back to the broker with its identity token:
  `POST /v1/credentials/x509/redeem` for a VOMS proxy,
  `POST /v1/credentials/krb5/redeem` for a Kerberos ticket, and
  `POST /v1/credentials/servicex/redeem` for a ServiceX access token. Hold the
  result for the one call,
  in a per-call temporary file, and delete it when the call finishes. Do not
  persist it or log it. A server holds no secrets of its own; long-lived
  secrets live in a vault behind the broker, and each root secret has one
  service that touches it.
- **Why.** The broker is where credentials are minted, renewed, stored and
  audited. The redeem routes are the deliberate, audited exception to "the PEM
  never leaves the broker", scoped to authenticated backend targets and released
  once per request.
- **Verify.** Reading for any other credential source (environment variables,
  files in the user's home, shared service accounts). A test that the temporary
  file is deleted after a successful call and after a failed one. A
  deployment's audit log shows an `x509_proxy_release`, `krb5_ticket_release`
  or `servicex_token_release` record for each redeem.
- **Spec.** Platform-specific.
- **In this repo.** [Authentication](auth.md) (the x509 redeem flow),
  [Redeeming credentials](#redeeming-credentials),
  `broker/src/af_mcp_broker/api/credentials.py` and
  `broker/src/af_mcp_broker/credentials/redeem.py`. ami-mcp is the
  example: its `BrokerProxyClientFactory` (`src/ami_mcp/auth/broker.py`)
  redeems per call.

### U5: Take no authorization decision from the token

**MUST.**

- **Rule.** Do not read permissions, groups or roles from the broker token, and
  do not add them. Use the token for subject, audience, expiry and, when the
  service declares `requires_posix`, the POSIX identity claims.
- **Why.** The token carries no authorization claim by design. Authorization is
  an attribute of the principal, decided per call by the broker. A backend that
  tests `token.permissions` has broken the design.
- **Verify.** Reading for any use of `groups`, `permissions` or `roles` claims
  after validation.
- **Spec.** Platform-specific.
- **In this repo.** `docs/auth.md`, "Authorization is an attribute of the
  principal, not the token".

### U6: Identity is ambient, never an argument

**MUST.**

- **Rule.** No tool takes a username, owner, uid or account that the caller
  could set to someone else. Derive the acting identity from the verified broker
  token (and the POSIX claims when `requires_posix`), and enforce it where the
  backend can: owner labels on a Kubernetes object, a kernel uid/gid on a
  subprocess, the nickname inside a redeemed proxy. State in the description
  that the caller is always the owner. No tool takes an argument that claims a
  privilege or picks the acting user either (`is_admin`, `role`, `as_user`,
  `on_behalf_of`): the gateway authorizes a tool by its name, not by its
  arguments. A parameter that selects another user's data on a cross-user tool
  names a target, not the actor; Z3 says when such a tool may exist.
- **Why.** A model-supplied value can be hallucinated or injected. A schema with
  no owner parameter cannot express "read bob's files", so the whole class of
  mistake is unrepresentable. Do not expose dangerous parameters; derive them
  from verified identity.
- **Verify.** Mechanical lead: parameters named `user`, `username`, `owner`,
  `uid`, `gid` or `unixname`, and privilege names such as `is_admin`, `role`,
  `as_user` or `on_behalf_of`, are reported. Reading for any parameter that
  selects whose data a tool touches.
- **Spec.** Platform-specific.
- **In this repo.** `create_jupyter_server` in af-jupyterhub-mcp takes no owner:
  the server belongs to the user the verified token names. af-filesystem-mcp
  runs a setuid subprocess so the kernel enforces it. A resource name that is not the caller (a Rucio
  `account` on a read) is a case for the reader to confirm, not an automatic
  pass.

### U7: Cache the broker JWKS

**SHOULD.**

- **Rule.** Fetch the broker's JWKS (`GET /.well-known/jwks.json`) once and
  verify tokens from memory. Refetch when a TTL lapses (an hour is a sound
  default), and early only when a token names a `kid` the cache does not hold,
  which is what a key rotation looks like. Rate-limit that early refetch (once
  per 30 seconds is enough) so a forged `kid` cannot turn every request into a
  fetch, and keep serving the keys already held when a refetch fails.
- **Why.** A verifier that fetches the key set per request adds a round trip to
  every call and makes verification depend on the broker's public endpoint being
  up. The `kid` is the RFC 7638 thumbprint of the key, stable across replicas and
  restarts, so a cache entry stays right until the broker rotates its key.
- **Verify.** Send several valid requests and count the fetches of the JWKS URL
  (the broker's access log, or a stub endpoint): one. Send a token with an
  unknown `kid` repeatedly and check the fetches stay bounded.
- **Spec.** Platform-specific. The authorization spec leaves key retrieval to
  the implementation.
- **In this repo.** `JwksCache` in the skill's reference server
  (`skills/af-mcp-builder/references/example-server/shelf_mcp/auth.py`). The
  token format is in [The token format](#the-token-format-an-internal-protocol).

### U8: Treat `_meta` as caller-supplied

**MUST.**

- **Rule.** Take no identity, authorization or audit decision from the
  `_meta` object of a request. Every key in it may have been set by the client,
  including `traceparent` and `tracestate`. The caller's identity comes only
  from the verified bearer token (U1, U2), and the request id only from the
  `X-Request-ID` header (L1). Read `_meta` only for what the specification
  defines it for, such as a `progressToken` (B2) or trace context (L4).
- **Why.** The gateway forwards the client's request `_meta` to the backend
  verbatim. It drops only the keys that describe the client's own connection
  (protocol version, client information, client capabilities), and replaces
  `traceparent` and `tracestate` only when it is tracing the call itself. A
  key such as `user` or `groups` in `_meta` is whatever the client wrote there,
  and the gateway does not check it.
- **Verify.** Reading for every read of the request's `_meta` (in Python,
  `ctx.request_context.meta`; in fastmcp, `Context` metadata). Then send a
  `tools/call` with `_meta` set to `{"user": "someone-else"}` and confirm the
  tool acts as the token's `sub`.
- **Spec.** Platform-specific. The specification defines
  [`_meta`](https://modelcontextprotocol.io/specification/2026-07-28/basic#_meta)
  as metadata attached to a message and does not authenticate it.
- **In this repo.** The forwarding is fastmcp's proxy behaviour, which the
  aggregator uses unchanged (`broker/src/af_mcp_broker/mcp/aggregator.py`).
  [Headers and `_meta` a backend receives](#headers-and-_meta-a-backend-receives)
  lists everything the gateway sends.

---

## Authorization: three decisions

This part is for developers of a backend, and for operators who register one.
It separates three questions that the rest of the guide answers in different
places, and says which component answers each.

### 📖 Identity, gateway authorization and downstream authorization

A tool call on this platform passes three separate checks. Each one answers a
different question, and each one has its own authority.

1. **Authentication and identity: who is the caller?** Keycloak authenticates
   the user. The broker validates the user's Keycloak JWT or gateway personal
   access token (PAT) and resolves the principal (subject, groups, POSIX
   identity) from the directory. A backend learns the caller's identity only
   from the credential the broker sends it (U1, U2): a broker identity token,
   or a credential for an external system that names the user there. It never
   learns it from a tool argument (U6) or from `_meta` (U8).
2. **Gateway authorization: may this user call this tool at all?** The broker
   maps the principal's groups to permissions (`policy.yaml`
   `group_permissions`), restricts them by a permission PAT's grant when there
   is one, and compares them with the tool's `required_permission` in
   `services.yaml`. This decision is about access to a capability of the
   gateway. It says nothing about whether the operation will succeed.
3. **Downstream authorization: may this user do this operation on this
   resource?** Rucio, GitLab, Kubernetes, HTCondor and similar services have
   their own accounts, roles and access lists. They decide, from the user's
   delegated credential, whether the user may delete this dataset, push to this
   repository or remove this job. The downstream service stays authoritative
   for its own resources.

A user needs a yes from both authorization decisions. The two decisions are
independent:

- A downstream permission does not make a tool callable. A user whom Rucio
  allows to delete a dataset still cannot call the delete tool when the
  gateway's policy does not grant its permission.
- A gateway permission does not grant anything downstream. A user who may call
  the delete tool still receives Rucio's refusal for a dataset Rucio does not
  let them delete.

The rule that follows:

> The gateway decides whether a user may invoke an MCP capability. The
> downstream service decides whether that user's delegated identity may perform
> the specific operation on the specific resource. The MCP server preserves the
> identity, enforces the ownership rules for data it holds itself, and respects
> the boundary through which gateway authorization is enforced.

The credentials involved have different purposes, and none of them stands in
for another:

| Credential | Held by | Proves | Used for |
|------------|---------|--------|----------|
| Keycloak JWT | the user's client (portal, `/v1` callers) | the user signed in to the facility | authenticating to the broker |
| Gateway PAT (`mcp_pat_…`) | the user's MCP client | which user it belongs to; a permission PAT also carries a grant that can only restrict | authenticating to `/mcp`; never sent to a backend |
| Broker identity token | sent by the broker to one backend (`aud`) | the broker vouches for `sub` (and POSIX identity when `requires_posix`) | the backend's identity check (U1, U2) and the redeem routes (U4); never a permission |
| Delegated downstream credential (brokered IAM token, `oauth21-direct` token, VOMS proxy, Kerberos ticket, ServiceX token) | the broker, which sends or releases it for one call | the user's identity at the downstream service | the downstream service's own authorization of the operation |

The PAT's permissions authorize gateway capabilities; the delegated
credential carries the user's identity and rights at the downstream service.
Neither reaches the other's decision.

### 📖 Example: deleting a Rucio dataset

This example is for backend developers and operators. A facility exposes a
Rucio backend with a destructive tool, `rucio_delete_dataset(dataset_scope,
dataset_name)`. The tool name is illustrative; the same flow holds for any
write tool of any service.

```text
user's MCP client
  |  credential 1: gateway PAT (or Keycloak JWT)
  v
broker  -- authenticates the user, resolves groups from the directory
  |
  |  DECISION 1 (gateway): may this user call rucio_delete_dataset?
  |    groups -> policy.yaml group_permissions -> permissions (∩ PAT grant)
  |    required_permission for delete_dataset in services.yaml: manage_data
  |    no  -> "Authorization denied: ..." ; Rucio is never contacted,
  |           no credential is minted, audit outcome "denied"
  |
  |  credential 2: the user's Rucio credential, obtained by the broker
  |    (brokered IAM token for auth_type bearer, or a broker identity token
  |     the backend redeems for the user's VOMS proxy for auth_type x509)
  v
rucio backend  -- verifies credential 2, acts as the user, holds no policy
  |  credential 2 (or the redeemed proxy)
  v
Rucio
  |  DECISION 2 (downstream): may this account delete this dataset?
  |    no  -> Rucio's refusal, returned to the user as a tool error
  v
dataset deleted
```

The operator sets up decision 1 with configuration only. The service entry
gates the write tool more strictly than the reads, keyed by native tool names:

```yaml
# services.yaml (excerpt)
- name: rucio
  prefix: rucio
  required_permission:
    __default__: read_data
    delete_dataset: manage_data
```

```yaml
# policy.yaml (excerpt; the group name is an example)
group_permissions:
  data-managers: [read_data, manage_data]
```

The same permission can gate destructive tools of several services, so a
facility states its rule for destructive capabilities once, not in each
backend.

What each side does not do:

- The gateway does not reproduce Rucio's dataset-level rules (scopes, account
  ownership, rule locks). It cannot see them, and a copy would drift from
  Rucio's own.
- Rucio is not expected to know the facility's policy for which users may run
  destructive operations through an agent. That policy is the facility's, and
  it applies across services.
- The backend does neither. It verifies the credential it receives, calls
  Rucio as the user, and passes Rucio's answer back (Z1, Z2).

### 📋 Who is responsible for what

The **Status** column says where the guarantee comes from: **Platform** (the
broker enforces it in every deployment), **Deployment** (it holds when the
operator configures it), **Backend** (the backend's own code), or **Not
available** (no mechanism exists today).

| Responsibility | Authoritative component | What the backend implements or assumes | Status |
|----------------|-------------------------|----------------------------------------|--------|
| User authentication | Keycloak; the broker validates the JWT or PAT on every `/v1` and `/mcp` request | Nothing. It never authenticates users itself | Platform |
| Establishing the caller's identity | The broker: the principal from the directory, stated in the broker identity token's `sub` (and POSIX claims) | Verify the token (U1, U2); take the actor from it. A service with `auth_type: none` receives no identity and cannot act per user | Platform |
| Gateway PAT validation | The broker (`/mcp` only; `/v1` accepts JWTs only) | Nothing. A PAT never reaches a backend | Platform |
| Gateway permission check | The broker's `AuthorizationMiddleware`, on every `tools/call`, per tool (`required_permission`, including the dict form), and on every `resources/read` and `prompts/get`, against the dict's `__resource__` or `__prompt__`, else the service's default permission; before any credential is minted; `exclude_tools` names are refused at resolution | Nothing; do not duplicate it (Z1). Listing filters are presentation, not the check | Platform |
| Group-to-permission mapping | `policy.yaml` `group_permissions`, groups from the directory, intersected with a permission PAT's grant | Nothing. The backend never sees groups or permissions (U5) | Deployment |
| Delegated credential acquisition | The broker's credential providers: stored brokered token, `oauth21-direct`, `broker-issued`, and the redeem routes for x509, Kerberos and ServiceX | Use the credential the broker sends, or redeem per call (U4); never substitute another (Z2) | Platform; the user links the identity once |
| Downstream authentication | The downstream service, against the delegated credential | Present the caller's credential (Z2) | Downstream service |
| Downstream resource authorization | The downstream service | Pass its refusal through as a tool error; do not reimplement or pre-empt it (Z1) | Downstream service |
| Ownership of data the backend holds | The backend | Scope every read and write to the verified actor (Z3) | Backend |
| Privileged cross-user operations | The gateway gates a separate tool with its own permission; the backend serves it only behind a boundary callers cannot bypass (Z3, Z4) | Ingress from the broker only; the token check still applies | Deployment (network isolation). A per-call authorization assertion a backend could verify is Not available |
| Audit and attribution | The broker writes one audit record per `tools/call`, `resources/read` and `prompts/get` (subject, permission, outcome, `permission_grant`, `token_id`, `request_id`); the downstream service records the operation under the user's own identity | Log `subject` and `request_id` (L1, L2); never act under a shared identity that would erase the attribution (Z2) | Platform; Backend for its own log |

### 📖 When gateway authorization is enough

This section is for backend developers and operators deciding whether a
backend must check anything beyond the caller's identity. The broker's
permission check runs on every `tools/call`, not only when it builds
`tools/list`. A caller who never saw a tool and calls it by name is checked the
same way. So for every call that goes through the broker, the gateway decision
holds. The question is whether every call that reaches the backend went
through the broker.

What a backend can learn from the request does not answer that question:

- A **broker identity token** shows that the broker vouched for the subject,
  for this audience, recently. It does not show that a `tools/call` was
  authorized: the broker also mints one for listings, and the token names no
  tool. No `/v1` route hands one to a caller, but a token that leaks stays
  valid for every tool of its audience until it expires
  (`BROKER_TOKEN_TTL_SECONDS`, 10 minutes by default).
- A **token for an external system** (a brokered IAM token, an `oauth21-direct`
  token) shows only that the external system issued it to the user.
- A service with **`auth_type: none`** receives no identity at all.

The answer therefore depends on what authority the backend exercises.

**The backend acts only with the caller's own delegated credential.** This
covers bearer services that forward the user's own token and services that
redeem the user's own proxy, ticket or token (`trust_tier: user-tier`). A
caller who reaches such a backend without the gateway can do nothing their own
credential does not already allow; they could do the same with the service's
own client and the same credential. The gateway permission is then a policy on
what agents may do through the gateway, not a privilege boundary, and the
backend needs no further check. Restricting the backend's ingress to the
broker is still recommended, so that every call appears in the broker's audit
log.

**The backend exercises authority the caller does not hold.** This covers a
service account or other facility credential (`service-tier`), a service with
`auth_type: none` that reaches shared infrastructure, cross-user operations on
data the backend stores, and administrative views. The gateway permission is
then the only thing between an ordinary user and that authority, and it holds
only if the backend cannot be reached except through the broker (Z4):

- A Kubernetes NetworkPolicy admits ingress to the backend's MCP port from the
  broker's pods only: its replicas (`app.kubernetes.io/component: broker`) and
  its CronJob pods (`broker-job`), such as the credmon sync and the daily
  report, which run the broker's image with its Secrets.
- No Ingress, Route, LoadBalancer or NodePort exposes the MCP port.
- The backend still verifies the broker identity token (U1, U2), which keeps a
  request from another workload in the cluster from being taken for the
  broker's.

```yaml
# NetworkPolicy for a backend whose authority exceeds the caller's own.
# The broker's replicas and CronJob pods carry these labels in the
# af-mcp-platform chart; the jobs use their own component so the broker
# Service never routes to them.
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: feedback-mcp
  namespace: mcp
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: feedback-mcp
  policyTypes: [Ingress]
  ingress:
    - from:
        - podSelector:
            matchLabels:
              app.kubernetes.io/name: af-mcp-platform
            matchExpressions:
              - key: app.kubernetes.io/component
                operator: In
                values: [broker, broker-job]
      ports:
        - protocol: TCP
          port: 8000
```

The chart's `networkPolicy` values cover the broker and portal pods only. Each
backend's policy is deployed with the backend.

Two things do not establish the boundary: an `admin` or `groups` claim in the
broker identity token (the token carries none by design, U5, and a claim
copied into it would be as stale as the token is long-lived), and a check that
the request carries any valid broker token (see above). When network isolation
cannot be guaranteed, the backend does not offer the privileged operation, or
it takes the decision from an authority of its own (Z3). A broker-signed
assertion bound to one authorized call (service, tool, subject, a short
lifetime, a token type distinct from the identity token, never released
through `/v1`) would let a backend verify the gateway decision itself. The
platform does not issue one today.

Resources, resource templates and prompts get the same gateway check, with one
difference: a dict-form `required_permission` maps tool names, so a
`resources/read` requires the dict's `__resource__` and a `prompts/get` its
`__prompt__`; without that key, both require the service's default permission
(the plain `required_permission`, or the dict's `__default__`). A dict with
neither key denies every resource or prompt of the service, and a caller who
holds only a per-tool permission is neither listed nor allowed to read them.
This applies to `auth_type: none` services too, and every read is audited. The
keys set one permission for all of a service's resources, or all of its
prompts. When one resource or prompt needs a narrower permission than the
others, expose it through a tool instead, which can carry its own key.

### 📖 User-scoped and privileged operations

This section is for developers of a backend that stores data of its own on
behalf of users. The example is a feedback server, prefix `feedback`, that
keeps reports in its own database. An ordinary user sees only their own
reports; a triager reads and updates everyone's.

The ordinary tools take no user argument. The backend takes the actor from the
verified token and scopes every query to it:

| Tool | Behaviour |
|------|-----------|
| `submit_feedback(summary, body)` | Stores the report with `reporter` set to the token's `sub` |
| `list_feedback(status, limit, cursor)` | Lists only reports whose `reporter` is the caller |
| `get_feedback(feedback_id)` | Returns the report if its `reporter` is the caller; otherwise the same "not found" error as for an id that does not exist, so the result does not reveal that the report exists |
| `update_feedback(feedback_id, ...)` | Same ownership check as `get_feedback` |

Triage is cross-user, so it is a separate set of tools, each gated by its own
permission:

| Tool | Behaviour |
|------|-----------|
| `list_all_feedback(reporter, status, limit, cursor)` | Lists any user's reports; `reporter` is an optional filter, a target, not the actor |
| `get_any_feedback(feedback_id)` | Returns any report |
| `set_feedback_status(feedback_id, status)` | Changes any report's status; the backend logs the actor (`subject`) and the report's reporter |

```yaml
# services.yaml (excerpt)
- name: feedback
  prefix: feedback
  trust_tier: service-tier
  required_permission:
    __default__: report_feedback
    list_all_feedback: triage_feedback
    get_any_feedback: triage_feedback
    set_feedback_status: triage_feedback
```

```yaml
# policy.yaml (excerpt; the group name is an example)
custom_permissions:
  report_feedback: state_change
  triage_feedback: state_change
group_permissions:
  __authenticated__: [report_feedback]
  feedback-triagers: [triage_feedback]
```

Why separate tools, and not one `list_feedback(reporter=...)`:

- The gateway authorizes by tool name. It does not inspect arguments, so it
  cannot allow `list_feedback` for one's own reports and refuse it for someone
  else's. One shared tool would have to be open to everyone (then the backend
  alone decides who may name another reporter) or gated by the triage
  permission (then ordinary users lose their own listing).
- The backend cannot make that decision itself from the token: the token
  carries no groups or permissions (U5), and a backend that hard-codes a
  Keycloak group duplicates the facility's policy where no one maintains it.

The names say what the tools do, not who may call them; an `admin_` prefix
adds nothing the permission does not already state. Separate tools are a
consequence of where the decision is made, not a naming convention.

The triage tools give the backend authority beyond the caller's own, so they
need the boundary in Z4: ingress from the broker only. Without it, anyone who
reaches the backend with a valid broker identity token for its audience, such
as a leaked one, could call `list_all_feedback` without `triage_feedback`,
because the token names no tool.

A shared tool is the right design when the authority lives outside the
gateway: when the backend, or the downstream service, keeps its own
authoritative record of who may see what. A GitLab backend calls GitLab with
the user's own token, and GitLab's project roles decide what the user sees;
the backend needs no triage tool. A feedback backend that keeps its own list of
triager subjects can do the same, at the cost of a second place where triagers
are managed. Either way, the decision uses the verified identity, never an
argument or `_meta`.

### 📋 Test scenarios

These are the cases a backend's tests and an operator's acceptance checks
cover. "Broker" rows are already enforced by the broker and are checked once
per deployment; "Backend" rows are the backend's own tests.

| # | Scenario | Decided by | Expected result |
|---|----------|------------|-----------------|
| 1 | A user with `read_data` calls a read-only Rucio tool | Broker, then Rucio | The broker allows the call; the backend calls Rucio with the user's credential; Rucio answers; the result is returned |
| 2 | A user without `manage_data` calls `rucio_delete_dataset` | Broker | A tool error starting `Authorization denied: target 'rucio' requires permission 'manage_data'`, followed by the groups that grant it when there are any; an audit record with outcome `denied`; no credential minted, nothing sent to the backend |
| 3 | A user with `manage_data` deletes a dataset Rucio does not let them delete | Rucio | The broker allows and audits the call; the backend returns `isError: true` with a permission-denied category that names Rucio as the source and is not retried (Z1, E2, E3) |
| 4 | A user with `manage_data` deletes a dataset Rucio lets them delete | Broker, then Rucio | Success; Rucio records the deletion under the user's own account |
| 5 | An ordinary user calls `feedback_get_feedback` with another user's report id | Backend | The same "not found" error as for an unknown id; nothing of the report returned (Z3) |
| 6 | A triager calls `feedback_list_all_feedback(reporter="someone")` | Broker, then backend | The broker allows it for `triage_feedback`; the backend returns that reporter's reports and logs the triager as `subject` |
| 7 | A caller sends a request to the backend's address directly, with or without a broker identity token | Network, then backend | From anywhere but the broker pods, the connection is refused or times out (Z4). Without a valid token for this audience, HTTP 401 (X2) |
| 8 | A caller adds `reporter`, `as_user` or `is_admin` to an ordinary tool's arguments, or `{"user": "someone-else"}` to `_meta` | Backend | The extra argument is rejected by the input schema or has no effect; the tool acts as the token's `sub` (U6, U8) |
| 9 | An authorization input is unavailable: the JWKS cannot be fetched and no key is cached, the redeem route answers 502, the ownership lookup fails | Backend | HTTP 401, or a tool error; never an unfiltered result, an anonymous call or a fallback credential (Z5) |
| 10 | The downstream credential represents a service account instead of the user | Backend | A test calls the service's identity endpoint (for Rucio, `whoami`) through the gateway as two different users and asserts two different identities (Z2) |
| 11 | A user without the permission a service's resources or prompts require (`__resource__` or `__prompt__`, else the default) reads one of its resources by URI, or gets one of its prompts by name | Broker | The resource or prompt is absent from the user's listing; the request fails with `Authorization denied: target '<service>' requires permission '<permission>'`; an audit record with action `resources/read` or `prompts/get` and outcome `denied`; nothing sent to the backend |

---

## 📋 Authorization rules

The rules that follow from
[Authorization: three decisions](#authorization-three-decisions). They extend
U1 to U8 and replace none of them.

### Z1: Keep gateway and downstream authorization separate

**MUST.**

- **Rule.** Do not implement the gateway's capability policy in the backend:
  no group or permission checks, no hard-coded administrator group, no list of
  which users may call which tool. Do not implement the downstream service's
  resource authorization either, and do not skip it because the gateway
  allowed the call: call the downstream service as the user and let it decide.
  Return its refusal as a tool error (`isError: true`) with a stable
  permission-denied category and a next step (E2), and do not retry it (E3).
- **Why.** Each decision has one authority. The gateway cannot see a
  downstream service's resource rules, the downstream service does not know
  the facility's policy for agents, and a copy of either drifts from the
  original. A backend with its own permission table also creates a second
  place an operator must change.
- **Verify.** Reading for any check on groups, roles or permissions, and for
  any condition that decides whether to call the downstream service from the
  user's rights there. Scenario 3 in
  [Test scenarios](#test-scenarios): a downstream refusal arrives as a tool
  error that names the downstream service.
- **Spec.** Platform-specific.
- **In this repo.** `required_permission` (including its dict form) in
  [Adding a Service](adding-a-service.md); `policy.yaml` in
  [Authentication](auth.md#authorization-is-an-attribute-of-the-principal-not-the-token).

### Z2: Act downstream as the caller

**MUST.**

- **Rule.** Call the downstream service with the caller's delegated
  credential: the one the broker sent, or the one redeemed with the broker
  identity token (U4). Never substitute a service account, an administrator
  credential or another user's credential, and never fall back to one when the
  caller's credential is missing, expired or refused. A design in which the
  backend acts with its own credential is a different service: it declares
  `trust_tier: service-tier`, says so in its documentation, scopes every
  operation to the verified actor itself (Z3) and needs the boundary in Z4.
- **Why.** The downstream service authorizes whoever the credential names. A
  substituted privileged credential silently replaces the user's rights with
  the service account's, and the downstream audit trail then names the service
  account instead of the user.
- **Verify.** Reading for every credential the backend constructs or loads
  (environment variables, mounted secrets, configuration). Scenario 10 in
  [Test scenarios](#test-scenarios).
- **Spec.** [Token handling](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization#token-handling)
  (a server uses a token issued for the downstream API, not the one it
  received).
- **In this repo.** [How credentials reach backends](auth.md#how-credentials-reach-backends);
  [P3](#p3-declare-a-trust_tier) for the tiers.

### Z3: Check ownership against the verified identity

**MUST.**

- **Rule.** For data the backend stores itself, take the actor from the
  verified token and scope every read and write to it. A request for a record
  the actor does not own gets the same error as a record that does not exist.
  An argument that names another user (`reporter`, `owner` as a filter) is a
  target, not the actor, and appears only on a tool whose cross-user scope is
  authorized: by its own `required_permission` behind the boundary in Z4, or
  by an authority the backend holds itself and evaluates against the verified
  identity.
- **Why.** The gateway authorizes the tool, not the record. Only the backend
  knows who owns a record it stores, so only the backend can refuse the wrong
  one, and only the verified identity makes that refusal trustworthy.
- **Verify.** Scenarios 5, 6 and 8 in [Test scenarios](#test-scenarios), as
  backend tests: two subjects, each sees only their own records through the
  ordinary tools.
- **Spec.** Platform-specific.
- **In this repo.**
  [User-scoped and privileged operations](#user-scoped-and-privileged-operations).

### Z4: Rely on gateway authorization only behind a boundary callers cannot bypass

**MUST.**

- **Rule.** A backend that exercises authority the caller does not hold (a
  service or facility credential, `auth_type: none` against shared
  infrastructure, cross-user tools) accepts traffic on its MCP port only from
  the broker: a NetworkPolicy admitting the broker pods only, and no Ingress,
  Route, LoadBalancer or NodePort for that port. Do not treat a valid broker
  identity token as proof that the gateway authorized the call. Where the
  boundary cannot be guaranteed, do not offer the privileged tool.
- **Why.** The gateway checks permissions on every `tools/call` it receives,
  and only on those. A backend reached another way has no gateway decision to
  rely on, and the token cannot replace it: it names no tool, and the broker
  also mints one for listings. A backend that acts only with the caller's own
  delegated credential is outside this rule, because going around the gateway
  gains nothing the credential does not already allow.
- **Verify.** In the deployment: list the NetworkPolicies that select the
  backend's pods and the Ingresses and Services that expose it. Scenario 7 in
  [Test scenarios](#test-scenarios), from a pod that is not the broker.
- **Spec.** Platform-specific.
- **In this repo.**
  [When gateway authorization is enough](#when-gateway-authorization-is-enough).
  The chart's `networkPolicy` values cover the broker and portal pods only.

### Z5: Fail closed

**MUST.**

- **Rule.** When the backend cannot establish an input to an authorization
  decision, it refuses. A token that cannot be verified, including when the
  JWKS cannot be fetched and no key is cached, gets HTTP 401 (X2). A redeem
  that fails, an ownership lookup that fails or finds no owner, and a
  downstream authorization check that errors instead of answering, each end
  the call with a tool error. None of them leads to an unfiltered result, an
  anonymous call or a fallback credential. Report an unavailable check as
  transient (E3), not as a denial.
- **Why.** An error path that continues with fewer checks is the easiest
  bypass to trigger: the caller only has to make a dependency fail. The broker
  already fails closed on its side: a call with no principal, a tool the dict
  form of `required_permission` does not list, and a directory outage longer
  than the principal cache's staleness bound are all refused.
- **Verify.** Scenario 9 in [Test scenarios](#test-scenarios): a test per
  dependency (JWKS, redeem route, the backend's own store) that makes it fail
  and asserts a refusal.
- **Spec.** Platform-specific.
- **In this repo.**
  [Authorization is an attribute of the principal, not the token](auth.md#authorization-is-an-attribute-of-the-principal-not-the-token)
  (the staleness bound).

---

## 📋 Observability

What a backend writes to its own log so that one tool call can be followed from
the client through the broker to the backend. The requirement differs by who
operates the component:

| Component | Requirement |
|-----------|-------------|
| The broker | Emits OpenTelemetry spans. This is the broker's own behaviour, not a backend rule. |
| A backend operated with the platform | Logs `X-Request-ID` (L1, L2, L3). May emit OpenTelemetry spans (L4). |
| A backend operated by someone else | No instrumentation requirement. The broker measures the outbound call (`duration_ms` and the outcome on its audit line). |
| An upstream service behind a backend | Integrate with its tracing only if it supports tracing independently. |

Distributed tracing is never a deployment requirement for a backend.

### L1: Log the broker's request id

**SHOULD.**

- **Rule.** Read the `X-Request-ID` header of every request and put its value in
  a `request_id` field on every log line written while serving that request.
  Bind it once at the HTTP edge (a context variable set by middleware) so tool
  and library code carry it without passing it around. The header is
  authoritative: the broker sends its own request id there on every request
  to a backend. Treat the value as an opaque string of at most 128 characters,
  never as an authentication or authorization input, and forward it only on
  calls made on behalf of the same request. Generate an id only when the header
  is absent, so that no line is without one. The broker identity token may carry
  a private `rid` claim naming the call that minted it; a backend does not need
  to read it, and it is not a substitute for the header.
- **Why.** The broker's audit line, its request lines and its usage row for a
  call all carry that id. A backend line that carries it too lets an operator go
  from a user's failed call to the backend's side with one query. Without it the
  join is a guess on timestamps.
- **Verify.** Send a request with `X-Request-ID: abc` and check that every JSON
  line written for it has `"request_id": "abc"`, including the tool-call line
  and the access line.
- **Spec.** Platform-specific. `X-Request-ID` is a widely used HTTP header
  convention, and the MCP specification does not define it.
- **In this repo.** [Observability](observability.md), "Following one call end
  to end", lists where the id appears and how to follow a call. The broker sets
  the header in `broker/src/af_mcp_broker/backend_client.py`.
  `RequestLogMiddleware` in the skill's reference server binds it. It wraps
  the whole ASGI app, outside fastmcp's auth middleware, so the id is bound
  before the token check; passing it through `http_app(middleware=...)` runs it
  inside auth, and the verifier's lines and the 401 access line lack the id.

### L2: Write structured JSON logs with the standard fields

**SHOULD.**

- **Rule.** Write one JSON object per line to stdout. Use these field names so
  that queries port across backends: `timestamp` (ISO 8601, UTC), `level`,
  `logger`, `event` (a short stable name such as `tool.call`, with data in
  fields rather than interpolated into the string), `request_id` (L1), `subject`
  (the verified token's `sub`, when known, never an argument), `tool`,
  `duration_ms` and `outcome` (`success` or `error`, the values the broker's
  audit line uses). Write one `tool.call` line per tool invocation carrying `tool`, `duration_ms`, `outcome` and `subject`, and
  put an error's category and detail in fields on that line. Never log a token,
  a credential, or a tool's arguments or results (U3).
- **Why.** The platform's logs are queried by field. A free-text line cannot be
  filtered on `outcome=error` or summed by `duration_ms`, and a field named
  differently in each backend needs a per-backend query. Server-side detail kept
  out of the tool's error text (E2) belongs on this line.
- **Verify.** Run a tool call, then check that every stdout line parses as JSON
  and that the `tool.call` line has all the fields above.
- **Spec.** Platform-specific. The MCP specification's logging utility is
  server-to-client notifications and is a different thing.
- **In this repo.** [Observability](observability.md), "Audit log line shape",
  describes the broker's own line, which shares `timestamp`, `level`, `logger`,
  `request_id`, `subject` and `outcome` with this convention. `JsonFormatter`
  and `ToolCallMiddleware` in the reference server write it.

### L3: Write no access-log line for health probes

**SHOULD.**

- **Rule.** A request to the health or readiness path that answers with a 2xx or
  3xx status writes no access-log line. One that answers with a 4xx or 5xx
  status is logged, because a failing probe is signal. Every other request keeps
  its access line. Where the HTTP server's own access log cannot filter by path,
  switch it off and write the access line from middleware.
- **Why.** The orchestrator probes every replica every few seconds, all day. A
  line per probe dominates the log's volume and hides the lines that matter,
  while a failed probe is exactly the line an operator wants.
- **Verify.** Send several `GET /healthz` requests and check that no line names
  that path. Make the probe fail and check that a line appears. Send a `/mcp`
  request and check that its access line is still there.
- **Spec.** Platform-specific.
- **In this repo.** The portal's nginx omits a successful `kube-probe` line and
  keeps a failing one ([Observability](observability.md), "Process and portal
  log lines"). `RequestLogMiddleware` does the same for the reference server.

### L4: Emit OpenTelemetry spans where they help

**MAY.**

- **Rule.** A backend operated with the platform can emit a span per tool call.
  Continue the caller's trace: when the request's `_meta` carries a W3C
  `traceparent`, use it as the remote parent. When the broker traces the call,
  it puts its own span there (never in an HTTP header); when it does not, the
  value is the client's (U8), which is still a sound parent for a span and is
  never an identity. Configure export with the standard
  `OTEL_*` variables (`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`) and
  leave tracing off when they are unset. Do not put tool arguments or results in
  span attributes. A backend that does none of this is conformant.
- **Why.** A span shows where the time inside a backend went, under the broker's
  `tools/call` span. The broker already measures the call from the outside, so
  this is for backends where the inside matters, not a requirement. Distributed
  tracing is never a deployment requirement, a backend the platform does not
  operate owes it no instrumentation, and an upstream service's tracing is
  joined only where that service supports it on its own.
- **Verify.** Reading, plus a run with `OTEL_EXPORTER_OTLP_ENDPOINT` pointing at
  a local collector: a `tools/call` span arrives with the broker's trace id when
  the request carried a `traceparent`. With the variable unset, nothing is
  exported and nothing fails.
- **Spec.** Platform-specific. Trace context in `_meta` follows SEP-414 (see
  [Connecting a Client: Join your own traces](connecting-a-client.md#join-your-own-traces)).
- **In this repo.** `configure_tracing` and `ToolCallMiddleware` in the
  reference server. The broker's own spans and the join to audit lines are in
  [Architecture](architecture.md#distributed-tracing-opentelemetry).

---

## 📋 Platform integration

These items are properties of the service's registry entry or of how the
backend is run. They are config, not protocol, but they are checked in the same
audit because a backend that cannot meet them cannot be registered.

### P1: The prefix rule

**MUST.**

- **Rule.** Tools reach callers as `<prefix>_toolname`. With the default
  `apply_namespace: true` the aggregator adds the prefix, so the backend
  advertises bare names. With `apply_namespace: false` the backend must
  advertise names already prefixed with exactly the registered `prefix`, and
  every per-tool `required_permission` and `exclude_tools` key uses the
  backend's names. Upgrade the backend and the service entry together.
- **Why.** Routing, entitlement and audit all find a tool's service from
  `<prefix>_`. See N1. `apply_namespace: false` is safe only while no other
  service can advertise an overlapping name.
- **Verify.** `audit_tools.py --prefix <prefix>` against the backend. On a
  deployed gateway, `af_mcp_service_tools_advertised` against
  `af_mcp_service_tools_routable`, and the `aggregator.tool_prefix_mismatch`
  log line.
- **Spec.** Platform-specific.
- **In this repo.** [Adding a Service](adding-a-service.md#apply_namespace-tool-naming)
  and its subsection on coupling `prefix` to the backend's names.
  rucio-mcp is the shipped `apply_namespace: false` example.

### P2: Write an `agent_policy` for the service

**SHOULD.**

- **Rule.** Set `agent_policy` on the service entry: one to three imperative
  sentences for the agent, saying which operations are safe reads and which
  change real facility state and should be confirmed with the user first. Keep
  it separate from `description`, which is user-facing catalog text. The
  gateway's instructions already say that the user's explicit allowance for
  the current task, naming the service or the whole gateway, counts as that
  confirmation, and that a request which only implies the action does not.
  State what an allowance covers for this service: for example the agent's own
  resources for the task, but not other resources, bulk or constraint-based
  operations, or much larger work than the user asked for.
- **Why.** `af_list_mcp_servers` returns the service's `agent_policy` in the
  service's entry, and the gateway's server `instructions` tell the model to
  call it before its first call to the service's tools and to follow the
  policy. The instructions name the services that declare one but do not
  carry the text: a client may truncate long instructions (Claude Code keeps
  the first 4096 characters by default). It is the model-facing half of dual
  enforcement (`docs/architecture.md`). It is guidance, not an access-control
  boundary: `required_permission` stays authoritative. The model reads the
  policy as one more tool result, so a short one is easier to follow.
  Put facility know-how that does not fit one tool (how storage and queues
  actually work) in the server's `instructions`, a resource or a published
  skill, not in every tool description: MCP gives the agent hands, skills give it
  expertise.
- **Verify.** Reading `services.yaml`. On a deployment, the service's entry
  in `af_list_mcp_servers` shows the policy, and the gateway's server
  `instructions` name the service.
- **Spec.** Platform-specific. The carrier is the gateway's
  `af_list_mcp_servers` result, which the spec's `instructions` field on
  `initialize` points to.
- **In this repo.** `broker/src/af_mcp_broker/mcp/services.yaml` carries one for
  every reference service. Rucio's says queries are safe and rule changes need
  confirmation.

### P3: Declare a `trust_tier`

**MUST.**

- **Rule.** Set `trust_tier` on the service entry to `user-tier` (acts only with
  the caller's own credentials), `service-tier` (touches shared facility
  infrastructure or acts with a facility credential) or `infrastructure-tier`
  (holds platform-wide secrets). Choose `required_permission` to match.
  `required_permission: __none__` is only for user-tier read-only services.
- **Why.** The tier sets the governance bar the service is reviewed against
  (runbook, policy, named reviewer for service-tier and above), and tells the
  model how much caution the service warrants.
- **Verify.** Reading `services.yaml`. A backend that forwards the caller's own
  token or proxy is user-tier. One that acts with its own credential is not.
- **Spec.** Platform-specific.
- **In this repo.** `docs/architecture.md`, "Trust tiers". The declaration in
  `services.yaml` is posture only; the authoritative per-deployment assignment
  lives in the deployment's own configuration.

### P4: Hide infrastructure tools with `exclude_tools`

**SHOULD.**

- **Rule.** A tool with no user story behind the broker (infrastructure-facing,
  or unsafe at facility scale, as in B1) is listed in the service's
  `exclude_tools` by its native, pre-namespace name, with a reason that says
  what to use instead, so it is absent from `tools/list` and a `tools/call` of
  it returns that reason. Better still, do not ship it in the server's default
  configuration.
- **Why.** `exclude_tools` is removal, not gating. For a tool you merely want
  fewer callers to reach, use per-tool `required_permission`.
- **Verify.** After deploy, the name does not appear in `tools/list` and a
  mistyped entry shows an `aggregator.exclude_tools_not_found` warning.
- **Spec.** Platform-specific.
- **In this repo.** [Adding a Service](adding-a-service.md#exclude_tools-hiding-backend-tools-entirely).
  The shipped example is condor-mcp's `advertise_to_collector`.

### P5: Offer a read-only mode

**SHOULD.**

- **Rule.** A server that has write or destructive tools can be started in a
  mode that withholds them, as a server-wide setting that applies on every
  transport, not only through the caller's scopes.
- **Why.** An operator who wants agents without the ability to submit, remove or
  edit has to say so once about the server, instead of relying on every path
  that reaches it to carry the right scopes. Annotations (A1) make the withheld
  set derivable from the server's own tool list.
- **Verify.** Start the server in read-only mode and check that every listed
  tool has `readOnlyHint: true`.
- **Spec.** Platform-specific.
- **In this repo.** golang-htcondor implements it in
  `webapi/mcpserver/read_only.go`, withholding the same set that the
  `mcp:read`-without-`mcp:write` scope sees. The registry's own filesystem
  service is read-only by construction, and its `agent_policy` says so.

---

## 📋 Implementation and testing

### I1: Wrap the client library, not the CLI

**SHOULD.**

- **Rule.** Build a tool on the service's native client library so that the
  server handles structured objects and returns curated text (O3). Where only a
  CLI exists, run the native binary and parse artifacts it produces (a ccache,
  a PEM, JSON output), never its human-readable text. Start on stdio from the
  user's own environment; add HTTP when a facility hosts it.
- **Why.** Parsing text tables is fragile, and CLI prose is locale-dependent.
- **Verify.** Reading for `subprocess` calls whose output is split or matched as
  text, and for the locale the child runs under.
- **Spec.** Platform-specific.
- **In this repo.** rucio-mcp wraps `rucio.client`; the three token services
  orchestrate the native binary and parse artifacts.

### T1: Test the agent-facing contract against the live service

**SHOULD.**

- **Rule.** Test what the model sees against the real service: that each
  example in a description runs and returns what the description says, that
  result caps hold, that errors carry their next step and category. Fix a
  description as you fix code, against the live behaviour. Run the audit script
  against a running instance in CI.
- **Why.** The model reproduces an example verbatim, so a documentation bug is a
  behaviour bug: a wrong query example in a description is copied with its
  wrong syntax. Tests against mocks pass while the real API is misused, and they
  prove nothing about credential plumbing.
- **Verify.** A test that extracts and runs the examples in descriptions; a
  test for each cap and error string. `audit_tools.py --call` against a live
  instance covers E1, E2, O1, O2 and the result size.
- **Spec.** Platform-specific.
- **In this repo.** The closing remark of the talk: "testing against the live
  services, not mocks". No linter checks that a description agrees with its
  schema.

---

## Auditing with the skill

The `af-mcp-builder` skill walks an agent through this checklist against a
backend's source and, where it can, against the running server.

### 🔧 Install

The repo is a source for both mechanisms below, which the
[README](https://github.com/maniaclab/af-mcp-platform#-install-the-af-mcp-builder-skill)
also lists.

With the GitHub CLI's skill installer (`gh skill`, in preview):

```bash
gh skill install maniaclab/af-mcp-platform af-mcp-builder
```

As a Claude Code plugin, from the repo's marketplace manifest
(`.claude-plugin/marketplace.json`):

```text
/plugin marketplace add maniaclab/af-mcp-platform
/plugin install af-mcp-builder@af-mcp-platform
```

### 📋 What it checks

`skills/af-mcp-builder/scripts/audit_tools.py` connects to a server with an MCP
client, lists its tools, and reports the items that can be read off the wire:
N1, N2, N3, N4, S1, O1, A1, A2, B1 (the `limit` parameter), U3 and U6 (parameter
names), and with `--call` E1, E2, O1, O2, O3, U3 (results) and the output size.
`--check-401` checks X2 and `--check-stateless` checks X1; with `--url` it also
flags a legacy HTTP+SSE-only endpoint as X1. The remaining items need the
source and the deployment and are checked by reading, following the skill's
procedure. That includes U7, U8 and L1 to L4: a JWKS cache, a read of `_meta`,
a log field and a missing access-log line are not visible on the wire, so the
script does not check them. It also includes Z1 to Z5, which depend on how the
server calls downstream, how it scopes its own data and how it is deployed. The skill reports findings as a table of ID, level,
location (`file:line`), and suggested change.

### 📋 A reference server

`skills/af-mcp-builder/references/example-server/` is a small runnable fastmcp
server over a fake in-memory data source that follows every MUST and SHOULD
here that applies to a read-only server. Its `ARCHITECTURE.md` maps each part
of the code to the item it implements. The skill's tests start it, run
`audit_tools.py` against it, and check its logs and its JWKS fetches. That
keeps it conformant to the items those tests encode; an item added to this
page, such as U8, is covered only once the server and its tests are updated.

### 📖 Where the skill reads the guide

This page is the only copy of the guide. The skill installs as a bare
directory, which cannot reach `docs/`, and a symlink does not fix that:
`gh skill install` drops a symlink, and the plugin install turns it into a
frozen copy. So the skill carries an index of item IDs and one-line rules
(enough to audit when it cannot fetch the guide) and points at this page:
inside an af-mcp-platform checkout it reads `docs/mcp-design.md`, and elsewhere
it fetches
`https://raw.githubusercontent.com/maniaclab/af-mcp-platform/main/docs/mcp-design.md`.
When you add, rename or re-level an item, update the index in
`skills/af-mcp-builder/SKILL.md` in the same change. This is a review
convention; no test enforces it.
