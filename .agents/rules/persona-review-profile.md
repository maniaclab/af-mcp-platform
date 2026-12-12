# Persona-review profile

Repository-specific values for the `reviewed-writer` plugin's `diataxis-writer`
and `diataxis-persona-panel` agents and `persona-review` skill. All three read
this file first and refer to its sections by name.

## Document

The documents are `README.md` and every `docs/*.md` of `af-mcp-platform`, a
credential-brokered MCP gateway that any analysis facility can deploy; the
published site is built from `docs/` by zensical (`zensical.toml`). One document
per run is the unit of work, and the section set is an output of the run. A run
may also create a document the profile names here but that does not exist yet:
`docs/overview.md`, the stakeholder-facing page.

`docs/plans/` is out of scope: it holds dated implementation plans, not reader
documentation. `docs/changelog.md` is out of scope too: it follows Keep a
Changelog, not the Diátaxis declaration, and its entries are written with the
`changelog-format` skill (`.agents/skills/changelog-format/`).

Scoping notes:

- When a run creates a document, it adds the page to the `nav` list in
  `zensical.toml` and to the "What this documentation covers" list in
  `docs/index.md`.
- Most existing documents carry no Diátaxis markers. A run on such a document
  gives every existing section its first marker during scoping. That is a
  reclassification, so the scope summary lists the proposed markers as an open
  question for Giordon.

## Personas

The five review personas are the persona head files in `.claude/personas/`:
`af-user.md`, `operator.md`, `mcp-developer.md`, `stakeholder.md`, and
`contributor.md`.

Default primary personas per document:

| Document                                                                                                                              | Primary personas                 |
| ------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------- |
| `README.md`                                                                                                                           | `af-user.md`, `operator.md`      |
| `docs/index.md`                                                                                                                       | `af-user.md`, `operator.md`      |
| `docs/overview.md`                                                                                                                    | `stakeholder.md`                 |
| `docs/connecting-a-client.md`                                                                                                         | `af-user.md`                     |
| `docs/deployment-runbook.md`, `docs/values-reference.md`, `docs/admin.md`, `docs/observability.md`                                    | `operator.md`                    |
| `docs/credmon.md`, `docs/identity-providers.md`                                                                                       | `operator.md`                    |
| `docs/adding-a-service.md`                                                                                                            | `operator.md`, `mcp-developer.md` |
| `docs/architecture.md`, `docs/auth.md`                                                                                                | `operator.md`, `mcp-developer.md` |
| `docs/mcp-design.md`, `docs/ecosystem.md`                                                                                             | `mcp-developer.md`               |
| `docs/local-development.md`, `docs/testing.md`, `docs/portal-styling.md`, `docs/internals.md`                                         | `contributor.md`                 |

The run's scoping notes override this table when Giordon says so; the panel
fixes the primaries at its first round from this section and those notes.

## Declaration mechanism

Each section's Diátaxis quadrant is declared by the visible marker in its
heading, as `.claude/rules/diataxis-declaration.md` specifies (marker legend,
section shapes, record). The Diátaxis rules are the shared review core in the
`reviewed-writer` plugin's `persona-review` skill
(`references/diataxis-review.md` in its directory).

Declarations travel with the text: each draft and the shipped documents declare
their own structure through their heading markers, and the review brief carries
each section's reader question, not its quadrant. Out-of-scope asks and
out-of-quadrant content are routed to the owning section of the same document,
creating or removing sections as the content requires. When the content's home
is another document (for example, chart-value tables in a how-to belong in
`docs/values-reference.md`; design rationale for stakeholders belongs in
`docs/overview.md`), it stays in place and is reported to Giordon as a suggested
cross-document move.

## Premise to pin

Trigger: revising any unit that describes how a credential reaches a backend
(IAM tokens, Keycloak token exchange, brokered tokens, x509/VOMS proxies,
Kerberos keytabs, PATs). Premise: Keycloak Standard Token Exchange (V2) mints
tokens that only AF-internal services accept; every credential for an external
ATLAS service (Rucio, PanDA, AMI) comes from Keycloak's stored brokered token
for the `atlas-oidc` identity provider, which requires the user to have linked
their CERN account; x509/VOMS proxies are minted by voms-token-service and
persisted in Vault. The paths are distinct and a draft never conflates them.
Authority: the "Critical auth constraint" section of `CLAUDE.md`, and the
provider classes in `broker/src/af_mcp_broker/credentials/` in the working tree.

