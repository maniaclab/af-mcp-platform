# AF MCP Platform

The AF MCP Platform is a credential-brokered [Model Context Protocol](https://modelcontextprotocol.io/) gateway that any ATLAS analysis facility can deploy: it authenticates callers against the facility's Keycloak, brokers per-user credentials to downstream systems (Rucio, PanDA, AMI, ATLAS GitLab, Jupyter, HTCondor, and more), and aggregates all registered MCP backends behind one URL. LLM clients never hold raw x509/IAM credentials — the broker is the strategic platform boundary, and the broker authorizes every tool invocation before it reaches any backend and writes an audit record for each one: a denied call when it is denied, an allowed call after the backend call returns.

The reference deployment is the [UChicago ATLAS Analysis Facility](https://af.uchicago.edu/), which runs this platform. The examples below use placeholder values (`example.org` hostnames, an `example` realm); hostnames, realm names and group mappings are per-deployment configuration, not platform requirements — see [docs/adding-a-service.md](docs/adding-a-service.md) and [docs/auth.md](docs/auth.md) for what's configurable per deployment.

## Architecture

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
        ├── ami-mcp           (ATLAS metadata interface)
        ├── condor-mcp        (HTCondor local cluster)
        ├── jupyterlab-mcp    (JupyterLab server / notebook management)
        ├── filesystem-mcp    (read-only AF filesystem access)
        └── ...               (Nth service — no code change)
```

## Quick Start for ATLAS AF Users

Point your MCP client at your facility's broker, shown here as `https://mcp.example.org/mcp`. The endpoint speaks standard MCP-over-HTTP (SSE or streamable-HTTP), so any client that supports the HTTP transport (Claude Desktop, Gemini, the MCP CLI, etc.) can connect.

Example `~/.config/claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "atlas-af": {
      "url": "https://mcp.example.org/mcp"
    }
  }
}
```

Most clients need nothing else configured: the first request 401s, the client discovers the broker's own OAuth endpoints, and a browser window opens to log in — Claude Desktop and Claude Code both work this way today. If your client can't do that browser-based flow (no browser to open, or it predates the MCP OAuth spec), mint a static Bearer token at `mcp-portal.example.org/tokens` and add it as an `Authorization` header instead — see [docs/auth.md](docs/auth.md#programmatic-client-bootstrap).

### How authentication works

Every caller — the portal SPA in your browser, or an MCP client like Claude Desktop — obtains its own bearer token via OIDC Authorization Code + PKCE against the facility's Keycloak realm (the `example` realm in the examples here), carrying the configured audience claim (`aud=mcp-gateway` by default). Nobody fetches, pastes, or configures a raw token by hand for the portal; MCP clients run the OIDC flow themselves.

- The broker's `HTTPBearer` dependency validates every request directly against that realm's JWKS — it's the sole validator, on both the MCP host and the portal host (`mcp.example.org` / `mcp-portal.example.org` in the examples). There's no ForwardAuth proxy in the `/v1` or `/mcp` path, or the portal's HTML, on either host — the portal SPA enforces its own client-side OIDC login.
- Once validated, the broker resolves your POSIX identity and brokers per-user credentials (ATLAS IAM token, x509/VOMS proxy) to whichever backend the tool call targets. **Your MCP client never sees those brokered credentials.**
- Most clients bootstrap their own bearer token via OAuth discovery against the broker's own `/v1/oauth/authorize`/`/v1/oauth/token` endpoints — see [docs/auth.md](docs/auth.md#mcp-oauth-discovery-pat-bootstrap-issue-140). A client that can't do that flow mints a static PAT from the portal's `/tokens` page instead — see [docs/auth.md](docs/auth.md#programmatic-client-bootstrap).

For the full credential chain — Keycloak, the broker's token validation, brokered ATLAS IAM tokens, and x509 proxy minting — see [docs/auth.md](docs/auth.md).

## Ecosystem

This repo is the broker + portal — the credential-brokering core. A full deployment pairs it with separate, independently-maintained backend MCP servers and credential-minting services, wired in through config, not code. The UChicago ATLAS AF reference deployment runs:

- **Backends:** [rucio-mcp](https://github.com/kratsg/rucio-mcp), [ami-mcp](https://github.com/kratsg/ami-mcp), [golang-htcondor](https://github.com/bbockelm/golang-htcondor) (HTCondor), [af-jupyterlab-mcp](https://github.com/maniaclab/af-jupyterlab-mcp), [af-filesystem-mcp](https://github.com/maniaclab/af-filesystem-mcp)
- **Credential-minting services:** [condor-token-service](https://github.com/maniaclab/condor-token-service), [krb5-token-service](https://github.com/maniaclab/krb5-token-service), [voms-token-service](https://github.com/maniaclab/voms-token-service), [af-credentials](https://github.com/maniaclab/af-credentials)

None of these are required by af-mcp-platform itself — a different facility registers its own mix of backends and credential services behind the same broker. See [docs/ecosystem.md](docs/ecosystem.md) for what each one does and how it plugs in.

## MCP Server Authors: the `af-mcp-builder` Skill

A backend fits the platform if it follows the MCP specification and the
checklist in the [MCP Design Guide](docs/mcp-design.md). The `af-mcp-builder`
agent skill (`skills/af-mcp-builder/`) audits an MCP server's codebase against
that checklist and reports, as a table of MUST and SHOULD findings with
`file:line` and a suggested change, what has to change. It works on Python
(fastmcp, `mcp` SDK) and Go (mcp-go, go-sdk, golang-htcondor style) servers.

Install it with the GitHub CLI's skill installer (`gh skill`, in preview):

```bash
gh skill install maniaclab/af-mcp-platform af-mcp-builder
```

Add `--agent claude-code --scope user` to install it for Claude Code in your
home directory; without `--agent`, `gh skill install` picks the default agent
for a non-interactive run (`gh skill install --help` lists the values).

Or, in Claude Code, install it as a plugin from this repo's marketplace
manifest (`.claude-plugin/marketplace.json`):

```text
/plugin marketplace add maniaclab/af-mcp-platform
/plugin install af-mcp-builder@af-mcp-platform
```

The skill carries no copy of the guide. It carries an index of item IDs and
one-line rules, and reads the canonical `docs/mcp-design.md` from a checkout or
fetches it from `raw.githubusercontent.com` (a symlink does not survive
`gh skill install`).

Both mechanisms were exercised when the skill was added, with `gh` and Claude
Code 2.1.323: `gh skill install` from a checkout (`--from-local`) and from
GitHub pinned to a commit (`--pin`), `gh skill publish --dry-run`,
`claude plugin marketplace add` and `claude plugin install` from a checkout and
from GitHub at a branch ref, and `claude plugin validate`. The unpinned commands
above resolve to the latest tagged release, or else the default branch, so they
work once this is merged. Publishing to a public marketplace is not done yet.

## For Operators

Deployment is via the Helm chart in [`charts/af-mcp-platform`](charts/af-mcp-platform) — `values.yaml` documents every configurable field. Follow the ordered [deployment runbook](docs/deployment-runbook.md) at a new facility; [docs/values-reference.md](docs/values-reference.md) tabulates every value. See [docs/architecture.md](docs/architecture.md) for the reference architecture and auth model.

Each release publishes the chart to GitHub's container registry as an OCI artifact, so a checkout is not needed to install it:

```bash
helm install af-mcp-platform oci://ghcr.io/maniaclab/charts/af-mcp-platform --version X.Y.Z -f values.yaml
```

The chart version equals the release tag without the `v`. See the [deployment runbook](docs/deployment-runbook.md#chart-source) for pulling the chart and for Flux.

The release images and the chart carry signed build provenance attestations. Check one before deploying it:

```bash
gh attestation verify oci://ghcr.io/maniaclab/af-mcp-platform-broker:X.Y.Z --owner maniaclab
```

The runbook lists the same check for the portal image and the chart.

`values.schema.json` validates every value before anything renders: `helm install`, `upgrade`, `template` and `lint` list all violations in one error (a misspelt key, a wrong type, an unsupported backend, a missing `oidc.issuer`, `portal.oidc.clientId` or `portal.brokerOrigin`, an empty `aggregator.services`, an empty `entitlements.group_permissions`, enabled ingress without `ingress.mcpHost`/`ingress.portalHost`, or an x509 identity provider without `voms`). The chart carries no facility-specific defaults: `ingress` hosts, the `oidc.issuer` realm and the group map are required, and `serviceMonitor` and `grafanaDashboard` are opt-in. [`examples/example-values.yaml`](charts/af-mcp-platform/examples/example-values.yaml) shows a worked set of facility values with placeholder names; The broker likewise refuses to boot without `OIDC_ISSUER`. Free-form blocks (`broker.env`, `resources`, annotations, `entitlements.target_action_types`) stay open.

## For Developers

The full new-contributor walkthrough lives in
[docs/local-development.md](docs/local-development.md): two-terminal broker +
portal workflow, the `BROKER_DEV_INSECURE_PRINCIPAL` bypass for clicking
through the UI without OIDC, `PORTAL_DEV_BROKER_URL` for a non-default
broker host, test/lint tasks, and a ports summary.

### Prerequisites

- [pixi](https://pixi.sh) installed (`curl -fsSL https://pixi.sh/install.sh | bash`)
- Node 22+ (for the portal)

### Start the broker locally

```bash
pixi run broker
```

The broker API is available at <http://localhost:8080/docs>.

### Start the portal locally

```bash
pixi run -e portal dev
```

### Run tests

```bash
pixi run -e dev test          # broker unit tests
pixi run test-spikes          # spike validation tests
pixi run -e portal portal-test # portal vitest suite
```

### Lint / format

```bash
pixi run -e dev lint
pixi run -e dev fmt
```

## License

MIT — see [LICENSE](LICENSE).
