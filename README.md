# AF MCP Platform

The AF MCP Platform lets researchers at an analysis facility (AF) use the
facility's services from a large language model (LLM) client, such as Claude,
without giving the client their credentials. It is a credential-brokered
[Model Context Protocol](https://modelcontextprotocol.io/) (MCP) gateway that
any facility running Keycloak, an open-source sign-in service, can deploy in
front of its backend MCP servers. A user points one MCP client at one
endpoint. The gateway signs the user in through the facility's Keycloak,
checks every tool call, writes one audit record per call, and supplies each
backend the credential it needs for that user.

| You want to                                    | Read                                                                   |
| ---------------------------------------------- | ---------------------------------------------------------------------- |
| use a facility's gateway from your MCP client  | [Connect an MCP client](#-connect-an-mcp-client)                       |
| deploy the gateway for a facility              | [Deploy the chart](#-deploy-the-chart)                                 |
| understand how the gateway handles a call      | [How the gateway works](#-how-the-gateway-works)                       |
| build an MCP server for the gateway            | [Install the af-mcp-builder skill](#-install-the-af-mcp-builder-skill) |
| change this repository                         | [Develop locally](#-develop-locally)                                   |
| describe this work to others, without code     | [Overview](docs/overview.md)                                           |

The reference deployment is the
[UChicago ATLAS Analysis Facility](https://af.uchicago.edu/). Hostnames below
are `example.org` placeholders. The full documentation is at
[maniaclab.github.io/af-mcp-platform](https://maniaclab.github.io/af-mcp-platform/).

## 🔧 Connect an MCP client

For researchers whose facility runs the gateway. Your facility gives you two
addresses: the gateway, shown here as `https://mcp.example.org/mcp/`, and the
portal, shown here as `https://mcp-portal.example.org`. The portal's Overview
page also shows the gateway address under "Connect to this endpoint".

1. Add the gateway, with the trailing slash, as an HTTP MCP server. For Claude
    Code:

    ```bash
    claude mcp add --transport http af-mcp https://mcp.example.org/mcp/
    ```

    For Claude, add a custom connector with the same address.

2. Call any tool. The client opens your facility's login page in your browser
   and keeps the resulting token.

3. If a service says an identity is not linked, link it once on the portal's
   Identities page.

Without a browser, create a personal access token (PAT) on the portal's Tokens
page and send it as `Authorization: Bearer <your-token>`. Each client's steps
and the errors the gateway returns are in
[Connecting a Client](docs/connecting-a-client.md).

## 🔧 Deploy the chart

For operators deploying the gateway at a facility. The chart is installed
last: the [Deployment Runbook](docs/deployment-runbook.md) first sets up
Keycloak, Vault or OpenBao when your setup needs it, and the Kubernetes
Secrets the chart refers to, in the order that [The order of things](docs/deployment-runbook.md#-the-order-of-things)
lists.

Each release publishes the Helm chart to GitHub's container registry as an
Open Container Initiative (OCI) artifact; `X.Y.Z` is a release tag without its
`v` ([Chart source](docs/deployment-runbook.md#-chart-source)). Check the
chart's signed build provenance, then install it with your facility's values:

```bash
gh attestation verify oci://ghcr.io/maniaclab/charts/af-mcp-platform:X.Y.Z --owner maniaclab
helm install af-mcp oci://ghcr.io/maniaclab/charts/af-mcp-platform --version X.Y.Z -f my-values.yaml
```

The chart carries no facility defaults, and `values.schema.json` rejects a
values file without
[the values it requires](docs/deployment-runbook.md#values-the-schema-requires)
before anything renders. Further pages:

- [`examples/example-values.yaml`](charts/af-mcp-platform/examples/example-values.yaml),
  a worked set of values with placeholder names;
- the [Chart Values Reference](docs/values-reference.md), every value;
- [Adding a Service](docs/adding-a-service.md), connecting a backend MCP
  server through configuration.

## 📖 How the gateway works

For operators and MCP server developers who want the model behind the
sections above, and for users curious about it. One broker process serves two
surfaces: the MCP aggregator at `/mcp`, which MCP clients call, and the `/v1`
HTTP API, which the portal calls from the browser.

```mermaid
flowchart LR
    client["MCP client<br>(Claude, Claude Code, a script)"]
    portal["Portal, in the browser<br>(sign-in, identities, tokens, catalog)"]
    broker["Broker<br>/mcp aggregator and /v1 API<br>identity, authorization, credentials, audit"]
    keycloak["Facility Keycloak"]
    backends["Backend MCP servers<br>(registered in services.yaml)"]
    client -->|"personal access token"| broker
    portal -->|"Keycloak token"| broker
    broker -->|"validates tokens, reads groups"| keycloak
    broker -->|"identity token or per-user credential"| backends
```

On each tool call the broker validates the caller's token itself, reads the
caller's groups from Keycloak's directory (not from the token), and checks
them against the facility's policy. It then forwards the call with what the
backend needs for that user. Some backends receive only a broker identity
token; some receive a token the broker obtains for the user at another
system; a backend that needs an x509 proxy, a Kerberos ticket or a ServiceX
token receives a broker identity token and redeems the credential from the
broker. The broker writes one audit record per call, whatever the
outcome.

The token a client holds identifies the caller and nothing else. MCP OAuth
discovery ends with the broker issuing the client a PAT, and a token from the
portal's Tokens page is also a PAT. Only the portal holds a Keycloak token,
with the audience `mcp-gateway` by default. The credentials for backends, such
as a grid certificate or an account at an external service, are linked once
on the portal's Identities page; the LLM client never holds them.

This repository holds the broker, the portal and the chart. Backend MCP
servers and the services that mint credentials are separate repositories that
a facility connects through configuration, and none is required;
[Ecosystem](docs/ecosystem.md) lists them.

Further reading:
[How your client signs in](docs/connecting-a-client.md#-how-your-client-signs-in),
[How credentials reach backends](docs/auth.md#-how-credentials-reach-backends),
[What a backend receives and may trust](docs/mcp-design.md#what-a-backend-receives-and-may-trust),
and [Architecture](docs/architecture.md).

## 🔧 Install the af-mcp-builder skill

For developers of an MCP server that will sit behind the gateway. The
`af-mcp-builder` agent skill audits a server's code against the checklist in
the [MCP Design Guide](docs/mcp-design.md) and reports MUST and SHOULD
findings with `file:line` and a suggested change.

```bash
gh skill install maniaclab/af-mcp-platform af-mcp-builder
```

In Claude Code, the same skill installs as a plugin:

```text
/plugin marketplace add maniaclab/af-mcp-platform
/plugin install af-mcp-builder@af-mcp-platform
```

`gh skill` is in preview. [Auditing with the skill](docs/mcp-design.md#auditing-with-the-skill)
describes what it checks; [Adding a Service](docs/adding-a-service.md)
connects a finished server to a gateway.

## 🔧 Develop locally

For contributors to this repository. Install [pixi](https://pixi.sh/); it runs
every Python and Node tool.

```bash
pixi run -e bypass broker        # broker with the local auth bypass, port 8080
pixi run -e portal dev           # portal, port 4321 (second terminal)
pixi run -e dev test             # tests, without the e2e tier
pixi run -e dev lint-all         # ruff, import layers, mypy, pre-commit
pixi run -e portal portal-check  # portal format, lint, type and test checks
```

See [Local development](docs/local-development.md) and
[Testing](docs/testing.md).

## 📋 License

MIT; see [LICENSE](LICENSE).
