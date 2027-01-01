# Identity Providers

This page is for operators configuring `broker.identityProviders`. Each entry
in that list is one source of per-user backend credentials. The page gives
each of the seven provider types its own section, with its fields, what it
needs at boot, how users link it, and how its credential is refreshed. For the
model behind them, read [Authentication](auth.md#how-credentials-reach-backends);
for what a backend receives, read
[MCP Design Guide](mcp-design.md#what-a-backend-receives-and-may-trust).
Users who arrived here from an error message will find it explained in
[Connecting a Client](connecting-a-client.md#errors-youll-see).

## 🔧 Adding a new Identity Provider

For operators connecting a backend whose credential no existing entry
supplies.

1. Pick a type: [Choosing a provider type](#choosing-a-provider-type).
2. Complete that type's prerequisites, listed under **Boot** in its section
   below. A missing prerequisite stops the broker at startup, with a log line
   that names it.
3. Add the entry to `broker.identityProviders` in the release's values, using
   the example in the type's section. Put the names of the
   `aggregator.services` entries that use the credential in `targets`.
4. Redeploy.
5. Sign in to the portal and open the Identities page. The entry is listed
   under its `displayName`; `GET /v1/identities` returns it with `id` equal to
   its `alias`.

## 📖 Choosing a provider type

For operators deciding which type a backend needs. All seven start from a
caller the broker has already identified through Keycloak. They differ in what
the backend trusts:

- **An upstream identity provider:** `keycloak-brokered`. Tokens from
  Keycloak's own token exchange are accepted only by facility-internal
  services. An external experiment service therefore gets the upstream token
  Keycloak stored when the user linked the account. The reference deployment
  uses this for its Virtual Organization's Identity and Access Management (IAM)
  tokens (alias `atlas-oidc`).
- **Its own OAuth 2.1 authorization server:** `oauth21-direct`. The broker is
  the OAuth client. The reference deployment uses this for JupyterHub; Indico
  and GitLab are further authorization servers it fits
  ([Ecosystem](ecosystem.md#backend-mcp-servers)).
- **A grid proxy:** `x509`, a Virtual Organization Membership Service (VOMS)
  proxy. Only the user's Globus passphrase can create one.
- **The broker itself:** `broker-issued`, for facility services that accept the
  broker's signed statement of who the caller is.
- **A credential that a facility token service mints from the broker's
  statement:** `condor-token` (HTCondor; no user step), `krb5-token` (Kerberos;
  the user gives a password or keytab once) and `servicex-token` (ServiceX; the
  user pastes a refresh token once).

A Rucio backend uses `keycloak-brokered` or `x509`, depending on how Rucio is
deployed for the experiment
([Worked example: a rucio-mcp service](adding-a-service.md#worked-example-a-rucio-mcp-service)).

## 📋 Identity provider types

The chart value `broker.identityProviders` becomes the broker's
`IDENTITY_PROVIDERS` environment variable, a JSON array in which the chart's
camelCase keys become snake_case (`serviceUrl` → `service_url`). `type`
selects one of the seven types. An empty list is valid.
`GET /v1/identities` lists entries in configured order.

| Field | Default | Meaning |
| --- | --- | --- |
| `type` | required | The provider type |
| `alias` | required | The entry's id, also `id` on `GET /v1/identities`; lowercase letters and digits in words joined by single `-` or by single `_`, never both in one alias, and unique across entries |
| `targets` | `[]` | Names of the `aggregator.services` entries that use the credential; a service may be in only one entry's `targets` |
| `displayName` | `""` | Label on the portal's Identities page |
| `enables` | `""` | One line saying what linking enables |

The `alias` pattern is
`^([a-z0-9]+(-[a-z0-9]+)*|[a-z0-9]+(_[a-z0-9]+)*)$`: `cern-gitlab` and
`cern_gitlab` match, while `cern-git_lab`, `-cern`, `cern--gitlab` and
`CERN` do not. A `keycloak-brokered` alias must also equal the identity
provider's alias in the Keycloak realm, so a realm alias outside the pattern
has to be renamed in Keycloak.

| Type | User step | `link_mechanism` | Broker unlinks | Delivered to the backend as |
| --- | --- | --- | --- | --- |
| `keycloak-brokered` | Link the upstream account in Keycloak | `redirect` | No (501) | The stored upstream token, as a bearer token |
| `oauth21-direct` | Authorize at the backend | `redirect` | Yes | The backend's own OAuth token, as a bearer token |
| `x509` | Enter the Globus passphrase | `passphrase` | No (501) | A broker identity token; the backend redeems the proxy with it |
| `broker-issued` | None | `none` | No (501) | A broker identity token, as a bearer token |
| `condor-token` | None | `none` | No (501) | An HTCondor IDTOKEN, as a bearer token |
| `krb5-token` | Password or keytab | `credential` | Yes | A broker identity token; the backend redeems the ticket with it |
| `servicex-token` | Paste a refresh token | `servicex-token` | Yes | A broker identity token; the backend redeems the access token with it |

"Broker unlinks" refers to `DELETE /v1/identities/link/{alias}`. The 501
answer tells the user to remove a brokered account in the Keycloak account
console. What each requires at boot is in [Boot-time checks](#boot-time-checks).

## Provider types

One section per type, with the how-to for the types that need one.

### 📋 `keycloak-brokered`: Keycloak's stored upstream token

```yaml
broker:
  identityProviders:
    - type: keycloak-brokered
      alias: examplevo-oidc        # the identity provider alias in Keycloak
      targets: ["my-service"]
      displayName: "ExampleVO IAM"
      enables: "Access to my-service on your behalf"
```

- **Fields:** the common ones only. `alias` must equal the identity provider's
  alias in the Keycloak realm.
- **Boot:** Keycloak is required
  ([Deployment Runbook](deployment-runbook.md#keycloak-is-required)). In
  Keycloak, turn on **Store Tokens** and **Stored Tokens Readable** for the
  identity provider and grant users the `broker` client's `read-token` role
  ([Deployment Runbook](deployment-runbook.md#required-keycloak-role-brokers-read-token)).
- **Link:** the portal starts Keycloak's account-linking action
  (`kc_action=LINK_IDP`). `link_url` is null.
- **Credential:** `GET {issuer}/broker/{alias}/token`, called with the user's
  own access token, returns the stored upstream token. The broker sends it to
  the backend as a bearer token.
- **Unlink:** 501, pointing the user at the Keycloak account console.

### 📋 `oauth21-direct`: the broker as an OAuth 2.1 client

```yaml
broker:
  publicOrigin: "https://mcp-portal.example.org"
  oauth21:
    existingStateKeySecret: "af-mcp-broker-state-key"
  identityProviders:
    - type: oauth21-direct
      alias: my-service-oauth
      targets: ["my-oauth-service"]
      authorizationEndpoint: "https://my-oauth-service.example.org/authorize"
      tokenEndpoint: "https://my-oauth-service.example.org/token"
      issuer: "https://my-oauth-service.example.org"
      displayName: "My OAuth service"
      enables: "Access to my-oauth-service on your behalf"
```

| Field | Default | Meaning |
| --- | --- | --- |
| `authorizationEndpoint` | required | The backend's authorization endpoint |
| `tokenEndpoint` | required | The backend's token endpoint |
| `issuer` | required | The backend's issuer |
| `scope` | `openid profile email` | Scope the broker requests |
| `revocationEndpoint` | unset | RFC 7009 revocation endpoint; set, unlinking also revokes upstream, logged as `oauth21.revoke.upstream_revoked` (`oauth21.revoke.upstream_failed` when the endpoint refuses; the stored copy is deleted either way) |
| `clientId` | unset | Client id the backend registered the broker under; unset, the broker's CIMD URL |
| `existingClientSecretSecret` | unset | Makes the entry confidential (next section) |

- **Boot:** `broker.publicOrigin` (`BROKER_PUBLIC_ORIGIN`) and
  `broker.oauth21.existingStateKeySecret` (`BROKER_STATE_KEY`; the Secret's
  `broker-state-key` key holds a Fernet key that encrypts the linking flow's
  `state`; see the
  [Deployment Runbook](deployment-runbook.md#6-kubernetes-secrets)) are
  required. An entry without `clientId` also needs `OAUTH21_CLIENT_ID`, the
  broker's CIMD URL. Whenever an `oauth21-direct` entry exists, the chart sets
  it to `https://<hosts.mcp>/.well-known/cimd`, so set
  `hosts.mcp` even if every entry has a `clientId`. On failure the
  broker logs `config.oauth21_invalid` and does not start.
- **Public origin:** `broker.publicOrigin` is the origin of the portal host
  (scheme and host, no trailing slash, for example
  `https://mcp-portal.example.org`). The broker builds every OAuth callback URL
  from it: the `redirect_uri` it sends to the backend and the `redirect_uris`
  in its [CIMD](#client-id-metadata-document-cimd). It is a separate setting
  from `portal.brokerOrigin`, the origin the portal sends `/v1` API requests
  to, which may be the gateway host; at the reference deployment the two
  differ.
- **Register:** the backend must accept
  `<publicOrigin>/v1/oauth/callback/<alias>` as a redirect URI, either
  registered directly or read from the broker's
  [CIMD](#client-id-metadata-document-cimd).
- **Link:** `link_url` is `<publicOrigin>/v1/oauth/authorize/<alias>`, the
  same origin as the redirect URI. The broker always sends Proof Key
  for Code Exchange (PKCE).
- **Storage:** `broker.oauth21.tokenStore.backend`: `in-memory` (one replica,
  lost on restart) or `vault`.
- **Unlink:** deletes the stored token, after revoking it upstream when
  `revocationEndpoint` is set.
- **Refresh and rejection:** [Token Lifetime and Refresh](#token-lifetime-and-refresh)
  and [Rejected `oauth21-direct` tokens](#rejected-oauth21-direct-tokens).

### 🔧 Confidential oauth21-direct clients

For an `oauth21-direct` backend that accepts only clients registered in
advance, so it cannot identify the broker by its CIMD URL. JupyterHub is one:
every OAuth client is a hub service with a fixed `oauth_client_id`, and its
token endpoint requires a client secret. The reference deployment links
JupyterHub this way.

1. Create a Secret whose `client-secret` key holds the client secret, for
   example as a SealedSecret. The chart does not create it.
2. Set `clientId` and `existingClientSecretSecret`:

    ```yaml
    broker:
      publicOrigin: "https://mcp-portal.example.org"
      identityProviders:
        - type: oauth21-direct
          alias: jupyterhub
          targets: ["jupyterhub_service"]
          authorizationEndpoint: "https://jupyterhub.example.org/hub/api/oauth2/authorize"
          tokenEndpoint: "https://jupyterhub.example.org/hub/api/oauth2/token"
          issuer: "https://jupyterhub.example.org"
          # JupyterHub scopes are space-separated in the OAuth `scope` parameter.
          scope: "servers!user access:servers!user read:users:name!user"
          clientId: "service-af-mcp-platform"
          existingClientSecretSecret: "af-mcp-platform-jupyterhub-client"
          displayName: "JupyterHub"
          enables: "Launching and driving your JupyterHub servers"
    ```

3. In JupyterHub, register the broker as a service whose `api_token` equals
   the Secret's value; JupyterHub uses `api_token` as the OAuth client secret:

    ```yaml
    jupyterhub:
      hub:
        services:
          af-mcp-platform:
            oauth_client_id: service-af-mcp-platform
            oauth_redirect_uri: https://mcp-portal.example.org/v1/oauth/callback/jupyterhub
            oauth_no_confirm: true
            oauth_client_allowed_scopes:
              - servers!user
              - access:servers!user
              - read:users:name!user
    ```

4. Redeploy both.

The chart passes the secret as `OAUTH21_CLIENT_SECRET_<ALIAS>`: the alias
uppercased, each non-alphanumeric character replaced by `_`, here
`OAUTH21_CLIENT_SECRET_JUPYTERHUB`. It is never part of `IDENTITY_PROVIDERS`.
The broker sends it with `client_secret_post` on the code exchange, refresh
and revocation calls. The broker refuses to start when a confidential entry has
no `clientId` or an empty secret, or when two confidential aliases map to the
same variable. An entry with its own `clientId` is left out of the CIMD's
`redirect_uris`.

JupyterHub issues no refresh tokens and has no revocation endpoint. Users
re-link when the token expires, and unlinking deletes only the broker's copy;
the token stays valid at the hub until it expires.

### 📋 `x509`: VOMS proxies

```yaml
broker:
  identityProviders:
    - type: x509
      alias: x509
      targets: ["my-x509-service"]
      serviceUrl: "https://voms-token-service.voms-token.svc.cluster.local:8080"
      voms: "examplevo"
      valid: "192:00"
      displayName: "Grid certificate (x509)"
      enables: "VOMS proxy minting for x509-authenticated services"
```

| Field | Default | Meaning |
| --- | --- | --- |
| `serviceUrl` | required | Base URL of voms-token-service; the broker appends `/v1/mint` |
| `voms` | required | VOMS attribute set, the experiment's Virtual Organization name |
| `valid` | `192:00` | Proxy validity as `HH:MM`, sent on every mint |
| `audience` | `voms-token-service` | The `aud` voms-token-service verifies on the broker's mint call. The token the backend receives carries the service entry's own `audience`, or its `name` when `audience` is unset ([Adding a Service](adding-a-service.md#audience-the-identity-tokens-aud)) |

- **Boot:** signing key and Vault. Every `auth_type: x509` service must be in
  an `x509` entry's `targets`, and every target of an `x509` entry must be an
  `auth_type: x509` service; a mismatch either way stops the broker. More than
  one `x509` entry, with different `serviceUrl` or `voms`, is allowed. The
  chart refuses to render an entry without `serviceUrl` or `voms`.
- **Link:** the user enters the Globus passphrase (`POST /v1/x509/proxy`). With
  `remember: false` the passphrase is not stored and the link lasts as long as
  the proxy. `GET /v1/identities` reports `x509_link_mode` (`auto-renew` or
  `until-expiry`) and `proxy_expires_at`.
- **Credential:** the aggregator sends the backend an identity token, and the
  backend redeems the proxy at `POST /v1/credentials/x509/redeem`. Renewal and
  re-link are in
  [Authentication](auth.md#x509-proxies-link-renewal-and-re-link); the backend
  side is in
  [Worked example: an x509 backend](adding-a-service.md#worked-example-an-x509-backend-ami-mcp).
- **Storage:** each entry keeps its own Vault record per user, at
  `<kvRoot>/x509/<subject>/x509/<alias>`: the Globus passphrase, the POSIX
  identity and the current proxy. Linking one entry does not link or change
  another, so a user with two entries links each once.
- **Unlink:** 501. `DELETE /v1/x509/proxy` clears the stored proxy and keeps the
  link. `DELETE /v1/x509/passphrase` deletes only the stored passphrase, leaving
  any valid proxy to expire (the link becomes `until-expiry`).

### 📋 `broker-issued`: broker-signed identity tokens

- **Fields:** the common ones only. The token's `aud` and its POSIX claims are
  declared on each target service (`audience`, `requires_posix`), so every
  token property of a service is in one place.
- **Boot:** signing key.
- **Link:** none; always `linked: true`.
- **Credential:** a short-lived token signed by the broker, sent as a bearer
  token. For a `requires_posix` service and a caller without a POSIX identity,
  the broker refuses without calling the backend: 404 on `/v1`, a tool error
  naming the service on `/mcp`.

### 🔧 Configuring broker-issued identity tokens

For operators enabling a `broker-issued`, `condor-token`, `krb5-token`,
`servicex-token` or `x509` entry. All of them need the broker's RS256 signing
key; without it the broker does not start, and the error lists the affected
services.

1. Create a Secret with the private key PEM under the key name
   `signing-key.pem`, as a SealedSecret. Generate it with
   `openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048`. Never commit
   a key or generate one automatically in production. For a local broker, see
   [Testing broker-issued identity tokens locally](local-development.md#testing-broker-issued-identity-tokens-locally).

2. Set `broker.identityToken.existingSigningKeySecret` to its name. The chart
   mounts it read-only and sets `BROKER_SIGNING_KEY_FILE`.
3. For a `broker-issued` backend, declare the contract on the service and list
   it in `targets`:

    ```yaml
    aggregator:
      services:
        - name: af-jupyterlab-mcp
          prefix: jlab
          url: "http://af-jupyterlab-mcp.mcp.svc.cluster.local:80/mcp"
          transport: http
          required_permission: manage_jupyter
          auth_type: bearer
          # audience omitted: aud = name (af-jupyterlab-mcp)
          requires_posix: true      # stamp uid, gid and unixname
    broker:
      identityProviders:
        - type: broker-issued
          alias: af-native
          displayName: "Facility services"
          targets: ["af-jupyterlab-mcp"]
      identityToken:
        existingSigningKeySecret: af-mcp-identity-token-signing-key
    ```

    `audience` defaults to the service `name`. Before renaming a service whose
    backend checks the current `aud`, set `audience` to that value; a rename
    alone changes the `aud`, and the backend answers 401.

4. Redeploy. `/.well-known/jwks.json` on the MCP host now lists the public key;
   without a key it answers 503.

Key rotation: [Rotate the signing key](deployment-runbook.md#rotate-the-signing-key).

### 📋 `condor-token`: HTCondor IDTOKENs

```yaml
broker:
  identityProviders:
    - type: condor-token
      alias: condor
      displayName: "HTCondor"
      targets: ["condor-mcp"]
      serviceUrl: "https://condor-token-service.condor-token.svc.cluster.local:8080"
```

| Field | Default | Meaning |
| --- | --- | --- |
| `serviceUrl` | required | Base URL of condor-token-service; the broker appends `/v1/token` |
| `audience` | `condor-token-service` | The `aud` condor-token-service verifies |

- **Boot:** signing key.
- **Link:** none; always `linked: true`.
- **Credential:** the broker sends condor-token-service an identity token with
  the caller's `uid`, `gid` and `unixname`. The service runs
  `condor_token_create` beside the pool's symmetric signing key, which never
  leaves HTCondor's infrastructure, and returns an IDTOKEN. The broker caches
  it until it expires and sends it as a bearer token.
- **POSIX identity:** always required. For a caller without one, the broker
  refuses without calling the backend: 404 on `/v1`, a tool error naming the
  service on `/mcp`.
- **Errors:** a 429 passes through with its `Retry-After`; anything else is a
  502 whose detail never contains the service's response body.
- **Revocation:** IDTOKENs cannot be revoked at the server; revoking drops the
  cached token, and the short lifetime bounds its use.

### 📋 `krb5-token`: Kerberos tickets

```yaml
broker:
  identityProviders:
    - type: krb5-token
      alias: krb5
      displayName: "CERN Kerberos ticket"
      enables: "Kerberos-authenticated access"
      targets: ["my-krb5-service"]     # auth_type: krb5 services
      serviceUrl: "https://krb5-token-service.krb5-token.svc.cluster.local:8080"
```

| Field | Default | Meaning |
| --- | --- | --- |
| `serviceUrl` | required | Base URL of krb5-token-service; the broker appends `/v1/mint` |
| `audience` | `krb5-token-service` | The `aud` krb5-token-service verifies on the broker's mint call. The token the backend receives carries the service entry's own `audience`, or its `name` when `audience` is unset ([Adding a Service](adding-a-service.md#audience-the-identity-tokens-aud)) |

- **Boot:** signing key and Vault, for every entry. Every `auth_type: krb5`
  service must be in a `krb5-token` entry's `targets`.
- **Link:** a username and password, or an uploaded keytab
  (`link_mechanism: credential`). `krb5_has_keytab` on `GET /v1/identities` is
  true only when a keytab is stored.
- **Unlink:** deletes the whole Vault record, keytab and ticket. Revoking a
  credential deletes only the ticket.
- **Credential:** the backend redeems the ticket at
  `POST /v1/credentials/krb5/redeem`, which renews or re-mints without user
  input before it answers 404
  ([MCP Design Guide](mcp-design.md#redeeming-credentials)).

The broker gets a ticket from the first of:

1. its in-process cache;
2. the ticket stored in Vault;
3. renewal of the stored ticket inside its `renew_until` window;
4. a new ticket from the stored keytab (a keytab that krb5-token-service
   rejects is unlinked);
5. a new ticket from a username and password the user enters.

Steps 1 to 4 need no user input. Every mint and renewal stores the ticket in
Vault, so step 3 works without a keytab.

`POST /v1/krb5/ticket` accepts optional `username`, `password`, `target`
(default: the first `krb5-token` target), `lifetime` and
`renewable_lifetime`. An empty body tries steps 1 to 4 and answers 409 when
none works, which tells the portal to ask for a password:

```json
{"detail": {"error": "krb5_unlock_required", "unlock_endpoint": "/v1/krb5/ticket"}}
```

`POST /v1/krb5/keytab` accepts `username`, `keytab_b64` (base64-encoded
keytab) and the same optional fields. It mints a ticket with the keytab and
stores the keytab only when that succeeds.

Both answer 201 with metadata; the ticket stays in the broker:

```json
{
  "target": "my-krb5-service",
  "principal": "<username>@CERN.CH",
  "realm": "CERN.CH",
  "expires_at": "2026-09-04T18:00:00+00:00",
  "remaining_seconds": 36000,
  "renew_until": "2026-09-11T06:00:00+00:00",
  "source": "password_mint"
}
```

`renew_until` is null when the ticket is not renewable. `source` is one of
`cache`, `vault`, `renew`, `keytab_remint`, `password_mint`, `keytab_link`.

| krb5-token-service answer | Broker answer |
| --- | --- |
| 400: wrong username, password or keytab | 400 |
| 403: account revoked or password expired | 403 |
| 422: malformed username or lifetime | 422 |
| 429: rate-limited | 429 with `Retry-After` |
| 401, 5xx, timeout, unreachable | 502 |

krb5-token-service answers 401 when it rejects the broker's own identity
token. The user cannot act on that, so the broker answers 502 rather than
suggest a wrong password. Every error detail is a fixed message; the service's
response body is never logged or passed on.

### 📖 Why users upload their own keytab

The broker cannot make a keytab from the password a user types.
`cern-get-keytab` needs CERN-internal directory servers that are not reachable
from outside CERN's network, and reaching them through lxplus requires an
interactive multi-factor login that an unattended service cannot complete. The
user generates the keytab on lxplus, which is inside CERN's network, and
uploads it. Using a stored keytab (`kinit -kt`) needs only the CERN Key
Distribution Center on port 88, which the facility can reach.

### 📋 `servicex-token`: ServiceX access tokens

```yaml
broker:
  identityProviders:
    - type: servicex-token
      alias: servicex
      displayName: "ServiceX access token"
      targets: ["servicex-mcp"]
      serviceUrl: "https://servicex-token-service.servicex-token.svc.cluster.local:8080"
      externalLoginUrl: "https://servicex.example.org/profile"
```

| Field | Default | Meaning |
| --- | --- | --- |
| `serviceUrl` | required | Base URL of servicex-token-service; the broker appends `/v1/redeem` |
| `audience` | `servicex-token-service` | The `aud` servicex-token-service verifies on the broker's redeem call. The token the backend receives carries the service entry's own `audience`, or its `name` when `audience` is unset ([Adding a Service](adding-a-service.md#audience-the-identity-tokens-aud)) |
| `externalLoginUrl` | unset | Where the portal sends the user to get a ServiceX token; unset hides the link |

ServiceX has no OAuth 2.1 authorization server, so `oauth21-direct` does not
apply. The user pastes a personal ServiceX refresh token once; the broker
stores it in Vault and exchanges it, with an identity token, for access
tokens.

- **Boot:** signing key and Vault. Every `auth_type: servicex` service must be
  in a `servicex-token` entry's `targets`.
- **Link:** `POST /v1/servicex/link` with `refresh_token` and an optional
  `target`. The broker redeems once before it stores anything. When ServiceX
  rejects the token, the broker logs `servicex_service.redeem.bad_refresh_token`
  at warning level and answers 400: "ServiceX rejected this token. Generate a
  new token from your ServiceX profile page and re-link. (ref: <request_id>)".
  The same `request_id` goes to servicex-token-service as `X-Request-ID`. An
  unavailable service gives a 502.
- **Later rejection:** a stored refresh token that ServiceX rejects is
  unlinked, and the portal asks for a new one. Other failures keep the link.
- **Unlink:** deletes the stored refresh token.
- **POSIX identity:** not required.
- **Credential:** the backend redeems the access token at
  `POST /v1/credentials/servicex/redeem`
  ([MCP Design Guide](mcp-design.md#redeeming-credentials)).

## 📋 Linkage detection is per-provider

The broker never reads linkage from the caller's token. Each provider checks
the place its credential lives, before any credential is issued and for
`providers[].linked` on `GET /v1/identities`. A provider that is not linked
answers 404 before a credential is requested.

| Type | Linked when |
| --- | --- |
| `keycloak-brokered` | Keycloak's stored-token endpoint answers 200 to the user's token; the result is cached per user for 60 seconds. A 403 sets `link_permission_denied` and the portal shows "Access required"; any other answer counts as not linked |
| `oauth21-direct` | A stored token exists that is not rejected and not expired. Without a refresh token it stops counting 60 seconds before expiry |
| `x509` | Vault holds the passphrase or a valid proxy. False when the user has no POSIX identity |
| `broker-issued`, `condor-token` | Always |
| `krb5-token` | Any of a cached ticket, a stored keytab, a valid stored ticket, or a stored ticket still renewable |
| `servicex-token` | Vault holds a refresh token |

## 📋 Boot-time checks

The broker refuses to start, naming the problem, when:

| Condition | Fix |
| --- | --- |
| An `alias` is not lowercase words joined by `-` or by `_` (see [Identity provider types](#identity-provider-types)), or two entries share an `alias` | Rename the alias; for `keycloak-brokered`, rename the identity provider in the Keycloak realm too |
| An `oauth21-direct` entry exists and `BROKER_PUBLIC_ORIGIN` or `BROKER_STATE_KEY` is empty | Set `broker.publicOrigin` and `broker.oauth21.existingStateKeySecret` |
| An `oauth21-direct` entry has no `clientId` and `OAUTH21_CLIENT_ID` is empty | Outside the chart only; the chart always sets it from `hosts.mcp` |
| A confidential `oauth21-direct` entry has no `clientId` or an empty secret, or two confidential aliases map to the same `OAUTH21_CLIENT_SECRET_<ALIAS>` | Fix the entry, or rename an alias |
| An `x509`, `krb5-token` or `servicex-token` entry exists and `VAULT_ADDR`, `VAULT_AUTH_ROLE` or `VAULT_KV_ROOT` is empty | Set `broker.oauth21.tokenStore.vault.addr`, `broker.oauth21.tokenStore.vault.authRole` and `broker.vault.kvRoot` ([Deployment Runbook](deployment-runbook.md#3-vault-or-openbao)) |
| A `broker-issued`, `condor-token`, `krb5-token`, `servicex-token` or `x509` entry exists and `BROKER_SIGNING_KEY_FILE` is not set | [Configuring broker-issued identity tokens](#configuring-broker-issued-identity-tokens) |
| An `auth_type: x509` service is in no `x509` entry's `targets`, or an `x509` entry targets a service that is not `auth_type: x509` | Make `targets` and `auth_type` agree |
| An `auth_type: krb5` or `auth_type: servicex` service is in no `krb5-token` or `servicex-token` entry's `targets` | Add the service to an entry of the matching type |
| A service is in more than one entry's `targets` | Remove it from all but one entry |

The `oauth21-direct` checks log `config.oauth21_invalid` and the Vault checks
log `config.vault_invalid`; a shared alias logs
`config.identity_providers_invalid`. The chart itself refuses to render an
alias outside the pattern, or an `x509` entry without `serviceUrl` or `voms`. Without any entry that needs the signing key,
the broker starts without one and `/.well-known/jwks.json` answers 503.

## 📋 Client ID Metadata Document (CIMD)

`GET /.well-known/cimd` serves the broker's Client ID Metadata Document
([draft-ietf-oauth-client-id-metadata-document](https://datatracker.ietf.org/doc/draft-ietf-oauth-client-id-metadata-document/)),
unauthenticated. An `oauth21-direct` backend's authorization server fetches it
to identify the broker, so the broker needs no registration step per backend.

| Field | Value |
| --- | --- |
| `client_id` | The URL the document was fetched from |
| `client_name` | `broker.cimd.clientName`; broker default `AF MCP Broker` |
| `redirect_uris` | `<publicOrigin>/v1/oauth/callback/<alias>` for each `oauth21-direct` entry without `clientId` |
| `token_endpoint_auth_method` | `none` |
| `grant_types` | `authorization_code`, `refresh_token` |
| `response_types` | `code` |
| `scope` | `openid profile email` |

Every callback URL, in this document and in the `redirect_uri` the broker
sends, is built from `broker.publicOrigin`
([`oauth21-direct`](#oauth21-direct-the-broker-as-an-oauth-21-client)), never
from the incoming request. The broker is reachable through more than one
ingress host, and the callback URL has to be the same on every request so
that it matches what the backend has registered.

## 📋 Token Lifetime and Refresh

| Credential | Lifetime | Refresh |
| --- | --- | --- |
| Portal access token | Keycloak realm setting (5 minutes at the reference deployment) | Silent renewal in the portal ([Authentication](auth.md#portal-sign-in-an-oidc-public-client)) |
| Personal access token | 90 days by default, or no expiry by explicit choice | Not refreshed: revoke and create a new one ([Authentication](auth.md#personal-access-tokens)) |
| `keycloak-brokered` upstream token | Upstream provider setting (1 hour for the reference deployment's IAM tokens) | Fetched from Keycloak again when the cached copy is missing or expired |
| `oauth21-direct` token | The backend's `expires_in` (14 days by default for JupyterHub); no expiry when the backend omits `expires_in` | With a refresh token: the identity stays linked after the access token expires, for as long as the refresh token is usable, and the next call sends a `refresh_token` grant once under 5 minutes, or the caller's requested minimum, remain. Without one: served until 60 seconds before expiry, then the user re-links. A token with no expiry is never refreshed |
| `x509` proxy | `valid` (default `192:00`) | Minted again with the stored passphrase when it expires |
| Broker identity token | `broker.identityToken.ttlSeconds` (default 600 seconds) | Minted again when under 300 seconds remain |
| `krb5-token` ticket | Set by krb5-token-service and the Kerberos realm | Renewed, or minted from the keytab, without user input |

Issued credentials are cached in the broker's process with their expiry. A
background task removes expired entries every 60 seconds, and the next request
mints a fresh one.

A link lasts as long as the refresh token, not the access token. If the
authorization server refuses a refresh (`oauth21.refresh_rejected`, with the
OAuth error code in `reason`) with `invalid_grant`, the broker marks the
credential rejected and the user re-links. Any other refusal, such as
`invalid_client` after a client secret change, fails that call without
changing the link, so the operator can fix the cause without every user
re-linking. When two replicas refresh
the same credential at once and the server revokes the used refresh token (a
rotating server), the replica that is refused serves the credential the other
replica stored instead of asking the user to re-link. If the refused replica
reads the store before the other replica has written, it marks the credential
rejected; the other replica then stores the tokens the server issued to it
over that rejection and logs `oauth21.refresh_race.rejection_overridden`
(`info`), so the link stays usable. The refused replica's own call still
fails once.

### Rejected `oauth21-direct` tokens

When a backend answers HTTP 401 to a request carrying an `oauth21-direct`
token, on `tools/list`, `tools/call` or the portal's per-service tool list:

- **With a refresh token,** the broker refreshes once, since the authorization
  server may still accept the refresh token; the user does nothing. A 401 for
  the refreshed token rejects it, so there is no refresh loop.
- **Without a refresh token, when the token endpoint refuses the refresh
  (400 or 401), or after a second 401,** the broker marks the token rejected:
  `linked` is false and `rejected` is true on `GET /v1/identities`, and a call
  answers 401 with a hint to re-link. The broker does not re-link for the
  user, because the authorization server may need the user's consent again.
  A re-link replaces the token.
- **When the token endpoint cannot be reached during the refresh, or answers
  with another error such as a 5xx,** the broker keeps the token as it was and
  logs `oauth21.mark_rejected.refresh_failed`. The next 401 tries again, so an
  outage never forces a re-link.

A 401 counts only against the token that was sent; a late 401 for a token
already refreshed or replaced is ignored. A request that got a 401 is never
replayed, because a tool call may have side effects. For a user whose token is
already rejected, tool listing does not contact the backend. The service's
status reads "Your linked credential was rejected. Re-link your identity.",
followed by where to find the provider to re-link, and that result is cached
for 30 seconds, so tools can take that long to reappear after a re-link.

The broker sees a rejection only when the backend answers with HTTP status
401. A backend that reports a bad token as a tool error inside a 200 response
never triggers any of this
([MCP Design Guide](mcp-design.md#why-a-backend-must-answer-a-bad-bearer-with-http-401)).

### Expired `oauth21-direct` links

A stored `oauth21-direct` credential stays usable while its access token is
valid, or while a refresh token that has not expired can renew it. When
neither holds, for example a backend that issues a one-hour access token and
no refresh token, the link has run out. The broker keeps the record, so it
can tell this from a user who never linked:

- `GET /v1/identities` and `af_list_identities` report `linked: false` and
  `expired: true`, and the Identities page shows "Link expired" with the
  re-link action.
- The catalog and `af_list_mcp_servers` report the services behind it as
  `link_required` with `link_state: "expired"`, and the status reads "Your
  linked credential expired. Re-link your identity.", followed by where to
  find the provider to re-link.
- A tool call answers with the same sentence and the portal link.

A rejected credential is reported as rejected, never as expired. Re-linking
replaces the record, which clears both.

## 📋 Credmon top tokens

With `broker.credmon.enabled`, the broker also stores long-lived identity
tokens in HTCondor's credd, one per user and kind (`x509`, `krb5`,
`servicex`). A credmon on the access point redeems them at
`POST /v1/credentials/<kind>/redeem`, which serves the first configured target
of that kind. When Vault or a required credmon setting is missing, the broker
logs `config.credmon_invalid` and refuses to start; it also refuses to start
without a signing key (`BROKER_SIGNING_KEY_FILE`), because credmon top tokens
are broker identity tokens. Setup and prerequisites
are in [HTCondor Credmon](credmon.md).
