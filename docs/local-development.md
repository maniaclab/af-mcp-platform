# Local development

This page is for contributors who run the broker and the portal on their own
computer, for example to work on a portal page with real broker answers. It
covers the two-terminal workflow, the ways past authentication, the test and
lint commands, the commit-message convention, and the design preview. The test
tiers are defined in [Testing](testing.md).

## 🔧 Run the broker and the portal

You need [pixi](https://pixi.sh/) and nothing else: every Python and Node
tool runs through it, and the `portal` environment installs Node from
conda-forge on first use. Install it with
`curl -fsSL https://pixi.sh/install.sh | bash`.

1. In the first terminal, start the broker on port 8080 with the
   authentication bypass:

    ```bash
    pixi run -e bypass broker
    ```

    The task runs `uvicorn af_mcp_broker.app:app --host 0.0.0.0 --port 8080
    --reload`, so the broker restarts when you edit its source. It also sets
    `EXPOSE_API_DOCS=true`, so the API documentation is at
    <http://localhost:8080/docs>; a deployed broker serves no `/docs`,
    `/redoc` or `/openapi.json` unless `broker.exposeApiDocs` is set.

2. In the second terminal, start the portal on port 4321:

    ```bash
    pixi run -e portal dev
    ```

    The task runs `npm install` when needed, then `astro dev` in `portal/`.

3. Open <http://localhost:4321>. The development server forwards every
   `/v1/*` request to the broker (the proxy is set in
   `portal/astro.config.mjs`), and the portal pages show the bypass's
   development principal.

To work against a broker without the bypass, see
[Local environments and the files they load](#local-environments-and-the-files-they-load).

## 📖 Why local runs need the auth bypass

In a deployment, the portal is its own OIDC client: it signs the user in at
Keycloak and sends the resulting JWT, with audience `mcp-gateway`, as a
`Bearer` token on every `/v1` request; the broker validates it (see
[Authentication](auth.md)). The checked-in `portal/public/config.json` has an
empty `oidc.issuer`, so a local portal skips sign-in and sends no token. A
broker that validates tokens would answer every `/v1` request with 401.

Running a Keycloak realm locally only to get a token is a large setup for UI
work. Instead, the broker has a local-only bypass: when
`BROKER_DEV_INSECURE_PRINCIPAL` is set, it does not read the request's
credential and returns a fixed development principal built from that
variable's JSON. Groups, POSIX identity, and therefore permissions come from
that JSON and the development policy, so every page renders as it would for a
signed-in user with those groups.

`BROKER_DEV_INSECURE_PRINCIPAL` must never be set in a deployment; the Helm
chart, the container image, and CI never set it. As a second safeguard, the
broker refuses to start with it when it runs inside Kubernetes
(`KUBERNETES_SERVICE_HOST` is set, as it is in every pod), or when the host
in `OIDC_ISSUER` is not a local host (the list is in
[Local environments and the files they load](#local-environments-and-the-files-they-load)).
The bypass therefore runs only on a workstation, not in a local kind or
minikube cluster.

## 📋 Local environments and the files they load

| Environment | Features                      | Use                                                    |
| ----------- | ----------------------------- | ------------------------------------------------------ |
| `bypass`    | `broker`, `bypass`, `localdev` | Broker with the auth bypass; the default for UI work   |
| `dev`       | `broker`, `dev`, `localdev`   | Broker without the bypass; tests, linters, type checks |
| `broker`    | `broker`                      | What the container image is built from                 |
| `portal`    | `portal`                      | Node and the portal tasks                              |
| `docs`      | `docs`                        | Documentation build and docstring check                |

**Policy and registry.** The broker refuses to start when `POLICY_FILE` is
missing, unreadable, or grants no permission, and when `SERVICES_FILE` is
missing, unreadable, invalid, or defines no service. The bypass does not
change this. The `localdev` feature, part of `dev` and `bypass`, points them
at the development policy
`broker/src/af_mcp_broker/authorization/policy.yaml` and the development
registry `broker/src/af_mcp_broker/mcp/services.yaml`. A value you export
before `pixi run` wins, so to use your own files:

```bash
export POLICY_FILE=/path/to/policy.yaml      # at least one group with a non-empty permission list
export SERVICES_FILE=/path/to/services.yaml  # at least one service
```

The `broker` environment sets neither path: the image's entrypoint exports
the environment's activation variables, which would override the
deployment's own configuration. Outside pixi, the defaults are
`/etc/af-mcp/policy.yaml` and `/etc/af-mcp/services.yaml`.

**Bypass variables.** The `bypass` feature exports:

| Variable                        | Value                                                                                                  | Overridable from your shell |
| ------------------------------- | ------------------------------------------------------------------------------------------------------ | --------------------------- |
| `BROKER_DEV_INSECURE_PRINCIPAL` | `{"uid":1000,"gid":1000,"unixname":"devuser","email":"dev@localhost","groups":["atlas"]}`              | No; see [Change the development principal](#change-the-development-principal) |
| `OIDC_ISSUER`                   | `http://localhost:8081/realms/dev`, unless already exported                                            | Yes                         |

Nothing needs to listen on port 8081: under the bypass the issuer is only
checked to name a local host, which is `localhost`, `127.0.0.1`, `::1`, or a
hostname ending in `.localhost`, `.local`, or `.test`, except one ending in
`cluster.local` (a Kubernetes service name). The bypass also refuses to start
inside Kubernetes; see
[Why local runs need the auth bypass](#why-local-runs-need-the-auth-bypass).
The development policy grants the `atlas` group most permissions, including
`read_data`.

**Without the bypass.** `pixi run -e dev broker` runs the same task without
`BROKER_DEV_INSECURE_PRINCIPAL`. The broker then refuses to start unless
`OIDC_ISSUER` is set and the Keycloak admin service account is configured
(`KEYCLOAK_ADMIN_CLIENT_ID` and `KEYCLOAK_ADMIN_CLIENT_SECRET`): every
credential, JWT or PAT, gets its groups and POSIX identity from that account.
Use it only with a real realm; the account is described in
[Operator setup: the Keycloak admin service account](deployment-runbook.md#operator-setup-the-keycloak-admin-service-account).

**x509 services.** The development registry holds only services the local
modes can satisfy, so it has no `auth_type: x509` entry. An x509 service needs,
at boot, an `x509` entry in `IDENTITY_PROVIDERS` whose `targets` names it, a
reachable voms-token-service (`service_url`), the broker signing key, and Vault;
[`x509`: VOMS proxies](identity-providers.md#x509-voms-proxies) lists them.
[Run an x509 service locally](#run-an-x509-service-locally) gives the steps.

## 🔧 Run an x509 service locally

This needs the infrastructure that
[`x509`: VOMS proxies](identity-providers.md#x509-voms-proxies) lists: a
voms-token-service, the broker signing key, and Vault.

1. Copy `broker/src/af_mcp_broker/mcp/services.yaml` to a file of your own
   and add the service; `broker/tests/data/x509-ami-service.yaml` shows the
   entry shape.
2. Export `SERVICES_FILE` with that file's path.
3. Export `IDENTITY_PROVIDERS`, a JSON array, with an `x509` entry that has
   an `alias` (the provider's name; required), whose `targets` names the
   service, whose `service_url` is the voms-token-service's base URL, and
   whose `voms` names the VOMS attributes to request.
4. Export `BROKER_SIGNING_KEY_FILE` (see
   [Testing broker-issued identity tokens locally](#testing-broker-issued-identity-tokens-locally)).
5. Export the Vault settings: `VAULT_ADDR`, `VAULT_AUTH_ROLE`, and
   `VAULT_KV_ROOT`. The broker logs in to Vault only through Vault's
   Kubernetes auth method (mount `VAULT_AUTH_MOUNT`, default `kubernetes`),
   with the ServiceAccount JWT it reads from `VAULT_SA_TOKEN_PATH` (default
   `/var/run/secrets/kubernetes.io/serviceaccount/token`). That file does not
   exist on a workstation, so set `VAULT_SA_TOKEN_PATH` to a file holding a
   ServiceAccount JWT that the Vault role accepts. The Vault side is described
   in [Vault or OpenBao](deployment-runbook.md#3-vault-or-openbao).
6. Start the broker with `pixi run -e bypass broker` or `pixi run -e dev broker`.

## 📋 Uvicorn lifecycle lines

The broker's own log lines are JSON. uvicorn's lifecycle lines
(`Started server process`, `Application startup complete.`, and the
`--reload` watcher's file-change messages) stay plain text under the `broker`
task, in both the `dev` and `bypass` environments, because the task passes no
`--log-config`. To see them as JSON, as the container image emits them, run
either of:

```bash
uvicorn af_mcp_broker.app:app --port 8080 --log-config broker/src/af_mcp_broker/uvicorn_log_config.json
python -m af_mcp_broker
```

`python -m af_mcp_broker` is the image's entrypoint: it binds `0.0.0.0:8080`
and does not reload. Run either inside a pixi environment, for example after
`pixi shell -e bypass`.

## 🔧 Get past auth for UI work

`pixi run -e bypass broker` (step 1 of
[Run the broker and the portal](#run-the-broker-and-the-portal)) is the usual
way. At startup the broker logs a warning:

```json
{"event": "dev_bypass.active",
 "detail": "AUTH BYPASSED — DO NOT USE IN PRODUCTION",
 "oidc_issuer": "http://localhost:8081/realms/dev",
 "unixname": "devuser", "uid": 1000,
 "level": "warning", ...}
```

Every response carries the header `X-Dev-Bypass: true`, and every bypassed
`/v1` request writes an `info` line with event `dev_bypass.used`. Reload the
portal; its pages now show the development principal.

### Change the development principal

The activation always overwrites `BROKER_DEV_INSECURE_PRINCIPAL`, because its
JSON value cannot be written as a shell default. To use other groups or
another POSIX identity, set it with `env` after the activation and start
uvicorn yourself:

```bash
pixi run -e bypass env \
  BROKER_DEV_INSECURE_PRINCIPAL='{"uid":1000,"gid":1000,"unixname":"devuser","email":"dev@localhost","groups":["cms"]}' \
  uvicorn af_mcp_broker.app:app --port 8080 --reload
```

The same setup without the `bypass` environment:

```bash
# Pick a group that your POLICY_FILE maps to permissions; the development
# policy maps atlas.
export BROKER_DEV_INSECURE_PRINCIPAL='{"uid":1000,"gid":1000,"unixname":"devuser","email":"dev@localhost","groups":["atlas"]}'
export OIDC_ISSUER=http://localhost:8081/realms/dev
pixi run -e dev broker
```

With the bypass set, this needs no Keycloak admin service account.

### View the Admin page

The Admin page and `/v1/admin/*` require the platform permissions. The
development policy grants them to `af-admins`, so add that group to the
development principal's groups:

```bash
pixi run -e bypass env \
  BROKER_DEV_INSECURE_PRINCIPAL='{"uid":1000,"gid":1000,"unixname":"devuser","email":"dev@localhost","groups":["atlas","af-admins"]}' \
  uvicorn af_mcp_broker.app:app --port 8080 --reload
```

`GET /v1/permissions` then lists the platform permissions, and the portal shows the Admin page.

### View the Feedback and Triage pages

The pages work when `features.feedback` in the portal's `/config.json` is
`true`; in a deployment, the chart renders it from `broker.feedback.enabled`.
Locally, set it in `portal/public/config.json` without committing the change:

```json
{
  "features": { "feedback": true }
}
```

Run the broker with the inbox on and a Postgres database for it. The
development policy grants `report_feedback` to every user and
`manage_feedback` to `af-admins`, so add `af-admins` to the development
principal's groups to see the Triage page:

```bash
pixi run -e bypass env \
  FEEDBACK_ENABLED=true \
  POSTGRES_DSN=postgresql://postgres:postgres@localhost:5432/postgres \
  BROKER_DEV_INSECURE_PRINCIPAL='{"uid":1000,"gid":1000,"unixname":"devuser","email":"dev@localhost","groups":["atlas","af-admins"]}' \
  uvicorn af_mcp_broker.app:app --port 8080 --reload
```

The DSN is a placeholder for a local Postgres server. Open
`http://localhost:4321/feedback/` and `http://localhost:4321/triage/`
directly: without a sign-in session the portal does not reveal the
navigation entries, as for the Admin page.

### Test the `/tokens` flow

The portal's `/tokens` page mints a personal access token (PAT) with
`POST /v1/tokens`. The broker generates the PAT itself, without calling
Keycloak, so minting, listing, and revoking all work under the bypass with no
extra setup.

A PAT authenticates only on `/mcp`; `/v1` accepts only identity-provider JWTs
(see [Where PATs are accepted](auth.md#where-pats-are-accepted)). Under the
bypass, `/mcp` also returns the development principal before it reads any
bearer, so a PAT you present there is ignored. To test a PAT for real, run the
broker without the bypass: unset `BROKER_DEV_INSECURE_PRINCIPAL`, point
`OIDC_ISSUER` at a real realm, and configure the Keycloak admin service
account (see "Without the bypass" in
[Local environments and the files they load](#local-environments-and-the-files-they-load)).

### Testing broker-issued identity tokens locally

Broker-issued identity tokens are JWTs the broker signs with its own RS256 key
(their claims are in
[The token format](mcp-design.md#the-token-format-an-internal-protocol)).
To mint them locally, generate a temporary key. Never commit it; deployments
get their key from a Secret, as
[Configuring broker-issued identity tokens](identity-providers.md#configuring-broker-issued-identity-tokens)
describes.

```bash
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 \
  -out /tmp/broker-signing-key.pem
export BROKER_SIGNING_KEY_FILE=/tmp/broker-signing-key.pem
export BROKER_TOKEN_ISSUER=http://localhost:8080   # the minted `iss` claim
```

With a key set, the broker also needs `BROKER_TOKEN_ISSUER` or
`BROKER_PUBLIC_ORIGIN`, or it refuses to start. Add a `broker-issued` entry to
`IDENTITY_PROVIDERS` whose `targets` names one of your services (the entry's
fields are in
[Configuring broker-issued identity tokens](identity-providers.md#configuring-broker-issued-identity-tokens)).
The token's `aud` is the service's `audience`, or its `name` when `audience`
is not set. The broker sends such a token only to the backend, on a tool call.
To call a backend directly with one, mint it from the same key:

```bash
pixi run -e dev python scripts/mint-broker-token.py \
    --audience <service audience> --subject <a Keycloak sub>
```

Add `--uid`, `--gid` and `--unixname` for a service that sets
`requires_posix`. Check the token's signature against
<http://localhost:8080/.well-known/jwks.json>.

Without a key, the broker starts and the JWKS endpoint answers 503, unless
`IDENTITY_PROVIDERS` has an entry that needs the key (`broker-issued`,
`condor-token`, `krb5-token`, `servicex-token`, or `x509`); then it refuses to
start and names the affected services.

### Use a token from a deployment instead

Without the bypass, you can give the local portal a real token. Copy an
access token from a deployed portal (it is in the browser's `sessionStorage`)
or from another OIDC client of the same realm. With a browser extension that
sets request headers, such as [ModHeader](https://modheader.com/) or
[Requestly](https://requestly.io/), add `Authorization: Bearer <token>` to
requests to `http://localhost:4321`. The development server forwards the
header to the broker.

The broker must validate that token, so run it without the bypass, with
`OIDC_ISSUER` set to the token's realm and the Keycloak admin service account
configured. Access tokens are short-lived, so this suits a short check,
not a long session.

## 🔧 Test the real OIDC flow

The portal skips sign-in while `oidc.issuer` in `portal/public/config.json` is
empty. To run its Authorization Code flow with PKCE against a Keycloak realm,
edit that file locally with the realm's values, and do not commit them:

```json
{
  "oidc": {
    "issuer": "https://auth.example.org/realms/example",
    "clientId": "mcp-portal",
    "scope": "openid profile email mcp-gateway"
  },
  "brokerOrigin": "http://localhost:8080"
}
```

The issuer, client ID, and scope above are placeholders; `mcp-gateway` here is
the name of a client scope that adds the broker's audience (`OIDC_AUDIENCE`,
default `mcp-gateway`). The realm's client must allow
`http://localhost:4321/callback` as a redirect URI; ask the realm's
administrator to add it.

Then choose the broker:

- A broker without the bypass, with `OIDC_ISSUER` (and `OIDC_AUDIENCE` if
  different) set to the same realm, tests sign-in from end to end.
- The bypass broker ignores the token, so it tests only the portal's own sign-in
  code.

## 🔧 Talk to a broker on a different port

When the broker is not at `http://localhost:8080`, set the proxy target:

```bash
PORTAL_DEV_BROKER_URL=http://127.0.0.1:9000 pixi run -e portal dev
```

`portal/astro.config.mjs` reads `PORTAL_DEV_BROKER_URL` and uses it as the
target for `/v1`.

## 📋 Test and lint commands

Broker, skill scripts, and documentation:

| Command                          | Runs                                                                         |
| -------------------------------- | ---------------------------------------------------------------------------- |
| `pixi run -e dev test`           | `pytest broker/ skills/ -m 'not e2e' -v -n auto`; add `-n 0` to run serially |
| `pixi run -e dev test-all`       | `test` plus `spikes/`, with coverage; the CI test job runs it                |
| `pixi run -e dev test-unit`      | Broker unit tests (`broker/tests/unit`)                                      |
| `pixi run -e dev test-integration` | Broker integration tests (`broker/tests/integration`)                     |
| `pixi run -e dev lint`           | `ruff check` and `ruff format --check` on `broker` and `skills`              |
| `pixi run -e dev typecheck`      | mypy on `broker/src` and `skills`                                            |
| `pixi run -e dev lint-imports`   | The import-layer contracts in `broker/pyproject.toml`                        |
| `pixi run -e dev lint-all`       | Everything the CI lint job runs: `lint`, `lint-imports`, `typecheck`, and the pre-commit hooks |
| `pixi run -e dev fmt`            | `ruff format` and `ruff check --fix`: fixes what `lint` reports              |
| `pixi run -e docs check-docstrings` | pydocstyle on `broker/src/af_mcp_broker/`; the docs workflow runs it      |
| `pixi run -e docs docs-build`    | Builds the documentation site with zensical; the docs workflow runs it      |
| `pixi run -e docs docs-linkcheck` | Checks the links in `docs/` with lychee; the docs workflow runs it          |

Portal (Astro, Vue, Tailwind):

| Command                              | Runs                                                     |
| ------------------------------------ | -------------------------------------------------------- |
| `pixi run -e portal portal-test`     | vitest                                                   |
| `pixi run -e portal astro-check`     | `astro check` and `vue-tsc --noEmit`                     |
| `pixi run -e portal portal-lint`     | eslint                                                   |
| `pixi run -e portal format-check`    | `prettier --check`                                       |
| `pixi run -e portal portal-check`    | All four above; the CI portal job runs it, then `build`  |
| `pixi run -e portal format`          | `prettier --write`: fixes what `format-check` reports    |

## 📋 Commit messages

For contributors: every commit subject and every pull request title follows
[Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/).
Operators read these subjects when they upgrade (see
[Upgrades](deployment-runbook.md#upgrades)). No hook or CI check enforces the
format.

```text
<type>(<scope>): <description>
<type>(<scope>)!: <description>
```

| Part          | Rule                                                                                                                                                                          |
| ------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `type`        | One of the types in the next table                                                                                                                                            |
| `(<scope>)`   | Optional. The part of the repository the change touches, for example `broker`, `portal`, `chart`, `mcp`, `credentials`, `logging`, `api`, `identity`, or `deps`; two parts as `(broker,portal)` |
| `!`           | Marks a breaking change (see [Breaking changes](#breaking-changes))                                                                                                           |
| `description` | A short summary of the change                                                                                                                                                 |

| Type       | Use for                                                                         |
| ---------- | ------------------------------------------------------------------------------- |
| `feat`     | New behavior                                                                    |
| `fix`      | A bug fix                                                                       |
| `docs`     | Documentation only                                                              |
| `refactor` | A code change that adds no behavior and fixes no bug                            |
| `test`     | Tests only                                                                      |
| `perf`     | A performance improvement                                                       |
| `ci`       | The workflows in `.github/workflows/`                                           |
| `build`    | Build and packaging                                                             |
| `chore`    | Maintenance that fits no other type, such as dependency updates (`chore(deps)`) |

Release commits are written by `tbump` (`chore: bump version <old> → <new>`). Before
it bumps, `tbump` checks that [the changelog](changelog.md) has a section for
the new version, and stops if it does not.

### Pull request titles

Pull requests are squash-merged. The commit on `main` takes the pull request
title as its subject (for a pull request with one commit, that commit's
subject), and GitHub appends the number, for example
`docs: rewrite the local development guide (#578)`. Write the title in the
same format, with `!` when the change is breaking.

### Breaking changes

A change is breaking when a deployment must act on it to upgrade. Changes
marked breaking in this repository include:

- a chart value removed, renamed, or newly required, or a values file that no
  longer renders;
- configuration that the broker accepted before and now refuses at boot;
- an environment variable renamed or removed;
- a `/v1` request or response field removed or changed;
- a renamed log event, log field, or audit field;
- a renamed column in the usage store;
- a removed feature or mode.

Mark a breaking change in two places: `!` before the colon in the subject, and
a `BREAKING CHANGE:` footer, a paragraph at the end of the message that says
what a deployment must change:

```text
chore(chart)!: drop the removed tracing keys

<body>

BREAKING CHANGE: values files that still set broker.tracing.endpoint fail
the schema with an additional-properties error. Use broker.otlp.endpoint.
```

GitHub fills in the squash commit's message from the pull request's commit
messages, so a footer written in a commit reaches `main`, unless the message is
edited at merge time and the footer is removed.

A change that renames a log event, log field, or audit field also adds the old
→ new pair to
[Renamed log and audit fields](deployment-runbook.md#renamed-log-and-audit-fields)
in the same pull request (`CLAUDE.md`, "Logging conventions").

## 🔧 Preview every page with example data

Without a broker, the signed-in pages are empty or show errors. For design
work, the design preview serves the built portal with stored example answers
for every `/v1` call, so each page can be viewed or captured with realistic
data and no sign-in:

```bash
pixi run -e portal design-preview                      # build, then serve the "healthy" scenario
pixi run -e portal design-preview --scenario problems  # blocked services, an expired proxy, maintenance on, ...
pixi run -e portal design-preview --port 4400          # default: a free port, printed at start
```

`--accent RRGGBB` sets the facility accent colour. All data it serves is
fictional (`example-user-1`, `mcp.example-facility.org`, ...) and exists for
design review only. Requests that change state, such as minting a token or
enabling maintenance, return a plausible success and change nothing.

The fixtures are in `portal/scripts/design-preview-fixtures/<scenario>/`, one
JSON file per endpoint, and follow the response types in
`portal/src/lib/api.ts`. Times are written as placeholders such as
`"@iso+3d"` (now plus three days), so a status such as "expires in 3 days"
stays true whenever the preview runs.

These URL parameters work on any page, so a headless browser needs no rebuild:

- `?theme=light` or `?theme=dark`.
- `?accent=RRGGBB`. It is kept in a cookie for later pages; `?accent=` with no
  value clears it.
- `?dialog=new-token` (add `&restrict=1` to tick "Restrict permissions") or
  `?dialog=revoke` opens that dialog once the page has loaded.

For example: `http://127.0.0.1:4400/tokens/?theme=dark&accent=800000`.

To capture every page at 1440 and 400 pixels wide, in light and dark, for
both scenarios, build the portal and run the screenshot script:

```bash
pixi run -e portal build
cd portal && pixi run -e portal node scripts/design-screenshots.mjs --out /tmp/design-shots
# some options: --pages tokens,admin  --scenarios problems  --accent 800000  --widths 1440,1024,400
```

Node is on the `PATH` only inside the `portal` environment, hence `pixi run`.
The script's header comment lists all of its options. It starts its own
preview server. It needs a headless Chromium: from
`--chrome <path>`, then `CHROME_BIN`, then the Playwright cache. Files are
named `<scenario>-<page>-<width>-<theme>.png`.

## 📋 Ports

| Port | Used by        | Notes                                                                  |
| ---- | -------------- | ---------------------------------------------------------------------- |
| 8080 | broker API     | `/v1/*`, `/mcp`, `/docs` (local task only), `/.well-known/*`; no `/metrics` |
| 9090 | broker metrics | Prometheus scrape target (`METRICS_PORT`)                              |
| 4321 | portal         | `astro dev`; forwards `/v1/*` to the broker                            |
| 8081 | nothing        | Only in the bypass's placeholder `OIDC_ISSUER`; no server is needed    |
