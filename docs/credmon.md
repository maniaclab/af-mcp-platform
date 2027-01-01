# HTCondor credmon integration

For the platform operator who wants HTCondor batch jobs to receive users'
linked credentials (an x509 proxy with Virtual Organization Membership
Service (VOMS) attributes, a CERN Kerberos ticket, or a ServiceX token) on
the worker node. The large language model (LLM) agent that submits a job is
never handed a credential: the broker delivers only credentials it already
holds, and HTCondor's own credential pipeline carries them to the job. A job
script that prints a credential still exposes it, because job output returns
to the agent unredacted; [Use the credentials in a job](#use-the-credentials-in-a-job)
says how to avoid that.

Setting it up takes work on two sides, the broker and the HTCondor access
point (AP); [Set up credmon](#set-up-credmon) lists the steps in order and
marks the ones for the AP's HTCondor administrator.
[How it works](#how-it-works) explains the chain. Then come reference
sections for the operator and the AP credmon, a how-to for people who write
job scripts ([Use the credentials in a job](#use-the-credentials-in-a-job)),
a reference on what agents are told ([What agents see](#what-agents-see)),
and [Known limitations](#known-limitations).

Code: `broker/src/af_mcp_broker/credmon/` (the storer, the sync service, the
htcondor-api client, the Vault lease), `wiring/services.py` (the
`af-credmon/<kind>` redeem audiences), `wiring/lifecycle.py` (building the
sync), `wiring/credmon_job.py` (the `af-mcp-broker credmon sync` command the
credmon-sync CronJob runs), `wiring/aggregator.py` (the agent guidance),
`api/credentials.py` (the redeem routes) and `api/admin.py`
(`/v1/admin/credmon`).

## 🔧 Set up credmon

Before you start, the broker needs a signing key
(`broker.identityToken.existingSigningKeySecret`), Vault, the Keycloak
principal directory, and at least one `x509`, `krb5-token` or
`servicex-token` identity provider.

### 1. Mint the storer's htcondor-api token

The broker stores top tokens through htcondor-api with one HTCondor token of
its own, read from `CREDMON_HTCONDOR_API_TOKEN_FILE` (the
`existingHtcondorApiTokenSecret` Secret, key `token`). htcondor-api passes it
to credd, so credd authenticates the broker as that token's identity. The
HTCondor and htcondor-api behaviour described in steps 1 and 2 is upstream
behaviour, not this repository's; check it against the versions you run.

1. On a host with the pool signing key, mint the token:

    ```bash
    condor_token_create -identity af-mcp-storer@<UID_DOMAIN> -authz WRITE -lifetime 31536000
    ```

    - Use a dedicated identity with no Unix account. credd writes into the
        target user's directory, never the storer's. Choose a name that no real
        account will have.
    - `-authz WRITE` is all that credd's `STORE_CRED` command needs (WRITE
        implies READ).
    - `-lifetime` is required. A token without it has no `exp` claim, and
        htcondor-api rejects it: every store fails with `401 ... JWT missing
        exp claim`.

2. Put the token in the Secret named by
   `broker.credmon.existingHtcondorApiTokenSecret`, under the key `token`.
   The chart does not create this Secret.

3. Have the AP administrator add the identity to `CRED_SUPER_USERS`
   ([step 2](#2-prepare-the-access-point-htcondor-administrator)).

To rotate the token, replace the Secret. The broker reads the token file on
every store, and the kubelet updates a mounted Secret in place, so no
restart is needed. When the token expires, every cycle fails and the
stale-sync alert fires; that is the signal to rotate.

### 2. Prepare the access point (HTCondor administrator)

1. Run credd and give the storer the right to store for other users:

    ```text
    DAEMON_LIST = $(DAEMON_LIST) CREDD
    SEC_CREDENTIAL_DIRECTORY_OAUTH = /var/lib/condor/oauth_credentials
    CRED_SUPER_USERS = af-mcp-storer   # bare user part of the storer token's identity
    ```

    List the storer as the bare user part, `af-mcp-storer`, not
    `af-mcp-storer@<domain>`: credd compares only the part before the `@`.
    Keep `SEC_DEBUG_PRINT_KEYS` off: it writes credentials into the ShadowLog.

2. Install the AP credmon daemon. The reference implementation is
   [af-credmon](https://github.com/maniaclab/af-credmon); a facility can run
   its own daemon that follows [The AP credmon contract](#the-ap-credmon-contract).

3. Apply the configuration with `condor_reconfig`, which starts newly listed
   daemons, rather than restarting the master.

4. On submit hosts without a local credd (for example login nodes that
    submit to the AP's schedd through `SCHEDD_HOST`), set:

    ```text
    CREDD_HOST = <AP hostname>      # for example ap.example.org
    ```

    `condor_submit` checks `use_oauth_services` credentials against credd
    before it submits. In HTCondor 25.0 that check uses the default credd
    lookup (`CREDD_HOST`, otherwise the local host), not the credd that the
    schedd advertises, so without this setting a login-node submit fails with
    `CRED: locate(credd) failed!`. Submits made on the AP itself, and jobs
    submitted through condor-mcp, do not need it.

5. If the AP already runs another credmon, check that the two do not claim
    the same files. Configuration decides which credmon writes a `.use` file:

    - The Local, Client and Pelican credmons claim only names listed in their
        `*_PROVIDER_NAMES`, and the OAuth2 credmon refreshes only `.use` files
        that have a `.meta` file, so none of them touch `af_*`.
    - The Vault credmon's default `*` wildcard claims every unclaimed `.top`
        file. A site that runs it must set an explicit
        `VAULT_CREDMON_PROVIDER_NAMES`.
    - credd keeps one `pid` file and one `CREDMON_COMPLETE` file per
        credential directory. When another credmon already owns them, run the
        AP credmon in its poll-only mode.

`condor_submit` checks credentials at submit time (`CREDD_CHECK_CREDS`): an
`af_*` service passes only when its `.use` file already exists. The storer
runs ahead of submission, so a linked user's files are normally in place. A
user who links an identity just before submitting may need to wait for the
next cycle, or an admin can run one now (see [Operating it](#operating-it)).

### 3. Enable credmon in the broker

The integration is off by default. Enable it in the chart:

```yaml
broker:
  identityToken:
    existingSigningKeySecret: broker-signing-key    # top tokens are broker JWTs
  credmon:
    enabled: true
    # example: htcondor-api served by an in-cluster condor-mcp
    htcondorApiUrl: http://condor-mcp.mcp.svc.cluster.local:8080
    userDomain: example.org    # the pool's UID_DOMAIN
    existingHtcondorApiTokenSecret: credmon-htcondor-api-token   # key: token
    kinds: [krb5, x509]          # empty = all three
    # syncSchedule: "0 */4 * * *"  # cron, UTC
    # syncIntervalSeconds: 14400   # longest gap of syncSchedule
    # topTokenTtlSeconds: 86400    # must exceed syncIntervalSeconds
    prometheusRule:
      enabled: true
networkPolicy:
  egress:
    endpoints:
      # the pods behind an in-cluster htcondorApiUrl; required while
      # networkPolicy.enabled is true (the default), or the render fails
      condor-mcp.mcp.svc.cluster.local:
        podSelector:
          app.kubernetes.io/name: condor-mcp
```

- The chart renders the CronJob `<release>-af-mcp-platform-broker-credmon-sync`,
  which runs one cycle on `syncSchedule`. When you change the schedule, set
  `syncIntervalSeconds` to the longest gap between two of its runs. The
  broker refuses to start unless `topTokenTtlSeconds` exceeds it, the
  stale-sync alert fires after twice it, and the portal's Admin page shows
  it as the interval. The chart cannot compute the gap from a cron
  expression, so it does not check that the two agree.
- `userDomain` is the pool's `UID_DOMAIN`. The broker sends each user to
  credd as `<unixname>@<domain>`, and credd refuses a bare unixname
  (`user "x" not in user@domain format`).
- An htcondor-api outside the cluster at a public address needs nothing
  more. One at a private address (RFC 1918) is excluded from the chart's
  public-internet egress rule; allow it with
  `networkPolicy.egress.extraEgress`. The
  [Deployment Runbook](deployment-runbook.md#network-policy-values) covers
  both.
- Every `broker.credmon` key, with its default, is in the
  [Values Reference](values-reference.md); the environment variables and the
  checks the broker runs at startup are in
  [Broker settings and boot checks](#broker-settings-and-boot-checks).
- The Vault paths and policy grants the sync needs are in
  [Deployment Runbook: Narrower policies per store](deployment-runbook.md#narrower-policies-per-store).

### 4. Check the first cycle

The first cycle runs at the next time `syncSchedule` names. To run one at
once, use "Run sync now" in
the "HTCondor credmon sync" section of the portal's Admin page, or call
`POST /v1/admin/credmon/sync` as an admin, or start a Job from the CronJob
(`kubectl create job --from=cronjob/<release>-af-mcp-platform-broker-credmon-sync credmon-sync-now`).
Then read the result in the same
section or from `GET /v1/admin/credmon`:

- `stored` counts per kind show users whose top token reached credd.
- `not_linked` and `skipped_no_posix` count users skipped because the
  identity is not linked (or the user is deleted or disabled in Keycloak)
  or the user has no POSIX unixname.
- `not_entitled` counts users skipped because they are not in
  `ACCESS_GROUPS`, or hold none of the permissions the kind's service
  requires ([Who qualifies](#who-qualifies)).
- `removed` counts credentials removed from credd because their user stopped
  qualifying ([How it works](#how-it-works)).
- `failed` counts and `errors` show stores and removals that credd or
  htcondor-api refused, and users the directory could not answer for;
  [Operating it](#operating-it) lists the common errors and their fixes.

On the AP, the user's credential directory then holds `af_<kind>.top` and,
after the AP credmon's next scan, `af_<kind>.use`.

## 📖 How it works

The integration has two halves. Inside the broker, a storer places one
long-lived token per user and credential kind in the facility's credd. On the
access point, a credmon daemon exchanges that token at the broker for the
credential itself, and HTCondor ships the credential to the job.

```text
credmon-sync CronJob (one cycle per syncSchedule run, under the Vault lease)
  for each qualifying user of kind K (see "Who qualifies" below):
    mint top token  = AF Broker Identity Token, aud=af-credmon/K
    POST htcondor-api /api/v1/creds/service/af_K  {user, refresh: true}
      → credd writes  <creddir>/<user>/af_K.top

AP credmon (one daemon, scans <creddir>/*/af_*.top)
    POST broker /v1/credentials/K/redeem   (Bearer: the top token)
      → writes <creddir>/<user>/af_K.use   (ccache / proxy PEM / token JSON)

job:  use_oauth_services = af_krb5, af_x509
    the shadow sends af_K.use to the starter, which writes it to
    $_CONDOR_CREDS/af_K.use on the worker node, and sends it again
    every SEC_CREDENTIAL_REFRESH (HTCondor default 300 s)
```

K is one of `x509`, `krb5` and `servicex`; `af_` is the default service
prefix. The last stage is upstream HTCondor behaviour: while the job runs,
HTCondor re-sends the `.use` file to the worker node at the interval
`SEC_CREDENTIAL_REFRESH` sets, so a job outlives the credential it started
with as long as the AP credmon keeps the file fresh.

The top token is an AF Broker Identity Token signed with the broker's
signing key, not a Keycloak token. The broker keeps **no copy** of it: the
token verifies itself, and credd holds the only copy. The kind is in the
`aud` claim, so an `af-credmon/krb5` token is rejected by every other kind's
redeem route. The redeem route maps each kind's audience to that kind's
first configured identity target, the same default the user-facing `/v1`
routes use. No HTCondor entry in `services.yaml` is involved: each identity
gains one more consumer.

The top token is a bearer credential: whoever holds it can redeem it until
it expires. On the AP it lives only in credd's credential directory
(`SEC_CREDENTIAL_DIRECTORY_OAUTH`, [step 2](#2-prepare-the-access-point-htcondor-administrator)),
which HTCondor makes readable only by root, and it never travels to a
worker node.

The kinds are a closed set, fixed by the three redeem routes. A custom
service that needs one of these credentials uses an existing identity
provider type (`x509`, `krb5-token` or `servicex-token`) and so inherits
that kind's file format and usage; adding a kind is a code change in the
broker and in the AP credmon.

What the redeem route returns is the credential the broker already holds
for the user: the VOMS proxy stored in Vault (minted by voms-token-service),
the Kerberos ticket, or the ServiceX token. The credmon path adds a way to
deliver it, not a new way to obtain it. When the stored credential has less
than 900 seconds left, the route renews it first if it can, so a credmon
that asks for a new credential shortly before the old one expires gets a
fresh one, not the same credential again.

Revocation works through the redeem route's own checks and through removal
from credd. A user who unlinks an identity gets no new top token, and the
existing one stops redeeming as soon as the identity is gone: the redeem
route answers 404. A top token also stops redeeming when its user leaves
the platform: at every redeem the route checks the token's subject again in
Keycloak, through the principal cache, and refuses a user who is disabled or
deleted (401) or no longer in `broker.accessGroups` (403). The change takes
effect within one principal-cache refresh (`PRINCIPAL_CACHE_REFRESH_SECONDS`).
At the next cycle the storer also removes the user's
`af_<kind>` credential from credd, which deletes both `af_<kind>.top` and
`af_<kind>.use`:

- credd answers only per-user queries, so the storer cannot list what it
  holds. It records each credential it stores in Vault
  (`<kvRoot>/credmon/stored`: per kind, unixname and subject), and checks
  every recorded user again each cycle, even when the kind's identity store
  no longer lists them.
- It removes a recorded credential only on a definite answer: the user no
  longer qualifies ([Who qualifies](#who-qualifies)), Keycloak reports the
  user deleted or disabled, or the user's unixname changed (the credential
  under the old name is removed). When the directory cannot be reached, or
  a link check fails, it removes nothing.
- It removes only credentials it recorded, and only the `<prefix><kind>`
  services of the kinds it syncs; other credentials in credd are not
  touched.
- The record is written before a store and an entry is dropped only after
  its removal succeeds, so a restart or a cycle that stops part-way loses
  nothing. Only the lease holder runs a cycle, so the scheduled job and a
  manual run do not compete for it. A failed removal is retried at the next
  cycle.

The removal goes through htcondor-api (`DELETE
/api/v1/creds/service/<service>?user=<unixname>@<domain>`), which uses the
same storer token and `CRED_SUPER_USERS` entry as a store. There is no early
revocation of a single top token.

### Who qualifies

A user qualifies for kind K, and the storer keeps a top token in credd for
them, when all of these hold:

1. The Keycloak principal directory resolves the user and gives a POSIX
   unixname.
2. The user is a platform member: they hold one of `ACCESS_GROUPS`, or
   `ACCESS_GROUPS` is empty. This is the same check that refuses a
   non-member on `/v1` and `/mcp`.
3. The user holds at least one permission that the service K's credential
   is for can require: the service named by K's first configured target in
   `services.yaml`, with the permissions `policy.yaml` grants the user's
   groups. A service with no permission gate, or with a tool open to every
   caller (`__none__`), admits everyone, as in the catalog. A target with no
   `services.yaml` entry adds no permission check.
4. The provider for K reports the identity linked.

Groups and the unixname come from one directory lookup. When it fails, the
user is counted as `failed` and nothing is stored or removed for them.

## 📋 Broker settings and boot checks

For the operator. The chart sets these environment variables; a deployment
without the chart sets them directly:

| Environment variable | Default | Chart key |
| --- | --- | --- |
| `CREDMON_ENABLED` | `false` | `enabled` |
| `CREDMON_HTCONDOR_API_URL` | none | `htcondorApiUrl` |
| `CREDMON_HTCONDOR_API_TOKEN_FILE` | none | the Secret in `existingHtcondorApiTokenSecret`, mounted at `/etc/af-mcp/credmon/token` |
| `CREDMON_USER_DOMAIN` | none | `userDomain` |
| `CREDMON_SERVICE_PREFIX` | `af_` | `servicePrefix` |
| `CREDMON_KINDS` | `x509`, `krb5`, `servicex` | `kinds` |
| `CREDMON_TOP_TOKEN_TTL_SECONDS` | `86400` | `topTokenTtlSeconds` |
| `CREDMON_SYNC_INTERVAL_SECONDS` | `14400` | `syncIntervalSeconds` (the longest gap of `syncSchedule`) |
| `CREDMON_AUDIENCE_PREFIX` | `af-credmon/` | none: a chart install uses the default |

A requested kind with no identity provider configured is skipped, with a
`credmon.kind_not_configured` warning at startup.

The broker refuses to start when credmon is enabled and:

- the htcondor-api URL, the token file or the user domain is not set (log
  event `config.credmon_invalid`);
- Vault is not configured: users are listed from the Vault-backed identity
  stores, and the scheduled job and a manual run take turns through a Vault
  lease;
- there is no signing key: `CREDMON_ENABLED requires
  BROKER_SIGNING_KEY_FILE: credmon top tokens are AF Broker Identity
  Tokens.`;
- there is no Keycloak principal directory: credd stores credentials per
  POSIX unixname, which the broker resolves from it;
- the token file cannot be read: `CREDMON_HTCONDOR_API_TOKEN_FILE could not
  be read: <path>`.

It also refuses to start, whether or not credmon is enabled, when the top
token TTL does not exceed the sync interval. The chart render fails earlier
when `htcondorApiUrl`, `userDomain` or `existingHtcondorApiTokenSecret` is
empty.

## 📋 The AP credmon contract

For whoever runs or writes the AP credmon. The daemon runs on the access
point and is not part of this repository;
[af-credmon](https://github.com/maniaclab/af-credmon) is the reference
implementation. Below, `<prefix>` is the credd service prefix
(`CREDMON_SERVICE_PREFIX`, default `af_`) and `<broker>` is the broker's
public origin, which the AP must be able to reach. The contract:

- The `.top` file is JSON whose `access_token` is a top token: an AF Broker
  Identity Token with `aud` `af-credmon/<kind>`. The audience prefix is the
  environment variable `CREDMON_AUDIENCE_PREFIX` (default `af-credmon/`);
  the chart has no key for it.
- Scan `<creddir>/*/<prefix>*.top`; the kind is the file name without
  `<prefix>` and `.top`.
- Call `POST <broker>/v1/credentials/<kind>/redeem` with the top token as
  the Bearer token. The route accepts it only when `broker.credmon.enabled`
  is true, and maps it to the first configured target of that kind.
- Write the response to `<creddir>/<user>/<prefix><kind>.use` in the format
    the job expects:

    | Kind | Response field | `.use` file |
    | --- | --- | --- |
    | `x509` | `pem` | the PEM as is (a VOMS proxy) |
    | `krb5` | `ccache_b64` | base64-decoded: a Kerberos credentials cache |
    | `servicex` | `access_token` | the JSON object `{"access_token": "<token>"}` |

    Write atomically (a temporary file in the same directory, mode 0400,
    owned by root, then a rename), and refresh it before the response's
    `expires_at`.

- On a 404 (the identity is no longer linked, or must be linked again),
  remove the stale `.use`.
- A 401 (`Invalid or expired broker identity token`) means the top token
  has expired or is not the broker's; a 403
  (`Audience '<aud>' is not a configured <kind> target`) means credmon is
  disabled or no target of that kind is configured.
- Primary mode: write `<creddir>/pid`, rescan on SIGHUP, and touch
  `CREDMON_COMPLETE` after each scan. Poll-only mode: write no `pid` file
  and do not touch `CREDMON_COMPLETE`.

The full response fields and every status (401, 403, 404, 422, 502, 503)
are in
[MCP Design Guide: Redeeming credentials](mcp-design.md#redeeming-credentials);
the same redeem contract is implemented by `af_credentials.ProxyClient`. The
redeem routes are outside the maintenance gate, so the AP credmon keeps
working while the gateway is in maintenance mode.

## 🔧 Use the credentials in a job

For people who write job scripts, and for operators who check them. The
service names below use the default prefix `af_`; which kinds exist depends
on the site. `af_list_identities` shows, for each identity, the `service` to
request and the `env` to set ([What agents see](#what-agents-see)).

1. Link the identity first, on the portal's Identities page or with
   `af_link_identity`. Linking does not start a sync: the user's credential
   reaches the AP at the next cycle, up to one sync interval later (4 hours
   by default). To have it sooner, ask your facility's admins to use "Run
   sync now". Until then, `condor_submit` refuses a job that requests it,
   because credd checks at submit time that the `.use` file exists.

2. List the services in the submit file:

    ```text
    universe           = vanilla
    executable         = run.sh
    use_oauth_services = af_krb5, af_x509
    queue
    ```

3. Point the tools at the files through environment variables, and stop
    early when a credential is missing:

    ```bash
    #!/bin/bash
    # Reference credentials by path only -- never print them.
    export KRB5CCNAME="FILE:${_CONDOR_CREDS}/af_krb5.use"
    export X509_USER_PROXY="${_CONDOR_CREDS}/af_x509.use"
    klist -s && voms-proxy-info -exists || { echo "credential missing" >&2; exit 1; }
    exec python analysis.py
    ```

    The `af_servicex.use` file holds a JSON object
    `{"access_token": "..."}`; tools read the file directly.

A login-node submit that fails with `CRED: locate(credd) failed!` needs a
facility fix (`CREDD_HOST`, see
[step 2 of the setup](#2-prepare-the-access-point-htcondor-administrator)),
not a change to the job.

**Keep credentials out of job output.** HTCondor does not redact job stdout
or stderr, and condor-mcp's output and exec tools return them to the agent
unchanged. Scripts must use the `$_CONDOR_CREDS` files only through
environment variables like the ones above; never `cat`, `base64` or `echo`
them. Only the short-lived `.use` credentials reach worker nodes; the top
token never leaves the AP credential directory.

## 📋 What agents see

Agents connected through `/mcp` learn about job credentials from two
generated places. Neither needs its own configuration: both follow the
site's `CREDMON_SERVICE_PREFIX` (default `af_`, written `<prefix>` below)
and the credmon kinds wired at the site.

- **Session instructions.** When credmon is enabled, the MCP `initialize`
  instructions gain one paragraph, directly after the platform preamble so
  that a client that truncates long instructions still shows it, that names
  no kind: request a credential
  with `use_oauth_services = <prefix><kind>`, find it at
  `$_CONDOR_CREDS/<prefix><kind>.use`, look up the details in
  `af_list_identities`, never print the files, and send unlinked users to
  `af_link_identity`. Sites without credmon get no paragraph.
- **`af_list_identities`.** Each identity whose provider type is a credmon
    kind enabled at this site carries a `job_credential`, next to whether this
    user has it linked:

    ```json
    "job_credential": {
      "service": "af_krb5",
      "path": "$_CONDOR_CREDS/af_krb5.use",
      "format": "Kerberos credentials cache",
      "env": "KRB5CCNAME=FILE:$_CONDOR_CREDS/af_krb5.use"
    }
    ```

| Kind | Provider type | `format` | `env` |
| --- | --- | --- | --- |
| `x509` | `x509` | `VOMS proxy (PEM)` | `X509_USER_PROXY=$_CONDOR_CREDS/af_x509.use` |
| `krb5` | `krb5-token` | `Kerberos credentials cache` | `KRB5CCNAME=FILE:$_CONDOR_CREDS/af_krb5.use` |
| `servicex` | `servicex-token` | `JSON object {"access_token": "<ServiceX access token>"}` | none |

The per-kind values are in code (`credmon/guidance.py`), not in deployment
configuration ([How it works](#how-it-works) says why). They describe the
`.use` files of [The AP credmon contract](#the-ap-credmon-contract).
`broker/tests/unit/test_credmon_guidance.py` fails when a kind has no entry;
no test checks that the entries match the AP credmon's files, so a change to
either is made in both by hand.

## 📋 Operating it

For the operator. The chart's CronJob
`<release>-af-mcp-platform-broker-credmon-sync` runs `af-mcp-broker credmon
sync` on `broker.credmon.syncSchedule` (UTC, `concurrencyPolicy: Forbid`),
with the broker's image, signing key and htcondor-api token and the settings
the storer reads (Vault, the Keycloak directory, the identity providers and
the credmon settings, but no oauth21-direct client secret or notification
credential); the broker replicas run no cycle on their own. A cycle, scheduled or manual,
runs only while it holds the per-cycle lease in Vault, so a manual run never
overlaps the job. Whoever runs the cycle writes the status record, and every
replica answers status queries from it. The command exits 0 after a
`success` or `partial` cycle or when the lease is held
(`credmon_sync.skipped`), 1 after a `failed` cycle or when it cannot start,
and 2 when credmon is not enabled (`credmon_sync.refused`), so a failed
cycle shows as a failed Job.

| Surface | What it gives |
| --- | --- |
| Portal, Admin page | The "HTCondor credmon sync" section: the last cycle, its per-kind counts and errors, and a "Run sync now" button. |
| `GET /v1/admin/credmon` (admins) | The same record as JSON. |
| `POST /v1/admin/credmon/sync` (admins) | Runs a cycle now on the replica that receives the request. 409 `A credmon sync cycle is already running (the scheduled job or another replica) -- retry shortly.` while the job or another replica runs one; 404 when credmon is not enabled. |
| CronJob history | `kubectl get jobs` shows each scheduled run; a failed cycle is a failed Job. |
| Metrics port | `af_mcp_credmon_sync_last_success_timestamp_seconds` and `af_mcp_credmon_sync_last_cycle_users{kind,outcome}`, which every replica reads from the status record; `af_mcp_credmon_sync_runs_total{outcome,trigger}`, `af_mcp_credmon_sync_credentials_total{kind,outcome}` and `af_mcp_credmon_sync_duration_seconds`, which count only the cycles a replica ran itself (manual runs: Prometheus does not scrape the job's pod); see [Observability](observability.md). |
| Audit log | One `credmon_top_token_store` line per user and kind, never the token, and one `credmon_top_token_remove` line per removal. |

A cycle's outcome is one of:

- `success`: no store failed.
- `partial`: some users stored and some failed. It counts as a success for
  alerting; its errors are in the status record.
- `failed`: the cycle raised an error, or it stored nothing and some stores
  failed. It does not move the last success, so the stale-sync alert fires
  when every store is rejected.

`af_mcp_credmon_sync_runs_total` also counts `skipped_lease`: a manual run
did not start because the scheduled job or another replica held the lease.
It is not a failure.

Every replica publishes the shared last success, so alert on the maximum
across replicas. `broker.credmon.prometheusRule.enabled` adds two alerts:
`AfMcpCredmonSyncStale` (`time() - max(af_mcp_credmon_sync_last_success_timestamp_seconds)`
above twice the interval, for 15 minutes) and `AfMcpCredmonSyncNeverSucceeded`
(no replica publishes a last success for twice the interval: the shared
status record holds no `success` or `partial` cycle). A restart does not
reset either alert, because every replica re-publishes the last success
from the Vault status record each minute.

Useful log events: `credmon_sync.completed` (each cycle's counts),
`credmon_sync.failed` (a cycle failed, or the job could not build the storer
or reach the lease or status record, for example a missing Vault grant),
`credmon_sync.skipped` (the job found the lease held),
`credmon_sync.publish_failed` (`warning`: a replica could not read the
status record to publish its gauges),
`credmon.credential.removed` (`info`, one per removal),
`credmon.credential.remove_failed` (`warning`), and
`htcondor_api.store.unreachable`, `htcondor_api.store.failed`,
`htcondor_api.remove.unreachable` and `htcondor_api.remove.failed`.

Common errors in the status record and the log, with their fixes:

| Error | Cause | Fix |
| --- | --- | --- |
| `401 ... JWT missing exp claim` | The storer token was minted without `-lifetime`. | Mint it again with `-lifetime` ([step 1](#1-mint-the-storers-htcondor-api-token)) and replace the Secret. |
| `not in user@domain format` | `userDomain` is empty or wrong. | Set `broker.credmon.userDomain` to the pool's `UID_DOMAIN`. |
| Every store fails with `htcondor-api store failed (status <code>): <reason>`, where the reason (relayed from credd; its text is upstream and varies by version) names a permission or super-user check | The storer identity is not in `CRED_SUPER_USERS`, or is listed with its domain. | List the bare user part on the AP ([step 2](#2-prepare-the-access-point-htcondor-administrator)). |
| `credmon_sync.failed` or `credmon_sync.publish_failed`, whose logged error shows Vault's 403 `permission denied` | A Vault grant is missing. | Add the grants in [Narrower policies per store](deployment-runbook.md#narrower-policies-per-store). |
| `htcondor_api.store.unreachable` | Wrong `htcondorApiUrl`, or a NetworkPolicy blocks it. | Check the URL and the egress endpoint ([step 3](#3-enable-credmon-in-the-broker)). |
| Every cycle fails, where earlier cycles succeeded | The storer token expired. | Mint a new token and replace the Secret; no restart is needed. |

A failing sync never fails `/v1/readyz`: an htcondor-api outage does not
take the gateway down.

## 📋 Known limitations

- A credential is removed from credd at the next cycle, up to one sync
  interval after the user stops qualifying; until then its top token stays
  in credd, but stops redeeming as soon as the identity is unlinked.
- A credential stored by a broker release that did not record its stores is
  not in the record, so it is not removed; it expires at the end of its TTL.
- A status record written by a broker release without the `not_entitled`
  and `removed` counts cannot be read by `GET /v1/admin/credmon` (and the
  portal panel shows an error) until the next cycle rewrites it;
  `POST /v1/admin/credmon/sync` rewrites it at once. The panel keeps its
  "Run sync now" button next to the error for this reason.
- A failed cycle is retried by the Job (twice), then at the next scheduled
  run. The top token
  TTL (by default six times the interval) covers missed cycles.
