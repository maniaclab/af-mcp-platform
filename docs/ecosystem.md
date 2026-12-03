# Ecosystem

This page is for Model Context Protocol (MCP) server developers and for
operators planning a deployment. A deployment of this platform is several
independently maintained repositories; the page lists each one, says what it
does, and says how the platform supplies it a credential. The list holds the
components that make up the UChicago ATLAS Analysis Facility's deployment, the
reference deployment, and further backends outside that deployment, each
labeled. Another facility registers its own mix behind the same broker. To use
a deployment, see [Connecting a Client](connecting-a-client.md); for what the
platform is and why it exists, see [Overview](overview.md).

## 📋 The broker and portal

For operators and developers placing the other components: this repository,
[af-mcp-platform](https://github.com/maniaclab/af-mcp-platform), is the one
part every deployment runs. It holds:

- the broker: one process serving the MCP aggregator at `/mcp` and the `/v1`
  HTTP API. It authenticates and authorizes callers, obtains per-user
  credentials, and forwards tool calls to backends
  ([Architecture](architecture.md)). It also serves its own gateway tools
  under the reserved `af` prefix
  ([Naming conventions and reserved names](adding-a-service.md#naming-conventions-and-reserved-names));
- the portal, where users sign in, link identities, and see the catalog.

The broker mints no grid credential and runs no compute. Every other
component below is reached through configuration only: an identity-provider
entry in the chart value `broker.identityProviders` (the `IDENTITY_PROVIDERS`
environment variable; see [Identity Providers](identity-providers.md)) or a
service entry in `aggregator.services` (the `services.yaml` registry; see
[Adding a Service](adding-a-service.md)).

## 📋 Credential-minting services

For operators wiring an identity-provider type: each of these services mints a
credential on the user's behalf when the broker asks, and authenticates the
broker by a short-lived broker identity token. Every type below needs the
broker's signing key, and every type except `condor-token` also needs Vault
([Boot-time checks](identity-providers.md#boot-time-checks)). Backend
developers never call these services directly. A backend that needs an x509
proxy, a Kerberos ticket, or a ServiceX access token redeems it from the
broker through af-credentials; an HTCondor backend receives the IDTOKEN as
its bearer token and redeems nothing.

| Service | Mints | Identity-provider type |
| --- | --- | --- |
| [voms-token-service](https://github.com/maniaclab/voms-token-service) | x509 Virtual Organization Membership Service (VOMS) proxies from the user's own grid certificate; the only component that mounts user home directories. The broker stores the proxy in Vault. | [`x509`](identity-providers.md#x509-voms-proxies) |
| [krb5-token-service](https://github.com/maniaclab/krb5-token-service) | CERN Kerberos tickets from the password or keytab the user linked | [`krb5-token`](identity-providers.md#krb5-token-kerberos-tickets) |
| [condor-token-service](https://github.com/maniaclab/condor-token-service) | HTCondor IDTOKENs for the caller's POSIX identity, next to the pool's signing key, which never leaves HTCondor's infrastructure | [`condor-token`](identity-providers.md#condor-token-htcondor-idtokens) |
| [servicex-token-service](https://github.com/maniaclab/servicex-token-service) | ServiceX access tokens, in exchange for the user's stored ServiceX refresh token | [`servicex-token`](identity-providers.md#servicex-token-servicex-access-tokens) |

Two components run beside the systems that use a credential, not beside the
broker:

| Component | Role |
| --- | --- |
| [af-credentials](https://github.com/maniaclab/af-credentials) | Python library a backend uses to verify the broker identity token and redeem the caller's x509 proxy, Kerberos ticket, or ServiceX access token at `POST /v1/credentials/<kind>/redeem`, so the credential never passes through the aggregator or the large language model (LLM) client ([What a backend receives and may trust](mcp-design.md#what-a-backend-receives-and-may-trust)) |
| [af-credmon](https://github.com/maniaclab/af-credmon) | HTCondor credential monitor on the access point; places the user's broker-held x509 proxy, Kerberos ticket, and ServiceX access token on worker nodes for batch jobs ([HTCondor credmon integration](credmon.md)) |

## 📋 Backend MCP servers

For MCP server developers: each backend below, except indico-mcp, is a
working example of one credential path. The `auth_type` column is the
service entry's value
([`services.yaml` field reference](adding-a-service.md#servicesyaml-field-reference));
the last column is the identity-provider type that supplies the credential.
The rows from rucio-mcp to servicex-mcp are the reference deployment's
catalog; the last three rows are backends that are not in it.

| Server | What it does | `auth_type` | Credential |
| --- | --- | --- | --- |
| [rucio-mcp](https://github.com/kratsg/rucio-mcp) | Rucio, ATLAS distributed data management: datasets, files, replicas, replication rules | `x509` or `bearer` | Depends on how Rucio is deployed for the experiment: an x509 proxy (`x509`, the reference deployment), or the ATLAS Identity and Access Management (IAM) token from Keycloak's stored brokered token (`keycloak-brokered`). [Worked example](adding-a-service.md#worked-example-a-rucio-mcp-service) |
| [ami-mcp](https://github.com/kratsg/ami-mcp) | ATLAS Metadata Interface (AMI): dataset provenance and physics metadata | `x509` | x509 proxy redeemed through af-credentials. [Worked example](adding-a-service.md#worked-example-an-x509-backend-ami-mcp) |
| [golang-htcondor](https://github.com/bbockelm/golang-htcondor) | HTCondor client library whose MCP server submits, queries, and manages batch jobs | `bearer` | HTCondor IDTOKEN from condor-token-service (`condor-token`) |
| [af-jupyterhub-mcp](https://github.com/maniaclab/af-jupyterhub-mcp) | Starts, stops, and deletes the user's JupyterHub named servers and works inside them, through the JupyterHub REST API | `bearer` | The user's own JupyterHub token; the broker is an OAuth 2.1 client of JupyterHub (`oauth21-direct`; JupyterHub is the reference deployment's `oauth21-direct` provider). [Configuration](identity-providers.md#confidential-oauth21-direct-clients) |
| [af-filesystem-mcp](https://github.com/maniaclab/af-filesystem-mcp) | Read-only browsing of the user's own `/home/<user>` and `/data/<user>` | `bearer` | Broker identity token with the caller's POSIX identity (`broker-issued`, `requires_posix: true`) |
| ATLAS OpenSearch, through [atlas-search-mcp-bridge](https://github.com/maniaclab/atlas-search-mcp-bridge) | CERN's OpenSearch cluster serves its own MCP endpoint behind Kerberos authentication (Simple and Protected GSSAPI Negotiation Mechanism, SPNEGO); the bridge verifies the broker identity token, redeems the Kerberos ticket, and forwards each request with Kerberos authentication | `krb5` | Kerberos ticket redeemed through af-credentials (`krb5-token`) |
| [servicex-mcp](https://github.com/maniaclab/servicex-mcp) | Wraps the `servicex` Python client as MCP tools for ServiceX, the IRIS-HEP on-demand data-delivery service | `servicex` | ServiceX access token redeemed through af-credentials (`servicex-token`) |
| [af-jupyterlab-mcp](https://github.com/maniaclab/af-jupyterlab-mcp) | Creates, inspects, and deletes per-user JupyterLab servers directly on a Kubernetes cluster, without JupyterHub, and works inside them. Listed in the development registry, `broker/src/af_mcp_broker/mcp/services.yaml` | `bearer` | Broker identity token with the caller's POSIX identity (`broker-issued`, `requires_posix: true`) |
| [indico-mcp](https://github.com/cohm/indico-mcp) | Searches categories and events, reads agendas, contributions, and attachments, and books rooms on an Indico instance, such as CERN's | `bearer` | On the broker's side, the user's own Indico token, with the broker as an OAuth 2.1 client of Indico (`oauth21-direct`). The server on the main branch of cohm/indico-mcp does not yet accept each caller's own token over HTTP, so this path does not work end to end with it. Indico tokens do not expire and come with no refresh token ([Rejected `oauth21-direct` tokens](identity-providers.md#rejected-oauth21-direct-tokens)) |
| GitLab's built-in MCP server ([documentation](https://docs.gitlab.com/user/gitlab_duo/model_context_protocol/mcp_server/)) | GitLab serves its own MCP endpoint at `/api/v4/mcp` on an instance, such as CERN's GitLab; there is no separate repository to deploy | `bearer` | The user's own GitLab token; the broker is an OAuth 2.1 client of GitLab (`oauth21-direct`) |

## 📖 Deploying your own mix

For operators planning a deployment and developers deciding how their server
authenticates: no component above is required by af-mcp-platform. The broker
knows each one only by its configuration entries, so a facility or experiment
deploys the same chart and registers the backends and credential services
that fit its own systems. Registering a backend is a configuration change with
no broker code change.

Which credential a backend gets follows from what the system behind it
trusts. There are three cases:

- The system trusts an identity outside the facility, such as ATLAS IAM. It
  gets a brokered token or an x509 proxy, and the user links that identity
  once.
- The system has its own accounts and issues its own credential: an OAuth
  authorization server (JupyterHub, Indico, GitLab), Kerberos, or ServiceX.
  The user links that account once, by authorizing the broker or by giving it
  a password, keytab, or refresh token. The broker then works from what the
  user linked until it expires or the system rejects it.
- The system trusts the facility itself. It gets a broker identity token, or
  an HTCondor IDTOKEN that condor-token-service issues against one, and the
  user links nothing.

The same server can therefore run with different credentials at different
facilities, as rucio-mcp does. The reasons are in
[Authentication: Federated and facility-native backends](auth.md#federated-and-facility-native-backends);
the rules a new backend follows are in the [MCP Design Guide](mcp-design.md).
