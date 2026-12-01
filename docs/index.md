# AF MCP Platform

The AF MCP Platform is a credential-brokered [Model Context Protocol](https://modelcontextprotocol.io/)
gateway that any analysis facility can deploy in front of its own backend MCP
servers. It gives an AF's users a single endpoint that:

- authenticates callers against the deployer's own Keycloak — every caller
  (MCP client or the portal SPA) presents its own bearer token, which the
  broker validates directly;
- brokers per-user credentials to downstream systems (Rucio, PanDA, AMI,
  ATLAS GitLab, Jupyter, HTCondor, …);
- aggregates every registered backend MCP server behind one URL.

LLM clients never hold raw x509 or IAM credentials. The broker authorizes
every method invocation (MCP "tool" call) before it reaches any backend, and
writes an audit record for each one: a denied call when it is denied, an
allowed call after the backend call returns.

The reference deployment is the [UChicago ATLAS Analysis Facility](https://af.uchicago.edu/).
The diagrams and examples below use placeholder
`example.org` endpoint names and values, not universal facts.

## Architecture at a glance

```
Claude / Gemini / any MCP client         Browser (portal SPA)
        │  own Bearer (OIDC)                     │  own OIDC login (client-side)
        ▼                                         ▼
mcp.example.org                         mcp-portal.example.org
(broker validates the                   (portal does its own OIDC;
 Bearer itself)                          /v1 + /mcp carry no gate)
        │                                         │
        └───────────────────┬─────────────────────┘
                             ▼
┌──────────────────────────────────────────────┐
│  FastMCP Aggregator  +  AF Credential Broker │
│  (FastAPI /v1 HTTP API)                      │
│  • Identity  • AuthZ  • Credential  • Audit  │
└──────────────────────────────────────────────┘
        │
        ├── rucio-mcp        (dataset / file catalog; ATLAS + ESCAPE)
        ├── ami-mcp          (ATLAS metadata interface)
        ├── condor-mcp       (HTCondor local cluster)
        ├── jupyterlab-mcp   (JupyterLab server / notebook management)
        ├── filesystem-mcp   (read-only AF filesystem access)
        └── …                (Nth service — no code change)
```

See [Architecture](architecture.md) for the full breakdown of the four
broker subsystems and the `/v1` contract, and
[Authentication](auth.md) for the credential-chain details.

## What this documentation covers

The pages are grouped by who reads them.

**About the platform.** You need to describe this work to others, without
technical detail.

- [Overview](overview.md) — what the platform is, why it was built, who
  benefits, and what it does not do.

**Using the platform.** You connect an MCP client to a facility's gateway and
call its tools.

- [Connecting a Client](connecting-a-client.md) — end-user setup for Claude,
  Claude Code, and any other MCP-over-HTTP client, plus the exact error
  strings you'll see if a prerequisite (permission, linked identity) is
  missing.

**Deploying and operating.** You run the gateway for a facility.

- [Deployment Runbook](deployment-runbook.md) — the ordered procedure from an
  empty Keycloak realm to a verified tool call, plus upgrades and failure
  modes.
- [Adding a Service](adding-a-service.md) — the five-step, config-only
  procedure for wiring a new MCP backend into the aggregator, with worked
  examples for a multi-site rucio-mcp and an x509 backend.
- [Admin Capabilities](admin.md) — configuring the admin group, the
  usage-for-other-users view, and maintenance mode (including its
  fail-open-on-store-outage limitation).
- [HTCondor Credmon](credmon.md) — delivering a user's credentials to
  HTCondor jobs on worker nodes.
- [Observability](observability.md) — operating the metering pipeline,
  usage store, metrics, and trace emission, plus the user-facing
  `GET /v1/usage` endpoint and how to join your own traces.
- [Chart Values Reference](values-reference.md) — every Helm chart value with
  its type, default and description.
- [Identity Providers](identity-providers.md) — the identity-provider types,
  how to add one, the boot rules each must satisfy, and token lifetimes.

**How it works.** You want the design behind the gateway.

- [Architecture](architecture.md) — the four broker subsystems (Identity,
  Authorization, Credential, Audit) and the `/v1` HTTP contract that is the
  platform boundary.
- [Authentication](auth.md) — the full credential chain: AF Keycloak, the
  broker's own bearer-token validation, ATLAS IAM brokered tokens, and
  x509/VOMS proxy minting.

**Building MCP servers.** You write a backend MCP server to run behind the
gateway.

- [MCP Design Guide](mcp-design.md) — the MUST/SHOULD checklist a backend
  meets to be onboarded, and how to audit a server against it.
- [Ecosystem](ecosystem.md) — the separately maintained backends and
  credential services the reference deployment runs.

**Contributing.** You change the broker, the portal or the chart.

- [Local Development](local-development.md) — running the broker and portal
  locally.
- [Testing](testing.md) — the unit, integration and e2e test tiers and how
  to run each.
- [Portal Styling](portal-styling.md) — how the portal's styling is built:
  tokens, light and dark themes, the facility accent, icons, and the tests
  and preview tooling that keep it on the design contract.
- [Internals](internals.md) — the broker's import layers and startup
  builders, the aggregator's credential dispatch, and Vault storage layering.

## Connecting an MCP client

See [Connecting a Client](connecting-a-client.md) for concrete config for
Claude, Claude Code, and other MCP-over-HTTP clients (the
[top-level README](https://github.com/maniaclab/af-mcp-platform#quick-start-for-atlas-af-users)
has a short version). Every client presents its own `aud=mcp-gateway` bearer
token directly to the broker; the portal obtains its own automatically via
OIDC, and MCP clients bootstrap theirs via MCP OAuth discovery against the
broker's own OAuth endpoints — the recommended path (issue maniaclab/af-mcp-platform#140). Pasting a
static token minted from the portal's `/tokens` page remains the fallback
for clients that can't run the discovery flow. The
[Authentication](auth.md) page walks through every hop of the credential
chain.

## Repository

Source, issues, and PRs live at
[maniaclab/af-mcp-platform](https://github.com/maniaclab/af-mcp-platform).
