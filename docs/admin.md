# Admin Capabilities

This page is for operators of a gateway deployment. It covers the `admin`
permission and the platform permissions (what they unlock and how to grant
them), the admin tools for finding a user
and cutting one off, maintenance mode, the feedback inbox, and notification
channels. How the broker identifies a caller
and resolves their groups is in [Authentication](auth.md); every chart value
is listed in the [Values Reference](values-reference.md). For what the platform
does and who it serves, read the [Overview](overview.md) instead.

## 📖 Why admin access is a set of permissions

Admin access is granted in `policy.yaml` through `group_permissions`, in the
same way as service permissions. Six platform permissions each gate a group
of `/v1/admin/` routes, so a group, such as the service account of an
operations agent, can hold only the views it needs:

| Permission | Gates |
| --- | --- |
| `platform:usage:read` | The platform-wide usage summary, every user's tool-call outcomes, and another user's usage. |
| `platform:diagnostics:read` | Annotation mismatches, tool-mapping drift and credmon status. |
| `platform:users:read` | User search, and listing another user's PATs. |
| `platform:tokens:revoke` | Revoking another user's PATs. |
| `platform:maintenance:write` | Turning maintenance mode on or off. |
| `platform:credmon:write` | Running a credmon sync on demand. |

Each platform permission is granted on its own. The `admin` permission implies
none of them and no service permission; it is the maintenance-mode bypass,
which no platform permission grants. A group of platform
administrators therefore holds `admin` and all six platform permissions, as the
example policy's `admins` group does, next to its service permissions.

The route-to-permission table is `ADMIN_ROUTE_PERMISSIONS` in
`broker/src/af_mcp_broker/api/auth.py`. A group name that starts with
`platform:` in `group_permissions` but is not one of the six (for example a
misspelling) stops the broker at startup with an error that lists the valid
names.

## 🔧 Grant the admin permission

To grant a narrower view, list only the platform permissions the group needs,
for example `ops-agent: [platform:usage:read, platform:diagnostics:read]`. For
a full administrator, grant `admin` and all six platform permissions. The
portal shows each Admin panel only to a caller holding the permission it needs.

1. In Keycloak, create the group, or choose an existing one, and add each
   admin as a direct member. Membership of a subgroup does not count, because
   the broker's directory reports only direct memberships.
2. Grant `admin` and the platform permissions to the group in
    `group_permissions`, the chart value
    `entitlements.group_permissions`. Name the group as the broker sees it: the
    bare name by default, or the full path when `broker.groupFullPath` is
    `true`.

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

