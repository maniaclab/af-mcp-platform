# AF MCP Platform

The AF MCP Platform is a credential-brokered
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP) gateway that
any analysis facility (AF) running Keycloak, an open-source sign-in service,
can deploy in front of its own backend MCP servers. Users point one MCP client
at one endpoint; the gateway signs them in through the facility's Keycloak,
checks every tool call, and supplies each backend the credential it needs for
the calling user, so a large language model (LLM) client never holds a
backend credential.

This site is for the people who use, run, build for, or change the gateway.
Find your page in
[What this documentation covers](#what-this-documentation-covers), or go
straight to:

- [Connecting a Client](connecting-a-client.md), to connect your MCP client to
  a facility's gateway; the
  [top-level README](https://github.com/maniaclab/af-mcp-platform#-connect-an-mcp-client)
  has a short version.
- [Overview](overview.md), to describe this work to others without technical
  detail.

The reference deployment is the
[UChicago ATLAS Analysis Facility](https://af.uchicago.edu/); hostnames in
these pages are `example.org` placeholders. Source, issues and pull requests
are at
[maniaclab/af-mcp-platform](https://github.com/maniaclab/af-mcp-platform).
Questions about your access, your groups or your linked identities go to your
facility, not to this repository.

## 📋 What this documentation covers

For every reader: the pages, grouped by who reads them. Read the group that
matches your task.

**About the platform.** You need to describe this work to others, without
technical detail.

- [Overview](overview.md) — what the platform is, why it is needed, who
  benefits, and what it does not do.

**Using the platform.** You connect an MCP client to a facility's gateway and
call its tools.

- [Connecting a Client](connecting-a-client.md) — connecting Claude, Claude
  Code or another MCP client, linking the identities a service needs,
  diagnosing a failed call and the errors the gateway returns, reporting a
  problem to the facility, personal access tokens for scripts, and your rate
  limits and usage.

**Deploying and operating.** You run the gateway for a facility.

- [Deployment Runbook](deployment-runbook.md) — how the broker uses Keycloak,
  the ordered procedure from an empty Keycloak realm to a verified tool call,
  and operating a running release: key rotation, upgrades, failure modes.
- [Adding a Service](adding-a-service.md) — the configuration-only steps that
  connect a backend MCP server to the aggregator, the `services.yaml` field
  reference, and worked examples for a rucio-mcp service and an x509 backend.
- [Admin Capabilities](admin.md) — the `admin` permission, the admin tools for
  finding a user and cutting one off, maintenance mode, and the feedback inbox.
- [HTCondor Credmon](credmon.md) — delivering a user's linked credentials (an
  x509 proxy, a Kerberos ticket, a ServiceX token) to HTCondor batch jobs on
  worker nodes.
- [Observability](observability.md) — what the broker measures for each tool
  call, the usage store, Prometheus metrics, OpenTelemetry signals, and the
  names and fields of the audit line and other log lines.
- [Chart Values Reference](values-reference.md) — every Helm chart value with
  its type, default and description.
- [Identity Providers](identity-providers.md) — each provider type that
  supplies per-user backend credentials: its fields, boot checks, how users
  link it, and how its credential is refreshed; and the Client ID Metadata
  Document (CIMD).
- [Changelog](changelog.md) — the notable changes in every release, with
  breaking changes marked.

**How it works.** You want the design behind the gateway.

- [Architecture](architecture.md) — what the gateway guarantees, how a tool
  call travels through it, the `/v1` contract that is the platform boundary,
  audit and metering, and running more than one broker replica.
- [Authentication](auth.md) — how the broker identifies a caller, platform
  membership, authorization, personal access tokens, and how a per-user
  credential reaches a backend.

**Building MCP servers.** You write a backend MCP server to run behind the
gateway.

- [MCP Design Guide](mcp-design.md) — the checklist a backend meets to be
  onboarded, what it receives from the broker and may trust, and how to audit
  a server against the checklist.
- [Ecosystem](ecosystem.md) — the separately maintained backends and
  credential services, and how each one receives a credential.

**Contributing.** You change the broker, the portal or the chart.

- [Local Development](local-development.md) — running the broker and the
  portal on your own computer, the ways past authentication, the test and lint
  commands, the commit-message convention, and the design preview.
- [Testing](testing.md) — the unit, integration and end-to-end test tiers, how
  to run each, the shared test helpers, and the suites outside
  `broker/tests/`.
- [Portal Styling](portal-styling.md) — how the portal's styling is built:
  tokens, light and dark themes, the facility accent, icons, and the checks
  that keep it on the design contract.
- [Internals](internals.md) — the broker's import layers and startup, the
  aggregator's credential dispatch, the Vault-backed stores, and how personal
  access tokens, the `/v1/rate-limits` route and the x509 unlock limit are
  implemented.

## 📖 Architecture at a glance

For operators and developers who want the shape of the system before a
detailed page. One broker process serves two surfaces: the MCP aggregator at
`/mcp`, which LLM clients call, and the `/v1` HTTP API, which the portal and
scripts holding a Keycloak token call. The broker validates every bearer token
itself; no proxy in front of it checks tokens.

```mermaid
flowchart TD
    client["MCP client<br>(Claude, Claude Code, any MCP-over-HTTP client)"]
    browser["Browser<br>(portal: catalog, identities, tokens)"]
    keycloak["Facility Keycloak<br>(sign-in, groups, linked accounts)"]
    broker["Broker<br>/mcp aggregator and /v1 API<br>identity, authorization, credentials, audit"]
    creds["Credential services and stores<br>(for example proxy minting, Vault;<br>as the facility configures them)"]
    backends["Backend MCP servers<br>(for example data management, metadata,<br>batch jobs, notebooks, files)"]
    client -->|"own bearer token"| broker
    browser -->|"own bearer token"| broker
    broker -->|"groups, Unix account (POSIX),<br>stored upstream tokens"| keycloak
    broker -->|"obtains and stores<br>per-user credentials"| creds
    broker -->|"tool call, with the credential<br>the backend needs, if any"| backends
    backends -.->|"some backends redeem<br>the user's credential"| broker
```

A bearer token says only who the caller is, and the broker never forwards it
to a backend. The broker reads the caller's groups from Keycloak's directory,
decides what the caller may do, and then obtains the credential the target
backend needs, if it needs one. Every tool call is checked before it reaches a
backend and leaves one audit record, whatever the outcome. Adding a backend is
a configuration change, not a code change.
[Architecture](architecture.md) covers the guarantees and the path of a tool
call; [Authentication](auth.md) covers sign-in and every credential path.
