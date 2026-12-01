# Deployment Runbook

An ordered procedure for deploying the `af-mcp-platform` Helm chart at a new
facility, from an empty Keycloak realm to a verified tool call. Every hostname,
realm and address below is a placeholder (`example.org`, the documentation
ranges `192.0.2.0/24` and `2001:db8::/32`); substitute your own.

The chart deploys the broker and the portal. It does not deploy Keycloak,
Vault/OpenBao, Postgres or Redis: you bring each, and the chart consumes them
through values and pre-existing Secrets. The chart never creates a Secret.

Companion pages:

- [Chart Values Reference](values-reference.md): every value, its type, default and whether it is required.
- [`examples/example-values.yaml`](https://github.com/maniaclab/af-mcp-platform/blob/main/charts/af-mcp-platform/examples/example-values.yaml): the facility-specific values the chart deliberately has no default for.
- [Authentication](auth.md): the Keycloak-side configuration in depth.
- [Adding a Service](adding-a-service.md): the `aggregator.services` and `identityProviders` entries.
- [Admin Capabilities](admin.md): the admin group and maintenance mode.

## Chart source

Each release publishes the chart to `oci://ghcr.io/maniaclab/charts/af-mcp-platform`. The chart version equals the release tag without its `v` (tag `v1.2.3` is chart `1.2.3`). The commands below use `X.Y.Z` for it; pick a release from the repository's tags.

```bash
# Install straight from the registry:
helm install af-mcp oci://ghcr.io/maniaclab/charts/af-mcp-platform --version X.Y.Z -f my-values.yaml

# Or pull it to inspect, lint and template locally:
helm pull oci://ghcr.io/maniaclab/charts/af-mcp-platform --version X.Y.Z --untar
helm lint af-mcp-platform -f my-values.yaml
```

Every release image and chart carries a signed build provenance attestation (GitHub artifact attestations, SLSA provenance), stored in the registry next to the artifact. Verify before installing, with the GitHub CLI:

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

## The order of things

Create things in this order; each step needs the output of the ones before it.

| Step | What | Produces |
| --- | --- | --- |
| 1 | Pick names | namespace, release name, `mcpHost`, `portalHost` |
| 2 | Keycloak | `oidc.issuer`, portal client id, audience, admin client id and secret, group names |
| 3 | Vault/OpenBao (optional) | `vault.addr`, auth role, `kvRoot` |
| 4 | Postgres (optional) | DSN Secret |
| 5 | Redis (needed for more than one replica) | URL Secret |
| 6 | Kubernetes Secrets | every `existing*Secret` the values name |
| 7 | Values file | `my-values.yaml` |
| 8 | Render and lint | proof the values are complete, before anything is installed |
| 9 | Install | the release |
| 10 | Verify | health, API, tool call, NetworkPolicy |

## 1. Pick names

- **Namespace**: for example `af-mcp`. Everything the chart renders lands in the release namespace.
- **Release name**: the chart's resource names are `<release>-af-mcp-platform-broker`, `<release>-af-mcp-platform-portal` and so on. When the release name already contains `af-mcp-platform`, the chart name is not repeated. Set `fullnameOverride` only if you need an exact prefix.
- **Two hostnames**: `ingress.mcpHost` (the broker: `/v1`, `/mcp`, the `/.well-known/` documents) and `ingress.portalHost` (the portal; it also routes the broker paths, so a browser can call the API same-origin). Both need DNS and a TLS certificate. With cert-manager, put the `cert-manager.io/cluster-issuer` annotation under `ingress.annotations`; the chart sets none because the issuer is a fact about your cluster.

If your cluster has no ingress controller the chart manages, set `ingress.enabled: false`; the two hosts are then not required.

## 2. Keycloak

Everything here is configured in the one realm named by `oidc.issuer` (for example `https://auth.af.example.org/realms/example`). The broker never manages Keycloak; [Keycloak operator setup reference](#keycloak-operator-setup-reference) below has the click-by-click detail, summarised here in dependency order.

1. **Audience client scope.** Create a client scope (for example `mcp-gateway`) with an **Audience** mapper whose included custom audience is the string you will set as `broker.oidc.audience` (default `mcp-gateway`). Every token the broker accepts must carry this `aud`.
2. **Portal client** (public). Client authentication off, Standard flow on, PKCE method `S256`. Valid redirect URI `https://<portalHost>/callback`, post-logout redirect `https://<portalHost>/`, web origin `https://<portalHost>`. Attach the audience scope as a **default** scope. Its client id becomes `portal.oidc.clientId`; set `portal.oidc.scope` to `openid profile email <audience scope>`.
3. **Admin service-account client** (confidential, required). Client authentication on, service accounts on, Standard flow off. Under service account roles grant only the `realm-management` roles `view-users` and `query-groups`. On Keycloak 26.8.2 or later, also attach the built-in `kc-admin-api` client scope as a **default** scope; without it the Admin REST API rejects the account's tokens with 401. The broker resolves every caller's current groups and POSIX identity from the Keycloak Admin REST API with this account and **refuses to start** without it. The client id becomes `broker.keycloakAdmin.clientId`; the secret goes in a Secret (step 6). See [Operator setup: the Keycloak admin service account](#operator-setup-the-keycloak-admin-service-account).
4. **MCP OAuth bootstrap client** (confidential, optional but needed for clients that discover their credentials by OAuth, such as most desktop MCP clients). Standard flow on, everything else off, PKCE `S256`, valid redirect URI exactly `<broker.publicOrigin>/v1/oauth/keycloak-login/callback`, the audience scope attached as default. Its client id becomes `broker.tokenMint.clientId`. Setting it makes `broker.publicOrigin` and `broker.oauth21.existingStateKeySecret` mandatory. See [Operator setup: the MCP OAuth discovery bootstrap login client](#operator-setup-the-mcp-oauth-discovery-bootstrap-login-client).
5. **Groups.** Create the groups that will receive permissions and the admin group. Group names are the keys of `entitlements.group_permissions`; the admin group is `broker.adminGroup`. If the broker should match a group by its full path (`/example/users`) rather than its name, set `broker.groupFullPath: true`.
6. **POSIX attributes** (only if a service needs the caller's uid/gid/unixname, for example home-directory access or job submission). The user profile attributes default to `uid`, `gid`, `unixname`; override `broker.posixAttributes.*` when your realm federates them under other names (for example `uidNumber`).

No groups claim mapper is needed on any client: group membership is read live from Keycloak, not from the token.

For ATLAS IAM credentials (the `atlas-oidc` `keycloak-brokered` provider), operators must ensure that:

1. AF Keycloak is configured as an identity provider for `atlas-auth.cern.ch`
   (or vice versa — the federation direction matters).
2. Users have completed the account-linking step in the AF portal before their
   first tool call that requires an ATLAS credential.

### Keycloak operator setup reference

Everything below is Keycloak-side configuration the broker depends on but never manages
itself — clients, roles, client-scope role restrictions, and group-to-role assignments. Read
this section together when standing up a new realm or debugging why a token doesn't carry
what you expected; the sections above it describe what the broker does at runtime once this
configuration already exists.

#### Operator setup: the Keycloak admin service account

Resolving any principal's current groups/uid/gid/unixname means *asking
Keycloak*, which requires a service account with standing read access to
every user's profile and group membership — a real, deliberate privilege
increase over the broker's original design, which only ever read claims
from a token the user themselves presented. Mitigated by scoping the
account to the narrowest roles that satisfy the two Admin REST API calls
`principal_directory.KeycloakPrincipalDirectory` makes
(`GET /admin/realms/{realm}/users/{id}` and
`GET /admin/realms/{realm}/users/{id}/groups`):

1. **Clients → Create client**, in the same realm as `oidc.issuer`.
2. **Client authentication: On** — a confidential client authenticating via
   `client_credentials`, not a public/redirect-based one.
3. **Service accounts roles: On**, then assign the client's service account
   these realm-management client roles ONLY: **`view-users`** and
   **`query-groups`**. Do not grant broader `realm-admin` or `manage-users`
   — this account only ever needs to read, never write, user/group data.
4. **Client scopes → Add client scope → `kc-admin-api`, attached as
   `Default`** — REQUIRED on Keycloak 26.8.2 and later. Keycloak 26.8.2
   added an audience check to the Admin REST API (CVE-2026-19688): it
   accepts a token only if the token carries the built-in `kc-admin-api`
   client scope, meaning both the `kc-admin-api` scope name and its
   audience, the realm's Admin REST API base URL resolved from the realm's
   frontend URL (for example `https://auth.af.example.org/admin/realms/example`).
   The 26.8.2 upgrade migration creates `kc-admin-api` in every realm but
   assigns it only to the built-in `admin-cli` and `security-admin-console`
   clients, so a custom client like this one needs it added by hand.
   *Default* is required, not *Optional*: the broker's `client_credentials`
   request sends no `scope=` parameter, so an Optional scope would never be
   included in its token. The scope only exists once the realm has been
   migrated, so on an older Keycloak this step is done right after the
   upgrade, not before. The check can be disabled server-wide with
   `--spi-admin--audience-check-enabled=false`; upstream strongly
   discourages that, and the broker does not rely on it.
   **Fail-closed symptom:** with the scope missing, the broker still
   obtains its service-account token, but Keycloak answers every Admin REST
   API call the broker makes with `401 Unauthorized`; see
   [Admin API 401 after upgrading Keycloak to 26.8.2 or later](#admin-api-401-after-upgrading-keycloak-to-2682-or-later).
   Upstream references: the
   [26.8.2 upgrade note](https://github.com/keycloak/keycloak/blob/26.8.2/docs/documentation/upgrading/topics/changes/changes-26_8_2.adoc)
   ("Admin REST API now enforces an audience check"), the
   [Admin REST API audience](https://github.com/keycloak/keycloak/blob/26.8.2/docs/documentation/server_admin/topics/admin-console-permissions/admin-api-audience.adoc)
   server administration page, and the
   [Upgrading Guide](https://www.keycloak.org/docs/latest/upgrading/index.html).
5. Note the client's **Client ID** and, from the **Credentials** tab, its
   **Client secret**. These become `KEYCLOAK_ADMIN_CLIENT_ID` /
   `KEYCLOAK_ADMIN_CLIENT_SECRET` (`Settings.keycloak_admin_client_id`/
   `keycloak_admin_client_secret`) — like `TOKEN_MINT_CLIENT_ID`/`SECRET`
   before it, this is a confidential-client credential the broker
   authenticates *as*, not a per-user credential.

**This account is now required for all authentication, not only PATs
(issue maniaclab/af-mcp-platform#144 step 3).** Before step 3, both empty (the chart default) was a
valid, degraded state: the broker logged `keycloak_admin_not_configured`
and only PAT authority resolution was unavailable -- a JWT's own claims were
enough on their own. That fallback no longer exists. As of step 3, the
broker's startup (`app.py`'s lifespan) **refuses to start** when
`KEYCLOAK_ADMIN_CLIENT_ID`/`KEYCLOAK_ADMIN_CLIENT_SECRET` are both empty
*and* the local-dev bypass (`BROKER_DEV_INSECURE_PRINCIPAL`, which
short-circuits the directory entirely -- see "Local-development auth
bypass" in `docs/local-development.md`) is not active. Refusing to start,
rather than degrading silently as before, follows the same reasoning as the
`unreachable_permissions`/`ungated_backends` startup checks elsewhere in
`app.py`'s lifespan: this is Kubernetes, so a Deployment rollout with a
failing new pod leaves the previous ReplicaSet serving traffic unaffected --
a loud startup failure surfaces the misconfiguration as a visible rollout
failure with zero outage risk, which is strictly better than a broker that
accepts every request and can authenticate none of them. See the
availability regression this account being unreachable *after* a successful
startup introduces for JWT callers specifically, under "Authorization is an
attribute of the principal, not the token" above.

The Helm chart wires both env vars from `broker.keycloakAdmin.clientId` (a
plain value — the client id is not a secret) and
`broker.keycloakAdmin.existingClientSecretSecret` (the name of a
pre-existing Secret with a `keycloak-admin-client-secret` key), the same
existing-Secret-by-reference pattern `broker.oauth21.existingStateKeySecret`
and `broker.tokenMint.existingClientSecretSecret` use:

```bash
kubectl create secret generic keycloak-admin-client-secret \
  --dry-run=client \
  --from-literal=keycloak-admin-client-secret='<client secret from the Credentials tab>' \
  -o yaml \
  | kubeseal --controller-namespace=sealed-secrets --format=yaml \
  > keycloak-admin-client-secret.sealed.yaml
```

Commit `keycloak-admin-client-secret.sealed.yaml` to the cluster's GitOps
repo alongside the other broker SealedSecrets, then reference it from the
deploying `HelmRelease`:

```yaml
spec:
  values:
    broker:
      keycloakAdmin:
        clientId: "mcp-keycloak-admin"
        existingClientSecretSecret: "keycloak-admin-client-secret"
```

#### Operator setup: the MCP OAuth discovery bootstrap login client

`broker.tokenMint.*`/`TOKEN_MINT_CLIENT_ID`/`TOKEN_MINT_CLIENT_SECRET`
(`Settings.keycloak_login_client_id`/`keycloak_login_client_secret`) existed
only to support the RFC 8693 token-exchange design the "broker-issued
identity PATs" section above replaced, and sat configured-but-unread until
issue maniaclab/af-mcp-platform#140 repurposed the identical "confidential client + sealed secret"
shape for a different grant type: the broker's own `/v1/oauth/authorize`
(`api/mcp_oauth.py`) authenticates *as* this client when it redirects an MCP
client's browser through a real Keycloak login on that MCP client's behalf
(see "MCP OAuth discovery + PAT bootstrap" above for the full flow). Same
env var names, same chart values, same reasoning as the Keycloak admin
service account above for why removing/re-adding chart values on every
design change would be needless churn for a deployment that already has the
Secret in place.

1. **Clients → Create client**, in the same realm as `oidc.issuer`.
2. **Client authentication: On** — a confidential client (this leg is
   server-to-server: the broker itself talks to Keycloak's token endpoint,
   never a browser), authenticating via `authorization_code`.
3. **Standard flow: On** (authorization_code); every other flow (implicit,
   direct access grants, service accounts) **Off** — this client only ever
   completes one specific redirect-based login, nothing else.
4. **Valid redirect URIs**: exactly
   `{broker_public_origin}/v1/oauth/keycloak-login/callback` — the broker's
   own callback for this leg, not to be confused with the account-linking
   callback (`/v1/oauth/callback/{alias}`) or any MCP client's own
   redirect_uri (which Keycloak never sees; that hop is entirely between the
   broker and the MCP client).
5. **Advanced → Proof Key for Code Exchange Code Challenge Method: S256** —
   the broker always sends PKCE on this leg in addition to the client
   secret, defence in depth rather than a substitute for either.
6. **Client scopes → Add client scope → `mcp-gateway`, attached as
   `Default`** — REQUIRED (issue maniaclab/af-mcp-platform#245). The bootstrap callback verifies
   this login's access token against the broker's `mcp-gateway` audience —
   the same gate `/v1` applies to every bearer — and the audience only
   appears in tokens minted through a client that has the scope (and its
   Audience mapper) attached. *Default* means Keycloak evaluates the scope
   on every token request from this client, with no `scope=` request
   needed; *Optional* means only when explicitly requested — the broker
   does request it, so Optional also works, but Default is the required
   baseline so the gate cannot be skipped. The scope itself carries no
   per-user role restriction (see "`mcp-gateway`/`mcp-gateway-b`: audience
   is population, not permission" below) — the audience mints for any
   `example`-realm user who authenticates through this client, unconditionally.
   **Fail-closed symptom:** with this attachment missing, no access
   token from this client ever carries the audience, so *every* bootstrap
   login — entitled users included — ends in an `access_denied` redirect
   back to the MCP client (the broker logs
   `mcp_oauth.bootstrap_not_entitled`).
7. Note the client's **Client ID** and, from the **Credentials** tab, its
   **Client secret**. These become `TOKEN_MINT_CLIENT_ID`/
   `TOKEN_MINT_CLIENT_SECRET`.

The Helm chart wires both env vars from `broker.tokenMint.clientId` (a plain
value) and `broker.tokenMint.existingClientSecretSecret` (the name of a
pre-existing Secret with a `token-mint-client-secret` key), the same
existing-Secret-by-reference pattern used throughout this file:

```bash
kubectl create secret generic token-mint-client-secret \
  --dry-run=client \
  --from-literal=token-mint-client-secret='<client secret from the Credentials tab>' \
  -o yaml \
  | kubeseal --controller-namespace=sealed-secrets --format=yaml \
  > token-mint-client-secret.sealed.yaml
```

```yaml
spec:
  values:
    broker:
      tokenMint:
        clientId: "mcp-login-client"
        existingClientSecretSecret: "token-mint-client-secret"
```

Both this client and `broker.publicOrigin`/`BROKER_STATE_KEY` (already
required for the oauth21-direct linking flow above, and reused here — see
`Settings._validate_mcp_oauth_config`) must be configured together before
the discovery endpoints in the next section do anything but 503.

#### Required Keycloak role: `broker`'s `read-token`

Retrieving a stored external-IdP token via
`GET /realms/<realm>/broker/<alias>/token` (the call `credentials/oidc.py`
makes for the ATLAS IAM path above) requires the caller's access token to
grant the **`read-token`** client role from Keycloak's built-in **`broker`**
client. Without it, Keycloak returns:

```
HTTP 403
{"errorMessage":"Client [<client_id>] not authorized to retrieve tokens from identity provider [<alias>]."}
```

This is **in addition to**, not instead of, "Store Tokens: ON" and "Stored
Tokens Readable: ON" on the IdP config (Identity Providers → `atlas-oidc` →
Settings). Both the IdP flags and the role are required; either one missing
produces the same 403.

**Why it's easy to miss:** it's a Keycloak-specific authorization check, not
part of the OAuth 2.0 or OIDC standard. The admin UI doesn't surface it when
you flip "Store Tokens" on an IdP — that toggle lives under Identity
Providers, while the role lives under Clients → `broker`, with no cross-link
between the two screens. Keycloak's own "Retrieving External IdP Tokens"
docs mention the role, but not prominently enough to catch before you hit
the 403 above.

**What `broker` is:** a built-in client that ships with every Keycloak
realm — not created by anything in this repo. Its purpose is precisely to
hang roles like `read-token` off of, for this exact permission model.

**Ways to grant it:**

- **Per-user** — Users → find the user → Role Mapping → Assign role →
  filter by clients: `broker` → check `read-token`. Simple; doesn't scale.
- **At production scale** — a client scope's Scope tab is *not* a grant
  mechanism, despite looking like one. See the next section for why, and
  for the two mechanisms that actually grant the role to many users.

**Verifying:** decode the caller's access token and confirm `read-token`
appears in `resource_access.broker.roles`. `credentials/oidc.py` is the
only code path in this repo that exercises `/broker/<alias>/token` — grep
there if you need to trace how the broker consumes the resulting token.

**Distinguishing "missing the role" from "never linked":** a principal
without `read-token` gets a 403 from every call this section describes —
including the `is_linked()`/`link_status()` probe `api/identities.py` runs
to build the portal's Identities page. Before `link_status()` existed
(`credentials/oidc.py`), that 403 collapsed into the same `linked: false`
an ordinary not-yet-linked user gets, so someone who genuinely lacks
`read-token` could run the entire IdP linking flow to completion and the
portal would still show "not linked" forever, with nothing pointing at the
real cause. `link_status()` now returns an `OIDCLinkStatus(linked,
permission_denied)`, and `/v1/identities`' `providers[]` entries carry the
`permission_denied` bit through as `link_permission_denied` — the portal's
`IdentityLink.vue` renders a distinct "access required" state (pointing the
user at the platform team) instead of the plain "not linked" + clickable
"Link account" a role-less user would otherwise see indefinitely.

#### Client scope Scope tab: a filter, not a grant

A client scope's **Scope** tab looks like a place to grant `read-token` to
everyone who gets that scope. It isn't — Keycloak's own admin UI says so,
in the info banner on that tab:

> If there is no role scope mapping defined, each user is permitted to use
> this client scope. If there are role scope mappings defined, the user must
> be a member of at least one of the roles.

Populating the Scope tab **restricts** the scope to users who already hold
one of the listed roles; it does not grant the role to anyone. Add
`read-token` there without users already having it some other way, and
Keycloak silently excludes every user from the scope.

**The cascading failure:** a scope's audience mapper — the thing that puts
a backend's expected audience into the token's `aud` claim — only fires
for users who actually get the scope. Excluded from the scope means
excluded from the mapper too, so minted tokens are missing the audience
entirely, not just the role. If a decoded token's `aud` doesn't contain the
audience you expected on a client scope that *does* carry a Scope-tab role
restriction, suspect this before anything else in the credential path — as
of this writing, that applies to nothing `mcp-gateway`/`mcp-gateway-b`
related (see the next section), but the mechanism is generic and any
future scope could hit it.

**How to actually grant `read-token` at scale:**

- **Realm default role** — Realm settings → Realm roles →
  `default-roles-<realm>` → Associated roles → assign `read-token`. Every
  user in the realm gets it transitively, with no per-user or per-group
  admin. Right for a realm dedicated to one purpose (e.g. an AF-only realm).
- **Group membership** — Groups → new group → add users → the group's Role
  Mapping tab → assign `read-token`. Users in the group get the role,
  users outside don't. Right for a realm serving multiple purposes, where
  only some users should get broker-token access.

Once one of those actually grants the role, the Scope tab becomes optional
belt-and-suspenders — it can additionally restrict which users obtain a
given scope — but it is never itself where the grant happens.

**Example setup:** the `example` realm has a `default-roles-example` composite,
but we grant `read-token` via group membership (`mcp-users`) instead of
adding it there, since the realm may serve more than just the facility and
`read-token` is a single, coarse, all-brokered-IdPs-or-nothing permission —
opening it realm-wide would let any `example` user retrieve a stored token
from *any* brokered IdP the realm ever configures, not just `atlas-oidc`.

#### `mcp-gateway`/`mcp-gateway-b`: audience is population, not permission

Earlier revisions of this setup also listed `read-token` on `mcp-gateway`'s
(and `mcp-gateway-b`'s) own Scope tab, so the audience only minted for
members of the same `mcp-users` group `read-token` came from. That
coupling is now removed (issue tracked alongside the ops-platform usability
pass): **`mcp-gateway` and `mcp-gateway-b` are Optional client scopes with
an empty Scope tab**, explicitly requested by their portal client
(`portal.oidc.scope` in the Helm values already includes it) — the audience
mints unconditionally for any `example`-realm user who authenticates
through that client, full stop.

**Why the coupling existed, and why it was the wrong lever:** `read-token`
had to stay group-scoped for the retrieval-blast-radius reason above,
regardless of anything to do with the gateway audience. Riding
`mcp-gateway`'s own population on that same role meant "who can reach the
broker's API at all" was accidentally decided by a permission that exists
purely to gate ATLAS-IAM/Rucio stored-token retrieval — unrelated
subsystems sharing a control neither actually wanted shared. Two concrete
symptoms this produced: a user could complete the ATLAS-IAM linking flow
and still never see `mcp-gateway` in their token if they weren't also in
`mcp-users` (fixed independently — see "Distinguishing 'missing the
role' from 'never linked'" above); and `entitlements.group_permissions`'
`__authenticated__` tier (meant to give every signed-in user some baseline
permission, e.g. `read_monitoring`) was unreachable in practice for anyone
outside `mcp-users`, since they had no audience to reach the broker with
at all.

**What decides access now:** `entitlements.group_permissions` alone — the
audience gate answers "is this a token for the MCP gateway", and the
group-permissions map answers "what can this principal do", and only the
second question is actually about authorization. This also makes standing
up a new facility simpler: `mcp-gateway`'s Keycloak config (client scope +
Audience mapper, Optional, empty Scope tab) is stock, generic, and requires
no group to pre-provision; only `read-token`/ATLAS-IAM linking (if a
deployment even has that integration — a condor-only deployment does not)
needs its own group.

**Consequence for `resource_access.broker`:** Keycloak's built-in `roles`
client scope ships an **Audience Resolve** mapper that unconditionally adds
`broker` to `aud` for any token whose holder has a `resource_access.broker`
entry — which `read-token`-holders always do, independent of
`mcp-gateway`. A user's token can therefore still show `aud` containing
both `mcp-gateway` and `broker` (the latter purely from holding
`read-token` for IAM purposes) — `api/auth.py`'s `keycloak_dependency` only
ever checks that `aud` *contains* `mcp-gateway`, so the extra `broker`
entry is inert to the broker and safe to ignore.

#### Configurable POSIX attribute names and group-path matching (issue #148)

`principal_directory.py`'s `KeycloakPrincipalDirectory` reads a principal's
POSIX identity directly from Keycloak's Admin REST API, bypassing the JWT
mapper layer entirely — so, as of issue maniaclab/af-mcp-platform#144 step 3b, this is the *only*
path (JWT and PAT alike; see above), and it needs to know the *real* profile
attribute key, not whatever a mapper used to normalize it to. Three
settings, all defaulting to AF's own convention:

| Setting | Env var | Default |
|---|---|---|
| `posix_uid_attribute` | `POSIX_UID_ATTRIBUTE` | `uid` |
| `posix_gid_attribute` | `POSIX_GID_ATTRIBUTE` | `gid` |
| `posix_unixname_attribute` | `POSIX_UNIXNAME_ATTRIBUTE` | `unixname` |

A facility whose POSIX identity is LDAP-federated under different names —
the common spelling is `uidNumber`/`gidNumber` — overrides these
(`broker.posixAttributes.*` in the chart) rather than the broker hardcoding
AF's own convention, the same reasoning as `entitlements.group_permissions`
(see "Group-to-Permission Mapping Example" below). When none of the
configured keys are present for a given user, the corresponding
`PrincipalAttributes` field is simply left `None` — not an error — and the
actionable error an x509-backed target eventually raises for that principal
names exactly which keys it looked for, so the operator's first diagnostic
step is checking those keys against the real attribute names above, not
guessing.

A related, separate setting: `principal_directory_group_full_path`
(`PRINCIPAL_DIRECTORY_GROUP_FULL_PATH`, default `false`) controls whether
the directory matches a Keycloak group by its bare `name` (e.g. `atlas`) or
its full `path` (e.g. `/atlas/users`). As of issue maniaclab/af-mcp-platform#144 step 3 this governs
group matching for **every** authenticated request, JWT and PAT alike —
groups resolution is fully unified through the directory, so there is no
separate "JWT path" convention left to keep in sync with it. Set this
`true` if your realm's group names, as the Admin REST API returns them,
need the full path to be unambiguous; the default (`false`, bare name)
matches `policy.yaml`'s `group_permissions` keys directly, and is what the
now-removable Group Membership mapper described below used to produce for
JWTs when "Full group path" was left OFF.

#### Group-to-Permission Mapping Example

The chart has no default `group_permissions` mapping: `values.schema.json`
rejects an empty `entitlements.group_permissions`. Group names come from
the deployer's own Keycloak realm, so a same-named group in a different
realm could mean something else entirely: every deployment **must** set
`entitlements.group_permissions` in its `HelmRelease` overlay with its own
group names (see the worked examples below), or every backend whose `required_permission` isn't
`__none__` becomes unreachable by everyone. The broker's startup check (see
`app.py`'s lifespan) walks every backend's `required_permission` and
**refuses to start** if no group grants it, naming both the backend and the
permission — a Kubernetes rollout failure with zero outage (the previous
ReplicaSet keeps serving) is far more visible than a config that silently
deploys broken.

This is the mapping in
`charts/af-mcp-platform/examples/example-values.yaml`, copyable as a
starting point for a similar shape:

```yaml
group_permissions:
  # Analysis + compute access.
  users: [read_data, read_metadata, read_monitoring, submit_jobs, manage_jobs, launch_compute, read_files]
  # Full access plus data management and platform administration.
  admins: [read_data, read_metadata, read_monitoring, submit_jobs, manage_jobs, launch_compute, manage_jupyter, manage_data, admin, read_files]
  # Any authenticated user (no group membership required)
  __authenticated__: [read_metadata, read_monitoring]
```

##### Worked example: a realm with its own group names

Override `entitlements.group_permissions` entirely — the group names
on the left must match Keycloak group names in *your* realm exactly (see
"Create the groups you reference in `group_permissions`" above); reusing
the `users`/`admins` names above only makes sense if your realm happens to
define groups with those same names. For example, a facility
whose Keycloak realm defines `myexperiment-users` and
`myexperiment-admins` groups instead might set:

```yaml
group_permissions:
  # Ordinary analysts: read data/metadata, submit jobs.
  myexperiment-users: [read_data, read_metadata, submit_jobs]
  # Full access plus data management and platform administration.
  myexperiment-admins: [read_data, read_metadata, read_monitoring, submit_jobs, manage_jobs, manage_data, admin]
  # Any authenticated user (no group membership required)
  __authenticated__: [read_metadata]
```

The permission names on the right (`read_data`, `submit_jobs`, ...) are not
site-specific — they're the fixed vocabulary this policy engine understands
(see `PERMISSIONS` in `broker/src/af_mcp_broker/authorization/base.py`),
matched against whatever `required_permission` values your `services.yaml`
declares.

Which permission a backend target requires is declared alongside the
service itself, in `services.yaml`'s `required_permission` field, not in
`policy.yaml` (see `docs/adding-a-service.md`):

```yaml
backends:
  - name: rucio
    required_permission: read_data
  - name: ami
    required_permission: read_metadata
  - name: condor-mcp
    required_permission: submit_jobs
  - name: docs
    required_permission: __none__     # open to any authenticated user
```

Keycloak group membership is resolved from `PrincipalDirectory` via the
principal cache (issue maniaclab/af-mcp-platform#144 step 3) -- not from a token claim, for either
credential type. Keycloak remains the authoritative source; the cache is a
stale-while-revalidate layer in front of it (see "Authorization is an
attribute of the principal, not the token" above), refreshed roughly every
`principal_cache_refresh_seconds` (default ~45s) rather than on every single
request.

#### Keycloak: POSIX User Attribute mappers

**As of issue maniaclab/af-mcp-platform#144 step 3b, the broker never reads a `posix` claim from any
token.** Every credential type -- JWT and identity PAT alike -- resolves a
principal's current POSIX identity (`uid`/`gid`/`unixname`) the same way:
from `PrincipalDirectory` (the Keycloak Admin REST API lookup above), via
the principal cache -- completing what step 3 did for groups. If your
realm's four POSIX User Attribute mappers on the `posix` client scope exist
only to satisfy this broker, **you may remove them (and the scope itself).**

**Check first whether anything else in your realm reads the `posix` claim.**
A Keycloak realm often serves more applications than this broker, and the
`posix` scope in particular tends to predate it -- a realm may
keep these mappers precisely because other applications consume
the claim. Removing them is safe *for the broker* and says nothing about
your other consumers. Leaving them costs nothing here: the broker simply
never looks at the claim.
The settings that control which Keycloak profile attributes the directory
reads are `posix_uid_attribute`/`posix_gid_attribute`/
`posix_unixname_attribute` (see "Configurable POSIX attribute names and
group-path matching" above) -- there is no longer a separate JWT-side mapper
convention they need to stay consistent with, because there is no longer a
JWT-side source of POSIX identity at all.

**POSIX identity remains optional (issue maniaclab/af-mcp-platform#148).** The broker still requires
no POSIX attributes to authenticate a request: a principal the directory has
no `uid`/`gid`/`unixname` for still authenticates successfully, with those
fields simply left `None` on the resulting `Principal`. Only x509/VOMS proxy
minting (`credentials/x509.py`) genuinely needs a POSIX identity — the broker
asserts uid/gid/unixname to voms-token-service, which mints as that user
against their home directory — and that requirement is enforced at that one point
of use: a principal with no POSIX identity who reaches an x509-backed target
gets a clear, actionable error naming the backend ("this backend needs a
grid identity your account doesn't have") rather than being refused at the
door for an unrelated backend. Everything else that used to read
`principal.uid` (cache keys, audit fields, log context) uses
`principal.subject` instead, which every principal has.

If your realm still has the four legacy POSIX User Attribute mappers on a
`posix` client scope, they're inert now — the broker never reads the
`posix` claim they used to produce — safe to leave in place or remove
independently of the steps above.

##### Verify (current)

POSIX identity now takes effect through Keycloak profile-attribute
assignment alone -- there is no token claim to inspect (any lingering
`posix` claim in a token is ignored). Set (or change) a user's
`posix_uid_attribute`/`posix_gid_attribute`/`posix_unixname_attribute`
profile attributes in Keycloak and confirm the broker-resolved
uid/gid/unixname changes within `principal_cache_refresh_seconds` (default
~45s; see "Authorization is an attribute of the principal, not the token"
above) on their next request, regardless of which credential type they
present.

**Finding your real Keycloak attribute keys (issue maniaclab/af-mcp-platform#148).** The directory's
configurable attribute names (`Settings.posix_uid_attribute`/
`posix_gid_attribute`/`posix_unixname_attribute`, below) refer to a
Keycloak profile attribute — an operator needs the real key, not the
display label the admin console shows by default:

- **Realm settings → User profile → Attributes** lists every profile
  attribute with its key shown alongside its display label — the trap is
  that the *label* (e.g. "Unix UID") is what's visually prominent, while the
  *key* (e.g. `uidNumber`) is what the settings below actually need.
- **Client Scopes → `posix` → Mappers** (if the mappers haven't been removed
  yet), for each of the four mappers, shows its source **User Attribute** —
  a convenient cross-check, since it names the same profile attribute the
  directory itself reads.

#### Keycloak: Group Membership mapper

**As of issue maniaclab/af-mcp-platform#144 step 3, the broker never reads a `groups` claim from any
token.** Every credential type -- JWT and identity PAT alike -- resolves a
principal's current groups the same way: from `PrincipalDirectory` (the
Keycloak Admin REST API lookup above), via the principal cache. If your
realm has a Group Membership mapper on the `mcp-gateway` client scope purely
to satisfy this broker, **you may remove it** -- but as with the POSIX
mappers above, check first that nothing else in your realm reads the
`groups` claim.

**Remove only the mapper, never the scope.** The `mcp-gateway` client scope
also carries the **Audience mapper** that puts `mcp-gateway` into a token's
`aud` claim, which the broker validates on every single request. Deleting
the scope, or excluding users from it, breaks authentication entirely and in
a way that is hard to trace -- see "The cascading failure" above.

The setting that controls how
the directory matches group names is `principal_directory_group_full_path`
(see "Configurable POSIX attribute names and group-path matching" above) --
there is no longer a separate JWT-side mapper convention it needs to stay
consistent with, because there is no longer a JWT-side source of groups at
all.

**Create the groups you reference in `group_permissions`** and assign
users to them. Group names are entirely up to you — the chart ships no
site-specific default, so pick names that match your own Keycloak realm
(see the worked example below). The broker's own dev-only fallback policy
(`broker/src/af_mcp_broker/authorization/policy.yaml`, which the pixi
`broker` environment points `POLICY_FILE` at) mirrors the ATLAS AF's own group names:
`atlas`, `cms`, `dune`, `escape`, `af-admins`. The broker refuses to boot
when `POLICY_FILE` is missing, unreadable, or no group grants any
permission.

If your realm still has a legacy Group Membership mapper on the
`mcp-gateway` client scope, it's inert now — the broker never reads the
`groups` claim it used to produce — safe to leave in place or remove
independently of the steps above.

##### Verify (current)

Group membership now takes effect through Keycloak group assignment alone
-- there is no token claim to inspect. Assign (or remove) a user from a
Keycloak group referenced in `group_permissions` and confirm their
permissions change within `principal_cache_refresh_seconds` (default
~45s; see "Authorization is an attribute of the principal, not the token"
above) on their next request, regardless of which credential type they
present.

---

## 3. Vault or OpenBao (optional)

Skip this step if every store can stay in memory: single replica, no x509/krb5/servicex identity provider, no OAuth 2.1 linking that must survive a restart. Otherwise a Vault-compatible server with a KV v2 engine and the Kubernetes auth method is required. The chart does not deploy one.

The Vault-backed stores each live under one prefix, `<kvRoot>/<name>`, on the KV mount named by `broker.oauth21.tokenStore.vault.kvMount` (default `secret`):

`tokens`, `token-registry`, `principal-cache`, `maintenance-mode`, `x509`, `krb5`, `servicex`, `credmon`.

1. Enable KV v2 at the mount, if it is not already (`vault secrets enable -path=secret kv-v2`).
2. Enable the Kubernetes auth method (default mount `kubernetes`, value `broker.oauth21.tokenStore.vault.authMount`) and configure it for your cluster.
3. Write a policy granting the release its own subtree. Two releases sharing a KV mount must use different `kvRoot` values and different policies.

   ```hcl
   path "secret/data/af-mcp/*" {
     capabilities = ["create", "read", "update", "delete"]
   }
   path "secret/metadata/af-mcp/*" {
     capabilities = ["read", "list", "delete"]
   }
   ```

   Replace `secret` with your KV mount and `af-mcp` with your `kvRoot`. With HTCondor credmon enabled, [HTCondor Credmon](credmon.md) lists the extra grants.
4. Create a Kubernetes auth role bound to the broker's ServiceAccount (`<release>-af-mcp-platform` unless you set `serviceAccount.name`) in the release namespace, with that policy. Its name becomes `broker.oauth21.tokenStore.vault.authRole`.

Then, in values, select the stores that should be durable. Each is chosen separately; `kvRoot` is required as soon as any of them, or an x509, krb5-token or servicex-token identity provider, needs Vault:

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

Changing `kvRoot` on a running release orphans the records stored under the old root.

### x509 paths + policy

One KV-v2 record per subject at
`{VAULT_KV_MOUNT}/data/{VAULT_KV_ROOT}/x509/{subject}/x509` holding the
Globus passphrase, the POSIX identity captured at link time, and the current
proxy PEM with its expiry. The broker's Vault policy needs, on
`{VAULT_KV_ROOT}/x509/*`: `create`+`update` on `data/` (CAS writes),
`read` on `data/`, and `delete` on `metadata/` (unlink destroys all
versions). The `x509` suffix is distinct from the other stores' suffixes
(`tokens`, `token-registry`, `principal-cache`, `maintenance-mode`, `krb5`,
`servicex`, `credmon`), all derived from the one root, so the stores never
collide. It holds the platform's most sensitive material — scope the policy
to exactly this prefix, nothing broader. The chart renders the root from
`broker.vault.kvRoot`. Two releases sharing one KV mount must set distinct
roots.

### Credmon paths + policy

The sync loop keeps its cross-replica lease and last-run status at
`{VAULT_KV_MOUNT}/data/{VAULT_KV_ROOT}/credmon/{lease,status}`, written
check-and-set. Users are enumerated
by a KV LIST of each identity store's prefix as a *bare* path. On top of the
stores' own grants, the broker's Vault policy needs:

```hcl
path "secret/data/mcp/credmon/*" {
  capabilities = ["create", "read", "update"]
}
# one per enumerated store prefix (x509, krb5, servicex)
path "secret/metadata/mcp/krb5" {
  capabilities = ["list"]
}
```

Missing either shows up as `VaultError ... status=403 ... permission denied`
in `credmon_sync.tick_failed` (lease/status) or in a failed cycle's error
(enumeration), and `GET /v1/admin/credmon` cannot read the status record.

## 4. Postgres (optional)

Needed for a durable usage store (`broker.usage.backend: postgres`) and, optionally, maintenance mode. With `in-memory` usage data is lost on restart and not shared between replicas.

1. Provide a database and a user that can create tables in its schema. With Crunchy PGO, the operator generates a `<cluster>-pguser-<user>` Secret whose `uri` key is exactly the DSN; see "Postgres via Crunchy PGO" in [Observability](observability.md).
2. Point `broker.usage.postgres.existingSecret.name` at that Secret (key `uri` by default).
3. Tell the NetworkPolicy generator which pods to allow: `broker.usage.postgres.networkPolicy.podSelector` (the labels of the Postgres pods; required), plus `namespace` (empty means the release namespace) and `port` (default 5432).

Maintenance mode on `postgres` reuses the usage DSN unless `broker.maintenanceMode.postgres.existingSecret` names another one. A separate database is unreachable while `networkPolicy.enabled` is true, because the egress rule is generated from the usage settings only.

### Postgres via Crunchy PGO

The reference deployment uses [Crunchy PGO](https://access.crunchydata.com/documentation/postgres-operator/latest).
The recipe:

1. Create a `PostgresCluster` CR with a user and a database for the
   broker, e.g.:

    ```yaml
    apiVersion: postgres-operator.crunchydata.com/v1beta1
    kind: PostgresCluster
    metadata:
      name: af-mcp-usage
    spec:
      users:
        - name: broker
          databases: ["usage"]
      # instances, storage, postgresVersion, … per your facility's PGO defaults
    ```

    **Give the user a writable schema** (learned in production): PGO can
    create a schema owned by the user automatically via the
    `postgres-operator.crunchydata.com/autoCreateUserSchema: "true"`
    annotation on the `PostgresCluster`, but that annotation requires
    **PGO ≥ 5.6**. On older operators (this facility runs 5.5.0) with
    Postgres ≥ 15 — where `public` is no longer world-writable — the user
    ends up with no writable schema at all, and the broker's startup DDL
    fails with `permission denied for schema public`. The fix is to create
    the user-owned schema yourself, in the user's database:

    ```sql
    CREATE SCHEMA IF NOT EXISTS broker AUTHORIZATION broker;
    ```

    ideally declaratively at cluster bootstrap via `spec.databaseInitSQL`
    (a ConfigMap of SQL PGO runs once at cluster creation), or as a single
    manual `psql` against an already-running cluster.

2. PGO generates a secret named `<cluster>-pguser-<user>`
   (here `af-mcp-usage-pguser-broker`) whose `uri` key is exactly the
   asyncpg-compatible DSN the broker needs. Point the chart at it:

    ```yaml
    broker:
      usage:
        backend: "postgres"
        postgres:
          existingSecret:
            name: "af-mcp-usage-pguser-broker"
            key: "uri"          # the default
          networkPolicy:
            namespace: ""       # empty = the release namespace
            podSelector:        # the postgres pods (Crunchy PGO labels)
              postgres-operator.crunchydata.com/cluster: "af-mcp-usage"
              postgres-operator.crunchydata.com/data: postgres
    ```

    The `existingSecret` is rendered as `USAGE_POSTGRES_DSN` via
    `secretKeyRef`; the broker fails closed at startup if the backend is
    `postgres` but the DSN is empty.

3. `broker.usage.postgres.networkPolicy` renders an egress rule (only
   when `backend: postgres` and the chart's NetworkPolicy is enabled)
   allowing the broker to reach the pods matching `podSelector` in
   `namespace` on `port` (5432 by default). `podSelector` is required; the
   labels above are the ones PGO puts on the cluster's postgres pods.

## 5. Redis (needed for more than one replica)

The chart renders `replicaCount: 2` by default and refuses to render with more than one replica unless there is a shared store or you opt out with `broker.sharedState.allowPerReplicaState: true`. The unlock brute-force limiter, rate limits and the cache invalidation between replicas live on the store. Redis, Valkey, Dragonfly and KeyDB all work.

1. Provide the store. Put its URL (`redis://` or `rediss://`, with any password) in a Secret with key `url` and name it in `broker.sharedState.existingSecret.name`.
2. Declare its pods for the NetworkPolicy: `broker.sharedState.networkPolicy.podSelector` (required), `namespace`, `port`; or `cidr` for a managed instance outside the cluster.
3. If two releases share one store, give each its own `broker.sharedState.keyPrefix`. The default is `<release name>:`. A redis database number does not isolate releases from each other, because pub/sub ignores it.

## 6. Kubernetes Secrets

Create each Secret in the release namespace before installing. The names are yours; the **key** inside each is fixed by the chart.

| Values key naming the Secret | Required key in the Secret | Needed when |
| --- | --- | --- |
| `broker.keycloakAdmin.existingClientSecretSecret` | `keycloak-admin-client-secret` | always (the broker will not start without it; the chart schema requires the value) |
| `broker.tokenMint.existingClientSecretSecret` | `token-mint-client-secret` | the MCP OAuth bootstrap client is configured |
| `broker.oauth21.existingStateKeySecret` | `broker-state-key` | an `oauth21-direct` identity provider or the bootstrap client |
| `broker.identityToken.existingSigningKeySecret` | `signing-key.pem` | any `broker-issued`, `condor-token`, `krb5-token`, `servicex-token` or `x509` provider |
| `broker.identityToken.existingAdditionalPublicKeysSecret` | any `*.pem` | key rotation overlap |
| `broker.existingServiceTokenSecret` | `af-service-token` | a service uses the shared service token |
| `broker.usage.postgres.existingSecret.name` | `uri` (configurable) | Postgres usage store |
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

Create the Secrets however the cluster manages secrets (SealedSecrets, External Secrets, `kubectl create secret generic`). Do not commit plaintext.

### Key rotation

Rotation is publish-before-use with an overlap window, entirely through the
JWKS — consumers never hardcode a key:

1. **Publish the successor.** Generate the new keypair; add its *public*
   PEM (a `*.pem` key in the Secret named by
   `broker.identityToken.existingAdditionalPublicKeysSecret`, mounted at
   `BROKER_ADDITIONAL_PUBLIC_KEYS_DIR`). The JWKS now serves both keys;
   nothing signs with the new one yet.
2. **Switch signing.** Replace the signing-key Secret's `signing-key.pem`
   with the new private key, and move the *old* key's public PEM into the
   additional-public-keys Secret. Roll the Deployment. New tokens carry the
   new `kid`; tokens signed by the old key keep verifying because its
   public half is still published.
3. **Retire the old key.** After at least one full token TTL (default
   600 s — in practice wait longer, e.g. a day, to absorb clock skew and
   consumer JWKS caches), remove the old public PEM from the
   additional-public-keys Secret and roll again.

The overlap property (a token signed by the retiring key verifies against
a JWKS whose active key is the successor) is regression-tested in
`broker/tests/unit/test_broker_issued.py`.

## 7. The values file

Start from [`examples/example-values.yaml`](https://github.com/maniaclab/af-mcp-platform/blob/main/charts/af-mcp-platform/examples/example-values.yaml) and the [Chart Values Reference](values-reference.md).

### Values the schema requires

`values.schema.json` rejects a values file without these, at `helm lint`, `helm template` and `helm install`:

| Key | Notes |
| --- | --- |
| `oidc.issuer` | The realm URL, shared by the broker and the portal. |
| `portal.oidc.clientId` | The portal's public client. |
| `portal.brokerOrigin` | Usually `https://<mcpHost>`; also the portal's CSP `connect-src`. |
| `broker.keycloakAdmin.clientId`, `broker.keycloakAdmin.existingClientSecretSecret` | The admin service account from step 3 of the Keycloak setup; the broker refuses to start without it. |
| `aggregator.services` | At least one service entry. |
| `entitlements.group_permissions` | At least one group. |
| `ingress.mcpHost`, `ingress.portalHost` | While `ingress.enabled` is true. |

### Values the chart or broker requires in combination

The "Caught by" column says where each combination is refused. A render failure names every missing key in one `helm` error (`values.schema.json`, plus a template check where a condition spans two selectors). The broker validates the same combinations at start as a backstop, and a pod that fails there goes into `CrashLoopBackOff` (the previous ReplicaSet keeps serving during a rollout).

| Condition | Required | Caught by |
| --- | --- | --- |
| `broker.replicaCount` above 1 | `broker.sharedState.url` or `existingSecret.name`, or `allowPerReplicaState: true` | chart render (`values.schema.json`, with a template check as backstop) and broker start |
| any Vault-backed store, or an x509, krb5-token or servicex-token provider | `broker.vault.kvRoot`, `broker.oauth21.tokenStore.vault.addr` and `authRole` | chart render |
| `broker.usage.backend: postgres` | `broker.usage.postgres.existingSecret.name` and `networkPolicy.podSelector` | chart render |
| `broker.maintenanceMode.backend: postgres` | `broker.maintenanceMode.postgres.existingSecret.name`, or `broker.usage.backend: postgres` with its secret (the DSN is reused) | chart render (template, since it spans two selectors) |
| an `oauth21-direct` provider | `broker.publicOrigin` (no trailing slash) and `broker.oauth21.existingStateKeySecret` | chart render; the trailing slash at broker start |
| `broker.tokenMint.clientId` | `broker.tokenMint.existingClientSecretSecret`, `broker.publicOrigin` and `broker.oauth21.existingStateKeySecret` | chart render |
| an x509 provider | `serviceUrl`, `voms`, the signing key, the Vault settings | chart render |
| a `broker-issued`, `condor-token`, `krb5-token`, `servicex-token` or x509 provider | `broker.identityToken.existingSigningKeySecret` | chart render |
| `broker.credmon.enabled` | `htcondorApiUrl`, `userDomain`, the token Secret | chart render |
| `broker.credmon.enabled` | a Vault-backed identity store | broker start |
| any OTLP signal enabled | `broker.otlp.endpoint` | chart render |
| a signing key and `ingress.enabled: false` | `broker.identityToken.issuer` | chart render |
| a service with a `required_permission` | some group in `entitlements.group_permissions` grants it | broker start |

Two values deserve a decision, not a copy:

- **`broker.identityToken.issuer`.** Backends verify the `iss` against the origin that serves the JWKS, which is the `mcpHost` origin. When empty, the chart sets the issuer to `https://<ingress.mcpHost>` if the ingress is enabled, and never falls back to `broker.publicOrigin` (it can be the portal origin). With the ingress disabled and a signing key set the value is required. Set it explicitly when the JWKS is served from another origin.
- **`broker.accessGroups`.** Empty admits every authenticated Keycloak user, including a first-time social login with no groups, to the gateway's own tools and PAT minting. List the groups that make someone a member of the platform; a user holding any of them (exact match, case-insensitive, direct memberships only, so list subgroups too) is admitted and everyone else gets a 403 naming them. See [Platform membership](auth.md#platform-membership-access_groups).
- **`broker.adminGroup`.** Empty means nobody is an admin. Set it before relying on maintenance mode, which an admin-less broker cannot turn off through the API.

### Network policy values

`networkPolicy.enabled` is true by default. The chart generates the broker's egress rules from the URLs it connects to, so the work is telling it what a URL cannot say:

- **Every in-cluster URL** needs an entry under `networkPolicy.egress.endpoints`, keyed by the host part of the URL (no scheme, no port), with a `podSelector` of the labels of the pods behind the Service. The render fails naming the host otherwise, so a rule never opens a whole namespace by accident. A single-label host (`http://svc:8080`) is a Service in the release namespace; `<service>.<namespace>.svc[.cluster.local]` names its namespace.
- **The pod port, not the Service port.** A NetworkPolicy matches the port the pod listens on, after the Service has translated it. When a URL carries the Service port and the pod port differs, set `targetPort` on the endpoint entry.
- **External hosts** share one rule to public addresses, on port 443 and the port of each external URL. Put your own node ranges in `networkPolicy.egress.external.exceptCidrs` (IPv4 and IPv6 together) so that rule cannot reach host-network services such as the kubelet or sshd.
- **Address families.** `networkPolicy.ipFamilies` defaults to `[IPv4, IPv6]`; a single-stack cluster lists one.
- **Who may reach the broker.** `networkPolicy.ingress.broker.sources` replaces its default list (the stock `ingress-nginx` namespace on 8080, a `monitoring` namespace on 9090); set it to your ingress controller's namespace and labels and your Prometheus namespace. `networkPolicy.ingress.portal.sources` does the same for the portal.
- **JWKS clients.** In-cluster services that fetch `/.well-known/jwks.json` (token services and backends that verify broker-signed tokens) are allowed in automatically, derived from the same URLs. `networkPolicy.ingress.broker.jwks.generate: false` turns that off.
- **Anything else** goes in `networkPolicy.egress.extraEgress` or `networkPolicy.ingress.broker.extraIngress`, written as plain NetworkPolicy rules; an `ipBlock` covers one address family, so add an IPv6 twin next to each IPv4 block.
- **The CNI must enforce NetworkPolicy.** If it does not, or you manage policies yourself, set `networkPolicy.enabled: false`.

#### A public hostname that is served in the same cluster

A public hostname resolves to a load balancer IP, which kube-proxy rewrites to
the ingress controller's (or Gateway's) private pod IPs *before* NetworkPolicy
is evaluated. The destination is then a private pod IP, so the public rule
never matches it, and the broker hangs on a URL that works from a laptop.
Either point the URL at the in-cluster Service (the usual fix, e.g.
`broker.oidc.internalUrl`, while `oidc.issuer` stays the public name that
appears in tokens), or declare the host as served by those pods:

```yaml
values:
  networkPolicy:
    egress:
      endpoints:
        hub.example.org:
          namespace: envoy-gateway-system
          targetPort: 10443        # the Gateway pods' port, not the Service's 443
          podSelector:
            gateway.envoyproxy.io/owning-gateway-name: public
```

Destinations no URL names (a public hostname whose URL is not in the values,
such as client metadata documents fetched from user hostnames; a node
service such as an S3 NodePort or XCache) go in `networkPolicy.egress.extraEgress`,
a list of NetworkPolicy egress rules appended verbatim. An `ipBlock` there
covers one address family: add an IPv6 twin next to each IPv4 block.

#### Switches, ingress, and extending the policies

- `networkPolicy.enabled: false` renders no NetworkPolicy objects at all; it
  is the full opt-out.
- `networkPolicy.egress.generate: false` keeps the broker's ingress rules
  and drops every URL-derived egress rule (the public-internet rule, the
  in-cluster rules, and the Postgres and shared-state store rules). The
  broker policy then allows DNS and `networkPolicy.egress.extraEgress` only,
  so something must allow the rest: your own NetworkPolicies, or
  `extraEgress`.
- Ingress sources are `networkPolicy.ingress.broker.sources` (API and MCP on
  8080, metrics on 9090; the in-cluster JWKS clients are generated, see below) and `networkPolicy.ingress.portal.sources` (8081):
  lists of `{namespaceSelector, podSelector, ports}`, with at least one
  selector. The defaults are the stock `ingress-nginx` and a `monitoring`
  namespace; a list you set replaces the default. `extraIngress` appends raw
  rules. The chart's own helm-test pod is always allowed on 8080.
- The chart renders no CNI-specific objects. NetworkPolicies are additive,
  so a site that needs more adds NetworkPolicies of its own next to the
  chart's, selecting the broker pods by their labels, as a facility's
  supplemental policies do. Another set of rules is never a patch to these.

#### The backends' way back: the JWKS ingress rule

A client that verifies a broker-signed token fetches the broker's
`/.well-known/jwks.json`, so it must reach the broker's API port (8080). Those
clients are the token services (the `serviceUrl` of a `condor-token`,
`krb5-token`, `servicex-token` or `x509` identity provider) and the backends
that authenticate with an AF Broker Identity Token: a service with `auth_type`
`x509`, `krb5` or `servicex`, or one that a `broker-issued` entry targets. A
backend that holds only an upstream token (an `oauth21-direct` or
`keycloak-brokered` target, a `condor-token` target, `auth_type` `bearer` or
`none`) never reads the JWKS and is not a source, because the rule opens the
whole API port. The chart generates the rule from the same URLs and the same
`networkPolicy.egress.endpoints` entries as the egress rules: each client that
names an in-cluster host becomes a peer selecting the pods behind it (their
namespace and `podSelector`; `targetPort` does not apply, since the client
connects to the broker's port, not its own). So [Step 4](adding-a-service.md#step-4-declare-the-pods-behind-the-service-for-the-networkpolicy)'s `endpoints` entry for a
new backend covers both directions.

- External hosts are skipped: a NetworkPolicy cannot select a DNS name, so
  their access comes through `networkPolicy.ingress.broker.sources` (the
  ingress controller) or `extraIngress`. A host declared through
  `endpoints.<host>.namespace` as served by an ingress controller or Gateway
  selects that controller's pods, not the backend's; the backend's own pods
  need an `extraIngress` rule in that case.
- With no in-cluster client the rule is omitted: an empty `from` would
  allow every source.
- The peers are selectors, so `networkPolicy.ipFamilies` does not change the
  rule.
- `networkPolicy.ingress.broker.jwks.generate: false` drops the rule, for a
  site that manages the clients' access itself. The rule does not depend on
  `networkPolicy.egress.generate`: with it on, every in-cluster client URL
  needs its `endpoints` entry even while `egress.generate` is false.
  `extraIngress` still appends raw rules.

#### Stores whose URL lives in a Secret

The Postgres usage store and the shared state store (Redis or a compatible
server) are reached through URLs held in Secrets, so no URL names their pods.
Each declares its peer in the shape of an `endpoints` entry, minus the host:

```yaml
values:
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
        # cidr: 203.0.113.0/24        # a managed instance outside the cluster
        #                             # replaces namespace and podSelector
```

Like an `endpoints` entry, `podSelector` is required (the render fails naming
the key), so a rule never opens a whole namespace by accident. The rules are
rendered only while the store is configured and, like every egress rule,
dropped by `networkPolicy.egress.generate: false`.

## 8. Render and lint before installing

The cheapest way to find a missing value is to render the chart. Nothing here touches the cluster.

```bash
helm lint charts/af-mcp-platform -f my-values.yaml
helm template af-mcp charts/af-mcp-platform -f my-values.yaml > rendered.yaml
```

The commands use the chart directory of a checkout of this repository; use whatever chart source your deployment pulls from in its place. Every failure is a message that names the key (see [Failure modes](#failure-modes)). Read the rendered `NetworkPolicy` objects, the `ConfigMap`s for `policy.yaml` and `services.yaml`, and the Ingress hosts once before the first install.

## 9. Install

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

## 10. Verify

### Health

The broker serves `/v1/healthz` (liveness) and `/v1/readyz`, which is ready only when the Keycloak JWKS is reachable. Both are routed through the ingress and need no credential.

```bash
curl -fsS https://mcp.af.example.org/v1/healthz
curl -fsS https://mcp.af.example.org/v1/readyz
curl -fsS https://mcp.af.example.org/.well-known/jwks.json   # 503 unless a signing key is configured
```

A `503 not_ready` from `readyz` with `jwks_reachable: false` means the broker cannot reach Keycloak: usually a NetworkPolicy or the hairpin case below.

### The API surface

`/openapi.json` and `/docs` are served by the broker pod and are not routed by the ingress. Reach them through a port-forward:

```bash
kubectl -n af-mcp port-forward svc/af-mcp-af-mcp-platform-broker 8080:8080 &
curl -fsS http://127.0.0.1:8080/openapi.json | head -c 200
```

Stop the port-forward when done.

### A tool call

With a bearer token for any user of the realm (see [Connecting a Client](connecting-a-client.md)), run the e2e tests. They connect to the deployment, list the tools the caller can see, and call the gateway's own `af_whoami` tool, which needs no linked identity and shows your subject, groups and effective permissions:

```bash
read -s -p "Bearer token: " MCP_BEARER_TOKEN
export MCP_BEARER_TOKEN
E2E_BROKER_URL=https://mcp.af.example.org pixi run test-e2e
```

A tools/list without `af_whoami` for a user who should have access means the broker rejected or mis-resolved the principal; an otherwise short list means no group grants a permission the missing services require. Then prove the broker reaches a real backend by naming one of its read-only, argument-free tools: `E2E_TOOL=rucio_whoami E2E_BROKER_URL=... pixi run test-e2e`. See [Testing](testing.md#the-e2e-tier).

### NetworkPolicy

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

### First user

A user opens `https://portal.af.example.org`, signs in, and links any identities their services need from the Identities page. Until a user links an identity a service requires, its tools are visible but fail with a "not linked" error; that is a policy outcome, not an outage.

## Upgrades

1. Read the release notes for breaking values changes. Chart breaking changes are marked `!` in the commit title.
2. Render the new chart against your existing values file before touching the cluster: `helm template ... -f my-values.yaml`. This is the migration check, and it needs no cluster.
3. Fix what it reports, then `helm upgrade`.

**How the schema catches stale keys.** `values.schema.json` sets `additionalProperties: false` on every block of values, so a key the chart no longer reads, or that you misspelled, fails the render instead of being silently ignored:

```text
Error: values don't meet the specifications of the schema(s) in the following chart(s):
af-mcp-platform:
- at '/broker': additional properties 'keycloakAdmn' not allowed
```

Several errors are reported together. Types are checked too (`replicaCount: abc` fails). The schema is part of the chart version you render, so a stale key surfaces on the first render against the new chart.

Removed values that now fail, and what replaced them:

| Removed | Use instead |
| --- | --- |
| every `kvPathPrefix` key (token store, token registry, principal cache, maintenance mode) and `x509KvPathPrefix`, `krb5KvPathPrefix`, `servicexKvPathPrefix`, `credmonKvPathPrefix` | one `broker.vault.kvRoot` (records under the old prefixes are not moved; copy them in Vault if they must survive) |
| `networkPolicy.broker.servicePorts`, and the `clusterName` and `namespaceSelector` keys of the Postgres and shared-state `networkPolicy` blocks | `networkPolicy.egress.endpoints` with `podSelector` and `targetPort`; `broker.usage.postgres.networkPolicy` and `broker.sharedState.networkPolicy` take the same peer shape |
| `broker.tracing.endpoint`, `broker.tracing.networkPolicy` | `broker.otlp.endpoint`, shared by every OTLP signal (the schema rejects these two keys as unknown; the collector egress rule is generated from `broker.otlp.endpoint`, with the collector pods declared under `networkPolicy.egress.endpoints`) |
| built-in facility defaults for hosts, TLS Secret names, cert-manager issuer, home-directory PVC and Grafana namespace | set them in your values (`ingress.*`, `grafanaDashboard.namespace`); TLS Secret names derive from the release when left empty |
| `broker.oidc.idpAlias` | A `keycloak-brokered` entry's `alias` in `broker.identityProviders` |
| `broker.oauth21.providers` | `oauth21-direct` entries in `broker.identityProviders` (same fields, still camelCase) |
| `broker.cimd.idpAliases` | Derived automatically from `oauth21-direct` entries — remove this value entirely |
| `broker.identitiesLinkClientId` | Removed entirely — `keycloak-brokered` entries no longer need it; the portal links them via its own client-side flow regardless |

### Renamed audit fields

`principal_uid` became `uid` and `principal_permission_grant` became `permission_grant` (see [Observability](observability.md#why-subject-and-request_id)). The audit line renames both with no alias, so a query, dashboard or
log-pipeline rule on the old names stops matching:

| Before | Now |
|---|---|
| `principal_uid` | `uid` |
| `principal_permission_grant` | `permission_grant` |

No usage table has a column for either, and the OTel usage events do not
carry them, so there is no database migration. `/v1` response bodies and the
portal never carried the old names.

### Usage store schema

**Upgrading from the `principal_sub` column.** The user column is `subject`
in all three tables that have one (`af_mcp_usage_events`, `af_mcp_usage_daily`,
`af_mcp_usage_daily_content`); a database created earlier has `principal_sub`.
Starting the broker renames the column in each table that still has the old
name, keeping every row, and does nothing once renamed (the primary keys and
indexes follow the column). During a rolling deploy a replica of the previous
release still inserts `principal_sub`; those inserts fail, are logged as
`usage.record_batch_failed` with their `audit_ids`, and the audit log keeps the
records, so the rows can be rebuilt. Queries of your own against these tables
must use `subject`.

**Upgrading from a release without the breakdown.** Starting the broker
creates the two content tables and backfills them once: each existing event
row with `result_bytes > 0` and no child rows gets one `text` child row from
its totals, and each daily row without content rows gets one `text` content
row. Only text was measured before the breakdown, so `text` is what those
totals were; the real block count is unknown, so `blocks` is an approximation
(1 per event row, `calls` per daily row). The backfill uses `NOT EXISTS` and
`ON CONFLICT DO NOTHING`, so it runs once per row no matter how often or from
how many replicas the DDL runs. During a rolling deploy, replicas of the
previous release keep inserting event rows without children; that does not
fail, readers treat such a row as "breakdown unknown", and the next start
adopts them as `text` (which is exactly what that release measured).

### OTLP tracing

**Breaking rename.** `broker.tracing.endpoint` and
`broker.tracing.networkPolicy` no longer exist, with no alias. `broker.otlp.networkPolicy` was removed as well:
the collector rule is generated from `broker.otlp.endpoint`. Tracing with an empty endpoint used to render
silently as "off"; it now fails, because an enabled signal with no
collector is a misconfiguration. **Setting `OTEL_EXPORTER_OTLP_ENDPOINT`
alone no longer turns tracing on:** the broker now needs
`TRACING_ENABLED=true` too (the chart renders both from
`broker.tracing.enabled` and `broker.otlp.endpoint`). A deployment that
set the endpoint by hand to get traces must add `TRACING_ENABLED=true`.

### Migrating existing PATs (capability → permission rename)

PAT records stored before the capability → permission rename keep their
grant under the old `capability_grant` key. The broker's decoder fails
**closed** on such a record: an unmigrated *scoped* PAT is treated as
granting nothing (deny-all, with a `token_registry.unmigrated_grant_denied`
warning naming the `lookup_id`) rather than decoding as unrestricted, and
an unmigrated *unscoped* identity PAT (`capability_grant: null`) keeps
working unchanged. So the safe rollout ordering is **deploy the renamed
broker first, then migrate** — in the window between the two, scoped PATs
are denied, never widened.

Run the one-time migration inside a broker pod (which already carries the
Vault/OpenBao environment). The image deliberately does not ship
`scripts/`, and `kubectl exec` bypasses the entrypoint so `python` is not
on `PATH` — pipe the script from a repo checkout over stdin into the pixi
environment's interpreter (arguments go after python's `-`):

```bash
# Dry run (the default): reports every record it would rewrite, writes nothing.
kubectl exec -i -n mcp deploy/af-mcp-platform-broker -- \
    /app/.pixi/envs/broker/bin/python - < scripts/migrate-pat-capability-grant.py

# Execute. Idempotent: already-migrated records are counted and skipped.
kubectl exec -i -n mcp deploy/af-mcp-platform-broker -- \
    /app/.pixi/envs/broker/bin/python - --apply < scripts/migrate-pat-capability-grant.py
```

The final summary counts migrated / already-migrated / unscoped-null /
skipped-unknown records; a record carrying BOTH keys or an unrecognizable
grant shape is reported and left untouched (nonzero exit) for a human to
inspect.

---

## Failure modes

### Missing required value

`helm template`, `helm lint` and `helm install` all stop with the schema error before rendering anything:

```text
- at '/oidc/issuer': minLength: got 0, want 1
- at '/ingress/mcpHost': minLength: got 0, want 1
- at '/portal/oidc/clientId': minLength: got 0, want 1
- at '/portal/brokerOrigin': minLength: got 0, want 1
- at '/entitlements/group_permissions': minProperties: got 0, want 1
- at '/aggregator/services': minItems: got 0, want 1
```

Template-level guards follow once the schema passes. The message names the key:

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

### A NetworkPolicy blocks something

Symptoms: timeouts (not refusals) from the broker to Keycloak, Vault, a backend or a store; `readyz` returning `not_ready`; a service missing from the catalog.

1. Find the failing destination from the broker log, then run the connectivity check from step 10 against it.
2. Compare it with the rendered rules: `helm template ... | grep -B2 -A30 'kind: NetworkPolicy'`, or `kubectl -n af-mcp get networkpolicy <name> -o yaml`.
3. A timeout to an in-cluster Service usually means a missing or wrong `networkPolicy.egress.endpoints.<host>` entry; a refusal usually means the pod port differs from the Service port (set `targetPort`).
4. To rule the generated policy in or out, set `networkPolicy.egress.generate: false` for one rollout (DNS and `extraEgress` remain). If the failure goes away, the generated rule is the cause. Restore it.
5. Policies are additive. Anything allowed by any policy selecting the pod is allowed, so a stale extra policy can hide a missing rule in the chart's own.

### Pod port versus Service port

A Service maps its port to a pod port; a NetworkPolicy sees only the pod port. The broker Service exposes 8080 and 9090 and the portal Service 8081, and the pods listen on the same numbers. A backend such as `http://rucio-mcp.mcp.svc.cluster.local:80/mcp` whose Service port 80 maps to pod port 9000 needs `targetPort: 9000` on its endpoint entry. The URL keeps the Service port; the policy needs the pod port.

### Public hostnames that resolve into the cluster (hairpin)

A URL naming a public hostname whose load-balancer IP is served by an ingress controller or gateway in the same cluster does not match the generated public-internet rule: kube-proxy rewrites the destination to a pod IP before policy runs, so the packet looks like pod-to-pod traffic. Symptoms are timeouts to that hostname only, from inside the cluster, while it works from outside.

Fix, in order of preference:

- Point the URL at the in-cluster Service instead (`broker.oidc.internalUrl` exists for exactly this, for Keycloak).
- Or declare the host under `networkPolicy.egress.endpoints` with `namespace`, `targetPort` and the `podSelector` of the controller pods, as in the example values.

### Stale policies and `prune: false`

Deleting a NetworkPolicy from the chart's output, or from your own manifests, does not delete the object when the tool applying it does not prune. In a Flux `Kustomization` with `prune: false`, removing a file from the repository leaves the object live and still allowing traffic. Helm itself removes objects a chart stops rendering, but extra policies you keep outside the chart do not get that treatment.

After removing or renaming a policy, list what is live and delete what you no longer declare:

```bash
kubectl -n af-mcp get networkpolicy
kubectl -n af-mcp delete networkpolicy <stale-name>
```

### Login works, every API call returns 401

The token's `aud` or `iss` does not match what the broker validates. Check that the audience scope is attached to the portal client as a default scope, that `portal.oidc.scope` includes it, that `broker.oidc.audience` equals the mapper's audience, and that the portal and broker use the same `oidc.issuer` (they share the one value).

### Admin API 401 after upgrading Keycloak to 26.8.2 or later

Symptoms: right after a Keycloak upgrade to 26.8.2 or later, the broker log shows `principal_cache.refresh_failed_serving_stale` warnings, then `principal_cache.resolve_failed_no_cached_value` or `principal_cache.stale_past_max_serving_failed_closed` errors, whose traceback is a `401 Unauthorized` from `GET /admin/realms/<realm>/users/<id>`. `keycloak_admin.token_refreshed` still succeeds. Users with a cached entry keep working until it is older than `PRINCIPAL_CACHE_MAX_STALENESS_SECONDS` (6 hours by default); everyone else gets a 503 ("authorization directory is temporarily unavailable") when calling with a Keycloak JWT, or a 401 when calling with a PAT.

Keycloak 26.8.2 checks the audience of every Admin REST API token (CVE-2026-19688). The admin service-account client (`broker.keycloakAdmin.clientId`) needs the built-in `kc-admin-api` client scope, which the upgrade creates but attaches only to `admin-cli` and `security-admin-console`. In the realm, open that client, **Client scopes → Add client scope → `kc-admin-api`**, and add it as **Default**. The next token the broker fetches carries the scope, and the broker picks it up on its next token refresh with no restart; restart the broker pods to apply it at once. Do not disable the check with `--spi-admin--audience-check-enabled=false`. Details are in step 4 of [Operator setup: the Keycloak admin service account](#operator-setup-the-keycloak-admin-service-account).

### Every user authenticates and no tool is visible

No group in `entitlements.group_permissions` matches the user's Keycloak groups (names versus full paths: see `broker.groupFullPath`), or the groups grant no permission any service requires. Call `af_whoami` to see the groups and permissions the broker resolved.