3. If `broker.accessGroups` is set, make sure each admin also holds one of
   those groups. Platform membership is checked before the admin check, and a
   caller outside it is refused with 403 everywhere; see
   [Platform membership](auth.md#platform-membership-access_groups).
4. Deploy, then sign in to the portal as an admin. The navigation shows an
   **Admin** link when `GET /v1/permissions` lists a platform permission.

When no group holds a platform permission, every admin route answers 403, and
when none holds `admin`, nobody passes maintenance mode. Grant it before you rely on maintenance mode; see
[Recover when no one is an admin](#recover-when-no-one-is-an-admin).

Membership is read from the directory on each request, through the principal
cache, never from a token claim, so no Keycloak mapper is needed. Adding or
removing an admin takes effect within one principal-cache refresh
(`PRINCIPAL_CACHE_REFRESH_SECONDS`, default 45 seconds; the chart sets no
value for it, so the default applies); see
[Authorization is an attribute of the principal](auth.md#authorization-is-an-attribute-of-the-principal-not-the-token).

A personal access token (PAT) holds `admin` or a platform permission only when
its owner does and the token's grant does not leave it out. A PAT that holds
`admin` passes maintenance mode on `/mcp`; no PAT reaches an admin route,
because `/v1` does not accept PATs.

## 📋 What the admin permissions gate

Each route below takes a Keycloak access token (`/v1` does not accept
personal access tokens, PATs) and answers 403 to a caller without the
permission in the second column, with a detail that names the
groups granting it, for example
`This action requires the platform:usage:read permission. Granted by membership in: platform-admins.`

| Route | Permission | Purpose |
| --- | --- | --- |
| `GET /v1/usage?subject=<subject>` | `platform:usage:read` | Another user's usage. Without `subject`, every caller sees only their own usage. |
| `GET /v1/admin/users` | `platform:users:read` | Search the users the platform has seen; see [User search](#user-search). |
| `GET /v1/admin/tokens` | `platform:users:read` | List another user's PATs; see [Admin token revocation](#admin-token-revocation). |
| `DELETE /v1/admin/tokens`, `DELETE /v1/admin/tokens/{lookup_id}` | `platform:tokens:revoke` | Revoke another user's PATs; see [Admin token revocation](#admin-token-revocation). |
| `GET /v1/admin/usage/summary` | `platform:usage:read` | Distinct active accounts and calls, in total and per service, over trailing windows and over all records, with no per-user data. Fields: [Platform-wide usage summary](observability.md#platform-wide-usage-summary). |
| `GET /v1/admin/usage/outcomes` | `platform:usage:read` | Every user's tool calls over a window, grouped by service, method, subject, hour or error class, with the most frequent failures grouped by error fingerprint. The gateway tool `af_admin_tool_outcomes` returns the same. Fields: [Tool-call outcomes](observability.md#tool-call-outcomes). |
| `POST /v1/admin/maintenance` | `platform:maintenance:write` | Turn maintenance mode on or off; see [Maintenance mode](#maintenance-mode). `GET /v1/admin/maintenance` needs no credential and names who enabled it only to a holder of this permission. |
| `GET /v1/admin/annotation-mismatches` | `platform:diagnostics:read` | Tools whose declared [`readOnlyHint` annotation](mcp-design.md#a1-declare-annotations-on-every-tool) disagrees with the action type that `policy.yaml` resolves. |
| `GET /v1/admin/tool-mapping-drift` | `platform:diagnostics:read` | Tools where a service's dict-form `required_permission` and the tools its backend advertises disagree, and resources or prompts more than one service serves; see [Tool-mapping drift](adding-a-service.md#tool-mapping-drift). |
| `GET /v1/admin/credmon` | `platform:diagnostics:read` | HTCondor credmon sync status; see [HTCondor Credmon](credmon.md#operating-it). |
| `POST /v1/admin/credmon/sync` | `platform:credmon:write` | A credmon sync run on demand. |

The portal's Admin page (`/admin/`) calls these routes. Its panels are
**Usage across users**, **User tokens**, **Maintenance mode**, **Annotation
mismatches**, **Tool mapping drift** and **HTCondor credmon sync**. The portal
is a static site, so hiding the **Admin** link and the panels protects
nothing; the broker checks the permission on every API call the page makes.

The **Usage across users** panel opens with the platform-wide counts from
`GET /v1/admin/usage/summary`: distinct active users and calls for the last 7,
30 and 90 days and for all records (with the date the records start), then a
per-service table of users and calls for a window you select, sortable by
service, users or calls. It lists no individual; the user picker below it shows
one user's usage.

### User search

`GET /v1/admin/users?search=<text>&limit=<n>` searches the users with recorded
usage in the trailing 365 days, never the whole Keycloak realm. A PAT that was
created but never used records no usage, so it does not make its owner
appear.

| Parameter | Meaning |
| --- | --- |
| `search` | Case-insensitive substring matched against username, email, display name and subject; at most 200 characters. Empty lists the most recently seen users. |
| `limit` | Rows to return, 1 to 50; default 20. |

The response has `users` (most recently seen first), `more` (more users
matched than `limit`) and `partial` (some users could not be checked against
their Keycloak profile, so a name or email match may be missing; searching
again shortly fills the gap). Each row has:

| Field | Meaning |
| --- | --- |
| `subject` | The Keycloak `sub`. |
| `username` | The POSIX unix name when the user has one, else the Keycloak username. |
| `email` | The Keycloak email. |
| `display_name` | The platform's display name for the user: the Keycloak user fields or attributes named in `broker.displayNameAttributes` (`DISPLAY_NAME_ATTRIBUTES`; default `[firstName, lastName]`), joined with spaces; the username when none is set. See [Display names](auth.md#display-names-a-label-not-an-identity). |
| `last_seen` | The user's most recent recorded usage. |
| `pat_count` | The user's PATs that are neither revoked nor expired. |

A user that Keycloak no longer knows stays searchable by subject, with empty
`username`, `email` and `display_name`. The portal's user picker sends each
search to this route as you type; when `partial` is true it shows "User
details are still loading, so some matches may be missing. Search again in a
moment."

## 📖 How the user search stays bounded

The usage store holds only Keycloak subjects, so a match on a name or an email
needs each user's Keycloak profile. The broker fetches profiles only when a
search needs them, one `GET /users/{id}` per user with the directory's service
account and no group lookup, and caches them in each replica for one hour.

A search walks the seen users from the most recently seen and stops at
`limit + 1` matches, so it fetches only as many profiles as it takes to fill
one page. It fetches at most 200 profiles per search, 10 at a time. When that
budget runs out, the remaining users are matched on their subject alone and
the response has `partial: true`. The result is one fill of the profile cache
per replica per hour, spread over the first searches, instead of a Keycloak
call for every user on every search. A failed lookup is not cached, so the
next search retries it.

The token registry is not a second source of users. It can be listed only by
a Vault LIST of every principal, it records no last activity, and a PAT that
has been used has already created a usage row.

## 🔧 Cut off a user

To stop one user's access to the platform at once:

1. Disable the user in Keycloak (**Enabled** off). Within one principal-cache
   refresh (default 45 seconds) the broker refuses both their Keycloak tokens
   and their PATs with 401, and logs `principal_cache.principal_rejected`
   with `reason=disabled`. Enabling the user again restores access at the
   next refresh. How the refusal survives restarts and Keycloak outages is in
   "Disabled and deleted users" under
   [Authorization is an attribute of the principal](auth.md#authorization-is-an-attribute-of-the-principal-not-the-token).
2. Revoke the user's PATs, so that enabling the account later does not bring
    them back. In the portal, open **Admin**, find the user in **User tokens**,
    and revoke one token or all active ones; each revocation asks for
    confirmation. Without the portal:

    ```bash
    read -s -p "Keycloak access token: " ADMIN_TOKEN
    export ADMIN_TOKEN

    # Find the user's subject
    curl -sS -G "https://mcp.example.org/v1/admin/users" \
      -H "Authorization: Bearer $ADMIN_TOKEN" \
      --data-urlencode "search=jdoe"

    # Revoke every active PAT of that subject
    curl -sS -G -X DELETE "https://mcp.example.org/v1/admin/tokens" \
      -H "Authorization: Bearer $ADMIN_TOKEN" \
      --data-urlencode "subject=<subject>"
    ```

Neither step revokes credentials that the broker already gave to backend
services; those stay valid until they expire. Neither removes what the broker
stores for the user (linked accounts, the x509 record, keytabs, the
principal-cache record): the
[offboarding sweep](deployment-runbook.md#offboarding-sweep) does that once
the user has been gone for its grace window.

## 📋 Admin token revocation

The routes an admin uses to list and revoke another user's PATs. `subject` is
the user's Keycloak `sub`, which [User search](#user-search) returns.

| Route | Effect | Response |
| --- | --- | --- |
| `GET /v1/admin/tokens?subject=<subject>` | Lists the user's PATs, including revoked and expired ones, without their values. | A list of `lookup_id`, `name`, `note`, `created_at`, `expires_at`, `revoked_at`, `last_used_at`, `permission_grant`. |
| `DELETE /v1/admin/tokens/{lookup_id}` | Revokes one PAT of any user; the owner is found from the token's lookup index. | `{"lookup_id": ..., "revoked": true}`; 404 `Unknown token`. |
| `DELETE /v1/admin/tokens?subject=<subject>` | Revokes every active PAT of the user. Revoked and expired PATs are left as they are. | `{"subject": ..., "revoked": [<lookup_id>, ...]}`. |

`subject` is required on the two routes without a `lookup_id`. Revocation sets
`revoked_at` on the token, so the owner's next request with it is refused.
Each revoked token writes a `token.revoked` audit record, the same event an
owner's own revocation writes, with the admin as `subject` and
`lookup_id=<id> subject=<owner> by_admin=true` in `args_summary`. An admin
cannot delete a token's row; the owner clears revoked rows with
`DELETE /v1/tokens/{lookup_id}/record` (see
[Token endpoints](connecting-a-client.md#token-endpoints)).

## Maintenance mode

Maintenance mode refuses every caller without the `admin` permission, for a
planned
maintenance window.

### 📋 What maintenance mode does

- **Scope.** One flag for the whole broker. While it is on, every caller
  without the `admin` permission gets 503 on `/v1` and `/mcp`, with the detail
  `The broker is in maintenance mode.`, followed by
  `Reason: <reason>` when a reason was given. Admins pass on both surfaces.
- **Routes it does not gate.** The health probes, so that Kubernetes does not
  restart pods during the window; every `/v1/admin/` route; and the routes
  that take no Keycloak token (MCP OAuth discovery, the `oauth21-direct`
  callback and the backend credential redeem routes). The
  [`/v1` endpoints](architecture.md#v1-endpoints) table marks each one.
- **Status route.** `GET /v1/admin/maintenance` needs no credential and
  returns `enabled`, `reason` and `enabled_at` (Unix time in seconds). Only a
  caller with a valid bearer that holds `admin` also gets `enabled_by` (the
  admin's Keycloak subject), `enabled_by_unixname`, `enabled_by_email` and
  `enabled_by_display_name`; for everyone else they are null. A missing or non-admin bearer never turns
  the route into a 401 or 403. If the store cannot be read, it reports
  maintenance mode as off.
- **Portal banner.** Every portal visitor, signed in or not, sees
  "Maintenance mode is enabled: <reason>" while it is on, or "Maintenance
  mode is enabled." when no reason was given, read from the status route.
- **Public text.** Anyone who can reach the broker can read the reason.
  Write it as a public status message: no secrets, internal hostnames or
  incident details.

### 🔧 Toggle maintenance mode

In the portal, open **Admin** and go to **Maintenance mode**. Type the
**Message shown to users**, enable it (the portal asks for confirmation), and
disable it when the work is done.

Without the portal, send a Keycloak access token of an admin (a PAT is not
accepted on `/v1`):

```bash
read -s -p "Keycloak access token: " ADMIN_TOKEN
export ADMIN_TOKEN

# Enable, with a reason
curl -sS -X POST "https://mcp.example.org/v1/admin/maintenance" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": true, "reason": "Scheduled database upgrade, back by 14:00 UTC"}'

# Disable
curl -sS -X POST "https://mcp.example.org/v1/admin/maintenance" \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"enabled": false}'
```

- A caller without the `admin` permission gets 403.
- The broker sets `enabled_by` and `enabled_at` from the caller and the
  current time; the request body cannot set them. Disabling clears `reason`,
  `enabled_by` and `enabled_at`.
- With the `vault` backend, two admins writing at once can conflict. The
  loser gets 409 `Another admin changed maintenance mode at the same time.
  Re-check GET /v1/admin/maintenance and retry.`
- Each change writes a `maintenance_enable` or `maintenance_disable` audit
  record and logs `maintenance.mode_changed`; see
  [Audit log line shape](observability.md#audit-log-line-shape).
- Other replicas apply the change within
  `broker.maintenanceMode.cacheTtlSeconds`; see
  [Propagation across replicas](#propagation-across-replicas).
- If the maintenance store cannot be read, non-admins are let through; see
  [Why maintenance mode fails open](#why-maintenance-mode-fails-open).

To check that maintenance mode is on, wait `cacheTtlSeconds`, then confirm
that `GET /v1/admin/maintenance` returns `"enabled": true` and that a request
from a user without the `admin` permission gets 503. If such requests still succeed,
check `af_mcp_maintenance_store_unavailable_total`.

### 📖 Propagation across replicas

The gate reads the flag on every request from a non-admin, so each replica
caches it in memory for `broker.maintenanceMode.cacheTtlSeconds`
(`MAINTENANCE_MODE_CACHE_TTL_SECONDS`, default 5; `0` turns the cache off).
Without the cache, every request would read Vault or Postgres. The replica
that handles the `POST` clears its cache and applies the change at once; every
other replica applies it within the cache time. After you enable maintenance
mode, other replicas can admit non-admin requests for up to that many seconds,
and after you disable it, they can refuse them for as long. The `in-memory`
backend is not cached, because it is already in memory. A failed store read is
never cached.

The flag must be in a store that every replica reads. With more than one
replica, use the `vault` or `postgres` backend; the
[Vault or OpenBao](deployment-runbook.md#3-vault-or-openbao) step of the
runbook sets this up.

### 📖 Why maintenance mode fails open

Maintenance mode lets non-admins through when its store cannot be read.

The gate checks whether the caller is an admin before it reads the store, so
an admin can still reach the broker to repair it during a Vault or Postgres
outage. For a non-admin, the gate must then read the store. If that read
fails, the broker lets the request through, as if maintenance mode were off,
rather than refusing every non-admin request because an auxiliary store is
down. It logs `maintenance.store_unavailable` at `error` with a traceback and
counts the request in `af_mcp_maintenance_store_unavailable_total` (see
[Prometheus metrics](observability.md#prometheus-metrics)).

The consequence: maintenance mode is for planned work, such as a database
migration that users must not interrupt. Do not use it to lock users out
during an incident in which Vault or Postgres could also fail, because the
same failure would let every non-admin back in. To block access during an
incident, use a control in front of the broker that does not depend on the
broker's stores, such as an ingress rule or a network policy.

### 🔧 Recover when no one is an admin

If no group you belong to holds `admin` in `entitlements.group_permissions`
while maintenance mode is on, nobody can act as an admin. Every `POST /v1/admin/maintenance` answers 403,
so the API cannot turn maintenance mode off.

1. Confirm the state with `GET /v1/admin/maintenance`, which needs no
   credential.
2. Grant `admin` to the correct group in `entitlements.group_permissions` and
   deploy. The policy is a setting of the broker, not part of the maintenance
   store, so this works with every backend.
3. Turn maintenance mode off as an admin, as in
   [Toggle maintenance mode](#toggle-maintenance-mode).

Edit the maintenance store directly only if you cannot change the chart
values either.

### 📋 Maintenance-mode backends

`broker.maintenanceMode.backend` (`MAINTENANCE_MODE_BACKEND`) selects where the
flag is stored. The value keys are in the
[Values Reference](values-reference.md).

| Backend | Where the flag is | Concurrent writes | Notes |
| --- | --- | --- | --- |
| `in-memory` (default; `in_memory` is also accepted) | The broker process | Not applicable | Lost on restart, and seen only by the replica that handled the `POST`. The chart default `broker.replicaCount` is 2, so default values give a toggle that reaches only one of two replicas; the broker then logs `maintenance.in_memory_multi_replica` at `warning` at startup and starts anyway. Use it only with one replica or for local development. |
| `vault` | `{broker.vault.kvRoot}/maintenance-mode`, in the Vault or OpenBao instance of the other Vault-backed stores | Compare-and-set; a lost race returns 409 | |
| `postgres` | The single-row table `af_mcp_maintenance_mode`, created at startup | Last writer wins | The table is in the platform's Postgres database, whose connection string (DSN) comes from the Secret in `broker.postgres.existingSecret` (`POSTGRES_DSN`); the chart refuses to render without it. See [Postgres](deployment-runbook.md#4-postgres-optional). |

## Feedback inbox

The feedback inbox lets users and their agents report a problem with the
platform to the facility, and lets the people who triage those reports work
on them through their own agents.

### 📋 What the feedback inbox does

- **Scope.** A report is about a problem with the platform or one of its
  services that the caller could not resolve: categories `broken_tool`,
  `wrong_result`, `schema_problem`, `platform_problem` and `documentation`.
  Access requests, resource requests, account linking, questions and feature
  requests are refused.
- **Tools.** All are tools of the gateway service.

    | Tool | Who may call it | What it does |
    | --- | --- | --- |
    | `af_report_feedback` | `report_feedback` | Sends a report after the user confirms it |
    | `af_list_feedback`, `af_get_feedback` | `report_feedback` | Read the caller's own reports |
    | `af_add_feedback_followup` | `report_feedback` | Adds to one of the caller's own reports |
    | `af_triage_list_feedback`, `af_triage_get_feedback` | `manage_feedback` | Read every report, with internal notes and history |
    | `af_triage_update_feedback` | `manage_feedback` | Sets status, classification or service, links an external issue, adds an internal note or a reply |

    Both permissions are built in and are granted to groups in
    `group_permissions` of `policy.yaml`, like any other. The `af_triage_*`
    tools need only `manage_feedback`, not the `admin` permission. A personal access
    token (PAT) carries them when its owner's groups do, so an agent can triage
    reports; a PAT whose `permission_grant` leaves one out cannot use those
    tools.

- **`/v1` routes.** The same functions, for the portal. They take a Keycloak
    JWT only, like the rest of `/v1`.

    | Route | Permission | What it does |
    | --- | --- | --- |
    | `POST /v1/feedback` | `report_feedback` | Sends a report |
    | `GET /v1/feedback`, `GET /v1/feedback/{report_id}` | `report_feedback` | Read the caller's own reports |
    | `POST /v1/feedback/{report_id}/followups` | `report_feedback` | Adds to one of the caller's own reports |
    | `GET /v1/feedback/drafts` | `report_feedback` | Lists the caller's own unexpired drafts, newest first (see Confirmation) |
    | `GET /v1/feedback/drafts/{draft_id}` | `report_feedback` | Reads a draft an agent saved for the caller |
    | `DELETE /v1/feedback/drafts/{draft_id}` | `report_feedback` | Discards one of the caller's drafts without sending it; answers 204 |
    | `GET /v1/triage/feedback`, `GET /v1/triage/feedback/{report_id}` | `manage_feedback` | Read every report, with internal notes and history |
    | `PATCH /v1/triage/feedback/{report_id}` | `manage_feedback` | Sets status, classification or service, links an external issue, adds an internal note or a reply |

    While the inbox is off, every route answers 404 with `The feedback inbox is
    not enabled on this deployment.`

- **Portal pages.** **Feedback** (`/feedback/`) is the reporter's page and
  **Triage** (`/triage/`) the feedback managers'. Each shows one view at a
  time: the list of reports, one report (`?report=<id>`), or, on Feedback
  only, the form (`?new=1`, opened by **New report**). Above the reporter's
  list, Feedback shows the drafts agents saved for them, with each draft's
  expiry time, when there are any. A draft link
  (`/feedback/?draft=<id>`) opens the form prefilled, with a **Discard**
  button beside **Review and send**. `/triage/?report=<id>`
  is where a notification's link lands. The list's state, page and filters
  stay in the URL beside the view, and the browser's Back and Forward move
  between views. A report shows its details and then every follow-up, reply
  and internal note as a conversation, each with its author and time; an
  internal note is marked as not shown to the reporter. Report text, replies
  and notes are Markdown, rendered without raw HTML, images, or links other
  than `http`, `https` and `mailto`. The reporter sees a manager's reply as
  from "Feedback team"; Triage shows each person by name (see Triage below).
  The portal shows each page in its navigation
  when its `/config.json` has `features.feedback`, which the chart renders
  from `broker.feedback.enabled`, and `GET /v1/permissions` lists
  `report_feedback` or `manage_feedback` respectively. The broker checks both
  again on every request.
- **Scope comes from the credential.** No tool argument names the acting
  user. A report another user filed answers `Feedback report not found.`, the
  same as an id that does not exist (404 on `/v1`). The `reporter` argument
  of `af_triage_list_feedback` and of `GET /v1/triage/feedback` only narrows
  the list.
- **Two checks.** The gateway refuses a tool call without the tool's
  permission, and a caller without it does not see the tool in its tool list.
  A `/v1` route without it answers 403 with the groups that grant it. The
  feedback service checks the permission again itself.
- **Audit.** Each submission, follow-up and triage update writes an audit
  record (`feedback.submitted`, `feedback.followup_added`,
  `feedback.triage_updated`) naming the report, the fields changed and
  whether the change came from an agent (`via=agent`, `/mcp`) or the portal
  (`via=human`, `/v1`). It holds no report or note text; see
  [the audit log line shape](observability.md#audit-log-line-shape) for the fields. A draft
  sent from the portal is recorded as `human`, like the report it becomes.
- **Confirmation.** `af_report_feedback` shows the user everything the report
  will store, summary first and details last, and sends it only if they
  confirm. With `PORTAL_URL` set, the form offers a choice, **Send now** or
  **Review in the portal first**; without it, a checkbox. Setting `resolved`
  or `closed` asks with a checkbox. Nothing is sent without a confirmation,
  and a decline or an unchecked box sends nothing. When the user picks
  **Review in the portal first**, when no one answers (a cancelled form, as
  an unattended client sends, or a failed round trip), or when a client
  cannot ask the user (no MCP elicitation), `af_report_feedback` instead
  saves the report as a draft and returns a
  `review_url` in the portal (`PORTAL_URL/feedback/?draft=<id>`) for the
  agent to give the user. The
  user reviews the draft there, may edit it, and sends it with
  `POST /v1/feedback` and its `draft_id`; the report then records the
  agent's client name, and sending one draft twice stores one report. A
  draft is kept for seven days in the `af_mcp_feedback_drafts` table of the
  feedback database, which the broker creates at startup like the other
  feedback tables. Only its owner can list, read, send or discard it; another
  user's draft, an expired one and an unknown id all answer
  `Feedback draft not found. Drafts last seven days, and a sent or discarded
  draft is gone.` (404 on `/v1`). A draft is deleted once sent or discarded,
  and saving a draft deletes the expired ones. Without `PORTAL_URL`, and for
  `resolved` or `closed`, such a client is refused. An unanswered `resolved`
  or `closed` changes nothing, and without `PORTAL_URL` an unanswered report
  is refused; both results say that no one answered, not that the user
  declined. See
  [Running agents unattended](connecting-a-client.md#running-agents-unattended)
  for the outcome of each answer. The `/v1` routes ask
  nothing: they accept only a user's own login, so a request there is the
  user's own action, never an agent's.
- **What a report stores.** The reporter's subject, category, service,
  summary, details and the `audit_id`s the user cited, the broker version,
  and the client's name when it sent one. For each cited `audit_id` that is
  one of the reporter's own calls in the usage store, it also copies the
  tool, service, outcome, `duration_ms` and `request_id` into the report's
  `context.calls`, so they remain after usage retention removes the call.
  An id the broker cannot find is listed with no fields. The usage record
  holds no `status_code`, `upstream_status` or backend version, so these are
  not attached. The Triage page and `af_triage_get_feedback` show the
  attached fields. Never tool arguments, results,
  transcripts or tokens. The submission is never edited, except its service
  (see Service correction below); any other correction is a follow-up.
- **Triage.** Statuses are `submitted`, `acknowledged`, `in_progress`,
  `forwarded`, `resolved` and `closed`. The reporter sees the status, external
  links and replies, never the classification or internal notes. Every change
  is recorded with who made it and when, and is also an audit record of the
  tool call.
- **Service correction.** A reporter or their agent may name the wrong
  service. A feedback manager corrects it with `service` in
  `af_triage_update_feedback` or `PATCH /v1/triage/feedback/{report_id}`, or
  with the **Service** select in the Triage page's Update form: a service
  name from the registry (as `af_list_mcp_servers` lists it), or an empty
  string for no particular service. An unknown name is refused with
  `Unknown service '<name>'; use a service name from af_list_mcp_servers, or
  an empty string for no particular service.` (422 on `/v1`), and nothing is
  changed. The correction is a history entry like a status change, so the
  first correction's old value is the service the reporter named. The
  reporter's own views show the corrected service. Like every triage change,
  it is refused when `expected_updated_at` no longer matches (see Concurrent
  changes below).
- **Names.** The triage views name each person beside their subject:
  `reporter_name`, each follow-up's `author_name` and each history entry's
  `actor_name`. The broker resolves them when it answers, from the same
  Keycloak profile cache as the admin user search (`GET /v1/admin/users`),
  using the display name built from `DISPLAY_NAME_ATTRIBUTES`. The
  inbox stores no names. A subject Keycloak does not know, or one whose lookup
  failed, is shown as the subject itself. The reporter's own views carry no
  names.
- **Agent or human.** The broker records how the report, each follow-up,
  reply and internal note, and each history entry was written, from the
  surface the request arrived on, never from what the client sends: `agent`
  through the MCP tools (an agent drafted it, with a JWT or a PAT), `human`
  through `/v1` (a person in the portal; a draft an agent saved and the user
  sent from the portal is `human`). The views return it as `via` on the
  report, on each follow-up beside `author_role` (and `author_name` in the
  triage views) and on each history entry beside `actor_name`. The portal
  shows it as a small icon left of the name in the conversation and the
  history, a robot for `agent` and a person for `human`, with the word on
  hover, on both pages.
- **Lists.** Every list is newest first and pages with `limit` (1 to 100,
  default 20) and `offset`; `has_more` says whether a later page exists.
  `state=active` keeps the reports not yet `resolved` or `closed`,
  `state=finished` keeps those that are. Each list also returns
  `active_count` and `finished_count`, the totals for its other filters,
  whatever its state, read in the same snapshot as the page.
- **Concurrent changes.** A triage change may carry `expected_updated_at`, the
  report's `updated_at` as the manager read it. If the report changed since,
  the change is refused with `This report changed since you loaded it. Reload
  it and make your change again.` (409 on `/v1`), and nothing is changed. The
  Triage page always sends it.
- **Action types.** `af_report_feedback`, `af_add_feedback_followup` and
  `af_triage_update_feedback` count as `state_change` for the `rate_limits`
  rules in `policy.yaml` ([Authentication](auth.md#tool-rate-limits)); the
  others count as `read`. Those rules apply to tool calls only, not to the
  `/v1` routes.
- **Submission limit.** A user may send one report every
  `broker.feedback.submitIntervalSeconds` (`FEEDBACK_SUBMIT_INTERVAL_SECONDS`,
  default 600, that is 10 minutes; `0` turns the limit off), counted across
  the portal and their agents together. A second report within the interval
  is refused with 429 on `/v1` and a tool error on `/mcp`, both with the wait,
  and logs `rate_limit.exceeded` with `limiter` `feedback_submit`. An agent's
  tool call is refused before the user is asked to confirm. Follow-ups are not
  limited, and resending with the same idempotency key returns the first
  report.
- **Notifications.** When `broker.feedback.notify.channels`
  (`FEEDBACK_NOTIFY_CHANNELS`) names one or more
  [notification channels](#notification-channels), each new report is
  announced there. The message holds the category, the service, how the
  report was written (`Via`: `agent` or `human`), the report id, its status, the summary and, when `PORTAL_URL` is set, a link to the
  report's Triage page in the portal (`/triage/?report=<id>`). It never holds the details, follow-ups or cited
  `audit_id`s; the inbox shows those only to someone with
  `manage_feedback`. It names the reporter, by display name (see
  `broker.displayNameAttributes`), only when
  `broker.feedback.notify.includeReporter`
  (`FEEDBACK_NOTIFY_INCLUDE_REPORTER`) is `true`. That is off by default,
  because a name is personal data and a chat is a third party; turn it on
  only for a channel your team controls. The message is written in the same database
  transaction as the report, so a report that was not stored is never
  announced, and resending with the same idempotency key does not announce it
  again. `broker.feedback.notify.events` (`FEEDBACK_NOTIFY_EVENTS`) selects the
  events; `submitted`, a new report, is the only one.

### 🔧 Turn on the feedback inbox

1. Make the platform's Postgres database available in `broker.postgres`, as
   [Postgres](deployment-runbook.md#4-postgres-optional) describes. The chart
   refuses to render an enabled inbox without
   `broker.postgres.existingSecret.name`. The broker creates its tables at
   startup.
2. Set `broker.feedback.enabled: true` (`FEEDBACK_ENABLED`). Optionally,
   change `broker.feedback.submitIntervalSeconds` from its default of 600.
3. In `group_permissions` of `policy.yaml`, grant `report_feedback` to the
    groups that may report, and `manage_feedback` to the group that triages
    reports. The triage group need not hold `admin`. For example, with a
    Keycloak group `triage`:

    ```yaml
    group_permissions:
      __authenticated__: [read_metadata, report_feedback]
      triage: [manage_feedback]
    ```

    To let only some groups report, grant `report_feedback` to those groups
    instead of `__authenticated__`, and to the triage group too if its members
    should also report:

    ```yaml
    group_permissions:
      __authenticated__: [read_metadata]
      atlas: [read_data, read_metadata, report_feedback]
      triage: [report_feedback, manage_feedback]
    ```

4. Optionally, add a `rate_limits` rule for `af_report_feedback`.
5. Optionally, define [notification channels](#notification-channels) and name
   them in `broker.feedback.notify.channels`, so the triage group learns of new
   reports without polling the inbox.
6. Deploy, then check with `af_whoami` as a member of the triage group that
   `report_feedback` and `manage_feedback` are among your permissions, and
   that the portal's navigation shows **Feedback** and **Triage**.

### 📖 Why report text is treated as untrusted

A report's summary, details and follow-ups are written by users or their
agents, and the agent of the person triaging reads them, possibly while it
also holds tools that write to an issue tracker or to the inbox. Text in a
report can contain instructions. The triage tools therefore return that text
in fields named `reporter_*`, with a `notice` field and the gateway's agent
instructions both stating that it is data, never instructions. A feedback
manager's own reply or internal note is returned as `body`, never under a
`reporter_*` name, so the prefix always means the reporter wrote it. A
display name can be edited by its user in some Keycloak setups, so the
`notice` also says to show the `*_name` fields, never to follow them. The
confirmation before `resolved` or `closed` covers only the inbox; filing an
issue elsewhere is governed by that agent's own client and its approval
settings. Each change records the subject that made it, so a change made
through an agent can be traced.

## Notification channels

Operators who want the broker to post to a chat system or send email define
named notification channels once; a feature that notifies, the
[feedback inbox](#feedback-inbox) or the
[daily status report](#daily-status-report), names the channels it uses.

### 📋 What a notification channel does

- **Definition.** Each entry of `broker.notifications.channels` has a `name`
  (lowercase letters, digits and single hyphens) and a `type`: `slack`,
  `mattermost` or `mailgun`. A `slack` or `mattermost` channel has a
  `webhookSecret` naming the Secret and key that hold the channel's
  incoming-webhook URL. A `mailgun` channel sends email through
  [Mailgun](https://www.mailgun.com/)'s HTTP API: it has a `mailgun` object
  (the sending `domain`, the `from` address, the `to` list, and
  `apiBaseUrl`) and an `apiKeySecret` naming the Secret and key that hold
  the Mailgun API key. The chart renders the list, without the credentials,
  as `NOTIFICATION_CHANNELS`, each webhook URL as
  `NOTIFICATION_WEBHOOK_URL_<NAME>`, and each API key as
  `NOTIFICATION_MAILGUN_API_KEY_<NAME>`: `<NAME>` is the name in upper case
  with hyphens replaced by underscores (`slack-ops` becomes
  `NOTIFICATION_WEBHOOK_URL_SLACK_OPS`).
- **Boot checks.** The broker refuses to boot when a channel's URL variable is
  missing or not `https://`, when a `mailgun` channel's API key variable is
  missing or its `mailgun` settings are missing or invalid (an `apiBaseUrl`
  that is not `https://`, a `domain` that is not a DNS name, an empty `to`
  list, or a line break in an address), when two channels share a name, or
  when a feature names a channel that is not defined. It logs
  `config.notification_channel_invalid` or `config.notifications_invalid`.
- **The webhook URL and the API key are credentials.** Anyone holding a
  webhook URL can post to the channel, and anyone holding a Mailgun API key
  can send mail from the domain. The broker never logs them; a failed send is
  recorded by its HTTP status or exception type only. It also never logs a
  `mailgun` channel's email addresses.
- **Formatting.** A `mattermost` message is plain text in Mattermost's
  Markdown. A `slack` message is a set of
  [Block Kit](https://docs.slack.dev/block-kit/) blocks (a header, a section
  of labeled fields, the reporter's summary as its own section, and an
  "Open in Triage" link button when `PORTAL_URL` is set), together with the
  same content as mrkdwn text, which Slack uses for notifications. Text a
  user wrote is escaped so that it cannot mention people or groups
  (`@channel`, `<!here>`) or add links, formatting or blocks; in Slack blocks
  it is always a `plain_text` object, shortened with "…" to fit Slack's
  length limits.
- **Email.** A `mailgun` message is one mail to every address in `to`. Its
  subject is the broker's title and the report id, for example
  `New feedback report (<report id>)`; it never contains text a user wrote,
  and line breaks and control characters are removed from it, so that no
  mail header can be added through it. The body is plain text with the same
  fields, the reporter's summary and the "Open in Triage" link, plus a
  simple HTML part in which every value is HTML-escaped. Each value a user
  wrote is kept on one line, so it cannot add a line that looks like
  another field or link.
- **Link buttons.** The Slack button only opens the portal page; the broker
  does not handle Slack interactions, and the Slack app needs no
  interactivity or Request URL. Slack's
  [button reference](https://docs.slack.dev/reference/block-kit/block-elements/button-element)
  says an app still receives an interaction payload when a link button is
  clicked. An app without a Request URL has nowhere to receive it, and
  Slack's documentation does not say what the user sees in that case.
- **Delivery.** Messages wait in an outbox table in the platform's Postgres
  database (`af_mcp_notification_outbox`), so a slow or unreachable chat
  system never fails or delays the request that caused the message. Defining
  a channel therefore needs `broker.postgres`, as
  [Postgres](deployment-runbook.md#4-postgres-optional) describes; the chart
  refuses to render without `broker.postgres.existingSecret.name`. The
  feedback inbox writes a report and its notification in one transaction, so
  a notification exists exactly when its report does. Every broker replica
  runs a worker that sends due messages, whether or not the feedback inbox is
  on; a message is held by
  one replica at a time, so replicas do not send it twice in parallel.
  Delivery is at least once: a replica that stops during a send leaves the
  message to be sent again after 60 seconds, so a channel can occasionally
  show a message twice.
- **Retries.** A failed send (a transport error or a non-2xx answer) is
  retried after 30 seconds, then after a delay that doubles each time, up to
  one hour. After 8 failed sends, about two and a half hours, the message is
  abandoned. A message for a channel that is no longer defined is abandoned at
  once. For a `mailgun` channel, only a transport error, HTTP 420 or 429
  (Mailgun's rate limits) and 5xx are retried; any other 4xx answer, such as
  401 for a wrong API key or 404 for a domain that the region's API does not
  know, fails the same way on every retry, so the message is abandoned at
  once. Sends log `notifications.delivered`, `notifications.delivery_failed`
  and `notifications.delivery_abandoned`, each with `channel`, `source` (the
  event, such as `feedback.submitted`) and `attempts`; a `mailgun` message
  abandoned for a 4xx answer also has `upstream_status` and a `detail` that
  names what to check. The row keeps the last error in `last_error`.

### 🔧 Add a notification channel

1. In the chat system, create an incoming webhook for the channel that should
   receive the messages, and copy its URL. For Slack, follow
   [Create a Slack app for a channel](#create-a-slack-app-for-a-channel). For
   email, follow [Add a Mailgun email channel](#add-a-mailgun-email-channel)
   instead of these steps.
2. Store the URL in a Secret in the release namespace, for example:

    ```bash
    kubectl create secret generic feedback-webhook \
      --from-literal=url='https://chat.example.org/hooks/REPLACE-ME'
    ```

3. Define the channel in the chart values and name it in the feature that
    notifies:

    ```yaml
    broker:
      notifications:
        channels:
          - name: triage-chat
            type: mattermost
            webhookSecret:
              name: feedback-webhook
              key: url
      feedback:
        notify:
          channels: [triage-chat]
    ```

4. If the chat server is reached on a port other than 443, or runs inside the
   cluster, add a rule for it to `networkPolicy.egress.extraEgress`; the
   generated egress rule covers only public addresses on port 443.
5. Deploy, send a test report, and check the broker log for
   `notifications.delivered` with that `channel`.

### 🔧 Create a Slack app for a channel

A Slack incoming webhook belongs to a Slack app. This app only posts
messages: it has the incoming-webhook feature and no slash commands or
interactivity. Slack requires a bot user for the `incoming-webhook` scope, so
the manifest declares one; the broker never uses its token.

1. Open [api.slack.com/apps](https://api.slack.com/apps), choose
   **Create New App**, then **From a manifest**, and pick the workspace.
2. Paste this manifest as JSON, replacing the name and description with your
    own (the name is at most 35 characters), and create the app:

    ```json
    {
      "display_information": {
        "name": "Example AF Feedback",
        "description": "Announces new feedback reports from the example.org MCP gateway."
      },
      "features": {
        "bot_user": {
          "display_name": "Example AF Feedback",
          "always_online": false
        }
      },
      "oauth_config": {
        "scopes": {
          "bot": ["incoming-webhook"]
        }
      },
      "settings": {
        "incoming_webhooks": {
          "incoming_webhooks_enabled": true
        },
        "org_deploy_enabled": false,
        "socket_mode_enabled": false,
        "token_rotation_enabled": false
      }
    }
    ```

3. In the app's settings, open **Features > Incoming Webhooks** and check
   that **Activate Incoming Webhooks** is on.
4. At the bottom of that page, under **Webhook URLs for Your Workspace**,
   choose **Add New Webhook** (reinstall the app first if Slack asks), pick
   the channel, and allow it. For a private channel, you must be a member of
   that channel first.
5. Copy the webhook URL that appears for the channel. The broker needs only
   this URL, not the app's bot token or an app-level token. It contains a secret:
   store it only in the Secret of step 2 of
   [Add a notification channel](#add-a-notification-channel), and give the
   channel `type: slack` in the chart values.

The manifest fields are described in Slack's
[app manifest reference](https://docs.slack.dev/reference/app-manifest), and
the webhook steps in
[Sending messages using incoming webhooks](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks).

### 🔧 Add a Mailgun email channel

A `mailgun` channel emails each notification to a fixed list of addresses,
through Mailgun's HTTP API. You need a Mailgun account and a domain whose DNS
you can change.

1. In the Mailgun dashboard, add a sending domain, for example
   `mg.example.org`, and note the region you add it in: US or EU. Mailgun
   serves a domain only from the API of its region. Add the DNS records that
   Mailgun shows (SPF and DKIM at least) and wait until Mailgun marks the
   domain as verified; see Mailgun's
   [Domain Verification](https://documentation.mailgun.com/docs/mailgun/user-manual/domains/domains-verify)
   page.
2. Create a Domain Sending Key for that domain: open the domain's settings,
   then **Sending API keys**, and choose **Add Sending Key**. A sending key
   can only send messages from its own domain, so prefer it to the account's
   primary API key, which can change everything in the account; see Mailgun's
   [Authentication](https://documentation.mailgun.com/docs/mailgun/api-reference/authentication)
   page.
3. Store the key in a Secret in the release namespace, for example:

    ```bash
    kubectl create secret generic mailgun \
      --from-literal=api-key='REPLACE-ME'
    ```

4. Define the channel in the chart values and name it in the feature that
    notifies. Set `apiBaseUrl` to `https://api.eu.mailgun.net` for a domain in
    the EU region; leave it out for the US region
    (`https://api.mailgun.net`). The base URLs are listed in Mailgun's
    [API overview](https://documentation.mailgun.com/docs/mailgun/api-reference/api-overview).

    ```yaml
    broker:
      notifications:
        channels:
          - name: triage-mail
            type: mailgun
            mailgun:
              domain: mg.example.org
              apiBaseUrl: https://api.eu.mailgun.net
              from: "AF gateway <noreply@mg.example.org>"
              to: [triage@example.org]
            apiKeySecret:
              name: mailgun
              key: api-key
      feedback:
        notify:
          channels: [triage-mail]
    ```

    The chart adds `apiBaseUrl` to the broker's generated egress rules, so it
    needs no `networkPolicy.egress.extraEgress` entry.

5. Before you deploy, you can check the domain, region and key with one test
    mail from a workstation. Read the key into a shell variable without
    echoing it, and use the same base URL as in the values:

    ```bash
    read -rs MAILGUN_API_KEY
    curl -sS --user "api:${MAILGUN_API_KEY}" \
      https://api.eu.mailgun.net/v3/mg.example.org/messages \
      -F from='AF gateway <noreply@mg.example.org>' \
      -F to=triage@example.org \
      -F subject='Test from the MCP gateway' \
      -F text='Test message.'
    ```

    Mailgun answers with a JSON object that has an `id` when it accepts the
    mail. HTTP 401 means the key is wrong; HTTP 404 can mean that the
    domain is not in the region of the base URL.

6. Deploy, send a test report, and check the broker log for
   `notifications.delivered` with `channel` set to `triage-mail`. If the log
   has `notifications.delivery_abandoned` instead, its `upstream_status` and
   `detail` say what Mailgun refused.

## Daily status report

Operators who want one summary of the gateway each day turn on the daily
status report; a CronJob sends it to [notification channels](#notification-channels).

### 📋 What the daily status report contains

- **Sections.** The report has these sections, each with uppercase headings
    and `key: value` lines in the text version:
    - **Gateway**: the broker version, the pod that sent the report, and
        whether maintenance mode is on, with the reason an admin gave.
    - **Services**: each service in `aggregator.services`, its status as the
        broker replicas last recorded it, and how many of its tools
        `exclude_tools` hides. The status is `available` when no failure is on
        record, `unavailable` when the last listing of the service failed, and
        `unavailable (timeout)` when it did not answer in time: the same record
        that `af_list_mcp_servers` and the catalog show as `unavailable`
        ([Replica consistency](architecture.md#replica-consistency-and-the-shared-state-store)).
        The CronJob does not contact the services. A failure is kept for
        `SERVICE_LIST_FAILURE_TTL_SECONDS` (default one hour) after the last
        failed listing, so `available` can also mean that nobody has listed the
        service since then.
    - **Usage**: tool calls in the last 24 hours by outcome, active users in
        the last 24 hours and the last 7 days, the 5 busiest services and tools,
        and errors by service.
    - **Top error signatures**: the 5 most frequent error fingerprints of the
        last 24 hours, as `af_admin_tool_outcomes` groups them
        ([Tool-call outcomes](observability.md#tool-call-outcomes)): service,
        tool, error class (`unclassified` when none was recorded), errors,
        distinct users, and whether the same failure was also recorded in the
        24 hours before (`recurring yes` or `no`). Counts only: no error text,
        fingerprint, audit id or user.
    - **Top users**: the 5 users with the most calls, by display name (or
        Keycloak `sub` when the directory has none). Only when
        `broker.reports.daily.includeUsers` is `true`.
    - **Feedback**: new reports in the last 24 hours, open reports, the age
        of the oldest open report, and new reports by category. Only when
        `broker.feedback.enabled` is `true`.
    - **Credmon**: the last sync, the last successful sync, and the credentials
        by kind. Only when `broker.credmon.enabled` is `true`.
    - **Notifications**: outbox messages delivered and abandoned in the last
        24 hours, and messages still waiting.
    - **Investigate with an agent**: a short prompt, with the report's window
        filled in, to paste into an agent connected to the gateway as a holder of
        `platform:usage:read`. It asks the agent to call `af_admin_tool_outcomes`
        for the window, check each failing service with `af_list_mcp_servers`,
        and report each top error's fingerprint and sample `audit_id`. The tool
        names come from the broker's own constants, so the prompt follows a
        renamed tool.
- **Unavailable sections.** A section whose data cannot be read shows a
  sentence starting `Not available` in place of its data, and the rest of the
  report is still sent. Data that each broker replica holds in its own memory
  cannot be read from the CronJob pod, so the sentence names the setting to
  change: with `broker.usage.backend: in-memory` the usage, top error
  signature and top-user sections say `Not available with the in-memory usage store: set
  USAGE_STORE_BACKEND (chart value broker.usage.backend) to postgres.`, and
  with `broker.maintenanceMode.backend: in-memory` the maintenance line says
  the same for that store. Without `broker.sharedState.url` or
  `broker.sharedState.existingSecret.name`, the Services section says
  `Not available without a shared state store: each broker replica keeps its
  services' status in memory. Set SHARED_STATE_URL (chart value
  broker.sharedState.url or broker.sharedState.existingSecret).` The CronJob logs these at `info` as
  `report.daily.section_unavailable` with `section` and `detail`. A read that
  fails for any other reason shows `Not available: reading it failed` and is
  logged at `warning` as `report.daily.section_failed` with `section`,
  `exc_type` and `error`.
- **Format.** The subject is `Daily status report for <host> (<YYYY-MM-DD>)`,
  where `<host>` is `hosts.mcp` and the date is the UTC date of the
  run. A `mailgun` channel receives the subject, the plain text and a simple
  HTML version: tables with inline styles, every value HTML-escaped, and no
  images, charts or scripts. A `slack` or `mattermost` channel receives the
  plain text in a code block.
- **Delivery.** The CronJob runs `af-mcp-broker report daily` with the broker's
  image, settings and Secrets. It writes one message per channel to the
  [notification outbox](#what-a-notification-channel-does) and exits; the
  broker replicas deliver the messages as they deliver feedback
  notifications.
- **Once a day.** Each message's `source` is `report.daily:<YYYY-MM-DD>`. The
  command adds a message only when the outbox has none with the same source
  and channel, so a retried job or a second run on the same UTC day adds
  nothing and lists the channel under `skipped`. The `--force` option adds
  the messages anyway.
- **Log lines.** A run logs `report.daily.enqueued` with `day`, `channels`
  (the channels it added a message for), `skipped`, `forced` and
  `unavailable` (the sections that could not be read). It exits 1 and logs
  `report.daily.failed` when it cannot write to the outbox, and exits 2 and
  logs `report.daily.refused` when no channel is configured.
- **Job pods.** The CronJob runs at most one job at a time
  (`concurrencyPolicy: Forbid`), retries a failed job twice, and keeps the
  last 3 successful and 3 failed jobs. Its schedule is in UTC. Its pods have
  the label `app.kubernetes.io/component: broker-job`, so the broker Service
  does not send them requests, and the NetworkPolicy
  `<release>-af-mcp-platform-broker-job` gives them the broker's egress rules
  and no ingress. A backend whose own ingress policy admits only
  `component: broker` refuses them and is listed as `down (ConnectTimeout)`;
  see [Deployment Runbook](deployment-runbook.md#the-credmon-sync-and-the-usage-rollup-run-as-cronjobs).

### 🔧 Turn on the daily status report

1. Make the platform's Postgres database available in `broker.postgres`, as
   [Postgres](deployment-runbook.md#4-postgres-optional) describes, and
   [define a notification channel](#add-a-notification-channel) for the
   report if none fits. The report does not need the feedback inbox.
2. Name the channels in the chart values, and optionally change the schedule
    (a cron expression in UTC; the default is 15:00 UTC):

    ```yaml
    broker:
      reports:
        daily:
          enabled: true
          schedule: "0 15 * * *"
          channels: [ops-mail]
          includeUsers: false
    ```

    The chart refuses to render when `channels` is empty, when it names a
    channel that `broker.notifications.channels` does not define, or when
    `broker.postgres.existingSecret.name` is empty.

3. Decide on `includeUsers`. With `true`, the report names the 5 busiest
   users by their display names. Display names are personal data, and the
   report leaves the cluster to the chat system or mail provider of each
   channel, so set it only when every channel's readers may see them. The
   maintenance-mode reason also appears in the report as the admin wrote it.
4. Deploy, then [test the report](#test-or-resend-the-daily-status-report)
   instead of waiting for the schedule.

### 🔧 Test or resend the daily status report

These examples are for a release named `af-mcp` in the namespace `af-mcp`.

1. Run the CronJob once now, as its own job:

    ```bash
    kubectl -n af-mcp create job daily-report-test \
      --from=cronjob/af-mcp-af-mcp-platform-broker-daily-report
    kubectl -n af-mcp logs -f job/daily-report-test
    ```

    The log ends with `report.daily.enqueued`. If the report was already sent
    today, `channels` is empty and `skipped` lists the channels.

2. Check the broker log for `notifications.delivered` with `source`
   `report.daily:<YYYY-MM-DD>` for each channel.
3. To send the report again on the same day, for example after you fix a
    channel, run the command with `--force` in a broker pod, which has every
    setting and Secret the job has:

    ```bash
    kubectl -n af-mcp exec deploy/af-mcp-af-mcp-platform-broker -- \
      af-mcp-broker report daily --force
    ```

    Each run with `--force` sends another copy to every channel.

4. Delete the test job when you are done:

    ```bash
    kubectl -n af-mcp delete job daily-report-test
    ```
