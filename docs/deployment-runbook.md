# Deployment Runbook

This runbook is for the operator who deploys the `af-mcp-platform` Helm chart
at a facility and keeps it running. It has two parts: **Deploy**, an ordered
procedure from an empty Keycloak realm to a verified tool call, and
**Operate**, for a running release (key rotation, upgrades, failure modes).
For what the platform is, without deploying it, see [Overview](overview.md).
Read [How the broker uses Keycloak](#how-the-broker-uses-keycloak) first if you
plan a new realm.
Every hostname, realm and address below is a placeholder (`example.org`, the
documentation ranges `192.0.2.0/24` and `2001:db8::/32`); substitute your own.

The chart deploys the broker and the portal. You bring Keycloak, and, when your
configuration needs them, Vault or OpenBao, Postgres and Redis; the chart
consumes them through values and Secrets you create. The chart never creates a
Secret.

**Keycloak is required.** The broker reads groups and POSIX identity through
Keycloak's Admin REST API, fetches upstream tokens from Keycloak's stored
brokered token endpoint, and relies on Keycloak account linking, so another
OpenID Connect provider cannot replace it today. [How the broker uses
Keycloak](#how-the-broker-uses-keycloak) explains each dependency;
[issue #547](https://github.com/maniaclab/af-mcp-platform/issues/547) tracks
support for other identity providers.

Companion pages:

- [Chart Values Reference](values-reference.md): every value, its type, default and whether it is required.
- [`examples/example-values.yaml`](https://github.com/maniaclab/af-mcp-platform/blob/main/charts/af-mcp-platform/examples/example-values.yaml): the facility-specific values the chart has no default for.
- [Authentication](auth.md): how the broker authenticates and authorizes a request.
- [Adding a Service](adding-a-service.md): the `aggregator.services` and `identityProviders` entries.
- [Admin Capabilities](admin.md): the `admin` permission and maintenance mode.
- [Connecting a Client](connecting-a-client.md): for the users of a deployment.

## 📖 How the broker uses Keycloak

This section explains the Keycloak dependencies behind step 2, for an operator
who plans a realm or debugs a token that does not carry what was expected.

### Keycloak is required

The broker works only with a Keycloak realm today. Any OpenID Connect (OIDC)
provider can issue a token, but the broker also uses three Keycloak-specific
interfaces:

- **The Admin REST API**, for each caller's groups and POSIX identity
  (`KeycloakPrincipalDirectory`, through the admin service account).
- **The stored brokered token endpoint**, `{issuer}/broker/{alias}/token`, for
  the credential of every `keycloak-brokered` identity provider.
- **Keycloak account linking**, which the portal starts so that a user can link
  an upstream account to their realm account.

Support for other identity providers is tracked in
[issue #547](https://github.com/maniaclab/af-mcp-platform/issues/547).

### Groups and POSIX identity come from Keycloak, not from the token

The broker does not read group membership or POSIX identity from token claims,
for a Keycloak token and for a personal access token (PAT) alike. It asks the
Admin REST API and keeps the answer in a principal cache, refreshed in the
background about every `PRINCIPAL_CACHE_REFRESH_SECONDS` (default 45 seconds). A change in Keycloak
therefore takes effect on the user's next request after a refresh, without a
new login. When Keycloak cannot be reached, the broker keeps serving a cached
entry for up to `PRINCIPAL_CACHE_MAX_STALENESS_SECONDS` (default 6 hours), then
refuses the request. [Authentication](auth.md#authorization-is-an-attribute-of-the-principal-not-the-token)
explains the design.

### Client scope Scope tab: a filter, not a grant

A client scope's **Scope** tab looks like a place to grant a role to everyone
who receives the scope. It is not. Keycloak's own banner on that tab says:

> If there is no role scope mapping defined, each user is permitted to use
> this client scope. If there are role scope mappings defined, the user must
> be a member of at least one of the roles.

A role listed there **restricts** the scope to users who already hold the role.
It grants the role to no one. The mappers of a scope run only for users who
receive the scope, so a user excluded by the Scope tab also loses what the
scope's Audience mapper adds: their token has no `aud` entry for it. If a
decoded token lacks an expected audience and its scope has a Scope-tab role,
check this first.

### The audience decides who reaches the broker, not what they may do

The audience scope answers one question: is this token meant for this broker?
It carries no role restriction, so every user who logs in through a client
with the scope receives the audience. What a user may do is decided only by
`entitlements.group_permissions`, from the groups the broker resolves. This
keeps the `__authenticated__` permission tier reachable for every signed-in
user, and it keeps `read-token`, which only `keycloak-brokered` providers need,
independent of access to the broker.

A token can also list `broker` in `aud`: Keycloak's built-in `roles` scope adds
it for any user who holds a `broker` client role such as `read-token`. The
broker checks only that `aud` contains its own audience, so the extra entry has
no effect.

## Deploy

From the chart source to a verified tool call; [The order of things](#the-order-of-things)
lists the steps and what each one produces.

### 🔧 Chart source

Each release publishes the chart to `oci://ghcr.io/maniaclab/charts/af-mcp-platform`. The chart version equals the release tag without its `v` (tag `v1.2.3` is chart `1.2.3`). The commands below use `X.Y.Z` for it; pick a release from the repository's tags.

```bash
# Install straight from the registry:
helm install af-mcp oci://ghcr.io/maniaclab/charts/af-mcp-platform --version X.Y.Z -f my-values.yaml

# Or pull it to inspect, lint and template locally:
helm pull oci://ghcr.io/maniaclab/charts/af-mcp-platform --version X.Y.Z --untar
helm lint af-mcp-platform -f my-values.yaml
```

Every release image and chart carries a signed build provenance attestation (GitHub artifact attestations, Supply-chain Levels for Software Artifacts (SLSA) provenance), stored in the registry next to the artifact. Verify before installing, with the GitHub CLI:

```bash
# The chart in the registry:
gh attestation verify oci://ghcr.io/maniaclab/charts/af-mcp-platform:X.Y.Z --owner maniaclab

# The packaged chart file from `helm pull`:
helm pull oci://ghcr.io/maniaclab/charts/af-mcp-platform --version X.Y.Z
gh attestation verify af-mcp-platform-X.Y.Z.tgz --owner maniaclab

# The images:
gh attestation verify oci://ghcr.io/maniaclab/af-mcp-platform-broker:X.Y.Z --owner maniaclab
gh attestation verify oci://ghcr.io/maniaclab/af-mcp-platform-portal:X.Y.Z --owner maniaclab
```

Flux can consume the same artifact, either as an `OCIRepository` (`spec.url: oci://ghcr.io/maniaclab/charts/af-mcp-platform`, `spec.ref.tag: X.Y.Z`) that a `HelmRelease` references through `chartRef`, or as a `HelmRepository` with `spec.type: oci` and `spec.url: oci://ghcr.io/maniaclab/charts` that a `HelmRelease` references through `chart.spec.chart: af-mcp-platform`. Argo CD and other OCI-aware tools take the same URL. A checkout of this repository pointed at `charts/af-mcp-platform` also works, and is the way to test unreleased chart changes.

Steps 8 and 9 below use the checkout path; substitute the registry reference or the pulled directory.

### 🔧 The order of things

Create things in this order; each step needs the output of the ones before it.

| Step | What | Produces |
| --- | --- | --- |
| 1 | Pick names | namespace, release name, `hosts.mcp`, `hosts.portal` |
| 2 | Keycloak | `oidc.issuer`, portal client id, audience, admin client id and secret, group names |
| 3 | Vault/OpenBao (for more than one replica, PATs that survive a restart, an `x509`, `krb5-token` or `servicex-token` provider, or credmon) | `vault.addr`, auth role, `kvRoot` |
| 4 | Postgres (optional) | data source name (DSN) Secret |
| 5 | Redis (needed for more than one replica) | URL Secret |
| 6 | Kubernetes Secrets | every `existing*Secret` the values name |
| 7 | Values file | `my-values.yaml` |
| 8 | Render and lint | proof the values are complete, before anything is installed |
| 9 | Install | the release |
| 10 | Verify | health, API, tool call, NetworkPolicy |

### 🔧 1. Pick names

- **Namespace**: for example `af-mcp`. Everything the chart renders lands in the release namespace.
- **Release name**: the chart's resource names are `<release>-af-mcp-platform-broker`, `<release>-af-mcp-platform-portal` and so on. When the release name already contains `af-mcp-platform`, the chart name is not repeated. Set `fullnameOverride` only if you need an exact prefix.
- **Two hostnames**: `hosts.mcp` (the broker: `/v1`, `/mcp`, the `/.well-known/` documents) and `hosts.portal` (the portal; it also routes the broker paths, so a browser can call the API same-origin). Both need DNS and a TLS certificate. Set `ingress.className` (default `nginx`) to your ingress controller's class. With cert-manager, put the `cert-manager.io/cluster-issuer` annotation under `ingress.annotations`; the chart sets none because the issuer is a fact about your cluster.

If your cluster has no ingress controller the chart manages, set `ingress.enabled: false`; `hosts.mcp` and `hosts.portal` are still required, because the broker's own configuration reads them.

### 🔧 2. Keycloak

Configure everything in this step in the one realm named by `oidc.issuer` (for
example `https://auth.af.example.org/realms/example`). The broker reads this
realm but never changes its configuration. The subsections below follow
dependency order; the admin console paths are those of the Keycloak admin
console.

#### Audience client scope

Create a client scope (for example `mcp-gateway`) with an **Audience** mapper
whose included custom audience is the value of `broker.oidc.audience` (default
`mcp-gateway`). The broker accepts only tokens whose `aud` contains this value.
Leave the scope's **Scope** tab empty: a role listed there restricts the scope
instead of granting anything (see
[Client scope Scope tab: a filter, not a grant](#client-scope-scope-tab-a-filter-not-a-grant)).

Do not add a groups or POSIX claim mapper for the broker. It reads group
membership and POSIX identity from Keycloak directly and ignores such claims in
a token, so mappers that already exist for other applications can stay.

#### Portal client

A public client for the portal's browser login:

- Client authentication **Off**, Standard flow **On**, Proof Key for Code
  Exchange (PKCE) method `S256`.
- Valid redirect URI `https://<hosts.portal>/callback`, valid post-logout
  redirect URI `https://<hosts.portal>/`, web origin `https://<hosts.portal>`.
- The audience scope attached as a **Default** scope.

Its client id is `portal.oidc.clientId`. Set `portal.oidc.scope` to
`openid profile email <audience scope>`; the default, `openid profile email`,
omits the audience.

#### Operator setup: the Keycloak admin service account

The broker resolves each caller's current groups and POSIX identity through the
Keycloak Admin REST API (`GET /admin/realms/{realm}/users/{id}` and
`GET /admin/realms/{realm}/users/{id}/groups`) with this service account. It is
required: the broker refuses to start without it.

1. **Clients → Create client**, in the realm of `oidc.issuer`.
2. Client authentication **On**, Service accounts roles **On**, Standard flow
   **Off**.
3. Under **Service accounts roles**, assign only the `realm-management` client
   roles **`view-users`** and **`query-groups`**. The account only reads user
   and group data; do not grant `manage-users` or `realm-admin`.
4. On Keycloak 26.8.2 or later: **Client scopes → Add client scope →
   `kc-admin-api`**, as **Default**. From 26.8.2 the Admin REST API accepts
   only tokens that carry this built-in scope and its audience; the upgrade
   creates the scope but attaches it only to `admin-cli` and
   `security-admin-console`. It must be Default, because the broker's
   `client_credentials` request sends no `scope` parameter. On an older
   Keycloak the scope does not exist yet; add it right after upgrading. Do not
   turn the check off with `--spi-admin--audience-check-enabled=false`.
   Without the scope, every Admin REST API call fails with `401`; see
   [Admin API 401 after upgrading Keycloak to 26.8.2 or later](#admin-api-401-after-upgrading-keycloak-to-2682-or-later).
   Upstream: the
   [26.8.2 upgrade note](https://github.com/keycloak/keycloak/blob/26.8.2/docs/documentation/upgrading/topics/changes/changes-26_8_2.adoc)
   and the
   [Admin REST API audience](https://github.com/keycloak/keycloak/blob/26.8.2/docs/documentation/server_admin/topics/admin-console-permissions/admin-api-audience.adoc)
   page.
5. Copy the **Client ID** into `broker.keycloakAdmin.clientId`. Put the
   **Client secret** from the **Credentials** tab in a Secret under the key
   `keycloak-admin-client-secret`, and name that Secret in
   `broker.keycloakAdmin.existingClientSecretSecret` (step 6 lists every
   Secret).

#### Groups

Create the groups that receive permissions, and assign users to them. The
broker grants permissions per group through `entitlements.group_permissions`;
[Group-to-Permission Mapping Example](#group-to-permission-mapping-example)
under step 7 shows the values; the `admin` and `platform:*` permissions there make a group's
members platform admins ([Admin Capabilities](admin.md)). Two more values name
groups:

- `broker.accessGroups`: the groups whose members may use the platform at all
  (required unless `broker.openToAllUsers` is true; see step 7).
- `broker.groupFullPath`: `false` (default) matches a group by its name
  (`users`); `true` matches its full path (`/example/users`). Use `true` when
  names alone are ambiguous in your realm. The keys of `group_permissions` must
  then be full paths.

#### POSIX attributes

Only needed when a service uses the caller's POSIX identity (uid, gid, Unix
user name), for example home-directory access, job submission or x509 proxy
minting. The broker reads three user-profile attributes:

| Chart value | Environment variable | Default |
| --- | --- | --- |
| `broker.posixAttributes.uid` | `POSIX_UID_ATTRIBUTE` | `uid` |
| `broker.posixAttributes.gid` | `POSIX_GID_ATTRIBUTE` | `gid` |
| `broker.posixAttributes.unixname` | `POSIX_UNIXNAME_ATTRIBUTE` | `unixname` |

Set them to the attribute **keys** of your realm (a realm federated from LDAP
often uses `uidNumber` and `gidNumber`). **Realm settings → User profile →
Attributes** shows each key next to its display label; the label (for example
"Unix UID") is not the key. A user without these attributes still
authenticates; only a backend that needs POSIX identity refuses them, with an
error that names the attribute keys it looked for.

Only administrators may edit these attributes. The broker puts them into
HTCondor tokens, broker identity tokens and proxy-minting requests, so a user
who could edit them could act as another POSIX user. In **Realm settings → User
profile → Attributes**, select each of the three attributes and, under
**Permission**, set **Who can edit** to **Admin** only (clear **User**). Keep
the realm's **Unmanaged Attributes** setting at **Disabled** or **Admin can
edit**, so that a user cannot add an attribute the profile does not declare.

#### Required Keycloak role: `broker`'s `read-token`

Only for `keycloak-brokered` identity providers: an upstream identity provider
configured in this realm whose tokens the broker hands to a backend. (The
reference deployment uses one with the alias `atlas-oidc`, for ATLAS Identity
and Access Management (IAM) tokens to Rucio, PanDA and AMI.) The broker
fetches the token that Keycloak stored when the user linked their upstream
account, from
`GET {issuer}/broker/{alias}/token`, with the user's own access token.

1. **Identity Providers → `<alias>` → Settings**: turn on **Store Tokens** and
   **Stored Tokens Readable**.
2. Grant users the **`read-token`** role of the built-in **`broker`** client.
    Every realm has this client. A client scope's Scope tab does not grant the
    role (see [Client scope Scope tab: a filter, not a grant](#client-scope-scope-tab-a-filter-not-a-grant)).
    Grant it in one of two ways:
    - **Group membership** (recommended when the realm serves more than this
        platform): **Groups → `<group>` → Role mapping → Assign role**, filter by
        clients, `broker` → `read-token`. `read-token` lets its holder read the
        stored token of *every* identity provider in the realm, so limit it to the
        users who need it.
    - **Realm default role** (for a realm used only by this platform):
        **Realm roles → `default-roles-<realm>` → Associated roles → Assign
        role**, `broker` → `read-token`. Every user in the realm then holds it.
3. Add the provider to `broker.identityProviders` as a `keycloak-brokered` entry
   with its `alias` ([Adding a Service](adding-a-service.md)).

Without either the two flags or the role, Keycloak answers the token request
with:

```text
HTTP 403
{"errorMessage":"Client [<client_id>] not authorized to retrieve tokens from identity provider [<alias>]."}
```

To check a user, decode their access token: `read-token` must appear in
`resource_access.broker.roles`. A user without the role sees "Access required"
for that provider on the portal's Identities page, not "Not linked", and the
portal tells them to contact the facility's support contact (see
[Support contact](#support-contact)) instead of linking again.

Users link the upstream account from the portal's Identities page, which uses
Keycloak's account-linking action. Until they link, the tools that need the
provider are left out of their tool list, and a call to one of them by name
returns a "not linked" error.

### 🔧 3. Vault or OpenBao

The `in-memory` stores, which are the default, live in one broker process: a
replica does not see what another one stored, and a restart or rollout loses
everything. For the token registry (PATs) and the OAuth 2.1 token store (linked
`oauth21-direct` accounts), that means a PAT works on one replica only and
every rollout invalidates every PAT and link. For maintenance mode, it means a
toggle reaches only the replica that handled it. Redis (step 5) holds none of
these stores.

Skip this step only for a single replica whose PATs and links may be lost on
restart, with no `x509`, `krb5-token` or `servicex-token` identity provider and
no HTCondor credmon. With the default `replicaCount: 2`, set at least
`broker.tokenRegistry.backend` and `broker.oauth21.tokenStore.backend` to
`vault`, and `broker.maintenanceMode.backend` to `vault` or `postgres`
(step 4).

For any configuration that uses Vault, you need a Vault-compatible server with
a key-value version 2 (KV v2) secrets engine and the Kubernetes auth method.
The chart does not deploy one.

Every Vault-backed store lives under one root, `<kvRoot>/<store>`, on the KV
mount `broker.oauth21.tokenStore.vault.kvMount` (default `secret`). The stores
are `tokens`, `token-registry`, `client-authorizations` (it follows
`broker.tokenRegistry.backend`), `principal-cache`, `maintenance-mode`,
`x509`, `krb5`, `servicex`, `credmon` and `offboarding`.

1. Enable KV v2 at the mount if it is not enabled yet:
   `vault secrets enable -path=secret kv-v2`.
2. Enable the Kubernetes auth method (default mount `kubernetes`, value
   `broker.oauth21.tokenStore.vault.authMount`) and configure it for your
   cluster.
3. Write a policy that grants the release its own subtree. Replace `secret`
    with your KV mount and `af-mcp` with your `kvRoot`:

    ```hcl
    path "secret/data/af-mcp/*" {
      capabilities = ["create", "read", "update", "delete"]
    }
    path "secret/metadata/af-mcp/*" {
      capabilities = ["read", "list", "delete"]
    }
    ```

    This covers every store, including what the credmon sync needs.

4. Create a Kubernetes auth role bound to the broker's ServiceAccount
   (`<release>-af-mcp-platform` unless you set `serviceAccount.name`) in the
   release namespace, with that policy. Its name is
   `broker.oauth21.tokenStore.vault.authRole`.

Then choose, store by store, which stores are durable. `kvRoot` is required as
soon as any store, or an `x509`, `krb5-token` or `servicex-token` provider, uses
Vault:

```yaml
broker:
  vault:
    kvRoot: af-mcp
  oauth21:
    tokenStore:
      backend: vault
      vault:
        addr: https://vault.example.org
        authRole: af-mcp-broker
  tokenRegistry:
    backend: vault
  principalCache:
    backend: vault
  maintenanceMode:
    backend: vault        # or postgres
```

Two releases that share a KV mount must use different `kvRoot` values and
different policies. Changing `kvRoot` on a running release orphans the records
under the old root; copy them in Vault if they must survive.

#### Narrower policies per store

If your site writes one policy per store instead of the subtree policy above,
grant each store its own prefix. A store without a grant fails with
`permission denied` (Vault status 403) on its first read: for
`client-authorizations`, the consent page of an MCP client sign-in answers
HTTP 500. It needs `create`, `read` and `update` on
`data/<kvRoot>/client-authorizations/*` and nothing on `metadata`. Three stores
need more than read and write on their own prefix:

- **`x509`** holds one record per user and `x509` entry at
  `<kvMount>/data/<kvRoot>/x509/<subject>/x509/<alias>`: the Globus
  passphrase, the POSIX identity captured at link time, and the current proxy
  with its expiry.
  It needs `create`, `update` and `read` on `data/<kvRoot>/x509/*`
  (check-and-set writes) and `delete` on `metadata/<kvRoot>/x509/*` (unlinking
  destroys every version). It is the most sensitive store; grant exactly this
  prefix.
- **`credmon`** keeps its lease (shared by the credmon-sync job and **Run sync
    now**), last-run status and the list
    of credentials it stored in credd at
    `<kvMount>/data/<kvRoot>/credmon/lease`, `.../credmon/status` and
    `.../credmon/stored`, and finds
    users by listing each identity store's prefix as a bare path:

    ```hcl
    path "secret/data/af-mcp/credmon/*" {
      capabilities = ["create", "read", "update"]
    }
    # one per enumerated store: x509, krb5, servicex
    path "secret/metadata/af-mcp/krb5" {
      capabilities = ["list"]
    }
    ```

    A missing grant shows as `permission denied` (Vault status 403) in a
    `credmon_sync.failed` or `credmon_sync.publish_failed` log line or in a
    failed cycle's error, and
    `GET /v1/admin/credmon` cannot read the status. [HTCondor Credmon](credmon.md)
    describes the sync.

- **`offboarding`** keeps one record, `<kvMount>/data/<kvRoot>/offboarding/gone-since`:
    the time each departed user was first seen gone. The
    [offboarding sweep](#offboarding-sweep) job writes it and needs `create`,
    `read` and `update` on `data/<kvRoot>/offboarding/*`. It finds users by
    listing the stores, which needs `list` on these bare paths, beyond what each
    store's own grant gives:

    ```hcl
    path "secret/data/af-mcp/offboarding/*" {
      capabilities = ["create", "read", "update"]
    }
    # the OAuth 2.1 token store: its users, then each user's linked aliases
    path "secret/metadata/af-mcp/tokens" {
      capabilities = ["list"]
    }
    path "secret/metadata/af-mcp/tokens/*" {
      capabilities = ["list"]
    }
    # one per Vault-backed identity store you configure: x509, krb5, servicex
    path "secret/metadata/af-mcp/x509" {
      capabilities = ["list"]
    }
    path "secret/metadata/af-mcp/token-registry/by-principal" {
      capabilities = ["list"]
    }
    path "secret/metadata/af-mcp/client-authorizations/by-principal" {
      capabilities = ["list"]
    }
    # when broker.principalCache.backend is vault
    path "secret/metadata/af-mcp/principal-cache" {
      capabilities = ["list"]
    }
    ```

    Removing a user's records needs what their own unlink and an admin's token
    revocation need: `delete` on `metadata/<kvRoot>/tokens/*`,
    `metadata/<kvRoot>/x509/*`, `metadata/<kvRoot>/krb5/*` and
    `metadata/<kvRoot>/servicex/*`, and `read` and `update` on the token
    registry and `client-authorizations`. Deleting the user's principal-cache
    record needs `delete` on `metadata/<kvRoot>/principal-cache/*`. A missing grant fails the run with
    `offboarding.failed` (listing) or `offboarding.remove_failed` (removing),
    each naming `permission denied` (Vault status 403).

### 🔧 4. Postgres (optional)

The platform keeps its durable state in one Postgres database, declared in
`broker.postgres`. It is needed for a durable usage store
(`broker.usage.backend: postgres`), maintenance mode on `postgres`, the
[feedback inbox](admin.md#feedback-inbox),
[notification channels](admin.md#notification-channels) and the
[daily status report](admin.md#daily-status-report). With the default
`in-memory` usage backend, usage data is lost on restart and not shared
between replicas.

1. Provide a database and a user that owns a schema in it where it can create
   tables. The broker creates its tables at startup.
2. Put the connection string (DSN) in a Secret, and name the
   Secret in `broker.postgres.existingSecret.name` (key `uri` by default,
   `existingSecret.key` to change it). The chart passes it to the broker as
   `POSTGRES_DSN` whenever the name is set, whatever the backends.
3. Declare the Postgres pods for the NetworkPolicy:
   `broker.postgres.networkPolicy.podSelector` (required), `namespace`
   (empty means the release namespace) and `port` (default `5432`).

Every feature uses this one database; there is no per-feature connection
string. The chart refuses to render a feature that needs Postgres while
`broker.postgres.existingSecret.name` is empty, and the broker refuses to
start without `POSTGRES_DSN` in the same case.

Each process that uses the database opens one connection pool for all of its
features: every broker replica, and every job pod that reads the database (the
daily report and the usage rollup). A pool opens one connection at start and
grows to at most `broker.postgres.pool.maxSize` connections
(`POSTGRES_POOL_MAX_SIZE`, default `10`) under load. A process opens no pool
when no feature needs Postgres. Set the server's `max_connections` to at least
`maxSize` times the number of replicas and job pods that run at the same time,
plus the connections of anything else that shares the server. During a rolling
update the old and the new replicas run at the same time, so count both.

#### Postgres via Crunchy PGO

With the [Crunchy Postgres Operator (PGO)](https://access.crunchydata.com/documentation/postgres-operator/latest),
which the reference deployment uses:

1. Create a `PostgresCluster` with a user and a database for the broker:

    ```yaml
    apiVersion: postgres-operator.crunchydata.com/v1beta1
    kind: PostgresCluster
    metadata:
      name: af-mcp-usage
    spec:
      users:
        - name: broker
          databases: ["usage"]
      # instances, storage, postgresVersion: per your site's PGO defaults
    ```

2. Give the user a writable schema. From Postgres 15, `public` is not writable
    by every user, and the broker's startup then fails with
    `permission denied for schema public`. PGO 5.6 and later create a schema
    owned by the user when the `PostgresCluster` carries the annotation
    `postgres-operator.crunchydata.com/autoCreateUserSchema: "true"`. On an
    older PGO, create it yourself in the user's database, either once with
    `psql` or at cluster creation through `spec.databaseInitSQL`:

    ```sql
    CREATE SCHEMA IF NOT EXISTS broker AUTHORIZATION broker;
    ```

3. PGO generates a Secret `<cluster>-pguser-<user>` (here
    `af-mcp-usage-pguser-broker`) whose `uri` key is the DSN. Point the chart at
    it, with the labels PGO puts on the cluster's Postgres pods:

    ```yaml
    broker:
      postgres:
        existingSecret:
          name: "af-mcp-usage-pguser-broker"
          key: "uri"
        networkPolicy:
          namespace: ""       # empty = the release namespace
          podSelector:
            postgres-operator.crunchydata.com/cluster: "af-mcp-usage"
            postgres-operator.crunchydata.com/data: postgres
      usage:
        backend: "postgres"
    ```

### 🔧 5. Redis (needed for more than one replica)

The chart renders `replicaCount: 2` by default and refuses to render with more than one replica unless there is a shared store or you opt out with `broker.sharedState.allowPerReplicaState: true`. The unlock brute-force limiter, rate limits, the cache invalidation between replicas and each service's status live on the store; the daily report job reads the status from it too. It does not hold PATs or linked accounts: those need the Vault-backed stores of step 3. Redis, Valkey, Dragonfly and KeyDB all work.

1. Provide the store. Put its URL (`redis://` or `rediss://`, with any password) in a Secret with key `url` and name it in `broker.sharedState.existingSecret.name`.
2. Declare its pods for the NetworkPolicy: `broker.sharedState.networkPolicy.podSelector` (required), `namespace`, `port`; or `cidr` for a managed instance outside the cluster. The chart gives the broker pods and its job pods (`app.kubernetes.io/component: broker-job`) egress to the store. If the store has an ingress NetworkPolicy of its own, it must admit both components; otherwise the daily report shows its Services section as `Not available: reading it failed`.
3. If two releases share one store, give each its own `broker.sharedState.keyPrefix`. The default is `<release name>:`. A redis database number does not isolate releases from each other, because pub/sub ignores it.

### 🔧 6. Kubernetes Secrets

Create each Secret in the release namespace before installing. The names are yours; the **key** inside each is fixed by the chart.

| Values key naming the Secret | Required key in the Secret | Needed when |
| --- | --- | --- |
| `broker.keycloakAdmin.existingClientSecretSecret` | `keycloak-admin-client-secret` | always (the broker will not start without it; the chart schema requires the value) |
| `broker.oauth21.existingStateKeySecret` | `broker-state-key` | an `oauth21-direct` identity provider, or MCP clients that sign in through OAuth discovery |
| `broker.identityToken.existingSigningKeySecret` | `signing-key.pem` | any `broker-issued`, `condor-token`, `krb5-token`, `servicex-token` or `x509` provider |
| `broker.identityToken.existingAdditionalPublicKeysSecret` | any `*.pem` | key rotation overlap |
| `broker.postgres.existingSecret.name` | `uri` (configurable) | the Postgres usage store or maintenance mode, the feedback inbox, or the daily status report |
| `broker.sharedState.existingSecret.name` | `url` (configurable) | shared state |
| `broker.credmon.existingHtcondorApiTokenSecret` | `token` | credmon enabled |
| `broker.identityProviders[].existingClientSecretSecret` | `client-secret` | a confidential `oauth21-direct` provider |

Generating the two cryptographic ones:

```bash
# RS256 signing key (key name in the Secret: signing-key.pem)
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out signing-key.pem

# Fernet key for the OAuth 2.1 state token (key name: broker-state-key)
openssl rand -base64 32 | tr '+/' '-_'
```

Create the Secrets however the cluster manages secrets (Sealed Secrets,
External Secrets, `kubectl create secret generic`). Do not commit plaintext.
With Sealed Secrets, for example, the admin client secret:

```bash
kubectl -n af-mcp create secret generic keycloak-admin-client-secret \
  --dry-run=client -o yaml \
  --from-literal=keycloak-admin-client-secret='<client secret>' \
  | kubeseal --controller-namespace=sealed-secrets --format=yaml \
  > keycloak-admin-client-secret.sealed.yaml
```

Commit the sealed file to the repository your GitOps tool applies, next to the
values that reference the Secret by name.

### 🔧 7. The values file

Start from
[`examples/example-values.yaml`](https://github.com/maniaclab/af-mcp-platform/blob/main/charts/af-mcp-platform/examples/example-values.yaml),
which lists the values the chart has no default for, and fill in the names
from steps 1–6. The [Chart Values Reference](values-reference.md) describes every
value; [Values the chart requires](#values-the-chart-requires) lists what the
chart refuses to render without.

#### Group-to-Permission Mapping Example

`entitlements.group_permissions` maps your Keycloak groups to permissions. The
chart has no default, because a group name means something only in its own
realm. The example values file uses:

```yaml
entitlements:
  group_permissions:
    # Analysis and compute access.
    users: [read_data, read_metadata, read_monitoring, submit_jobs, manage_jobs, launch_compute, read_files]
    # Full access plus data management and platform administration.
    admins: [read_data, read_metadata, read_monitoring, submit_jobs, manage_jobs, launch_compute, manage_jupyter, manage_data, admin, platform:usage:read, platform:diagnostics:read, platform:users:read, platform:tokens:revoke, platform:maintenance:write, platform:credmon:write, read_files]
    # Any authenticated user, no group membership required.
    __authenticated__: [read_metadata, read_monitoring]
```

The keys on the left are your realm's group names, matched exactly (by name, or
by full path with `broker.groupFullPath: true`). A realm with groups
`myexperiment-users` and `myexperiment-admins` would use those names instead.
The permission names on the right are the broker's built-in permissions
(`read_data`, `read_metadata`, `read_monitoring`, `read_gitlab`, `read_files`,
`submit_jobs`, `manage_jobs`, `launch_compute`, `manage_jupyter`,
`manage_gitlab`, `manage_data`, `admin`), plus any your site declares in
`entitlements.custom_permissions` ([Chart Values Reference](values-reference.md)).
Each service declares the
permission it requires in its `required_permission` field
([Adding a Service](adding-a-service.md)); `__none__` opens a service to every
authenticated user. The broker refuses to start when some service requires a
permission that no group grants, and names the service and the permission.

#### Three values to decide

- **`broker.identityToken.issuer`.** Backends check a broker-signed token's
  `iss` against the origin that serves the JSON Web Key Set (JWKS)
  ([MCP Design, U2](mcp-design.md#u2-validate-signature-issuer-audience-and-expiry)), which is the `hosts.mcp` origin.
  When the value is empty, the chart uses `https://<hosts.mcp>`, whether or
  not the ingress is enabled; it never uses `broker.publicOrigin`, which can
  be the portal origin. Set it when the JWKS is served from another origin.
- **`broker.accessGroups`.** List the groups that make someone a member of the
  platform. A user who holds any of them (exact, case-insensitive match; direct
  memberships only, so list subgroups too) is admitted; everyone else gets a
  `403` that names the groups. The chart refuses an empty list unless
  `broker.openToAllUsers` is true, which admits every authenticated Keycloak
  user, including a first-time social login with no groups, to the gateway's
  own tools and to PAT creation. See
  [Platform membership](auth.md#platform-membership-access_groups).
- **The `admin` and platform permissions.** Until `entitlements.group_permissions`
  grants `admin` and the `platform:*` permissions to a group, nobody is an
  admin. Grant them before you rely on maintenance mode, which a broker
  without admins cannot turn off through the API.

#### Support contact

Set `support.name` and `support.url` so that users know whom to contact. Every
broker error and portal message that tells a user to contact someone names
this contact: `Contact <name> (<url>)` in the broker's messages, and a link in
the portal. `support.url` is an `https://` URL (a help desk or a ticket form)
or a `mailto:` address; the schema rejects any other scheme. With only
`support.url` set, the messages show the URL in place of the name. With
neither set, they say `your facility's administrators`, which names no one.

```yaml
support:
  name: "AF support"
  url: "mailto:support@example.org"
```

#### Network policy values

`networkPolicy.enabled` is true by default. The chart generates the broker's
egress rules from the URLs in the values, so you only add what a URL cannot
say. If your CNI (container network interface) plugin does not enforce
NetworkPolicy, or you manage policies yourself, set `networkPolicy.enabled:
false`; the chart then renders no NetworkPolicy objects.

- **Every in-cluster URL** needs an entry under
  `networkPolicy.egress.endpoints`, keyed by the URL's host (no scheme, no
  port), with a `podSelector` of the labels of the pods behind the Service.
  Otherwise the render fails and names the host, so that a rule never opens a
  whole namespace by accident. A single-label host (`http://svc:8080`) is a
  Service in the release namespace; `<service>.<namespace>.svc[.cluster.local]`
  names its namespace.
- **The pod port, not the Service port.** A NetworkPolicy matches the port the
  pod listens on, after the Service has translated it. When the URL carries a
  Service port that differs from the pod port, set `targetPort` on the
  endpoint entry. Example: `http://rucio-mcp.mcp.svc.cluster.local:80/mcp`, whose
  Service maps port 80 to pod port 9000, needs `targetPort: 9000`. The broker
  and portal Services use the same port numbers as their pods (8080 and 9090;
  8081).
- **External hosts** share one rule to public addresses, on port 443 and the
  port of each external URL. Put your node address ranges in
  `networkPolicy.egress.external.exceptCidrs` (IPv4 and IPv6 together) so that
  this rule cannot reach host-network services such as the kubelet or sshd.
- **Address families.** `networkPolicy.ipFamilies` defaults to `[IPv4, IPv6]`;
  a single-stack cluster lists one.
- **Who may reach the broker and the portal.**
  `networkPolicy.ingress.broker.sources` (API and MCP on 8080, metrics on 9090)
  and `networkPolicy.ingress.portal.sources` (8081) are lists of
  `{namespaceSelector, podSelector, ports}`, each with at least one selector.
  The defaults are the stock `ingress-nginx` controller pods, and on the
  metrics port the pods labeled `app.kubernetes.io/name: prometheus` in a
  `monitoring` namespace, the label that the Prometheus Operator (and so
  kube-prometheus-stack) puts on its Prometheus pods. A list you set replaces
  the default. Set them to your ingress controller's namespace and labels and
  your Prometheus namespace and labels. The chart's own `helm test` pod is
  always allowed on 8080.
- **Whose forwarded headers the broker believes.** The broker takes the
  request scheme and client address from `X-Forwarded-Proto` and
  `X-Forwarded-For` when the connecting peer is in `broker.trustedProxyIps`.
  The ingress controller must be in it: the URLs the broker serves about
  itself (`/.well-known/cimd`, the protected-resource metadata, the OAuth 2.1
  link URL) need the client-visible `https`. The default `["*"]` believes
  every peer, and relies on the sources above to limit who reaches port 8080:
  the ingress controller, the JWKS clients and the `helm test` pod. To narrow
  it, list the pod CIDR your ingress controller runs in, for example
  `["10.42.0.0/16"]`; a peer outside the list gets the pod's own `http`
  scheme. The broker refuses to start on an entry that is not an IP address
  or CIDR.
- **Anything else** goes in `networkPolicy.egress.extraEgress` or
  `networkPolicy.ingress.broker.extraIngress` (and `.portal.extraIngress`), as
  plain NetworkPolicy rules appended without change. This includes destinations
  no URL names, such as client metadata documents fetched from user hostnames,
  or a node service such as an S3 NodePort or XCache. An `ipBlock` covers one
  address family, so add an IPv6 rule next to each IPv4 one.
- **`networkPolicy.egress.generate: false`** drops every URL-derived egress
  rule (public, in-cluster, Postgres and shared state) and keeps DNS and
  `extraEgress`; something else must then allow the rest.

The chart renders no CNI-specific objects. NetworkPolicies are additive, so a
site that needs more adds its own NetworkPolicies next to the chart's, selecting
the broker pods by their labels.

#### Narrowing the broker's public egress

The broker's public rule allows any public address on 443 and on the port of
each external URL, in both address families of `networkPolicy.ipFamilies`. It
excludes `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`,
`169.254.169.254/32`, `fc00::/7` and `fe80::/10`, plus
`networkPolicy.egress.external.exceptCidrs`. The rule stays this wide by
default because identity providers and backends serve from public addresses
that change, and a NetworkPolicy cannot select a DNS name. The broker's jobs
(the CronJobs) get the same egress rules as the broker.

There are two ways to narrow it:

- **Exclude address ranges.** List the ranges the broker must never reach in
  `networkPolicy.egress.external.exceptCidrs`, IPv4 and IPv6 together: your
  node ranges, and any public range of your own that it has no reason to
  contact.
- **Replace the generated rules with your own.** NetworkPolicies are additive,
  so a policy of your own cannot take away what the chart's public rule
  allows. Set `networkPolicy.egress.generate: false`, which drops the public
  rule together with the in-cluster, Postgres and shared-state rules and keeps
  DNS and `networkPolicy.egress.extraEgress`. Then allow the destinations
  below with a policy that can select host names, for example a
  CiliumNetworkPolicy with `toFQDNs` or a Calico Enterprise policy with
  `domains`. FQDN policies need the CNI to see the pods' DNS lookups; follow
  its documentation for the DNS rule that requires. Select both the broker
  pods (`app.kubernetes.io/component: broker`) and its job pods
  (`app.kubernetes.io/component: broker-job`), each with the release's
  `app.kubernetes.io/name` and `app.kubernetes.io/instance` labels.

The destinations the broker connects to are:

- Keycloak: `broker.oidc.internalUrl`, or `oidc.issuer` when that is empty.
- Vault or OpenBao: `broker.oauth21.tokenStore.vault.addr`.
- The backends: `aggregator.services[].url`, the `services.yaml` entries.
- The identity providers: each `broker.identityProviders[]` entry's
  `serviceUrl`, `tokenEndpoint` and `revocationEndpoint`.
- htcondor-api: `broker.credmon.htcondorApiUrl`.
- The OTLP collector: `broker.otlp.endpoint`, while tracing, OTLP metrics or
  OTLP usage events are enabled.
- Notification channels: a `mailgun` channel's `apiBaseUrl`
  (`https://api.mailgun.net` by default), and a `webhook` channel's URL,
  which is in a Secret.
- The stores whose URLs are in Secrets: Postgres (`broker.postgres`) and the
  shared state store (`broker.sharedState`).
- The client metadata document at the `client_id` URL of each MCP client that
  signs in through OAuth discovery; `broker.mcpOAuth.allowedClientIds` lists
  them when set.

#### A public hostname that is served in the same cluster

A public hostname resolves to a load-balancer IP, which kube-proxy rewrites to
the private pod IPs of the ingress controller (or Gateway) *before*
NetworkPolicy is evaluated. The public rule then never matches, and the broker
times out on a URL that works from outside the cluster. Either point the URL at
the in-cluster Service (the usual fix: `broker.oidc.internalUrl` for Keycloak,
while `oidc.issuer` stays the public name that appears in tokens), or declare
the host as served by those pods:

```yaml
networkPolicy:
  egress:
    endpoints:
      hub.example.org:
        namespace: envoy-gateway-system
        targetPort: 10443        # the Gateway pods' port, not the Service's 443
        podSelector:
          gateway.envoyproxy.io/owning-gateway-name: public
```

#### The backends' way back: the JWKS ingress rule

A client that verifies a broker-signed token fetches `/.well-known/jwks.json`
from the broker's API port (8080). Those clients are the token services (the
`serviceUrl` of a `condor-token`, `krb5-token`, `servicex-token` or `x509`
identity provider) and the backends that receive a broker identity token (a
service with `auth_type` `x509`, `krb5` or `servicex`, or one that a
`broker-issued` provider targets). The chart allows them in automatically, from
the same URLs and `networkPolicy.egress.endpoints` entries as the egress rules,
so an `endpoints` entry for a new backend
([Adding a Service, Step 4](adding-a-service.md#step-4-declare-the-pods-behind-the-service-for-the-networkpolicy))
covers both directions. A backend that holds only an upstream token never reads
the JWKS and is not allowed in, because the rule opens the whole API port.

- External hosts are skipped, since a NetworkPolicy cannot select a DNS name;
  they come in through the ingress controller.
- A host declared under `endpoints.<host>.namespace` as served by an ingress
  controller or Gateway selects that controller's pods, not the backend's; the
  backend's own pods then need an `extraIngress` rule.
- `networkPolicy.ingress.broker.jwks.generate: false` drops the rule. It does
  not depend on `networkPolicy.egress.generate`: while it is on, every
  in-cluster client URL needs its `endpoints` entry.

#### Stores whose URL lives in a Secret

The Postgres usage store and the shared-state store are reached through URLs
held in Secrets, so no URL names their pods. Each declares its peer in the
shape of an `endpoints` entry without the host:

```yaml
broker:
  usage:
    postgres:
      networkPolicy:
        namespace: database         # empty = the release namespace
        port: 5432                  # the default
        podSelector:                # required; `{}` allows the whole namespace
          postgres-operator.crunchydata.com/cluster: example-usage
          postgres-operator.crunchydata.com/data: postgres
  sharedState:
    networkPolicy:
      namespace: cache
      port: 6379                    # the default
      podSelector:
        app.kubernetes.io/name: redis
      # cidr: 203.0.113.0/24        # a managed instance outside the cluster;
      #                             # replaces namespace and podSelector
```

`podSelector` is required here too. The rules are rendered only while the store
is configured.

### 📋 Values the chart requires

What the chart and the broker refuse to run without, for checking a values file
before step 8.

#### Values the schema requires

`values.schema.json` rejects a values file without these, at `helm lint`, `helm template` and `helm install`:

| Key | Notes |
| --- | --- |
| `oidc.issuer` | The realm URL, shared by the broker and the portal. |
| `portal.oidc.clientId` | The portal's public client. |
| `portal.brokerOrigin` | Usually `https://<hosts.mcp>`; also the portal's Content Security Policy (CSP) `connect-src`. |
| `broker.keycloakAdmin.clientId`, `broker.keycloakAdmin.existingClientSecretSecret` | The admin service account from step 2; the broker refuses to start without it. |
| `aggregator.services` | At least one service entry. |
| `entitlements.group_permissions` | At least one group. |
| `hosts.mcp`, `hosts.portal` | Always, whether or not `ingress.enabled` is true. |

#### Values the chart or broker requires in combination

The "Caught by" column says where each combination is refused. A render failure names every missing key in one `helm` error (`values.schema.json`, plus a template check where a condition spans two selectors). The broker validates the same combinations at start as a backstop, and a pod that fails there goes into `CrashLoopBackOff` (the previous ReplicaSet keeps serving during a rollout).

| Condition | Required | Caught by |
| --- | --- | --- |
| `broker.accessGroups` empty | `broker.openToAllUsers: true`; the two together are refused too | chart render |
| a `serviceUrl` in `broker.identityProviders` that starts with `http://` | `broker.tokenServices.allowPlaintextHttp: true` | chart render |
| `broker.replicaCount` above 1 | `broker.sharedState.url` or `existingSecret.name`, or `allowPerReplicaState: true` | chart render (`values.schema.json`, with a template check as backstop) and broker start |
| any Vault-backed store, or an x509, krb5-token or servicex-token provider | `broker.vault.kvRoot`, `broker.oauth21.tokenStore.vault.addr` and `authRole` | chart render |
| `broker.usage.backend: postgres`, `broker.maintenanceMode.backend: postgres`, `broker.feedback.enabled`, a `broker.notifications.channels` entry or `broker.reports.daily.enabled` | `broker.postgres.existingSecret.name` | chart render and broker start |
| `broker.postgres.existingSecret.name` while `networkPolicy.enabled` | `broker.postgres.networkPolicy.podSelector` | chart render |
| an `oauth21-direct` provider | `broker.publicOrigin` (no trailing slash) and `broker.oauth21.existingStateKeySecret` | chart render; the trailing slash at broker start |
| an x509 provider | `serviceUrl`, `voms`, the signing key, the Vault settings | chart render |
| a `broker-issued`, `condor-token`, `krb5-token`, `servicex-token` or x509 provider | `broker.identityToken.existingSigningKeySecret` | chart render |
| `broker.credmon.enabled` | `htcondorApiUrl`, `userDomain`, the token Secret | chart render |
| `broker.credmon.enabled` | a Vault-backed identity store | broker start |
| any OpenTelemetry Protocol (OTLP) signal enabled | `broker.otlp.endpoint` | chart render |
| a signing key and `ingress.enabled: false` | `broker.identityToken.issuer` | chart render |
| a service with a `required_permission` | some group in `entitlements.group_permissions` grants it | broker start |

### 🔧 8. Render and lint before installing

The cheapest way to find a missing value is to render the chart. Nothing here touches the cluster.

```bash
helm lint charts/af-mcp-platform -f my-values.yaml
helm template af-mcp charts/af-mcp-platform -f my-values.yaml > rendered.yaml
```

The commands use the chart directory of a checkout of this repository; use whatever chart source your deployment pulls from in its place. Every failure is a message that names the key (see [Failure modes](#failure-modes)). Read the rendered `NetworkPolicy` objects, the `ConfigMap`s for `policy.yaml` and `services.yaml`, and the Ingress hosts once before the first install.

### 🔧 9. Install

```bash
helm install af-mcp charts/af-mcp-platform \
  --namespace af-mcp --create-namespace \
  -f my-values.yaml
```

Or declare the same chart and values in a Flux `HelmRelease` or an Argo CD application. The chart's own `NOTES.txt` prints the endpoints and the remaining checks.

Wait for both Deployments:

```bash
kubectl -n af-mcp rollout status deploy/af-mcp-af-mcp-platform-broker
kubectl -n af-mcp rollout status deploy/af-mcp-af-mcp-platform-portal
```

A broker that does not become ready: read its log first (`kubectl -n af-mcp logs deploy/af-mcp-af-mcp-platform-broker`); startup validation prints the setting it refused.

### 🔧 10. Verify

#### Health

The broker serves `/v1/healthz` (liveness) and `/v1/readyz`, which is ready only when the Keycloak JWKS is reachable. Both are routed through the ingress and need no credential.

```bash
curl -fsS https://mcp.af.example.org/v1/healthz
curl -fsS https://mcp.af.example.org/v1/readyz
curl -fsS https://mcp.af.example.org/.well-known/jwks.json
```

The JWKS request answers `503` unless a signing key is configured; `-f` makes
`curl` exit nonzero on it, so a deployment without a signing key expects that
failure. A `503 not_ready` from `readyz` with `jwks_reachable: false` means the
broker cannot reach Keycloak: usually a NetworkPolicy, or a public hostname
served in the same cluster (see
[A public hostname that is served in the same cluster](#a-public-hostname-that-is-served-in-the-same-cluster)).

#### The API surface

`/openapi.json` and `/docs` are served by the broker pod and are not routed by the ingress. Reach them through a port-forward:

```bash
kubectl -n af-mcp port-forward svc/af-mcp-af-mcp-platform-broker 8080:8080 &
curl -fsS http://127.0.0.1:8080/openapi.json | head -c 200
```

Stop the port-forward when done.

#### A tool call

With a bearer token for any user of the realm (see [Connecting a Client](connecting-a-client.md)), run the e2e tests. They connect to the deployment, list the tools the caller can see, and call the gateway's own `af_whoami` tool, which needs no linked identity and shows your subject, groups and effective permissions:

```bash
read -s -p "Bearer token: " MCP_BEARER_TOKEN
export MCP_BEARER_TOKEN
E2E_BROKER_URL=https://mcp.af.example.org pixi run test-e2e
```

Run it from a checkout of this repository with [pixi](https://pixi.sh)
installed. A tools/list without `af_whoami` for a user who should have access
means the broker rejected or mis-resolved the principal. A list that lacks a
service has two possible causes: no group of the user grants the permission the
service requires, or the service needs an identity the user has not linked
(check `af_list_identities` or the portal's Identities page). Then prove the
broker reaches a real backend by naming one of its read-only tools that takes
no arguments: `E2E_TOOL=<prefix>_<tool> E2E_BROKER_URL=... pixi run test-e2e`
(the reference deployment uses `rucio_whoami`). See
[Testing](testing.md#the-e2e-tier).

#### NetworkPolicy

The chart renders `<fullname>-broker` and `<fullname>-portal` policies. Confirm they exist and select the pods:

```bash
kubectl -n af-mcp get networkpolicy
kubectl -n af-mcp describe networkpolicy af-mcp-af-mcp-platform-broker
```

Then prove each dependency is reachable from the broker pod, which is what the policy actually decides. A refused connection means the packet reached a pod (check the port); a timeout means the policy dropped it.

```bash
kubectl -n af-mcp exec deploy/af-mcp-af-mcp-platform-broker -- \
  python -c \
  "import socket; socket.create_connection(('auth.af.example.org', 443), 5); print('ok')"
```

The image sets `PATH` itself, so `python` resolves to the broker environment even though `kubectl exec` bypasses the entrypoint. Repeat for Keycloak (or `broker.oidc.internalUrl`), Vault, Postgres, Redis and each backend in `aggregator.services`.

#### First user

A user opens `https://portal.af.example.org`, signs in, and links any identities their services need from the Identities page. Until a user links an identity a service requires, that service's tools are
left out of the user's tool list, and a call to one of them by name returns a
"not linked" error with the portal address; that is a policy outcome, not an
outage. Point your users to [Connecting a Client](connecting-a-client.md) and
tell them whom to contact for support.

## Operate

Tasks on a running release.

### 🔧 Rotate the signing key

The broker signs identity tokens with the key in
`broker.identityToken.existingSigningKeySecret` and publishes the public keys
at `/.well-known/jwks.json`. Backends find keys through that JWKS, so a rotation publishes the new key before the broker uses it:

1. **Publish the successor.** Generate the new key pair and extract its public
    key:

    ```bash
    openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out signing-key-new.pem
    openssl pkey -in signing-key-new.pem -pubout -out signing-key-new.pub.pem
    ```

    Add the public key as a `*.pem` entry in the Secret named by
    `broker.identityToken.existingAdditionalPublicKeysSecret` and roll the broker
    Deployment; the broker reads the keys at startup. The JWKS now lists both
    keys; the broker still signs with the old one. Wait at least as long as the
    longest time a backend caches the JWKS
    ([MCP Design, U7](mcp-design.md#u7-cache-the-broker-jwks) recommends about
    an hour). A backend
    that follows U7 fetches the JWKS again when it sees an unknown `kid`; the
    wait covers backends that do not.

2. **Switch signing.** Replace `signing-key.pem` in the signing-key Secret with
   the new private key, and move the *old* key's public key into the
   additional-public-keys Secret. Roll the Deployment. New tokens carry the new
   key id (`kid`); tokens signed with the old key still verify, because its
   public key is still published.
3. **Retire the old key.** Wait at least one token lifetime
   (`broker.identityToken.ttlSeconds`, default 600 seconds), plus a margin for
   clock differences between hosts, so that no valid token signed with the old
   key remains. Then remove the old public key from
   the additional-public-keys Secret and roll again.

### 🔧 Offboarding sweep

A user disabled or deleted in Keycloak, or removed from
`broker.accessGroups`, loses access within one principal-cache refresh, but
what the broker stores for them stays. The offboarding sweep removes it: a
CronJob (`af-mcp-broker offboarding sweep`) that, for every user the
directory has reported gone without a break for `broker.offboarding.graceDays`
(default 14) days, does what the user's own unlink does for every linked
identity, and what an admin's revocation does for their PATs and MCP client
approvals:

- revokes each linked `oauth21-direct` account at its authorization server
  when the entry has a `revocationEndpoint`, then deletes the stored tokens;
- deletes the x509 records of every `x509` entry (the Globus passphrase and
  the proxy), including one not yet moved to an entry's own path, the Kerberos
  keytab and ticket, and the ServiceX tokens;
- revokes every active PAT and deletes every MCP client approval;
- deletes the user's principal-cache record (email, display name, groups and
  POSIX identity) when `broker.principalCache.backend` is `vault`.

A principal-cache record alone does not make a user a candidate: the sweep
looks only at users who hold a credential, a PAT or an MCP client approval,
and deletes their principal-cache record together with those.

A user who comes back inside the window keeps everything, and the count starts
again if they leave later. When Keycloak cannot answer for a user (unreachable,
an error status, a malformed answer), the sweep keeps that user and logs
`offboarding.directory_unavailable` at `warning`: a Keycloak outage never
removes anyone. A store kept in memory lives in the broker process, out of the
job's reach, so the sweep covers only the Vault-backed stores; it refuses to
run (exit code 2) when no store is in Vault or `broker.keycloakAdmin` is
unset. Credentials the broker already handed to backend services stay valid
until they expire.

1. Grant the job's Vault reads and writes. The subtree policy in
   [step 3](#3-vault-or-openbao) already covers them; with per-store policies,
   add the `offboarding` grants in
   [Narrower policies per store](#narrower-policies-per-store).
2. Turn the sweep on. It starts as a dry run, which removes nothing:

    ```yaml
    broker:
      offboarding:
        enabled: true
        schedule: "47 3 * * *"   # daily, UTC
        graceDays: 14
        dryRun: true
    ```

3. Read what the dry runs would remove. Each user past the window gets an
    `offboarding.removal_planned` line (with `subject`, `stores`, `reason` and
    `gone_since`) and an audit record whose `action` is the same; every run ends
    with `offboarding.completed`:

    ```bash
    # The sweep's Jobs are named after the CronJob, newest last.
    kubectl get jobs -n <namespace> --sort-by=.metadata.creationTimestamp \
      | grep offboarding-sweep
    kubectl logs -n <namespace> job/<job name> \
      | jq -c 'select(.event | startswith("offboarding."))'
    ```

    The first run only starts each departed user's window, so nothing is due
    before the run `graceDays` later.

4. When the planned removals are right, set `dryRun: false`. From then on each
   removed user gets an `offboarding.removed` line and audit record.

A run that cannot list the stores or write its record exits 1 with
`offboarding.failed`; a user whose removal fails is logged with
`offboarding.remove_failed`, kept for the next run, and the run exits 1. The
CronJob retries a failed run twice; a repeated run is safe.

### 🔧 Upgrades

1. Read the commits since your current release. A commit whose type carries
   `!` (for example `refactor(audit)!:`) is a breaking change, but not every
   values change is marked, so step 2 is the check that counts.
2. Render the new chart against your existing values file before you touch the
   cluster: `helm template ... -f my-values.yaml`. This is the migration check,
   and it needs no cluster.
3. Fix what it reports (see [Removed values](#removed-values)), then
   `helm upgrade`.
4. Update log queries, dashboards and alerts that use a renamed field (see
   [Renamed log and audit fields](#renamed-log-and-audit-fields)).

`values.schema.json` sets `additionalProperties: false` on every block of
values, so a key the chart no longer reads, or a misspelled one, fails the
render instead of being ignored:

```text
Error: values don't meet the specifications of the schema(s) in the following chart(s):
af-mcp-platform:
- at '/broker': additional properties 'keycloakAdmn' not allowed
```

All errors are reported together, and types are checked too
(`replicaCount: abc` fails).

#### Identity-provider aliases follow one pattern

For every deployment that sets `broker.identityProviders`. Each `alias` must
be lowercase letters and digits in words joined by single `-` or by single
`_`, never both in one alias, and no two entries may share an alias. The chart
refuses to render an alias outside the pattern, and the broker refuses to
start with one, or with a shared alias, and logs
`config.identity_providers_invalid` for the shared alias. See
[Identity provider types](identity-providers.md#identity-provider-types).

1. Check each `alias` in your values against the pattern with
   `helm template ... -f my-values.yaml`.
2. For any other entry outside the pattern, rename the alias. An
   `oauth21-direct` entry stores each user's token in Vault under its alias,
   so its users link the identity again after the rename; for a confidential
   one, rename the `OAUTH21_CLIENT_SECRET_<ALIAS>` variable to match.
3. For a `keycloak-brokered` entry outside the pattern, rename the identity
   provider in the Keycloak realm first, then set the same alias in your
   values: the alias must equal the realm's identity-provider alias.

#### Metrics ingress selects the Prometheus pods

For a deployment that keeps the default `networkPolicy.ingress.broker.sources`.
The metrics source (port 9090) used to admit every pod in the `monitoring`
namespace; it now admits only the pods labeled
`app.kubernetes.io/name: prometheus` there. If your Prometheus pods lack that
label, the broker's metrics stop being scraped after the upgrade. Check with:

```bash
kubectl get pods -n monitoring -l app.kubernetes.io/name=prometheus
```

If it lists none of your Prometheus pods, set
`networkPolicy.ingress.broker.sources` to the ingress source and a metrics
source whose `podSelector` carries your Prometheus pods' labels (see
[Network policy values](#network-policy-values)).

#### x509 records are kept per entry

For a deployment with an `x509` entry in `broker.identityProviders`. Each
`x509` entry keeps its own Vault record per user, at
`<kvRoot>/x509/<subject>/x509/<alias>`, instead of one record at
`<kvRoot>/x509/<subject>/x509` that every `x509` entry read and overwrote.

- No change to the Vault policy is needed: the grants on
  `data/<kvRoot>/x509/*` and `metadata/<kvRoot>/x509/*` in
  [Narrower policies per store](#narrower-policies-per-store) cover the new
  paths.
- Users do not re-link the default entry: the entry that targets the first
  `auth_type: x509` service (the one `/v1/x509/proxy` uses when no `target` is
  given) moves a user's existing record to its own path the first time it reads
  it, then deletes the old record. Each move logs
  `x509_store.legacy_record.migrated` with `subject` and `alias`.
- Any other `x509` entry starts unlinked, and its users link it once. It never
  takes over the old record, which holds the default entry's passphrase and
  proxy.
- A broker of an earlier release does not find a moved record. After a
  rollback, affected users link again.

#### MCP OAuth sign-in asks for the user's consent

For a deployment that set `broker.tokenMint`. An MCP client that signs in
through OAuth discovery no longer sends the browser to a Keycloak login as the
broker's own client. It sends it to the portal's `/authorize` page, where the
user, signed in to the portal, sees which client is asking and approves the
permissions and lifetime of the PAT it receives, or denies it. See
[Authentication](auth.md#getting-a-pat-through-mcp-oauth-discovery).

1. Remove `broker.tokenMint` from your values; the schema rejects it.
2. Keep `broker.oauth21.existingStateKeySecret` and `broker.publicOrigin`: the
   flow is on whenever the state key is set.
3. If `broker.tokenRegistry.backend` is `vault` and your Vault policy grants
   each store separately instead of the whole `<kvRoot>` subtree, grant
   `create`, `read` and `update` on
   `<kvMount>/data/<kvRoot>/client-authorizations/*` before upgrading: the
   user's approvals are stored there, and without the grant the consent page
   answers HTTP 500. See
   [Narrower policies per store](#narrower-policies-per-store).
4. Optionally list the clients allowed to start the flow in
   `broker.mcpOAuth.allowedClientIds`, for example
   `["https://claude.ai/oauth/claude-code-client-metadata"]`.
5. After the upgrade, delete the Keycloak client that `broker.tokenMint.clientId`
   named, and the Secret that held its `token-mint-client-secret`.

PATs minted before the upgrade keep working until they expire or are revoked.
A client that was mid-sign-in during the rollout starts it again. The route
`GET /v1/oauth/keycloak-login/callback` answers HTTP 404.

#### Access groups are required

The chart refuses to render while `broker.accessGroups` is empty, because an
empty list admits every authenticated user in the Keycloak realm. The render
fails with:

```text
- at '/broker': 'anyOf' failed
  - at '/broker/accessGroups': minItems: got 0, want 1
  - at '/broker/openToAllUsers': value must be true
```

- To restrict the platform, list its groups in `broker.accessGroups`
  ([Three values to decide](#three-values-to-decide)).
- To keep admitting every authenticated user, set
  `broker.openToAllUsers: true`. The chart refuses it together with a
  non-empty `broker.accessGroups`.

The broker itself is unchanged: `ACCESS_GROUPS` unset still admits every
authenticated user.

#### Token-service URLs must be https

The broker sends a Globus passphrase, a Kerberos password or keytab, or a
ServiceX refresh token to the token services, and its signed identity tokens
to all of them. The chart now refuses a `serviceUrl` of a `condor-token`,
`krb5-token`, `x509` or `servicex-token` entry in `broker.identityProviders`
that does not start with `https://`:

```text
- at '/broker/identityProviders/0/serviceUrl': 'http://voms-token-service.voms-token.svc.cluster.local:8080' does not match pattern '^https://'
```

- Serve the token service over TLS and change the URL to `https://`.
- Or, only when that traffic is encrypted below HTTP, keep the `http://` URL
  and set `broker.tokenServices.allowPlaintextHttp: true`. Two setups
  qualify: a pod network that encrypts traffic between nodes (for example
  Calico WireGuard, `wireguardEnabled` and `wireguardEnabledV6` in the
  `FelixConfiguration`, or Cilium transparent encryption), and a service mesh
  with mutual TLS. Enable the encryption before setting the value. On Calico,
  every node carries a `projectcalico.org/WireguardPublicKey` annotation once
  WireGuard is active.

#### Pods carry only the credentials they use

No values change is needed for these.

- The portal pods no longer run as the chart's ServiceAccount and mount no
  ServiceAccount token. The broker pods and the broker's jobs mount it only
  when a Vault-backed store is selected, since Vault's Kubernetes auth is its
  only reader; the usage-rollup job never mounts it.
- The usage-rollup job gets only the usage store and Postgres settings, and
  the token-sweep job only the token registry and Vault settings, plus
  `broker.env` in both. Neither receives the Keycloak admin client secret or
  any other broker Secret.
- The credmon-sync and daily-report jobs get only the settings their command
  reads, plus `broker.env`. The credmon-sync job gets Vault, the Keycloak
  directory (with the admin client secret), the identity providers, the
  credmon settings and the identity-token signing key. The daily-report job
  gets Postgres, the shared state store, the store backends, Vault and
  `NOTIFICATION_CHANNELS`, and the Keycloak directory only when
  `broker.reports.daily.includeUsers` is `true`. Neither receives an
  oauth21-direct client secret, `BROKER_STATE_KEY` or a notification
  channel's webhook URL or API key: only the broker pods read those, and the
  broker refuses to start without them.
- The portal sends `Strict-Transport-Security: max-age=86400` on every
  response (`portal.hsts`). Raise `portal.hsts.maxAge` once https works for
  `hosts.portal`, or set `portal.hsts.enabled: false` to send no header. The
  header does not cover `hosts.mcp`, whose responses come from the broker; set
  HTTP Strict Transport Security (HSTS) for that host in the ingress
  controller.
- `image.broker.digest` and `image.portal.digest` pin an image by digest
  (`sha256:<64 hex digits>`) in place of its tag.

#### Migrate stored PATs to `permission_grant`

Only for a deployment whose token registry holds PATs created before the
`capability_grant` key was renamed to `permission_grant`. The broker reads such
a record safely: a *scoped* PAT under the old key grants nothing (logged as
`token_registry.unmigrated_grant_denied` with its `lookup_id`), and an unscoped
one keeps working. So deploy the new broker first, then migrate; in between,
scoped PATs are refused, never widened.

The image does not contain `scripts/`, so pipe the script from a checkout of
this repository, at the tag of the deployed release, into a broker pod, which already has the Vault settings:

```bash
# Dry run (the default): reports every record it would rewrite, writes nothing.
kubectl exec -i -n af-mcp deploy/af-mcp-af-mcp-platform-broker -- \
    python - < scripts/migrate-pat-capability-grant.py

# Apply. Safe to repeat: migrated records are counted and skipped.
kubectl exec -i -n af-mcp deploy/af-mcp-af-mcp-platform-broker -- \
    python - --apply < scripts/migrate-pat-capability-grant.py
```

The summary counts migrated, already-migrated, unscoped and unknown records. A
record that carries both keys, or a grant of an unknown shape, is reported and
left unchanged, and the script exits nonzero so that someone inspects it.

#### `POST /v1/credential` is removed

The route returned the caller's minted credential for any configured target,
including a broker identity token and the raw access token of an external
system, to any signed-in user. It checked no `required_permission`, applied no
tool rate limit and wrote no audit record. Nothing in this repository or the
backends that build on `af-credentials` called it.

- MCP clients and agents call tools on `/mcp`. The broker attaches the
  credential to each authorized call itself.
- Backends redeem x509, Kerberos and ServiceX credentials with
  `POST /v1/credentials/{kind}/redeem`, unchanged.
- To test a backend locally with a broker identity token, sign one with
  `scripts/mint-broker-token.py`
  ([Local development](local-development.md#testing-broker-issued-identity-tokens-locally)).
- `DELETE /v1/credential`, which the portal calls on sign-out, is unchanged.

A caller of the removed route now receives HTTP 405.

#### The notification outbox gains a `blocks` column

Only for a deployment that ran the feedback inbox before Slack messages used
Block Kit. The broker creates the outbox table with a `blocks` column but does
not add the column to an existing table, so add it once, before or right after
the upgrade, in the database that holds the feedback tables:

```sql
ALTER TABLE af_mcp_notification_outbox ADD COLUMN IF NOT EXISTS blocks jsonb;
```

Until then, enqueuing a notification fails.

#### The notification outbox gains `subject` and `html` columns

Only for a deployment that ran the feedback inbox before Mailgun email
channels existed. The broker creates the outbox table with the columns that
hold a mail's subject and HTML part, but does not add them to an existing
table, so add them once, before or right after the upgrade, in the database
that holds the feedback tables:

```sql
ALTER TABLE af_mcp_notification_outbox
    ADD COLUMN IF NOT EXISTS subject text,
    ADD COLUMN IF NOT EXISTS html text;
```

Until then, enqueuing a notification fails, for every channel type.

#### The feedback tables gain a required `via` column

Only for a deployment that ran the feedback inbox before it recorded whether
each entry was written through an agent or in the portal. The broker creates
the report, follow-up and history tables with a `via` column that is
`NOT NULL` and holds only `agent` or `human`, but does not change existing
tables. Run these three steps, in this order, in the database that holds the
feedback tables. A deployment that already added the column for an earlier
release starts at step 2.

1. Add the column, before or right after the upgrade. Until then, every
    feedback request fails.

    ```sql
    ALTER TABLE af_mcp_feedback_reports ADD COLUMN IF NOT EXISTS via text;
    ALTER TABLE af_mcp_feedback_followups ADD COLUMN IF NOT EXISTS via text;
    ALTER TABLE af_mcp_feedback_history ADD COLUMN IF NOT EXISTS via text;
    ```

2. Give every existing row a value. `agent` is correct when every existing
    entry came through the MCP tools. An operator who knows that some entries
    were written in the portal sets `human` on those rows instead.

    ```sql
    UPDATE af_mcp_feedback_reports SET via = 'agent' WHERE via IS NULL;
    UPDATE af_mcp_feedback_followups SET via = 'agent' WHERE via IS NULL;
    UPDATE af_mcp_feedback_history SET via = 'agent' WHERE via IS NULL;
    ```

3. Only after the new release runs on every broker replica, make the column
    required. An older release inserts rows without `via`, so running this
    step while an older replica still serves makes that replica's feedback
    writes fail. The step also fails while any row has no value, so give rows
    that an older replica wrote after step 2 a value first, as in step 2.

    ```sql
    ALTER TABLE af_mcp_feedback_reports
        ALTER COLUMN via SET NOT NULL,
        ADD CONSTRAINT af_mcp_feedback_reports_via_check
            CHECK (via IN ('agent', 'human'));
    ALTER TABLE af_mcp_feedback_followups
        ALTER COLUMN via SET NOT NULL,
        ADD CONSTRAINT af_mcp_feedback_followups_via_check
            CHECK (via IN ('agent', 'human'));
    ALTER TABLE af_mcp_feedback_history
        ALTER COLUMN via SET NOT NULL,
        ADD CONSTRAINT af_mcp_feedback_history_via_check
            CHECK (via IN ('agent', 'human'));
    ```

    The constraint names match the ones the broker gives a table it creates.

#### The usage events table gains three columns

Only for a deployment that stores usage in Postgres
(`broker.usage.backend: postgres`). A tool call's audit record and its row in
`af_mcp_usage_events` now carry `status_code`, `upstream_status` and
`backend_version`
([Observability](observability.md#what-a-tool-calls-record-says-of-the-backend)).
The broker adds the three nullable columns itself at startup
(`ADD COLUMN IF NOT EXISTS`), so no step is needed. Rows written before the
upgrade keep `NULL` in them. During a rolling update, a replica that still runs
the previous release writes rows without the columns, which is valid. The
database role must be able to alter the table, as it already must to create it.

To add the columns before the upgrade instead:

```sql
ALTER TABLE af_mcp_usage_events
    ADD COLUMN IF NOT EXISTS status_code integer,
    ADD COLUMN IF NOT EXISTS upstream_status integer,
    ADD COLUMN IF NOT EXISTS backend_version text;
```

#### The admin routes need platform permissions

Only for a deployment where a group holds `admin`. The `/v1/admin/*` routes,
and the portal's Admin page, are gated by six platform permissions
(`platform:usage:read`, `platform:diagnostics:read`, `platform:users:read`,
`platform:tokens:revoke`, `platform:maintenance:write` and
`platform:credmon:write`), and `admin` implies none of them. Before upgrading,
grant all six to each group that holds `admin`, or its members lose the admin
routes and the Admin page, and every one of them answers 403. `admin` itself
stays what lets a caller through maintenance mode, so keep it in the list:

```yaml
entitlements:
  group_permissions:
    platform-admins:
      - admin
      - platform:usage:read
      - platform:diagnostics:read
      - platform:users:read
      - platform:tokens:revoke
      - platform:maintenance:write
      - platform:credmon:write
```

To give a group, such as an operations agent's service account, only some of
the views, list just those permissions. A `platform:` name that is not one of
the six stops the broker at startup, with an error that lists the valid names.
See [Admin Capabilities](admin.md#why-admin-access-is-a-set-of-permissions).

#### `broker.adminGroup` is replaced by the `admin` permission

Admin access is the `admin` permission in `policy.yaml`, not membership in the
group that `broker.adminGroup` (`ADMIN_GROUP`) named. Before you upgrade, add
`admin` to that group's list in `entitlements.group_permissions`, then remove
`broker.adminGroup` from your values:

```yaml
entitlements:
  group_permissions:
    platform-admins: [admin]
```

An upgrade that also crosses
[The admin routes need platform permissions](#the-admin-routes-need-platform-permissions)
grants that group the `platform:*` permissions too; `admin` alone no longer
opens the admin routes or the Admin page.

- The schema rejects `broker.adminGroup`, and the broker refuses to start while
  `ADMIN_GROUP` is set, so an old value cannot silently leave the deployment
  without admins.
- `admin` implies no other permission. Keep the group's service permissions in
  its list.
- `GET /v1/identities` no longer returns `is_admin`. A client that read it
  calls `GET /v1/permissions` and looks for `admin` instead.
- A PAT whose grant includes `admin` passes maintenance mode on `/mcp`; a PAT
  whose grant leaves it out does not.
- The 403 detail of an admin route is now
  `This action requires the admin permission. Granted by membership in: <groups>.`

#### `POST /v1/authorize` is removed

The route answered whether the caller held the permission one tool needs, for
an external aggregator that now runs inside the broker. Nothing called it. The
broker takes that decision itself on every `/mcp` `tools/call`, and records it
in that call's audit line.

- To see what a caller may use, call `GET /v1/catalog` (each service's status)
  or `GET /v1/catalog/{service}/tools` (each tool's permission).
- The `authorization.decision` log event, which only this route wrote, is gone.
  Each `/mcp` decision is in the `audit` line, with `outcome` `denied` for a refused call and the `permission` it required.

A caller of the removed route now receives HTTP 404.

#### Triage feedback follow-ups: `reporter_body` or `body`

Only for a client of `GET` or `PATCH /v1/triage/feedback/{report_id}`, or of
the `af_triage_get_feedback` and `af_triage_update_feedback` tools. Each
follow-up used to carry its text in `reporter_body`, also when a feedback
manager wrote it. Now exactly one of the two fields is set: `reporter_body`
for the reporter's text and `body` for a feedback manager's reply or internal
note; the other is `null`. Read `reporter_body ?? body`. The triage responses
also gain `reporter_name`, `author_name` and `actor_name`
([Admin](admin.md#feedback-inbox)). The reporter's own routes
(`/v1/feedback`) are unchanged.

#### Resources and prompts require a permission of their own

`resources/read` and `prompts/get` on `/mcp` now take the same check as a
`tools/call`, and each writes an audit record. Before, they passed for a
caller holding any permission the service could require, and for any caller
on an `auth_type: none` service. A service's resources and resource templates
now require the `__resource__` key of a per-tool map, and its prompts the
`__prompt__` key; without that key, they require the plain
`required_permission` or the map's `__default__`
([`required_permission`](adding-a-service.md#required_permission-who-may-call-the-tools)).
Only callers who hold the permission see them listed. Check every service
whose backend serves resources or prompts:

- A caller who holds only a per-tool permission of a map loses access to the
  service's resources and prompts. This is intended: a per-tool key grants
  that tool only. To give their group the resources or prompts, set
  `__resource__` or `__prompt__` to a permission the group holds. Setting
  `__default__` instead also opens every tool the map does not list.
- A map with neither `__default__` nor the component's own key closes those
  components to every caller.
- Queries that count audit lines or usage rows per `action` or `method` see
  the new values `resources/read` and `prompts/get`.
- A resource URI or prompt name that two services serve is refused. The
  admin page's tool mapping drift panel lists it
  ([Tool-mapping drift](adding-a-service.md#tool-mapping-drift)).

#### `broker.admin.userDisplayName.attributes` is `broker.displayNameAttributes`

The attribute list that named people in the admin user search now names them
everywhere the platform shows a person, so it moved to the top of `broker`.
Rename the value; its contents and default (`[firstName, lastName]`) are
unchanged:

```yaml
broker:
  displayNameAttributes: [firstName, lastName]
```

- The schema rejects `broker.admin`, and the broker refuses to start while
  `ADMIN_USER_DISPLAY_NAME_ATTRIBUTES` is set. Outside the chart, set
  `DISPLAY_NAME_ATTRIBUTES` instead.
- `af_whoami` gains `display_name`, and `GET /v1/admin/maintenance` gains
  `enabled_by_display_name` for an admin caller
  ([Display names](auth.md#display-names-a-label-not-an-identity)).

#### `exclude_tools` is a map from tool name to reason

A service's `exclude_tools` in `aggregator.services` (or `services.yaml`) no
longer accepts a list of names. Each excluded tool now carries the reason
callers are shown, and what to use instead. Before:

```yaml
exclude_tools: ["advertise_to_collector"]
```

After:

```yaml
exclude_tools:
  advertise_to_collector: >-
    Infrastructure only: jobs advertise themselves to the collector. Use
    condor_query_pool to see the pool.
```

- The chart schema rejects the list form and an empty reason, so
  `helm template` reports it before the upgrade. Outside the chart, the broker
  refuses to start and names the service:
  `service '<name>' exclude_tools must be a map from native tool name to the
  reason it is excluded, ...`.
- Callers who could see any of the service's tools see the reason in
  `af_list_mcp_servers`, `af_search_tools` and the portal catalog, and a
  `tools/call` of an excluded tool returns a tool error with the reason instead
  of an unknown-tool error. Write the reason as plain text, for an agent and a
  person to read
  ([`exclude_tools`](adding-a-service.md#exclude_tools-hiding-backend-tools-entirely)).
- A `tools/call` of an excluded tool by such a caller is audited with
  `outcome` `denied` and counted in `af_mcp_tool_invocations_denied_total`;
  before, it was an `error`.

#### Feedback drafts move to the feedback database

Only for a deployment that runs the feedback inbox. Saved feedback drafts
are kept in a new `af_mcp_feedback_drafts` table in the database that holds
the feedback tables, instead of in shared state. The broker creates the table
at startup, so the upgrade needs no manual step. Drafts saved in shared state
before the upgrade are not moved: their review links answer `Feedback draft
not found.` after the upgrade, and the shared-state entries expire on their
own within seven days.

#### One Postgres setting: `broker.postgres`

The usage store, maintenance mode, the feedback inbox and the daily status
report now read one connection string, `POSTGRES_DSN`, from the new
`broker.postgres` block. The per-feature blocks and variables are removed,
with no fallback:

| Removed | Use instead |
| --- | --- |
| `broker.usage.postgres.existingSecret`, `broker.usage.postgres.networkPolicy` | `broker.postgres.existingSecret`, `broker.postgres.networkPolicy` (same keys) |
| `broker.maintenanceMode.postgres.existingSecret` | `broker.postgres.existingSecret` |
| `broker.feedback.postgres.existingSecret` | `broker.postgres.existingSecret` |
| `USAGE_POSTGRES_DSN`, `MAINTENANCE_MODE_POSTGRES_DSN`, `FEEDBACK_POSTGRES_DSN` | `POSTGRES_DSN` |

A deployment that set only `broker.usage.postgres` moves its two sub-blocks
up one level. The Secret and the database stay the same, so no data moves:

```yaml
# Before
broker:
  usage:
    backend: "postgres"
    postgres:
      existingSecret:
        name: "example-pguser-broker"
      networkPolicy:
        podSelector:
          postgres-operator.crunchydata.com/cluster: "example"
          postgres-operator.crunchydata.com/data: postgres

# After
broker:
  postgres:
    existingSecret:
      name: "example-pguser-broker"
    networkPolicy:
      podSelector:
        postgres-operator.crunchydata.com/cluster: "example"
        postgres-operator.crunchydata.com/data: postgres
  usage:
    backend: "postgres"
```

A deployment that pointed `broker.maintenanceMode.postgres` or
`broker.feedback.postgres` at a different database than the usage store
must first copy those tables into the one database: `af_mcp_maintenance_mode`
for maintenance mode, and for the feedback inbox its `af_mcp_feedback_*`
tables and the notification outbox, `af_mcp_notification_outbox`.

The schema rejects the removed chart keys, and the broker refuses to start
while one of the removed variables is set, naming `POSTGRES_DSN`. Outside the
chart, set `POSTGRES_DSN` and unset the old variables. The boot error for a
missing connection string is now one log event, `config.postgres_invalid`
(see [Renamed log and audit fields](#renamed-log-and-audit-fields)).

#### Notification channels need `broker.postgres`, and the daily report no longer needs the feedback inbox

The notification outbox no longer belongs to the feedback inbox. Every broker
replica delivers it whenever `broker.notifications.channels` is not empty,
whether or not `broker.feedback.enabled` is `true`.

- A deployment that defines notification channels must set
  `broker.postgres.existingSecret.name`. The chart refuses to render without
  it, and the broker refuses to start, naming
  `notification_channels (NOTIFICATION_CHANNELS)` in `config.postgres_invalid`.
  A deployment that runs the feedback inbox already sets it.
- `broker.reports.daily.enabled` no longer needs `broker.feedback.enabled`.
  Without the inbox, the report has no Feedback section.
- The outbox stays in the same table, `af_mcp_notification_outbox`, in the
  same database, and messages that wait for delivery are kept. The upgrade
  needs no manual step.

#### The credmon sync and the usage rollup run as CronJobs

The broker replicas no longer run the credmon sync or the usage rollup on a
timer. The chart runs each as a CronJob with the broker's image and settings,
at most one job at a time (`concurrencyPolicy: Forbid`), on a schedule in UTC:

| Job | Renders when | Schedule value (default) | Command |
| --- | --- | --- | --- |
| credmon sync | `broker.credmon.enabled` | `broker.credmon.syncSchedule` (`0 */4 * * *`) | `af-mcp-broker credmon sync` |
| usage rollup | `broker.usage.backend: postgres` and `broker.usage.retentionDays` above `0` | `broker.usage.rollupSchedule` (`30 0 * * *`) | `af-mcp-broker usage rollup` |
| token sweep | `tokenSweep.enabled` | `tokenSweep.schedule` (unchanged) | `af-mcp-broker token sweep` |

- `broker.usage.rollupIntervalSeconds` and `USAGE_ROLLUP_INTERVAL_SECONDS`
  are removed with no replacement value: set `broker.usage.rollupSchedule`
  instead. The schema rejects the chart key, and the broker refuses to start
  while the variable is set. The rollup now runs once a day by default
  instead of every hour; rows move to the daily table at most one day later.
- `broker.credmon.syncIntervalSeconds` stays. It is now the longest gap
  between two runs of `syncSchedule`, which the chart cannot compute from a
  cron expression: when you change `syncSchedule`, set `syncIntervalSeconds`
  to match. The broker still requires `topTokenTtlSeconds` to be longer, and
  the stale-sync alert and the admin page use it.
- **Run sync now** and the CronJob take the same lease in Vault, so they never
  run a cycle at the same time. The broker gains no Kubernetes API
  permission.
- The token-sweep CronJob now uses the same pod template as the other broker
  jobs. Its schedule is now read as UTC (it used the cluster's time zone),
  and its memory limit is the broker job's `512Mi`.
- The job pods carry `app.kubernetes.io/component: broker-job`, so the broker
  Service does not select them, and the NetworkPolicy
  `<release>-af-mcp-platform-broker-job` gives them the broker's egress rules
  and no ingress. That policy now renders when any broker CronJob renders.
- **Before upgrading, check each backend's own ingress policy.** A backend
    NetworkPolicy that admits only `app.kubernetes.io/component: broker`
    refuses the job pods. Make it admit both components (see
    [MCP Design Guide](mcp-design.md#when-gateway-authorization-is-enough)):

    ```yaml
    - podSelector:
        matchLabels:
          app.kubernetes.io/name: af-mcp-platform
        matchExpressions:
          - key: app.kubernetes.io/component
            operator: In
            values: [broker, broker-job]
    ```

    Otherwise the credmon sync job logs `htcondor_api.store.unreachable` for
    every user and stores no top token when htcondor-api sits behind such a
    policy.

- The scheduled credmon cycles run in the job pod, which Prometheus does not
  scrape. Each replica reads the last cycle from the credmon status record in
  Vault and publishes `af_mcp_credmon_sync_last_success_timestamp_seconds`
  and the new `af_mcp_credmon_sync_last_cycle_users{kind,outcome}`, so the
  stale-sync alert keeps working. `af_mcp_credmon_sync_runs_total`,
  `af_mcp_credmon_sync_credentials_total` and
  `af_mcp_credmon_sync_duration_seconds` on a replica now count only manual
  runs. The chart's Grafana dashboard shows the last cycle's outcomes instead
  of the per-user outcome rate.

#### One Postgres connection pool per process

The usage store, maintenance mode, the feedback inbox and the notification
outbox share one connection pool per process instead of opening one pool each.
A broker replica that used all four held up to 20 connections; it now holds at
most `broker.postgres.pool.maxSize` (`POSTGRES_POOL_MAX_SIZE`, default `10`).
The daily-report and usage-rollup job pods use the same setting. The upgrade
needs no manual step; to size Postgres `max_connections`, see
[4. Postgres](#4-postgres-optional).

#### The daily report shows the broker's service status

The daily report's Services section no longer sends a request to each
service from the CronJob pod. It reads the status the broker replicas record
in the shared state store, the one `af_list_mcp_servers` shows, and the
status values change from `up`, `error (HTTP <status>)` and
`down (<exception type>)` to `available`, `unavailable` and
`unavailable (timeout)`
([Daily status report](admin.md#what-the-daily-status-report-contains)).

- Without `broker.sharedState.url` or `broker.sharedState.existingSecret.name`
  the section says `Not available` and names the setting.
- **Before upgrading, check the store's own ingress policy.** If a
  NetworkPolicy in front of the store admits only
  `app.kubernetes.io/component: broker`, make it admit `broker-job` too, as
  for a backend in
  [The credmon sync and the usage rollup run as CronJobs](#the-credmon-sync-and-the-usage-rollup-run-as-cronjobs).
  Otherwise the section says `Not available: reading it failed` and the job
  logs `report.daily.section_failed` with `section: services`.
- A backend's service-wide listing failure is now one record for every
  replica, deleted by the next successful listing on any replica and expired
  after `SERVICE_LIST_FAILURE_TTL_SECONDS` (default 3600) without a new
  failure. While the store is unreachable each replica uses its own record and
  logs `service_registry.shared_state_unavailable`.

### 📋 Removed values

Values the schema now rejects, and what replaces them:

| Removed | Use instead |
| --- | --- |
| every `kvPathPrefix` key (token store, token registry, principal cache, maintenance mode) and `x509KvPathPrefix`, `krb5KvPathPrefix`, `servicexKvPathPrefix`, `credmonKvPathPrefix` | one `broker.vault.kvRoot`. Records under the old prefixes are not moved; copy them in Vault if they must survive. |
| `networkPolicy.broker.servicePorts`, and the `clusterName` and `namespaceSelector` keys of the Postgres and shared-state `networkPolicy` blocks | `networkPolicy.egress.endpoints` with `podSelector` and `targetPort`; `broker.postgres.networkPolicy` and `broker.sharedState.networkPolicy` take the same peer shape |
| `broker.tracing.endpoint`, `broker.tracing.networkPolicy`, `broker.otlp.networkPolicy` | `broker.otlp.endpoint`, shared by every OTLP signal; the collector egress rule is generated from it, with the collector pods declared under `networkPolicy.egress.endpoints`. An enabled signal with an empty endpoint fails the render. Outside the chart, `TRACING_ENABLED=true` is needed in addition to `OTEL_EXPORTER_OTLP_ENDPOINT`. |
| built-in facility defaults for hosts, TLS Secret names, cert-manager issuer, home-directory PVC and Grafana namespace | your own values (`ingress.*`, `grafanaDashboard.namespace`); TLS Secret names are derived from the release when left empty |
| `broker.oidc.idpAlias` | the `alias` of a `keycloak-brokered` entry in `broker.identityProviders` |
| `broker.oauth21.providers` | `oauth21-direct` entries in `broker.identityProviders` (same fields, still camelCase) |
| `broker.cimd.idpAliases` | nothing; derived from the `oauth21-direct` entries |
| `broker.identitiesLinkClientId` | nothing; the portal links `keycloak-brokered` providers with its own client |
| `ingress.mcpHost`, `ingress.portalHost` | `hosts.mcp`, `hosts.portal`, with no fallback to the old keys. Set both even with `ingress.enabled: false` (Gateway API): the broker's `PORTAL_URL`, OAuth 2.1 client id and identity-token issuer default read them. The issuer default is `https://<hosts.mcp>` whether or not the ingress is enabled, so `broker.identityToken.issuer` is no longer required when `ingress.enabled` is false; an explicit value still wins. |
| `broker.adminGroup` | `admin` in that group's `entitlements.group_permissions` list; see [`broker.adminGroup` is replaced by the `admin` permission](#brokeradmingroup-is-replaced-by-the-admin-permission) |
| `broker.admin.userDisplayName.attributes` | `broker.displayNameAttributes`, the same list; see [`broker.admin.userDisplayName.attributes` is `broker.displayNameAttributes`](#brokeradminuserdisplaynameattributes-is-brokerdisplaynameattributes) |
| `broker.existingServiceTokenSecret` | nothing; the broker never read it. Delete the Secret it named. |
| `broker.usage.postgres`, `broker.maintenanceMode.postgres`, `broker.feedback.postgres` | `broker.postgres`; see [One Postgres setting: `broker.postgres`](#one-postgres-setting-brokerpostgres) |
| `broker.tokenMint` | nothing; MCP OAuth sign-in needs no Keycloak client. See [MCP OAuth sign-in asks for the user's consent](#mcp-oauth-sign-in-asks-for-the-users-consent) |
| `broker.usage.rollupIntervalSeconds` | `broker.usage.rollupSchedule`, a cron schedule; see [The credmon sync and the usage rollup run as CronJobs](#the-credmon-sync-and-the-usage-rollup-run-as-cronjobs) |

### 📋 Renamed log and audit fields

The audit log line renamed these fields with no alias, so a query, dashboard or
log-pipeline rule on the old name stops matching:

| Old name | New name |
| --- | --- |
| `principal_uid` | `uid` |
| `principal_permission_grant` | `permission_grant` |

No usage table and no OpenTelemetry usage event carries either field, so no
database change is needed. `/v1` response bodies and the portal never used the
old names. [Observability](observability.md#why-subject-and-request_id) explains
the field names.

The broker's boot-time log events for a missing Postgres connection string
are one event:

| Old event | New event |
| --- | --- |
| `config.usage_store_invalid`, `config.maintenance_mode_invalid`, `config.feedback_invalid` | `config.postgres_invalid` |

The credmon sync's periodic loop is gone, so its failure event is renamed. The
new event is a `warning`: it means a replica could not read the status record
to publish the metrics, not that a cycle failed. A cycle the CronJob could not
start logs `credmon_sync.failed`:

| Old event | New event |
| --- | --- |
| `credmon_sync.tick_failed` | `credmon_sync.publish_failed` (a replica) or `credmon_sync.failed` (the credmon-sync job) |

The OAuth 2.1 link callback's `oauth21.callback.token_exchange_failed` event
and the refresh grant's `oauth21.refresh_rejected` event now carry the
provider's HTTP status as `upstream_status`, because `status_code` is the
broker's own response. The callback event also carries the provider's `error`
and `error_description` when its reply is a JSON error object:

| Event | Old field | New field |
| --- | --- | --- |
| `oauth21.callback.token_exchange_failed` | `status_code` | `upstream_status` |
| `oauth21.refresh_rejected` | `status_code` | `upstream_status` |

The MCP OAuth sign-in no longer has a Keycloak login leg, so its events are
gone; the consent step writes its own:

| Old event | New event |
| --- | --- |
| `mcp_oauth.keycloak_login_succeeded` | `mcp_oauth.consent.approved` |
| `mcp_oauth.keycloak_login_failed`, `mcp_oauth.keycloak_token_exchange_failed` | none; a refused consent ticket is a 400 on `POST /v1/oauth/consent` |
| `mcp_oauth.bootstrap_not_entitled` | none; the portal's JWT passes the same audience check as every `/v1` call |

### 🔧 Failure modes

#### Missing required value

`helm template`, `helm lint` and `helm install` all stop with the schema error
before rendering anything. Rendering the chart with no values of your own
reports every required value at once:

```text
Error: values don't meet the specifications of the schema(s) in the following chart(s):
af-mcp-platform:
- at '/hosts': validation failed
  - at '/hosts/mcp': minLength: got 0, want 1
  - at '/hosts/portal': minLength: got 0, want 1
- at '/portal': validation failed
  - at '/portal/brokerOrigin': minLength: got 0, want 1
  - at '/portal/oidc/clientId': minLength: got 0, want 1
- at '/oidc/issuer': minLength: got 0, want 1
- at '/broker': validation failed
  - at '/broker/keycloakAdmin': validation failed
    - at '/broker/keycloakAdmin/clientId': minLength: got 0, want 1
    - at '/broker/keycloakAdmin/existingClientSecretSecret': minLength: got 0, want 1
  - at '/broker': 'allOf' failed
    - at '/broker/sharedState': 'anyOf' failed
      - at '/broker/sharedState/url': minLength: got 0, want 1
      - at '/broker/sharedState/existingSecret/name': minLength: got 0, want 1
      - at '/broker/sharedState/allowPerReplicaState': value must be true
- at '/aggregator/services': minItems: got 0, want 1
- at '/entitlements/group_permissions': minProperties: got 0, want 1
```

The `sharedState` lines come from the default `replicaCount: 2` (step 5).

Template checks run once the schema passes. The first two rows below are
backstops: the schema reports the same condition first. The message names the
key:

| Message starts with | Fix |
| --- | --- |
| `broker.replicaCount > 1 requires broker.sharedState.url` | set the shared store (step 5) or `allowPerReplicaState: true` |
| `broker.vault.kvRoot is required when a Vault-backed store is configured` | set `broker.vault.kvRoot` (step 3) |
| `"<host>" (from "<url>") is in-cluster namespace "<ns>": set networkPolicy.egress.endpoints.<host>.podSelector` | add the endpoint entry with the pods' labels |
| `<...>.podSelector is required: set it to the labels of the store's pods` | set `podSelector` under the Postgres or shared-state `networkPolicy` |
| `cannot derive a NetworkPolicy rule from "<url>"` | the URL has no host, or no port and an unknown scheme: add the port |
| `broker.otlp.endpoint is required when ...` | set the collector endpoint or disable the signal |
| `an x509 identityProviders entry needs serviceUrl` / `voms` | add the missing field |

Broker start-up failures show in the pod log, not at render time (Keycloak admin client unset; `VAULT_ADDR` or `VAULT_AUTH_ROLE` unset with a Vault store; `BROKER_PUBLIC_ORIGIN` missing or with a trailing slash; a service whose `required_permission` no group grants; an `auth_type: x509` service with no x509 entry). The message names the setting.

#### A NetworkPolicy blocks something

Symptoms: timeouts (not refusals) from the broker to Keycloak, Vault, a backend or a store; `readyz` returning `not_ready`; a service missing from the catalog.

1. Find the failing destination from the broker log, then run the connectivity check from step 10 against it.
2. Compare it with the rendered rules: `helm template ... | grep -B2 -A30 'kind: NetworkPolicy'`, or `kubectl -n af-mcp get networkpolicy <name> -o yaml`.
3. A timeout to an in-cluster Service usually means a missing or wrong `networkPolicy.egress.endpoints.<host>` entry, or a pod port that differs from the Service port (set `targetPort`; see [Network policy values](#network-policy-values)).
4. To rule the generated policy in or out, set `networkPolicy.egress.generate: false` for one rollout (DNS and `extraEgress` remain). If the failure goes away, the generated rule is the cause. Restore it.
5. Policies are additive. Anything allowed by any policy selecting the pod is allowed, so a stale extra policy can hide a missing rule in the chart's own.

#### Timeouts to a public hostname from inside the cluster only

The hostname is served by an ingress controller or Gateway in the same cluster,
so the public-internet rule does not match it. Point the URL at the in-cluster
Service, or declare the host under `networkPolicy.egress.endpoints`; see
[A public hostname that is served in the same cluster](#a-public-hostname-that-is-served-in-the-same-cluster).

#### Stale policies and `prune: false`

Deleting a NetworkPolicy from the chart's output, or from your own manifests, does not delete the object when the tool applying it does not prune. In a Flux `Kustomization` with `prune: false`, removing a file from the repository leaves the object live and still allowing traffic. Helm itself removes objects a chart stops rendering, but extra policies you keep outside the chart do not get that treatment.

After removing or renaming a policy, list what is live and delete what you no longer declare:

```bash
kubectl -n af-mcp get networkpolicy
kubectl -n af-mcp delete networkpolicy <stale-name>
```

#### Login works, every API call returns 401

The token's `aud` or `iss` does not match what the broker validates. Check that the audience scope is attached to the portal client as a default scope, that `portal.oidc.scope` includes it, that `broker.oidc.audience` equals the mapper's audience, and that the portal and broker use the same `oidc.issuer` (they share the one value).

#### Admin API 401 after upgrading Keycloak to 26.8.2 or later

Symptoms: right after a Keycloak upgrade to 26.8.2 or later, the broker log shows `principal_cache.refresh_failed_serving_stale` warnings, then `principal_cache.resolve_failed_no_cached_value` or `principal_cache.stale_past_max_serving_failed_closed` errors, whose traceback is a `401 Unauthorized` from `GET /admin/realms/<realm>/users/<id>`. `keycloak_admin.token_refreshed` still succeeds. Users with a cached entry keep working until it is older than `PRINCIPAL_CACHE_MAX_STALENESS_SECONDS` (6 hours by default); everyone else gets a 503 ("authorization directory is temporarily unavailable") when calling with a Keycloak JWT, or a 401 when calling with a PAT.

Keycloak 26.8.2 checks the audience of every Admin REST API token (CVE-2026-19688). The admin service-account client (`broker.keycloakAdmin.clientId`) needs the built-in `kc-admin-api` client scope, which the upgrade creates but attaches only to `admin-cli` and `security-admin-console`. In the realm, open that client, **Client scopes → Add client scope → `kc-admin-api`**, and add it as **Default**. The next token the broker fetches carries the scope, and the broker picks it up on its next token refresh with no restart; restart the broker pods to apply it at once. Do not disable the check with `--spi-admin--audience-check-enabled=false`. Step 4 of [Operator setup: the Keycloak admin service account](#operator-setup-the-keycloak-admin-service-account) has the details.

#### Every user authenticates and no tool is visible

No group in `entitlements.group_permissions` matches the user's Keycloak groups (names versus full paths: see `broker.groupFullPath`), or the groups grant no permission any service requires. Call `af_whoami` to see the groups and permissions the broker resolved.