## Sources

- `CLAUDE.md`, `README.md`, and every `docs/*.md` (the other documents, for
  cross-links and to avoid duplicating content they own).
- `broker/src/af_mcp_broker/` — in particular `config.py` (environment
  variables), `identity.py`, `authorization/`, `credentials/`, `audit/`,
  `api/` (the `/v1` routes), and `mcp/` (the aggregator, `services.yaml`).
- `broker/src/af_mcp_broker/authorization/policy.yaml` and
  `broker/src/af_mcp_broker/mcp/services.yaml` (the development policy and
  registry).
- `charts/af-mcp-platform/values.yaml`, `values.schema.json`, `templates/`, and
  `examples/example-values.yaml`.
- `portal/src/` (user-facing portal pages and their wording).
- `skills/af-mcp-builder/SKILL.md` and its `references/`.
- `pixi.toml` (task names), `.github/workflows/`, and `zensical.toml`.
- `git log` and the release tags, for what changed since a document was last
  revised.

## Fact-check targets

For every behavioral claim: the source files under Sources in the working tree,
never a document's own earlier text. Specific checks:

- Environment variable names and defaults match `config.py`; chart value keys
  and defaults match `values.yaml` and `values.schema.json`.
- Error strings and HTTP status codes a user is told to expect match the broker
  source verbatim.
- Log event names and field names match the logger calls in `broker/src` and
  the conventions in `CLAUDE.md` ("Logging conventions").
- Commands match a task in `pixi.toml`, a CLI the repository ships, or a
  documented upstream tool invocation.
- Version literals match a release tag (`git tag`) or `Chart.yaml`.
- Every link resolves, including `#anchor` links into other documents.
- Claims about the live reference deployment are checked against it with the `atlas-af` gateway tools (`af_whoami`,
  `af_list_mcp_servers`, `af_search_tools`) when the session has them, and are
  otherwise marked as unverified in the run report.
- The documents carry no figures about adoption, users, or call volume (see
  `.claude/rules/docs-voice.md`); a draft that adds one is reverted, and a run
  never estimates them.

## Status dimension

Disabled.

## Verification

No one-time wiring. Checks, re-run each review round:

- `pixi run -e docs docs-build` succeeds (zensical; catches nav and markdown
  errors).
- `pixi run -e docs docs-linkcheck` passes.
- `pixi run -e dev prek run --files <changed files>` passes (the pre-commit
  hooks; `git add -N` new files first).
- Every `#anchor` link into a changed document, from `docs/`, `README.md`,
  `portal/src/`, and `broker/src/`, still matches a heading id in the built
  site (marker emoji must not change the generated ids).
- A new document appears in `zensical.toml` `nav` and in `docs/index.md`.

## Record

The shipped documents' heading markers are themselves the declaration record;
there is no table to keep in sync. The run report lists every section-set change
(added, split, merged, removed, reclassified, first marker given), every
suggested cross-document move, and every claim left unverified.

## Voice rules

`.claude/rules/docs-voice.md`.

## Extra guidelines

- The platform is facility-generic; one facility runs the reference
  deployment (`CLAUDE.md` names it). Hostnames, group names, and values from
  that deployment appear as examples labeled as such, or as `example.org`
  placeholders, never as universal facts. The facility's name may appear only
  in provenance phrases that
  `broker/tests/integration/test_no_private_references.py` allowlists;
  `docs/overview.md`, which is about the work done there, names it directly,
  and the run that creates it adds each such phrase to that allowlist.
- Never put a real token, passphrase, keytab, or proxy in an example, even an
  expired one; use an obvious placeholder.
- Reclassification — changing a section's declared quadrant while keeping its
  content — is a scoping decision made by Giordon, never a review-round outcome.
- Some documents began as notes from earlier AI-assisted sessions and may
  describe experiments, plans, or states that no longer hold. A run checks
  such a document against the working tree before revising it; sections that
  describe something that no longer exists are removed. When a whole document
  has no current reader, the run reports it to Giordon as a suggested deletion
  or archive instead of revising it, since a run never removes a document.
