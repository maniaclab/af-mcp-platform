# Connecting a Client

This page is for researchers who use an analysis facility (AF) that runs this
gateway. It explains how to connect a Model Context Protocol (MCP) client,
such as Claude or Claude Code, and how to read the errors the gateway returns.
It assumes no knowledge of how your facility deployed the gateway.

Go directly to the part you need:

- First connection: [Before you start](#before-you-start), then your client
  under [Connect your client](#connect-your-client).
- A tool is missing or a call failed:
  [Diagnose a failed call](#diagnose-a-failed-call).
- A problem that troubleshooting did not fix:
  [Report a problem with the platform](#report-a-problem-with-the-platform).
- A token for a script or a CI job:
  [Personal access tokens](#personal-access-tokens).
- An agent that runs with no one to answer its questions:
  [Running agents unattended](#running-agents-unattended).
- Your limits and usage: [Your rate limits](#your-rate-limits) and
  [Your usage](#your-usage).

The examples use the placeholder hosts `https://mcp.example.org` (the gateway)
and `https://mcp-portal.example.org` (the portal). Use your facility's hosts
instead; the portal's Overview page shows your gateway address under
"Connect to this endpoint".

## 📋 Before you start

A tool call succeeds only when all three of these are true:

1. **You can sign in to the gateway.** You need an account that your
   facility's login accepts (the same login the portal uses), and your
   facility may limit the gateway to members of some groups. If you are not
   a member, every request is refused with a message that names the groups to
   ask for (see [Errors you'll see](#errors-youll-see)).
2. **Your groups grant the permission the service requires.** The facility
   maps groups to permissions; each service requires one. The gateway reads
   your groups from the facility's user directory and refreshes them
   periodically, so a group change takes effect after a short delay without
   a new sign-in. Tools of a service you lack the permission for do not
   appear in your client at all.
3. **You have linked the identities the service needs.** Some services act
   with your own credential for another system: an account at an external
   service, a grid certificate, or a Kerberos login. Link each of these once
   on the portal's Identities page. Until you do, the tools are visible but a
   call fails with a "not linked" error.

## 📖 How your client signs in

Your client presents a credential on every request. That credential says only
who you are. The credentials a service needs, such as your account at an
external service or your grid certificate, are a separate matter: you link
them once on the portal's Identities page, and the gateway uses them on your
behalf. Your client never holds them.

There are two ways to get the client's credential:

- **OAuth discovery (recommended).** OAuth is the standard browser sign-in
  that lets an application act for you. A client that supports
  [MCP authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization)
  needs only the gateway address. On its first request the gateway answers
  "401 Unauthorized" and describes its own sign-in endpoints; the client opens
  your browser at the portal, where you sign in and approve the client, and
  the client stores the result itself.
- **A personal access token (PAT).** A PAT is a long-lived token that the
  gateway issues to you, of the form `mcp_pat_…`. You create it on the
  portal's Tokens page or from the command line and paste it into the client's
  configuration. Use it for scripts, continuous integration (CI) jobs, and
  clients that cannot open a browser. The gateway shows the token value
  exactly once, when you create it; if you lose it, revoke it and create a new
  one.

OAuth discovery also produces a PAT, stored by the client. Both kinds appear in
the portal's Tokens page, expire after 90 days unless your facility changed
that default, and can be revoked there.

### 📖 What you approve when a client signs in

This section is for users connecting a client through OAuth discovery. Before
the client receives anything, the portal's **Authorize** page shows which
client is asking, as the web address it identifies itself with (its
`client_id`) and that address's host, the name the client gives itself, and
where your browser returns afterwards. A name can be chosen by anyone; the
`client_id` host is what identifies the client. If you did not just start a
sign-in in an MCP client, or you do not recognize the client, choose **Deny**.

To approve, choose the permissions the client may use (only ones you hold)
and how many days its token lasts (at most the default lifetime). The client
receives a PAT restricted to those permissions, as described in
[Restrict a token to some permissions](#restrict-a-token-to-some-permissions).
You can also name the token and add a note, for example the project or
computer the session runs on, so you can tell several sessions of the same
client apart on the Tokens page. The name must differ from the names of your
other live tokens; left empty, the token gets a generated name.
The portal remembers your choice for the next sign-in of the same client.
Your facility may allow only some clients to sign in this way.

To disconnect a client, revoke it on the portal. That removes your approval
and revokes every token it received; a single token can also be revoked on
the Tokens page.

## Connect your client

Each client below uses OAuth discovery first and a PAT as the fallback.

### 🔧 Claude (Claude.ai, Claude Desktop)

1. Open the custom connector dialog:
    - On a Free, Pro, Max, or Ultra plan: **Customize > Connectors > Add >
        Add custom connector**.
    - On a Team or Enterprise plan, an organization Owner adds the connector
        for the whole organization under **Organization settings > Connectors >
        Add > Custom > Web**. If you are not an Owner, ask one.
2. Enter the server URL `https://mcp.example.org/mcp/`, with the trailing
   slash.
3. Click **Add**, then enable the connector for your conversation from the
   "+" button's Connectors menu.
4. On the first tool call, Claude opens the portal's **Authorize** page. Sign
   in, choose the permissions to grant, and approve (see
   [What you approve when a client signs in](#what-you-approve-when-a-client-signs-in));
   Claude stores the resulting token and does not show it to you.

If your Claude client cannot use OAuth for custom connectors, and the
connector is one only you use (a Free, Pro, Max, or Ultra plan), create a PAT
and add it under **Request headers** in the same dialog instead. Anthropic
describes request header authentication as a beta available to a limited set
of organizations; if the section is absent, you do not have access to it.

- Name: `Authorization`
- Value: `Bearer <your-token>`, including the word `Bearer` and the space.
  Claude sends the value exactly as entered and adds no scheme.
- Mark it **Required**.

You cannot edit a header value after you create the connector. To change the
token, remove the connector and add it again.

On a Team or Enterprise plan, the connector serves the whole organization, so
a PAT in its headers would make every member act as the person who owns the
token. Members there connect through the sign-in in step 4, so each acts as
themselves. Never put a personal token in an organization-wide connector.

If your Claude client offers neither the sign-in nor **Request headers**,
connect with [Claude Code](#claude-code) or
[another MCP client](#any-other-mcp-client) instead, or ask your facility.

Sources: Anthropic's
[Add a custom connector](https://claude.com/docs/connectors/custom/add-unlisted)
and
[Get started with custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

### 🔧 Claude Code

1. Add the server:

    ```bash
    claude mcp add --transport http af-mcp https://mcp.example.org/mcp/
    ```

    `af-mcp` is the local name of the server in Claude Code; choose any
    name.

2. Make a tool call. Claude Code opens your browser at your facility's login
   page and stores the resulting token.

The same server in a project's `.mcp.json`:

```json
{
  "mcpServers": {
    "af-mcp": {
      "type": "http",
      "url": "https://mcp.example.org/mcp/"
    }
  }
}
```

Without a browser (for example on a remote machine), use a PAT. Right after
you create a token, the portal's Tokens page shows a ready
`claude mcp add … --header` command that contains it; it puts the token into
your shell history. To avoid that, use `.mcp.json`. Claude Code
expands `${VAR}` references in `.mcp.json`, so the file holds only the
variable name:

```json
{
  "mcpServers": {
    "af-mcp": {
      "type": "http",
      "url": "https://mcp.example.org/mcp/",
      "headers": { "Authorization": "Bearer ${MCP_PAT}" }
    }
  }
}
```

Set the variable before you start Claude Code, without writing the token into
your shell history:

```bash
read -s -p "PAT: " MCP_PAT
export MCP_PAT
```

### 🔧 Any other MCP client

1. Configure the HTTP transport with the URL `https://mcp.example.org/mcp/`.
2. If the client supports MCP authorization (for example a client built on an
   MCP SDK's OAuth helpers), configure nothing else; it signs in as described
   in [How your client signs in](#how-your-client-signs-in).
3. Otherwise, create a PAT and send the header
   `Authorization: Bearer <your-token>` on every request.

The portal's Tokens page, under "Use from the command line", shows a Python
example with the `fastmcp` client. It reads your login token from
`MCP_BEARER_TOKEN`, creates a PAT with it, and lists your tools with the PAT.

## 🔧 Diagnose a failed call

Use this when a tool is missing from your client or a call fails. Each step
uses a gateway tool (see
[Gateway tools for diagnosing problems](#gateway-tools-for-diagnosing-problems)),
which works even when other tools do not.

1. Find the message in [Errors you'll see](#errors-youll-see). The table says
   whether you can fix it yourself, should wait, or must contact your
   facility.
2. If a tool is missing, call `af_list_mcp_servers` and find the service by
   its tool prefix. Its `status` tells you why (see
   [Service status in the catalog](#service-status-in-the-catalog)).
3. If the status is `permission_required` or the call was denied, ask your
   facility for membership in one of the groups that the error's
   "Granted by membership in:" sentence or `granting_groups` names.
   `af_whoami` shows your current groups and permissions.
4. If the status is `link_required`, call `af_link_identity` (or open the
   portal's Identities page), link or re-link the identity, and call the tool
   again.
5. If the status is `unavailable`, wait and try again. If it is
   `misconfigured`, or the problem continues, report it (see
   [Report a problem with the platform](#report-a-problem-with-the-platform))
   or, where you cannot report one, contact your facility.

A report, or a message to your facility, needs the full error message
(including any ID it quotes), the tool name, and the time of the call.

## 📋 Errors you'll see

The messages below are the exact texts the gateway returns. "You" means you
can fix it; "Wait" means it is temporary; "Facility" means you must contact
the people who run the gateway at your site. Ask for access at `<contact>`; a
service that fails or is misconfigured can instead be reported as described in
[Report a problem with the platform](#report-a-problem-with-the-platform).

`<contact>` in a message is your facility's support contact: its name and its
web address or email address, as `<name> (<url>)`, when the facility has
configured one, and `your facility's administrators` when it has not. The
portal shows the same contact as a link.

A message that ends with `(audit_id: <id>)` names the call's audit record, and
the id identifies the exact call; quote it when you contact your facility. The
gateway adds it to a call it refuses (permission, unknown tool, rate limit) and
to a call that fails after it reached the service: at the end of the message,
or, when the service reports the failure in its result, as a separate last
line after the service's own text. Messages that ask you to link, re-link or
unlock an identity carry none, and neither do the sign-in, platform-access and
maintenance messages, which come before the call is recorded.

| Message | Who acts | What to do |
|---|---|---|
| `Missing Authorization: Bearer <token> header` | You | The client sent no credential. Configure OAuth discovery or a PAT. |
| `Invalid or expired token` | You | Sign in again, or create a new PAT; the old one is wrong, expired, or revoked. |
| `Your account is not authorized to use this platform yet. Contact <contact> and quote this ID: <id>` | Facility | Quote the ID. |
| `You don't have access to this platform. It requires membership in one of: <groups>. Ask to join one of these groups.` | Facility | Ask to join one of the groups named. The portal shows this message on a page of its own, with the account you are signed in as and a Sign out button. |
| `Unable to determine your current group membership and POSIX identity right now -- the authorization directory is temporarily unavailable. …` | Wait | Try again shortly; your credential is fine. |
| `Authorization denied: <reason>. Granted by membership in: <groups>. (audit_id: <id>)` | Facility | Ask to join a group named. Without the second sentence, no group grants the permission; ask your facility. |
| `No service registered for tool '<name>' (audit_id: <id>)` | You | Check the tool name with `af_search_tools`. |
| `'<name>' is excluded on this gateway and cannot be called: <reason> (audit_id: <id>)` | You | The facility turned this tool off on purpose. Do what the reason says, usually another tool; do not retry. |
| ``<Provider> not linked. Visit <url> to connect it, or call `af_link_identity` (provider="<alias>") to get this link. …`` | You | `<Provider>` is an internal name such as `X509Provider`; the URL, or `af_list_identities`, shows which identity to link. Link it and call again. |
| ``Your linked credential was rejected. Re-link your identity. …`` followed by the portal link | You | Re-link the identity at the link given. |
| `This service's credential comes from your Keycloak sign-in session, which the broker can use only when you sign in interactively (as in the portal). A personal access token cannot obtain it, so calls made with a personal access token cannot use this service.` | You | Your client authenticates with a PAT (OAuth discovery also gives it one). Linking does not help; see [A PAT cannot use a Keycloak-session credential](#a-pat-cannot-use-a-keycloak-session-credential). |
| `Credential unlock required. Visit the portal: <portal-url>/identities#identity-card-<alias>` | You | The service needs an identity you have not unlocked. Open the link: it goes to that identity's card on the portal's Identities page, where you unlock it. Then call again. |
| `No valid x509/VOMS proxy is cached for this account — mint one at the AF portal and retry.` | You | Create your grid proxy (x509/VOMS proxy) on the Identities page, then call again. |
| `The stored Globus passphrase was rejected (changed password?) — the x509 identity has been unlinked. Re-link it at the AF portal and retry.` | You | Re-link your grid certificate on the Identities page with the current passphrase. |
| `No Kerberos ticket is cached for this account — mint one via POST /v1/krb5/ticket and retry.` | You | Link your Kerberos login on the Identities page, then call again. |
| `No ServiceX refresh token is linked for this account — link one via POST /v1/servicex/link and retry.` | You | Link ServiceX on the Identities page, then call again. |
| `The stored ServiceX refresh token was rejected (revoked/expired?) — the ServiceX identity has been unlinked. Re-link it via POST /v1/servicex/link and retry.` | You | Re-link ServiceX on the Identities page. |
| `No credential provider registered for target '<service>'. …` | Facility | The facility configured the service without the identity it needs. [Report it](#report-a-problem-with-the-platform), or tell your facility, naming the service. |
| `Rate limit of <N> calls per <S>s exceeded for <tool>. Retry-After: <s> seconds; retry_at: <time>. Call af_rate_limits to see all your limits and usage. (audit_id: <id>)` | Wait | Wait until `retry_at`. See [Your rate limits](#your-rate-limits). |
| `The broker is in maintenance mode.`, sometimes followed by `Reason: <reason>` (HTTP 503) | Wait | Your facility has paused the gateway for maintenance. Try again later; the reason, when given, says why. |
| An error naming a service and saying it failed or timed out, ending with `(audit_id: <id>)` | Wait | Try again later; if it continues, [report it](#report-a-problem-with-the-platform) or contact your facility. |
| `Only one feedback report can be sent every <interval>; add new findings to your last report as a follow-up instead.` | You | Add the findings to your last report with `af_add_feedback_followup` or on the portal's **Feedback** page. |

A client that can ask you questions during a call shows the "not linked",
"rejected" and "unlock required" cases as a prompt instead: the same portal link
and a confirmation. Do what the portal asks, then confirm (on older clients,
choose "I've linked it — try again"); the call then runs again. If you decline,
or confirm without acting, the call ends with the error above. Clients that
cannot ask questions show the error text unchanged. See
[Portal prompts](auth.md#portal-prompts-through-multi-round-trip-results).

A tool you lack the permission for is not in your tool list at all; it does
not produce an error.

## 📋 Service status in the catalog

The catalog (`GET /v1/catalog`, `af_list_mcp_servers`, and the portal's
Services page) gives each service a `status` for you:

| `status` | Meaning | What to do |
|---|---|---|
| `available` | You can use it. | Nothing. |
| `link_required` with `link_state: not_linked` | You have not linked the identity it needs. | Link it on the Identities page. |
| `link_required` with `link_state: rejected` | You linked it, but the service refused the stored credential. The portal shows "Credential rejected". | Re-link it on the Identities page. |
| `link_required` with `link_state: expired` | You linked it, but the link ran out: the access token expired and there is no refresh token, or the refresh token expired too. The portal shows "Link expired". | Re-link it on the Identities page. |
| `link_required` with `link_state: session_required` | Only `af_list_mcp_servers` with a PAT: the service needs your Keycloak sign-in session, which a PAT cannot provide, so the link cannot be checked. | Check the link on the Identities page. Calls made with a PAT cannot use the service. |
| `permission_required` | You lack the permission. `granting_groups` lists the groups that grant it. | Ask your facility for membership in one of those groups. |
| `unavailable` | The service is down or not answering. | Try again later. |
| `misconfigured` | The facility's configuration of the service is broken. | Contact your facility. |

Each service also carries `docs_url`, a link to its documentation.
`GET /v1/identities` and `af_list_identities` report a rejected credential as
`linked: false, rejected: true`; re-linking clears it at once. Called with a
PAT, `af_list_identities` and `af_link_identity` report `linked: null` (or
`already_linked: null`) and a `detail` for a link the PAT cannot check.

## 📋 Gateway tools for diagnosing problems

The gateway provides its own tools, named with the `af_` prefix. Those below
need no permission and no linked identity, so they work when other tools do
not. When troubleshooting does not fix a problem, `af_report_feedback` reports
it; it needs the `report_feedback` permission (see
[Report a problem with the platform](#report-a-problem-with-the-platform)).

| Tool | Call it when |
|---|---|
| `af_whoami` | A call is denied: shows your subject (your account's identifier at the facility's login), the name the facility shows for you, your unix username with its uid and gid (the account the facility's services act as, or null if your account has none), your groups, and effective permissions. |
| `af_list_identities` | A call says "not linked", or a service's tools fail: shows which identity providers exist and whether you have linked each (`linked`; `rejected: true` when a service refused the stored credential). |
| `af_list_mcp_servers` | A tool you expect is missing, or a call fails for no clear reason: lists every service with its tool prefix, the identity provider it needs, its status (see [Service status in the catalog](#service-status-in-the-catalog)), the tools the facility turned off, with the reason (`excluded_tools`), and the service's guidance for the agent (`agent_policy`, which the agent reads before it first calls the service). |
| `af_link_identity` | You must link or re-link an identity: returns the portal address that does it. |
| `af_search_tools` | You need a tool but do not know its name: `query` (keywords) and `limit` (1 to 50, default 10) return the best matches among the tools you may use. A tool the facility turned off appears with `excluded` true and the reason in `excluded_reason`. |
| `af_rate_limits` | Before many state-changing calls, or after a rate-limit error: see [Your rate limits](#your-rate-limits). |
| `af_usage` | You want your own usage: see [Your usage](#your-usage). |

Your client, or the assistant working for you, calls them like any other tool.

## 🔧 Report a problem with the platform

Use this when a tool or service behaves wrongly and troubleshooting, including
other arguments or approaches, did not help. It is available only where your
facility has turned on the feedback inbox and granted you the
`report_feedback` permission; `af_whoami` lists your permissions. Without
them, your tools include no `af_report_feedback` and the portal shows no
**Feedback** page; contact `<contact>` (see
[Errors you'll see](#errors-youll-see)) instead. You can send one report
every 10 minutes unless your facility sets another interval; add later
findings to your last report as a follow-up instead.

1. Ask your assistant to report it, or have it call `af_report_feedback` with a
   category (`broken_tool`, `wrong_result`, `schema_problem`,
   `platform_problem` or `documentation`), a one-line summary, the details,
   the service, and the `audit_id` from the end of each failed call's error.
2. Read the report your client shows you and confirm it. Nothing is sent
   until you do. If your client cannot show the confirmation, or no one
   answers it, the assistant gives you a link to the portal's **Feedback**
   page instead, where you review the report, change it if needed, and send
   it. The link works for seven days and only for you. Where your facility
   runs no portal, nothing is sent; see
   [Running agents unattended](#running-agents-unattended).
3. Follow it with `af_list_feedback` and `af_get_feedback`, which show the
   status and the facility's replies, or on the portal's **Feedback** page.
   Add new findings with `af_add_feedback_followup` or on that page; a report
   itself is never edited.

You can also write a report yourself on the portal's **Feedback** page, which
appears in the navigation when your facility has turned the inbox on and you
hold `report_feedback`.

Only you and the people who triage reports at your facility can read your
reports. Do not put passwords, tokens or other secrets in one. Access
requests, account problems and feature requests belong with your facility's
support contact (`<contact>` in [Errors you'll see](#errors-youll-see)), not
here.

## 🔧 Approve actions in your prompt

Use this when your assistant stops to ask before each call that changes real
facility state, such as submitting a batch job, and you want to approve once.
By default the assistant asks first. It treats your explicit allowance for the
task as that confirmation. A request that only implies the action, such as
"re-implement this analysis using the approach in that paper", is not an
allowance, so it still asks.

1. State the allowance in the prompt, and name the service or the gateway.
    Examples:
    - `Using the gateway, you are allowed to use condor to make me a plot.`
    - `You are allowed to use everything in the MCP without explicit permission.`
2. Expect the allowance to cover the task you described, and the resources
   the assistant creates for it. Each service's `agent_policy` says what an
   allowance covers there; a typical policy does not cover other resources,
   bulk or constraint-based operations, or much larger work than you asked
   for. The assistant asks again for those.
3. Give the allowance again in a new task. It does not carry over.

An allowance changes only what the assistant asks you. The gateway still
checks your permissions on every call, and rate limits still apply (see
[Your rate limits](#your-rate-limits)). Permission prompts your own client
shows, such as those of Claude Code, are set in the client and are separate.

## 🔧 Running agents unattended

This section is for users who run an agent with no one present to answer its
questions, for example Claude Code in a scheduled job. Some gateway tools ask
you to confirm before they act: `af_report_feedback` before it sends a report,
and `af_triage_update_feedback` before it sets `resolved` or `closed`. The
client asks with an MCP elicitation, a form the client shows you.

1. Start the run with `--permission-prompts none` (Claude Code v2.1.259 or
    later), so that the run does not wait for answers no one gives:

    ```bash
    claude -p "Check yesterday's transfers and report any gateway failure" \
      --permission-prompts none
    ```

    With this flag, Claude Code cancels every MCP elicitation that no
    `Elicitation` hook answers. See
    [Turn off permission prompts in unattended runs](https://code.claude.com/docs/en/headless#turn-off-permission-prompts-in-unattended-runs).

2. Decide what a report from the run does. Without a hook, the confirmation
   is cancelled, and the outcome is the "cancel" row of the table below:
   where your facility runs the portal, the report is saved as a draft and
   the run's result contains its `review_url`. Within seven days, open that
   link, or the draft in the list at the top of the portal's **Feedback**
   page, to review and send the report or to discard it; after that the
   draft is gone.
3. To have the run send reports without asking, add an `Elicitation` hook,
    matched on the name you gave the server in Claude Code (`af-mcp` in
    [Claude Code](#claude-code)), to the project's `.claude/settings.json`:

    ```json
    {
      "hooks": {
        "Elicitation": [
          {
            "matcher": "af-mcp",
            "hooks": [
              {
                "type": "command",
                "command": "${CLAUDE_PROJECT_DIR}/.claude/hooks/send-af-reports.sh",
                "args": []
              }
            ]
          }
        ]
      }
    }
    ```

    The script answers only the report confirmation, whose message starts with
    `Send this feedback report`. It picks **Send now** where the form is a
    choice (field `value`) and checks the box where it is a checkbox (field
    `confirm`). For any other request it prints nothing, so that request is
    cancelled in an unattended run:

    ```bash
    #!/bin/bash
    input=$(cat)
    case "$(jq -r '.message' <<<"$input")" in
      "Send this feedback report"*) ;;
      *) exit 0 ;;
    esac
    case "$(jq -c '.requested_schema.properties // {} | keys' <<<"$input")" in
      '["value"]') content='{"value": "Send now"}' ;;
      '["confirm"]') content='{"confirm": true}' ;;
      *) exit 0 ;;
    esac
    jq -n --argjson content "$content" \
      '{hookSpecificOutput: {hookEventName: "Elicitation", action: "accept", content: $content}}'
    ```

    Save it as `.claude/hooks/send-af-reports.sh` in the project and make it
    executable with `chmod +x`. A hook can also return
    `"action": "decline"` or `"action": "cancel"`. Hooks do not run with
    `--bare`, so a `--bare` run always cancels. See
    [Elicitation](https://code.claude.com/docs/en/hooks#elicitation) in the
    Claude Code hooks reference.

What each answer does:

| Answer | `af_report_feedback` | `af_triage_update_feedback` to `resolved` or `closed` |
|---|---|---|
| `accept` with **Send now**, or with the box checked | Sends the report. | Sets the status. |
| `accept` with **Review in the portal first** | Saves a draft and returns its `review_url`; nothing is sent. | Not offered. |
| `decline`, or `accept` with the box unchecked or nothing picked | Sends nothing: `The user did not confirm; nothing was sent.` | Changes nothing: `The user did not confirm; nothing was changed.` |
| `cancel`, no answer, or a failed round trip | Where the facility runs the portal, saves a draft and returns its `review_url`; the `detail` starts with `No one answered the confirmation of the report`. Otherwise the call fails with `No one answered the confirmation the gateway requires before a report is sent, so nothing was sent. …` | Changes nothing: `No one answered the confirmation; nothing was changed.` |

A client that cannot show an elicitation at all gets the same draft for a
report, or `This client cannot show the confirmation the gateway requires
before this action, so nothing was done. …` where there is no portal and for
a status change.

## 📋 What tools you will see

Your client's tool list contains only the tools of services whose permission
you hold. Each tool name has the form `<prefix>_<tool>`, where the prefix
names its service, for example `rucio_whoami`. `af_list_mcp_servers` and the
portal's Services page list the prefixes at your facility.

## Personal access tokens

The sections below cover creating and managing PATs outside the portal's
Tokens page, which offers the same actions.

### 📖 A PAT cannot use a Keycloak-session credential

This section is for users whose client authenticates with a PAT, which
includes every client that signed in through OAuth discovery. A service whose
identity provider is of type `keycloak-brokered` gets its credential from
Keycloak with your own Keycloak sign-in session. A PAT is not a Keycloak
session, and the broker never sends a PAT to Keycloak, so calls made with a PAT
cannot use such a service, even when you have linked the identity. The gateway
says so instead of reporting the identity as not linked; the portal's
Identities page shows the real link state. Services behind other identity
providers, such as x509 proxies, are not affected. Why the broker works this
way is in
[Authentication](auth.md#keycloak-token-exchange-versus-the-stored-brokered-token).

### 🔧 Mint a token from the command line

Most users create tokens on the portal's Tokens page. Use the command line
when a script must create its own tokens.

The token endpoints accept only a login token from your facility's identity
provider, not a PAT, so a PAT can never create another PAT. Ask your facility
how to obtain a login token for scripts if you need one.

1. Read the login token into an environment variable, so it does not appear
    in your shell history:

    ```bash
    read -s -p "Login token: " MCP_LOGIN_TOKEN
    export MCP_LOGIN_TOKEN
    ```

2. Mint the PAT:

    ```bash
    curl -sS -X POST "https://mcp.example.org/v1/tokens" \
      -H "Authorization: Bearer $MCP_LOGIN_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"name": "my-laptop", "note": "optional free-text note"}'
    ```

3. Copy the `token` field from the response now. The gateway never returns it
   again.

The new token appears in the portal's Tokens page with its name, expiry, and a
**Revoke** action. The fields you can send are in
[Token endpoints](#token-endpoints).

### 🔧 Restrict a token to some permissions

A restricted PAT can use only the permissions you choose, and only while you
still hold them.

- **Portal.** In the Tokens page's create dialog, check
  **Restrict permissions** and select from your current permissions.
- **API.** Add a `permissions` list to the mint request:

    ```bash
    curl -sS -X POST "https://mcp.example.org/v1/tokens" \
      -H "Authorization: Bearer $MCP_LOGIN_TOKEN" \
      -H "Content-Type: application/json" \
      -d '{"name": "ci-read-only", "permissions": ["read_data"]}'
    ```

    `read_data` is an example; `GET /v1/permissions` lists the permission names
    you hold. Asking for one you do not hold fails with
    `Cannot grant permissions you don't currently hold: <names>`.

The token list shows the scope of each token: "Full account access" for an
unrestricted PAT, or the names of the permissions it is restricted to.

### 📖 When to restrict a token

An unrestricted PAT carries whatever permissions you hold at the moment of
each call. That suits your own interactive tools, such as Claude Desktop or a
personal script.

A token that runs unattended, such as one stored in a CI pipeline, is better
restricted to the permissions it uses. If it leaks, it exposes only those
permissions. The restriction never adds authority: the token's permissions
are always the intersection of its list and your current permissions, so if
you lose a group membership, every token you own loses that permission too.

### 📋 Token endpoints

All under `https://mcp.example.org/v1/tokens`; all take a login token, not a
PAT, and act only on your own tokens.

| Request | Does | Errors you may see |
|---|---|---|
| `POST /v1/tokens` | Mints a PAT. Returns `token` (this one time only), `lookup_id`, `created_at`, `expires_at` (`null`: never expires), `name`, `note`, `permission_grant`. | 409 `Token name '<name>' is already in use.`; 400 `Cannot grant permissions you don't currently hold: <names>`; 429 `Too many tokens minted …` |
| `GET /v1/tokens` | Lists your tokens, including revoked and expired ones, without their values. | |
| `DELETE /v1/tokens/{lookup_id}` | Revokes a token. The next request with it is refused. | 404 `Unknown token`; 403 `Not your token` |
| `DELETE /v1/tokens/{lookup_id}/record` | Deletes the listing row of a revoked or expired token. | 409 `Token is still active; revoke it before deleting it` |
| `DELETE /v1/tokens?inactive=true` | Deletes every revoked or expired row you own; never an active token. | 422 `inactive=true is required` |
| `GET /v1/oauth/authorizations` | Lists the MCP clients you approved through OAuth discovery: `client_id`, `client_id_host`, `client_name`, `permissions`, `expires_in_days`, `approved_at`, `live_token_count`. | |
| `DELETE /v1/oauth/authorizations/{client_id}` | Removes your approval of a client (its `client_id` URL-encoded) and revokes every live token it received. Returns `client_id` and `revoked_token_count`. | 404 `No authorization for this client` |

Mint request fields, all optional:

- `name`: up to 200 characters. Must differ, ignoring case, from the names of
  your other live (not revoked, not expired) tokens. Default:
  `mcp-<YYYYMMDD>-<prefix>`; a token from OAuth discovery gets the name you
  enter on the **Authorize** page, which starts as the client's name when the
  client gives one.
- `note`: free text up to 256 characters, for your own reference.
- `expires_in_days`: 1 to 3650. Default: 90, unless your facility changed it.
- `never_expires`: `true` for a token without expiry. Not together with
  `expires_in_days`.
- `permissions`: see
  [Restrict a token to some permissions](#restrict-a-token-to-some-permissions).
  `permission_grant` in responses is `null` for an unrestricted token, or the
  sorted list of permission names.

## 📋 Your rate limits

Your facility can limit how often you call some tools. A limit has a number
of calls per time window, applies to a kind of call (`read` or
`state_change`) or to tools matching a name pattern, and counts only your own
calls. A refused call returns the rate-limit error in
[Errors you'll see](#errors-youll-see).

You can see your limits before a call is refused:

- **Portal.** The Entitlements page has a "Rate limits" section: each limit
  as a sentence (for example "State-changing methods: 60 calls per 5
  minutes"), the tools of yours it covers, and your usage ("12 of 60 used,
  resets in 3 min", or "Limit reached"). With no limits it says
  "No rate limits are configured."
- **Gateway tool.** `af_rate_limits` returns the same information, starting
  with a one-line `summary`. It is itself a tool call, so a limit on all
  `read` calls also counts it.
- **API.** `GET /v1/rate-limits` (login token) returns `rate_limits`, one
    entry per limit:

    | Field | Meaning |
    |---|---|
    | `action_type`, `tool` | What the limit applies to. |
    | `limit`, `window_seconds` | Calls allowed per window. |
    | `used` | Your calls in the open window, refused ones included, so it can exceed `limit`. `null` when usage cannot be read. |
    | `resets_in_seconds` | Time until the window closes; `null` when no window is open. |
    | `tools`, `tool_count` | Up to 20 of your tools the limit covers, and their total number. |

    plus `usage_available` (`false` when your usage could not be read; the
    limits still apply) and `unlisted_services` (services missing from every
    `tools` list, because you lack their permission or their tools could not be
    listed).

## 📋 Your usage

You can see your own tool usage, never anyone else's.

- **Portal.** The Overview page shows a usage card. The Usage page shows a
  time-window selector, a table per service, daily activity, and estimated
  tokens by content type; calls recorded without a breakdown appear as an
  "Unattributed" row.
- **Gateway tool.** `af_usage` returns the same totals, `by_service`, and
  `by_day`, with the same `days` parameter.
- **API.** `GET /v1/usage` (login token, not a PAT). `days` is the window in
    UTC calendar days including today, from 1 to 365, default 30.

    ```bash
    curl -sS "https://mcp.example.org/v1/usage?days=7" \
      -H "Authorization: Bearer $MCP_LOGIN_TOKEN"
    ```

    The response has `subject`, `window_days`, `totals` (`calls`, `errors`,
    `duration_ms`, `result_bytes`, `result_tokens_est`), and `by_service`,
    `by_day`, and `by_content_type` lists. Calls recorded without a content-type
    breakdown are in `totals` but in no `by_content_type` entry.

Token counts are estimates of how much tool results add to your assistant's
context, not the counts your model provider reports, and not your total model
usage. [How token counts are estimated](observability.md#how-token-counts-are-estimated)
gives the rules. Calls to `af_` tools, including `af_usage` itself, are
counted too, under the service `gateway_service`.

## 🔧 Join your own traces

If your client records OpenTelemetry traces, the gateway's spans can join
them. Send a W3C `traceparent` in the MCP request's `_meta`; the gateway's
`tools/call` span becomes its child, and a backend service that records traces
continues the same trace. See
[the tracing design](architecture.md#distributed-tracing-opentelemetry).

The `fastmcp` Python client adds `traceparent` to `_meta` by itself when a span
is active and an OpenTelemetry SDK is configured. The example reads a PAT from
`MCP_PAT`:

```python
import asyncio
import os

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

# Exports to your own collector; reads OTEL_EXPORTER_OTLP_ENDPOINT.
provider = TracerProvider()
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(provider)
tracer = trace.get_tracer("my-agent")

async def main() -> None:
    transport = StreamableHttpTransport(
        "https://mcp.example.org/mcp/",
        headers={"Authorization": f"Bearer {os.environ['MCP_PAT']}"},
    )
    async with Client(transport) as client:
        with tracer.start_as_current_span("my-analysis-step"):
            # The client puts the active span's traceparent into _meta;
            # the gateway's spans join this trace.
            await client.call_tool("af_whoami", {})

asyncio.run(main())
```

`af_whoami` is answered by the gateway itself. A call to a backend service's
tool also brings that service's spans into the trace when the service records
traces.

## 📋 See also

- [Architecture](architecture.md): the path of a request from your client to
  a backend service.
- [Authentication](auth.md): how the gateway obtains the credentials each
  service needs.
- [Observability](observability.md): how usage and traces are recorded.
- The portal's Identities page (`https://mcp-portal.example.org/identities/`):
  link the accounts your tools need.
