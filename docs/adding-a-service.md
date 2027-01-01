# Adding a Service

This page is for operators who connect a backend Model Context Protocol (MCP)
server to the broker's aggregator, and for MCP server developers who want to
know how their server will be configured. Adding a service needs no code
change: it is one entry in the chart's `aggregator.services` list, which the
chart renders into the broker's `services.yaml`, plus the permission, group and
network-policy values that go with it.

Related pages:

- If the service needs a per-user credential that no configured identity
  provider supplies yet, add the provider first:
  [Adding a new Identity Provider](identity-providers.md#adding-a-new-identity-provider).
- What a backend must implement to fit the platform (transport,
  authentication, tool names, descriptions, errors, size limits), and what it
  receives from the broker and may trust, is in the
  [MCP Design Guide](mcp-design.md).
- Every chart value is listed in the [Values Reference](values-reference.md).
- To use a facility's gateway rather than run it, see
  [Connecting a Client](connecting-a-client.md).

Operators follow the steps in order. MCP server developers will find what
their server receives and how its tools are named in the
[field reference](#servicesyaml-field-reference) (in particular
[`auth_type`](#auth_type-which-credential-reaches-the-backend)) and in
[Tool names and namespacing](#tool-names-and-namespacing). To check a backend
against a broker on your own machine first, see
[Try a backend against a local broker](#try-a-backend-against-a-local-broker).

## 🔧 Step 1 — Add the service to the aggregator service list

For operators: add one entry under `aggregator.services` in the values you
deploy the chart with.

```yaml
aggregator:
  services:
    # existing services omitted
    - name: my-new-service
      url: http://my-new-service.my-namespace.svc.cluster.local:8000/mcp
      required_permission: my-new-service:use
      auth_type: none
      display_name: My New Service
      description: What the service does, in one sentence for the portal.
```

`name` and `url` are the only required keys; the
[field reference](#servicesyaml-field-reference) lists every key and its
default. The chart's `values.schema.json` rejects a key that is not a service
field, so `helm lint` and `helm template` catch a misspelt key before the
values are applied.

Choose `auth_type` by the credential the backend needs from each caller:

- `none` — the backend needs no per-user credential.
- `bearer` (the default) — the broker sends a per-user token. An
  `identityProviders` entry must list the service's `name` in its `targets`.
- `x509` — the backend redeems the caller's VOMS (Virtual Organization
  Membership Service) proxy from the broker. See
  [Worked example: an x509 backend](#worked-example-an-x509-backend-ami-mcp).
- `krb5` or `servicex` — the backend receives a broker identity token, and an
  entry of type `krb5-token` or `servicex-token` must list the service in its
  `targets`.

The identity-provider types are described in
[Identity provider types](identity-providers.md#identity-provider-types).

Also declare the service's `trust_tier`, and an `agent_policy` if the service
can change state; the MCP Design Guide says how to choose them
([P2](mcp-design.md#p2-write-an-agent_policy-for-the-service),
[P3](mcp-design.md#p3-declare-a-trust_tier)). The policy should also say what
a user's explicit allowance covers for the service: for example the agent's
own resources for the task, but not other resources, bulk or
constraint-based operations, or much larger work than the user asked for.

## 🔧 Step 2 — Pick (or reuse) a permission for the service

For operators: `required_permission` on the service entry is the only place a
service's permission is declared; `policy.yaml` only maps permissions to groups
(Step 3).

1. Reuse a permission when one already describes the access, for example the
   built-in `read_data` or `read_metadata`. The built-in permissions are the
   `PERMISSIONS` table in `broker/src/af_mcp_broker/authorization/base.py`;
   the policy format is shown in
   [Deployment Runbook: Group-to-Permission Mapping Example](deployment-runbook.md#group-to-permission-mapping-example).
   If the permission is already granted to the right groups, go to Step 4.
2. Otherwise choose a new name and declare its action type, `read` or
    `state_change`, under `entitlements.custom_permissions`:

    ```yaml
    entitlements:
      custom_permissions:
        my-new-service:use: read
    ```

3. If some tools of the service need a different permission than others, give
   `required_permission` a map keyed by tool name; see
   [`required_permission`](#required_permission-who-may-call-the-tools).

## 🔧 Step 3 — Map the permission to Keycloak groups (if new)

For operators: grant the permission to the Keycloak groups whose members may
use the service.

```yaml
entitlements:
  group_permissions:
    # existing mappings omitted
    my-new-service-users:
      - my-new-service:use
```

Members of `my-new-service-users` now hold `my-new-service:use`. The broker
refuses to start when a service requires a permission that no group grants,
and names the service and the permission. The policy format is described in
[Deployment Runbook: Group-to-Permission Mapping Example](deployment-runbook.md#group-to-permission-mapping-example).

## 🔧 Step 4 — Declare the pods behind the service for the NetworkPolicy

For operators: the chart generates the broker's egress NetworkPolicy from the
URLs in the values, including every `aggregator.services[].url`. A URL cannot
name the pods behind a Service, so an in-cluster host needs an entry under
`networkPolicy.egress.endpoints`, keyed by the host part of the URL. While
`networkPolicy.enabled` and `networkPolicy.egress.generate` are true (the
defaults), the render fails without the entry and names the host.

1. Read the Service's pod selector:
   `kubectl get svc <svc> -n <namespace> -o jsonpath='{.spec.selector}'`.
   Leave out labels that change at runtime.
2. Read the port the pods listen on:
   `kubectl get endpointslice -n <namespace> -l kubernetes.io/service-name=<svc>`.
   When it differs from the port in the URL, set `targetPort`: a NetworkPolicy
   matches the pod's port, not the Service's.
3. Add the entry:

    ```yaml
    networkPolicy:
      egress:
        endpoints:
          my-new-service.my-namespace.svc.cluster.local:
            targetPort: 9000
            podSelector:
              app.kubernetes.io/name: my-new-service
    ```

4. Check the rendered policy:
   `helm template ... | yq 'select(.kind == "NetworkPolicy")'`.

The backend's own ingress policy, if it has one, is deployed with the backend.
It must admit both the broker's replicas and its CronJob pods
(`app.kubernetes.io/component` `broker` and `broker-job`), as the example in
[MCP Design Guide](mcp-design.md#when-gateway-authorization-is-enough) does; a backend that admits
only `broker` is unreachable from the credmon sync and the daily report.

The same entry also lets a backend that receives a broker identity token reach
the broker's JSON Web Key Set (JWKS). External hosts, a public hostname served
in the same cluster, and the other policy values are in
[Deployment Runbook: Network policy values](deployment-runbook.md#network-policy-values).

## 🔧 Step 5 — Redeploy

For operators: apply the changed values the way you deploy the chart (`helm
upgrade`, or your GitOps tool's reconcile); see
[Deployment Runbook: Install](deployment-runbook.md#9-install). The broker reads
`services.yaml` and `policy.yaml` at startup, and the chart restarts the broker
pods when either changes. A configuration error stops the new pods from
starting and names the cause, while the previous pods keep serving; the
messages are listed under
[Boot-time checks](#boot-time-checks).

## 🔧 Verification

For operators: confirm the service is in the catalog, then call one of its
tools through `/mcp`.

`/v1/catalog` needs a Keycloak access token for the broker's audience
(`mcp-gateway` by default), for example one copied from a logged-in portal
session; `/v1` refuses a personal access token.

```bash
read -s -p "Keycloak access token: " KEYCLOAK_TOKEN
export KEYCLOAK_TOKEN

curl -fsS -H "Authorization: Bearer $KEYCLOAK_TOKEN" \
  https://mcp.example.org/v1/catalog \
  | jq '.servers[] | select(.name=="my-new-service")'
```

The entry's `status` is the service's state for you; the values are listed in
[Connecting a Client: Service status in the catalog](connecting-a-client.md#service-status-in-the-catalog).
`GET /v1/catalog/my-new-service/tools` lists the service's tools with the names
callers see.

To call a tool end to end, run the repository's end-to-end test against the
deployment from a checkout of this repository with [pixi](https://pixi.sh).
`MCP_BEARER_TOKEN` is a token `/mcp` accepts: a personal access token or a
Keycloak access token. `E2E_TOOL` names a read-only tool of the new service
that takes no arguments:

```bash
read -s -p "Bearer token: " MCP_BEARER_TOKEN
export MCP_BEARER_TOKEN
E2E_BROKER_URL=https://mcp.example.org E2E_TOOL=my-new-service_whoami \
  pixi run test-e2e
```

The test prints the tools the token's user can see, grouped by service, and
calls the `E2E_TOOL` tool. The other variables, such as `E2E_TIMEOUT`, are in
[Testing: The e2e tier](testing.md#the-e2e-tier).

## 🔧 Try a backend against a local broker

For MCP server developers and operators: before you register a backend in a
deployment, check on your own machine that the broker lists its tools and
that a call reaches it. This needs a checkout of this repository,
[pixi](https://pixi.sh), and a backend that needs no per-user credential; the
local broker runs with the development auth bypass, described in
[Local development: Why local runs need the auth bypass](local-development.md#why-local-runs-need-the-auth-bypass).

1. Start the backend so that it serves streamable HTTP MCP on your machine,
   for example at `http://localhost:9000/mcp`. The entry below uses
   `auth_type: none`, so the broker sends no `Authorization` header; run a
   backend that checks bearer tokens with that check turned off.
2. Write a registry file of your own, for example `my-services.yaml`, with an
    entry for the backend:

    ```yaml
    services:
      - name: my-new-service
        url: http://localhost:9000/mcp
        required_permission: read_data
        auth_type: none
        display_name: My New Service
    ```

    The broker registers only the services in this file. The development
    policy grants `read_data` to `atlas`, the development principal's group.
    To try a permission of your own, also point `POLICY_FILE` at a policy that
    declares it under `custom_permissions` and grants it to `atlas`.

3. Point `SERVICES_FILE` at the file and start the broker:

    ```bash
    export SERVICES_FILE=/path/to/my-services.yaml
    pixi run -e bypass broker
    ```

    How the environment picks up your files is in
    [Local development: Local environments and the files they load](local-development.md#local-environments-and-the-files-they-load).
    If the broker refuses to start, the message names the service and the
    cause; see [Boot-time checks](#boot-time-checks). The broker reads both
    files only at startup, so restart it after you change either.

4. From a second terminal, list the service's tools. Under the bypass, no
    token is needed:

    ```bash
    curl -fsS http://localhost:8080/v1/catalog/my-new-service/tools
    ```

    `"status": "ok"` means the broker listed the backend, and `tools` holds the
    names callers will see. `unavailable` with an empty list means the broker
    got no listing: check that the backend runs and that `url` is its MCP
    endpoint. `timeout` means the backend did not answer within its
    `timeout_seconds` or within `MCP_LIST_TIMEOUT_SECONDS`, whichever ends
    first: check that it answers `tools/list` quickly. `permission_required`
    means no group of the development principal grants the service's
    permission. Use this request, not the service's entry in
    `/v1/catalog`, which shows `available` until a listing has failed.

5. Call one tool end to end. The bypass ignores the token, so any placeholder
    works; `E2E_TOOL` names a read-only tool of the backend that takes no
    arguments:

    ```bash
    E2E_BROKER_URL=http://localhost:8080 MCP_BEARER_TOKEN=placeholder \
      E2E_TOOL=my-new-service_whoami pixi run test-e2e
    ```

    The check passes when all three tests pass: the output lists `af_whoami`
    and the backend's tools, and the `E2E_TOOL` call returns content without
    an error: structured content, or text content from a tool with no output
    schema. A call that returns an error or empty content fails the last
    test. The other variables are in
    [Testing: The e2e tier](testing.md#the-e2e-tier).
    To see the service's card in the portal instead, start the portal as
    [Local development: Run the broker and the portal](local-development.md#run-the-broker-and-the-portal)
    describes.

A backend that needs a per-user credential needs more than this:

- `auth_type: bearer` with no identity provider for the service: the broker
  requests the tool list without a credential, so a backend that answers a
  missing bearer with 401, as
  [X2](mcp-design.md#x2-reject-a-bad-bearer-with-http-401-at-the-transport)
  requires, shows no tools. A call is refused with "No credential provider
  registered for target ...". A `broker-issued` provider can supply the token
  locally, with a temporary signing key; see
  [Local development: Testing broker-issued identity tokens locally](local-development.md#testing-broker-issued-identity-tokens-locally).
- `auth_type: x509`: see
  [Local development: Run an x509 service locally](local-development.md#run-an-x509-service-locally).
- `auth_type: krb5` or `servicex`: the broker needs its signing key and Vault
  at startup; see [Boot-time checks](#boot-time-checks).

When the backend answers, register it in the deployment from
[Step 1](#step-1-add-the-service-to-the-aggregator-service-list), with the URL
at which the broker reaches it in the cluster.

## 📋 `services.yaml` field reference

For operators and MCP server developers: the keys of one `aggregator.services`
entry. The broker reads them from `services.yaml`
(`broker/src/af_mcp_broker/service_registry.py`); the chart's
`values.schema.json` accepts exactly these keys.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `name` | string | required | Registry key, unique across the registry (the broker refuses to boot on a duplicate), catalog identity, audit and metrics label; also the name `identityProviders[].targets` refers to. |
| `url` | string | required | The backend's streamable HTTP MCP endpoint. |
| `prefix` | string | `name` | Prefix of the service's tool names, `<prefix>_<tool>`. |
| `transport` | `http` | `http` | The only supported transport, streamable HTTP. Any other value stops the broker at startup. |
| `required_permission` | string, map, or unset | unset | Who may call the tools; see [below](#required_permission-who-may-call-the-tools). |
| `auth_type` | `bearer`, `x509`, `krb5`, `servicex`, `none` | `bearer` | Which per-user credential reaches the backend; see [below](#auth_type-which-credential-reaches-the-backend). |
| `audience` | string | `name` | The `aud` of the broker identity token minted for this backend; see [below](#audience-the-identity-tokens-aud). |
| `display_name` | string | `""` | The service's name in the portal catalog. |
| `description` | string | `""` | What the service does, shown in the portal catalog. The portal renders it as Markdown with raw HTML shown as text, images replaced by their alt text, and only `http(s)` and `mailto:` links kept. |
| `apply_namespace` | boolean | `true` | Whether the aggregator adds `<prefix>_` to the backend's tool names; see [below](#apply_namespace-tool-naming). |
| `timeout_seconds` | number > 0 | `30` | Read timeout, in seconds, for one tool call to this service. It does not bound `tools/list`; see [Listing deadline](#listing-deadline). |
| `tools_cache_ttl` | number ≥ 0 | `300` | Seconds the broker serves a caller's cached listing of this service (tools, resources, resource templates, prompts) and the cached tool list used to look a tool up by name. `0` disables both caches; set `0` for a backend whose tool list differs per caller. |
| `trust_tier` | `user-tier`, `service-tier`, `infrastructure-tier` | unset | The service's declared trust tier; see [MCP Design Guide, P3](mcp-design.md#p3-declare-a-trust_tier). Another value stops the broker at startup. |
| `agent_policy` | string | unset | Guidance on the service for the large language model (LLM) agent: `af_list_mcp_servers` returns it in the service's entry, and the MCP instructions name the service and tell the agent to read it; not an access-control boundary. See [MCP Design Guide, P2](mcp-design.md#p2-write-an-agent_policy-for-the-service). |
| `requires_posix` | boolean | `false` | Put the caller's Portable Operating System Interface (POSIX) identity, its `uid`, `gid` and `unixname` in the backend's identity token, and refuse a caller who has none; see [below](#requires_posix-the-callers-posix-identity). |
| `exclude_tools` | map of tool name to reason | `{}` | Backend tools the broker hides, each with the reason callers are told; see [below](#exclude_tools-hiding-backend-tools-entirely). |
| `docs_url` | string | unset | Link to the service's documentation; see [below](#docs_url-linking-to-where-the-service-is-described). |

### `required_permission` — who may call the tools

| Form | Effect |
| --- | --- |
| A permission name, for example `read_data` | The caller must hold that permission for every tool. |
| `__none__` | Any authenticated caller may call every tool. |
| Unset | No permission check; the caller's linked credential is the only gate. The broker refuses to start if no credential provider resolves for the service. |
| A map from tool name to permission | Each listed tool needs its own permission. `__default__`, optional, applies to tools not listed, and to resources and prompts unless `__resource__` or `__prompt__` is set (see below). Without `__default__`, a tool not listed is disabled for every caller. |

```yaml
required_permission:
  __default__: manage_jobs
  query_jobs: read_monitoring
  query_history_db: read_monitoring
```

Map keys and `exclude_tools` entries are the tool's native name: the name the
backend advertises, before the aggregator adds `<prefix>_`. With
`apply_namespace: false` that name already includes the backend's own prefix.

The backend's resources, resource templates and prompts require the service's
default permission: the permission name, or the map's `__default__`. A map
can set a different permission for them with two more optional keys, which
name no tool:

| Key | Applies to | Without it |
| --- | --- | --- |
| `__resource__` | resources and resource templates (`resources/list`, `resources/templates/list`, `resources/read`) | `__default__` |
| `__prompt__` | prompts (`prompts/list`, `prompts/get`) | `__default__` |

```yaml
required_permission:
  __default__: manage_jobs
  __resource__: read_monitoring
  query_jobs: read_monitoring
```

Here a caller with `read_monitoring` may call `query_jobs` and read the
service's resources, but only a caller with `manage_jobs` may use its other
tools and its prompts. Tool keys never apply to resources or prompts, even
one with the same name as a tool. When neither the component's own key nor
`__default__` is set, every caller is refused that kind of component and no
caller sees it listed. The values follow the same rules as any other
permission in the map, `__none__` included.

A permission must be built in (`PERMISSIONS` in
`broker/src/af_mcp_broker/authorization/base.py`) or declared under
`entitlements.custom_permissions` with its action type, and at least one group
in `entitlements.group_permissions` must grant it. The group
`__authenticated__` in `group_permissions` grants its permissions to every
authenticated caller.

`GET /v1/catalog` reports one `permission` per service: the permission name,
`__none__` for `__none__` or unset, the map's `__default__`, or `null` for a
map without `__default__`. `GET /v1/catalog/{service}/tools` reports each
tool's own permission.

When a caller lacks a service's permission, `GET /v1/catalog` and
`af_list_mcp_servers` return `granting_groups`: the groups whose membership
grants it, computed from `group_permissions`. For a map, the list is the union
over the service's tools, and a permission-denied tool error names only the
groups granting that tool's permission. `__authenticated__` is never listed,
and a tool no group can reach lists no group.

### Action types: `entitlements.target_action_types`

A tool's action type, `read` or `state_change`, comes from its permission and
labels the catalog, the audit record and rate-limit rules. To override it for
some tools, map a service `name` to globs over the tool names callers see
(including `<prefix>_` unless `apply_namespace` is false):

```yaml
entitlements:
  target_action_types:
    condor_service:
      "condor_exec_*": state_change
```

A key that names no service, or a glob that matches no tool, changes nothing.
A value other than `read` or `state_change` stops the broker at startup.

### `auth_type` — which credential reaches the backend

| Value | What the backend receives | Identity-provider entry required |
| --- | --- | --- |
| `bearer` | A per-user token from the provider whose entry lists the service in `targets`, in the `Authorization` header: the stored upstream token for `keycloak-brokered` and `oauth21-direct`, a broker identity token for `broker-issued`, an HTCondor IDTOKEN for `condor-token`. | Any type that supplies a bearer token. With no provider, the service's tools are listed without a credential, and a tool call is refused with "No credential provider registered for target ...". |
| `x509` | A broker identity token; the backend redeems the caller's VOMS proxy at `POST /v1/credentials/x509/redeem`. | `x509`, listing the service. The broker refuses to start if an `x509` service is in no `x509` entry's `targets`, or an `x509` entry targets a service that is not `x509`. |
| `krb5` | A broker identity token; the backend redeems the caller's Kerberos credential from the broker. | `krb5-token`, listing the service; the broker refuses to start otherwise. |
| `servicex` | A broker identity token; the backend redeems the caller's ServiceX token from the broker. | `servicex-token`, listing the service; the broker refuses to start otherwise. |
| `none` | No per-user credential. | None. |

A `bearer` backend bound to a `keycloak-brokered` or `oauth21-direct` entry
receives the user's upstream token unchanged and can use it with any service
that accepts that token. Binding a backend to such an entry is therefore a
decision to trust it with the user's upstream identity.

What a backend receives and how it verifies and redeems it is in
[MCP Design Guide: What a backend receives and may trust](mcp-design.md#what-a-backend-receives-and-may-trust).

A caller who has not linked the credential that a `bearer`, `x509`, `krb5` or
`servicex` service needs does not see the service's tools, and calling one
returns an error that tells the caller to link it. A provider that needs no
action from the user (`broker-issued`, `condor-token`) counts as always
linked. How each case is reported in the catalog is in
[Architecture: Catalog status and listing failures](architecture.md#catalog-status-and-listing-failures).

### `audience` — the identity token's `aud`

For a service that receives a broker identity token, `audience` is the `aud`
claim the broker mints and the backend checks. It defaults to `name`. Set it
when the backend expects a value other than `name`, or when you rename a
service: change `name` and set `audience` to the old name, and update the
`targets` of the identity-provider entry to the new name in the same change.
Renaming `name` without `audience` changes the `aud` and the backend rejects
every call.
No two services may share an audience, counting the `name` default: a
token minted for one would be accepted by the other, so the broker refuses
to boot.

### Listing deadline

`tools/list` is bounded by one broker-wide deadline per service,
`MCP_LIST_TIMEOUT_SECONDS` (default 10 seconds), which covers the whole
listing attempt including any credential the broker obtains for it. The chart
does not set this variable, so the default applies unless you set it through
`broker.env`. A service that has not
answered in time is left out of that `tools/list` (the other services' tools
are returned), logged as `aggregator.service_list_failed` with
`reason: timeout`, and shown as `unavailable` in the catalog until a
listing succeeds. The failure is cached for 30 seconds per caller, so a
service that stays down delays each caller's listing at most once per 30
seconds. The same deadline bounds `GET /v1/catalog/{service}/tools`, which
reports `"status": "timeout"` when it expires. How
listing failures are reported is in
[Architecture: Catalog status and listing failures](architecture.md#catalog-status-and-listing-failures).

### `requires_posix` — the caller's POSIX identity

Set it only for a backend that acts as the caller's POSIX user, for example one
that reads the caller's home directory. The broker then adds the caller's
`uid`, `gid` and `unixname`, read from the directory, to the identity token it
mints for the backend, and refuses the call when the caller has no POSIX
identity. Leave it unset for other backends, so they do not receive these
values. It applies to tokens a `broker-issued` provider mints. The identity
token for an `x509`, `krb5` or `servicex` backend carries the caller's
identity only, so `requires_posix` has no effect there.

### `apply_namespace` — tool naming

`true` (the default): callers see each backend tool as `<prefix>_<tool>`.
`false`: callers see the backend's names unchanged, so the backend must name
every tool `<prefix>_<tool>` itself; a tool without that prefix cannot be
routed. Use `false` only for a backend whose tools already carry the prefix,
and only while no other service can advertise the same names. Why, and what
happens when the backend renames its tools, is in
[Tool names and namespacing](#tool-names-and-namespacing).

### `exclude_tools` — hiding backend tools entirely

A map from native tool name to the reason the tool is excluded. The broker
removes each named tool from `tools/list` and never forwards a call of it to
the backend. It is for a backend tool that has no use through the broker, such
as condor-mcp's `advertise_to_collector`, or one that is unsafe at facility
scale; to limit who may call a tool, use a per-tool `required_permission`
instead.

Every exclusion needs a reason: a non-empty string that says why the tool is
off and what to use instead. A list of names, or an empty reason, stops the
broker at startup. For example, ServiceX's transform list is unpaginated, so a
ServiceX service excludes it and points callers at the per-request tool:

```yaml
- name: servicex_service
  prefix: servicex
  url: http://servicex-mcp.my-namespace.svc.cluster.local:8000/mcp
  required_permission: read_data
  exclude_tools:
    list_transforms: >-
      ServiceX's transform list is unpaginated (~1.5 GB per call;
      ssl-hep/ServiceX#1634). Keep the request_id that servicex_submit_query /
      servicex_get_structure return, and use servicex_get_transform_status.
```

Callers who could see any of the service's tools are told the reason, by the
tool's wire name (`servicex_list_transforms` above):

- `af_list_mcp_servers` lists it under the service's `excluded_tools`.
- `af_search_tools` returns it for a matching query (its reason is searched in
  place of a description), with `excluded` true and `excluded_reason` set.
- A `tools/call` of it returns a tool error that carries the reason, instead
  of an unknown-tool error. The audit record has `outcome` `denied`.
- The portal's catalog lists it under the service's methods, as "Turned off on
  this gateway".

A caller who holds none of the service's permissions sees none of this, and a
`tools/call` of the name gets the same denial as any other tool of the
service. The reason is shown as plain text, so write it as one: no Markdown or
HTML. Administrators see every exclusion and its reason in the portal's tool
mapping drift section (`GET /v1/admin/tool-mapping-drift`, `excluded_tools`).

A name the backend does not advertise logs one
`aggregator.exclude_tools_not_found` warning.

### `docs_url` — linking to where the service is described

An absolute `https` URL; `http` is accepted only for `localhost`, `127.0.0.1`
and `::1`. Any other value (a relative path, a host name without a scheme,
`javascript:`, an empty string) stops the broker at startup, naming the service
and the field. The portal shows it on the service's card as "About this
service", and as the link to follow on an "Access required" card.
`GET /v1/catalog` and `af_list_mcp_servers` return it as `docs_url`, `null`
when unset.

## 📋 Naming conventions and reserved names

For operators naming a new service.

- **Tool names.** The backend names its tools; the rule is
  [MCP Design Guide, N1](mcp-design.md#n1-tool-names-are-prefixed-stable-verb_noun-identifiers).
- **Reserved prefix `af`.** It belongs to the gateway's own tools (`af_whoami`,
  `af_list_identities`, `af_list_mcp_servers`, `af_link_identity`, `af_usage`,
  `af_search_tools`, `af_rate_limits`), which the aggregator serves itself. A
  service entry with `prefix: af` stops the broker at startup.
- **Reserved service name.** The registry always contains the gateway's own
  service, named by `broker.builtinServiceName` (environment variable
  `BUILTIN_SERVICE_NAME`, default `gateway_service`). A service entry with that
  name stops the broker at startup. The gateway service is not a
  `services.yaml` entry.
- **Unique permission keys.** A per-tool `required_permission` key, after
  namespacing, and each service's `name` share one lookup table. Two services
  that declare different permissions for the same key stop the broker at
  startup.
- **Renaming a service.** Keep the backend's `aud` with an explicit
  `audience`; see [`audience`](#audience-the-identity-tokens-aud).

## 📋 Boot-time checks

For operators: the configuration errors that stop the broker at startup. The
message names the service and the cause; the previous pods keep serving until
the new ones start.

| Condition | Where to fix |
| --- | --- |
| `transport` is not `http`. | The service entry. |
| `prefix` is `af`, or `name` is the gateway service's name. | The service entry. |
| Two services declare different permissions for the same tool key. | `required_permission` or `prefix`. |
| `trust_tier` is not `user-tier`, `service-tier` or `infrastructure-tier`. | The service entry. |
| `docs_url` is not an absolute `https` URL (or `http` on a loopback host). | The service entry. |
| `exclude_tools` is not a map from tool name to a non-empty reason (a list of names is refused). | The service entry. |
| A required permission is neither built in nor in `entitlements.custom_permissions`. | `custom_permissions`, or the typo. |
| A required permission is granted by no group in `entitlements.group_permissions`. | `group_permissions`. |
| `required_permission` is unset and no credential provider resolves for the service. | Set `required_permission` (`__none__` to open it), or add an identity-provider entry that targets the service. |
| An `auth_type: x509` service is in no `x509` entry's `targets`, or an `x509` entry targets a service that is not `auth_type: x509`. | `broker.identityProviders` or `auth_type`. |
| An `auth_type: krb5` or `servicex` service is in no `krb5-token` or `servicex-token` entry's `targets`. | `broker.identityProviders` or `auth_type`. |
| `custom_permissions` repeats a built-in name, or gives an action type other than `read` or `state_change`. | `custom_permissions`. |
| `target_action_types` gives an action type other than `read` or `state_change`. | `target_action_types`. |
| An entry needs the broker signing key (any `x509`, `broker-issued`, `condor-token`, `krb5-token` or `servicex-token` entry) and none is set. | `broker.identityToken.existingSigningKeySecret`. |
| An `x509`, `krb5-token` or `servicex-token` entry exists and the Vault connection is incomplete. | `broker.oauth21.tokenStore.vault` and `broker.vault.kvRoot`. |

Values that the chart itself refuses to render are listed in
[Deployment Runbook: Values the chart requires](deployment-runbook.md#values-the-chart-requires).

## 📖 Tool names and namespacing

For operators and MCP server developers: why tool names have a service prefix,
and what changes when a backend supplies the prefix itself.

Every MCP client sees one flat list of tools from all services. If two services
advertised a tool with the same name, one would hide the other without an
error. The aggregator prevents this by adding each service's `prefix`:
condor-mcp's `query_jobs` reaches callers as `condor_query_jobs`. The broker
also uses the prefix in the other direction: routing, the permission check and
the audit record all find a tool's service from the `<prefix>_` at the start of
its name.

Some backends already prefix their own tools; rucio-mcp advertises
`rucio_list_dids` and `rucio_whoami`. Namespacing them again would give
`rucio_rucio_list_dids`, so such a service sets `apply_namespace: false` and
callers see the backend's names unchanged. The broker still routes by prefix,
so `prefix` is no longer a name the operator chooses freely: it must equal the
prefix the backend puts on its names. Per-tool `required_permission` keys and
`exclude_tools` entries are written with the backend's names too.

This has two consequences.

- **Only one such backend per prefix.** Two services with
  `apply_namespace: false` that advertise the same names (two rucio-mcp
  instances, for two Rucio sites) would hide each other. Set
  `apply_namespace: true` on both, with a different `prefix` each, and accept
  names such as `rucio-atlas_rucio_whoami` and `rucio-escape_rucio_whoami`.
- **A backend rename can break the service without a configuration change.**
  If the backend changes its prefix, for example from `atlas_opensearch_` to
  `aos_`, while the service entry still says `prefix: atlas_opensearch`, no
  tool can be routed and the service's tools disappear for every caller. The
  backend still answers and lists its tools without error. The fix is in the
  configuration: set `prefix` to the backend's new prefix and rename the
  per-tool `required_permission` keys and `exclude_tools` entries to match.
  Upgrade the backend and change the service entry in the same change.

The broker reports this mismatch in several places; see
[Tool-mapping drift](#tool-mapping-drift). The rule for backend developers is
[MCP Design Guide, P1: The prefix rule](mcp-design.md#p1-the-prefix-rule).

## 📋 Tool-mapping drift

For operators: where the broker reports that a service's configuration and the
tools its backend advertises no longer agree. The broker observes this when a
caller lists the service's tools, so each report shows the state at the most
recent listing.

| Kind | Meaning |
| --- | --- |
| `unroutable` | An `apply_namespace: false` backend advertises a tool without the service's `prefix`. No caller can reach it. |
| `unmapped` | A per-tool `required_permission` map has no key for an advertised tool and no `__default__`, so the tool is disabled. |
| `stale` | A per-tool `required_permission` key names a tool the backend does not advertise, usually after a rename. |
| component conflict | Two or more services serve the same resource URI, resource template or prompt name, for example two `apply_namespace: false` services in front of one backend. The broker cannot tell which service's permission applies, so it refuses every `resources/read` or `prompts/get` of it. Fix it by giving one service's components different names, or by removing one of the services. |

Component conflicts are recorded when a read is refused, not when a caller
lists components. A conflict nobody has tried to read is not reported, and a
conflict leaves the report when no read of it has been refused for
`retention_seconds` (24 hours).

| Where | What it shows |
| --- | --- |
| `GET /v1/admin/tool-mapping-drift`, and the portal's Admin page (callers with the `platform:diagnostics:read` permission only) | Per service: `prefix`, `advertised` and `routable` counts, and the `unmapped`, `stale` and `unroutable` tool names. `component_conflicts`: each conflicting component's `method` (`resources/read` or `prompts/get`), `component` (the URI, the URI template of a template, or the prompt name), `services`, and `observed_at`, the time of the last refused read. |
| `GET /v1/catalog` and `af_list_mcp_servers` | Status `misconfigured` ("No routable tools ...") when the backend advertises tools and none can be routed. If only some are unroutable, the status stays `available`. |
| Metrics | `af_mcp_service_tools_advertised` and `af_mcp_service_tools_routable` (gauges, label `service`); `af_mcp_tool_mapping_drift_total` (counter, labels `service` and `kind`). |
| Alert | `AfMcpServiceNoRoutableTools`, from the chart's optional PrometheusRule (`prometheusRule.enabled: true`), when routable stays at 0 while advertised is above 0 for 15 minutes. |
| Logs | `entitlement.tool_mapping_drift` once per change; `aggregator.tool_prefix_mismatch` (warning) per upstream listing, with `service`, `prefix`, `count` and a `sample` of the names; `mcp.component_owner_ambiguous` (warning) per refused component read, with `services` and `method`. |

## Worked examples

Two complete service additions, each with its credential wiring.

### 🔧 Worked example: a rucio-mcp service

For operators adding [rucio-mcp](https://rucio-mcp.readthedocs.io/en/latest/),
the MCP server for the Rucio data-management system. Rucio accepts more than
one kind of credential, and which one your deployment uses depends on how
Rucio is deployed for the experiment. The broker can supply two of them: a
VOMS proxy (`auth_type: x509`) or an OpenID Connect (OIDC) token that Keycloak
stored when the user linked their experiment account (`auth_type: bearer` with
a `keycloak-brokered` provider). How rucio-mcp authenticates to Rucio with
each credential is described in
[rucio-mcp's documentation](https://rucio-mcp.readthedocs.io/en/latest/); this
section covers only what the platform configures.

rucio-mcp serves each Rucio site (one Rucio instance, such as the instance of
one experiment) under its own path, `/site/<site>`, so the service `url` ends
in `/site/<site>`. rucio-mcp prefixes its own tools (`rucio_list_dids`,
`rucio_whoami`), so a single Rucio service sets `prefix: rucio` and
`apply_namespace: false`, and callers see `rucio_list_dids`. With two or more
sites, set `apply_namespace: true` and a different `prefix` on each; see
[Tool names and namespacing](#tool-names-and-namespacing).

**With a VOMS proxy (`auth_type: x509`).** This is the arrangement of the
reference deployment. It needs everything in
[Worked example: an x509 backend](#worked-example-an-x509-backend-ami-mcp)
(signing key, Vault, voms-token-service, an `x509` identity-provider entry);
rucio-mcp is one more target of the same entry.

1. Add the service entry:

    ```yaml
    aggregator:
      services:
        - name: rucio
          prefix: rucio
          apply_namespace: false
          url: http://rucio-mcp.my-namespace.svc.cluster.local/site/<site>
          auth_type: x509
          audience: rucio-mcp-<site>
          required_permission: read_data
    ```

2. Add `rucio` to the `targets` of the existing `x509` identity-provider
    entry (here it already lists `ami`):

    ```yaml
    broker:
      identityProviders:
        - type: x509
          alias: x509
          targets: ["ami", "rucio"]
          serviceUrl: https://voms-token-service.my-namespace.svc.cluster.local:8080
          voms: "<vo>"
    ```

3. Configure rucio-mcp to accept the broker identity token. In the reference
   deployment, the rucio-mcp chart sets `auth.mode: broker`, a `sites` list,
   `broker.issuer` to the broker's identity-token issuer
   (`broker.identityToken.issuer`; when that is empty,
   `https://<hosts.mcp>`), and `broker.audience` to the
   service entry's `audience` (`rucio-mcp-<site>` above). The issuer is the
   public origin in the token's `iss` claim, not the broker's in-cluster
   Service URL. Check the key names against rucio-mcp's documentation for
   the version you deploy.

**With a Keycloak-stored token (`auth_type: bearer`).** The user links their
experiment account in Keycloak once, Keycloak stores the token from that
identity provider, and the broker reads the stored token on each call and sends
it to rucio-mcp. Keycloak's Standard Token Exchange is not used: its tokens are
accepted only by services inside the facility.

1. Configure the experiment's identity provider in Keycloak with "Store
    Tokens" and "Stored Tokens Readable" on, grant callers the `read-token`
    role of Keycloak's `broker` client, and add a `keycloak-brokered` entry whose `alias` equals the Keycloak identity
    provider alias (the reference deployment's is `atlas-oidc`); see
    [Adding a new Identity Provider](identity-providers.md#adding-a-new-identity-provider)
    and
    [Deployment Runbook: Required Keycloak role](deployment-runbook.md#required-keycloak-role-brokers-read-token).

    ```yaml
    broker:
      identityProviders:
        - type: keycloak-brokered
          alias: <keycloak-idp-alias>
          targets: ["rucio"]
          displayName: "<Experiment> account"
          enables: "Rucio access on your behalf"
    ```

2. Add the service entry with `auth_type: bearer` (the default) and no
    `audience`:

    ```yaml
    aggregator:
      services:
        - name: rucio
          prefix: rucio
          apply_namespace: false
          url: http://rucio-mcp.my-namespace.svc.cluster.local/site/<site>
          required_permission: read_data
    ```

3. Configure rucio-mcp to accept the forwarded token as its documentation
   describes.

For either credential, add the `networkPolicy.egress.endpoints` entry for the
rucio-mcp host ([Step 4](#step-4-declare-the-pods-behind-the-service-for-the-networkpolicy)).
The URLs above carry no port, so the rule uses port 80; set `targetPort` when
the rucio-mcp pods listen on another port. Then verify with
`E2E_TOOL=rucio_whoami` ([Verification](#verification)).

### 🔧 Worked example: an x509 backend (ami-mcp)

For operators adding a backend whose per-user credential is a VOMS proxy; the
example is ami-mcp, the MCP server for the ATLAS Metadata Interface (AMI).
The broker never mounts user home directories. voms-token-service, a separate
service, mints the proxy from the user's grid certificate; the broker stores
the proxy and the user's passphrase in Vault, and the backend redeems the
proxy from the broker on each call:

```mermaid
flowchart TD
    user["user links once in the portal<br>(enters the certificate passphrase)"]
    mint["broker asks voms-token-service<br>to mint a VOMS proxy"]
    store["broker stores passphrase and proxy<br>in Vault"]
    user --> mint --> store
    client["MCP client calls an ami_ tool"]
    token["aggregator sends ami-mcp a broker identity token<br>(aud = the service's audience)"]
    verify["ami-mcp verifies the token<br>against the broker's JWKS"]
    redeem["ami-mcp redeems the proxy:<br>POST /v1/credentials/x509/redeem<br>(the broker re-mints an expired proxy<br>with the stored passphrase)"]
    run["ami-mcp calls AMI with the proxy"]
    client --> token --> verify --> redeem --> run
```

The backend's side of the token and the redeem call is in
[MCP Design Guide: Redeeming credentials](mcp-design.md#redeeming-credentials)
and [Example: the ami-mcp side of an x509 backend](mcp-design.md#example-the-ami-mcp-side-of-an-x509-backend).

1. **Signing key.** Set `broker.identityToken.existingSigningKeySecret` to a
   Secret with a `signing-key.pem` key; the chart does not create it (see
   [Deployment Runbook: Kubernetes Secrets](deployment-runbook.md#6-kubernetes-secrets)).
   The broker signs the identity tokens for the backend, for the redeem call and
   for the mint call with it, and refuses to start without it, naming the
   affected services.
2. **Vault.** Set the Vault connection (`broker.oauth21.tokenStore.vault`,
   at least `addr` and `authRole`) and `broker.vault.kvRoot`, with a Vault
   policy on `<kvRoot>/*`; see
   [Deployment Runbook: Vault or OpenBao](deployment-runbook.md#3-vault-or-openbao). Proxies and passphrases are stored under
   `<kvRoot>/x509`, one record per user shared by every `x509` entry; there is
   no in-memory store.
3. **voms-token-service.** Deploy it from its repository,
   [maniaclab/voms-token-service](https://github.com/maniaclab/voms-token-service).
   It is the only component that mounts the users' home directories
   (read-only), where their grid certificates are.
4. **Service entry.**

    ```yaml
    aggregator:
      services:
        - name: ami
          prefix: ami
          url: http://ami-mcp.my-namespace.svc.cluster.local:8000/mcp
          auth_type: x509
          required_permission: read_metadata
    ```

5. **Identity-provider entry.** One `x509` entry lists every `auth_type: x509`
    service in `targets`. `serviceUrl` and `voms` are required; `valid`
    defaults to `192:00`; `audience` is the `aud` that voms-token-service
    expects on the mint call. Several entries with different `serviceUrl` or
    `voms` values are allowed. The fields are described in
    [Identity provider types](identity-providers.md#identity-provider-types).

    ```yaml
    broker:
      identityProviders:
        - type: x509
          alias: x509
          displayName: "Grid certificate (x509)"
          enables: "VOMS proxy minting for x509 backends"
          targets: ["ami"]
          serviceUrl: https://voms-token-service.my-namespace.svc.cluster.local:8080
          voms: "<vo>"
    ```

6. **NetworkPolicy.** Add `networkPolicy.egress.endpoints` entries for the
   ami-mcp host and the voms-token-service host
   ([Step 4](#step-4-declare-the-pods-behind-the-service-for-the-networkpolicy)).
   The same entries let both reach the broker's JWKS.
7. **Configure ami-mcp** to verify broker identity tokens and redeem proxies
   (its `--auth broker` mode), with the service's `audience` (here the default,
   `ami`).

Verify:

1. `curl -s https://mcp.example.org/.well-known/jwks.json | jq .keys` returns a
   non-empty list.
2. As a user, link the grid certificate on the portal's Identities page.
3. Call a read-only `ami_` tool as that user from an MCP client, and find the
   `x509_proxy_release` record for the call in the broker's audit log. Until
   the user has linked, the redeem call fails and the backend tells the user to
   link the certificate in the portal.
