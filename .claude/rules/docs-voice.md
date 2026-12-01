---
paths:
  - "README.md"
  - "docs/**/*.md"
---

# Documentation voice

## Voice

The audience is international: physicists and other researchers using an
analysis facility, facility operators and sysadmins, MCP server developers,
contributors to this repository, and non-technical university stakeholders.
Many read English as a second language. These rules apply to the documents'
prose, not to code, manifests, or commit messages.

- No slang, idioms, or figures of speech; prefer literal expressions.
  Established technical terms ("broker", "token exchange", "rollout", "pin") are
  fine.
- Use precise names: exact file paths, `pixi run` task names, environment
  variables, chart value keys, tool names, log event names, and error strings,
  copied verbatim from the source. Do not invent precision, and avoid literal
  values that go stale (counts, versions) when a stable reference exists.
- State things directly. Calibrated uncertainty is information, not hedging; do
  not upgrade an unverified claim to fact.
- Spell out each acronym on first use in a document, except those the audience
  knows as the short form (URL, API, HTTP, JSON, CI). In `docs/overview.md`,
  spell out every acronym, including MCP and LLM.
- Name the reader a section is for in its first sentence when the document
  serves several audiences, so a reader can tell early whether to keep reading.
- Prefer the shortest text at equal clarity, never below what an unambiguous
  reading needs.
- `docs/overview.md` is written for readers without a computing background:
  outcomes and reasons before mechanisms, no configuration or code.
- `docs/overview.md` stays true without dated upkeep: no user counts, call
  counts, registered-user totals, adoption percentages, or other point-in-time
  figures. Describe who the platform serves and what it enables in qualitative
  terms; a figure someone needs for a specific report comes from the usage
  data at that time, not from the page.

## Conventions

- Inline links (`[text](target)`), matching the existing documents; links
  between documents are relative (`[Authentication](auth.md)`).
- Prose hard-wrapped at about 80 columns, matching the existing documents; no
  formatter enforces it, so a run does not rewrap text it does not change.
- Fenced code blocks name a language (`text` for diagrams and plain output).
- Placeholder hostnames use `example.org`; values from the UChicago reference
  deployment are labeled as such.
- Section headings carry their Diátaxis marker per
  `.claude/rules/diataxis-declaration.md`; container headings and document front
  matter carry none.

## During persona review

Persona-suggested wording is advisory; the writer agent writes the final text
itself. A persona ask that conflicts with this file is resolved in favor of this
file unless the user rules otherwise.
