# Overview

This page is for university leaders, partner institutions and others who need
to describe this work without a technical background. Researchers who want to
connect an assistant can go to [Connecting a Client](connecting-a-client.md),
and other technical readers can start at the
[documentation home](index.md).

## 📖 In brief

The Analysis Facility Model Context Protocol Platform (the AF MCP Platform)
lets physicists use a shared computing facility through an artificial
intelligence (AI) assistant. The facility keeps control of who may do what,
and the assistant never holds the physicists' credentials. Giordon Stark built
it at the University of Chicago's
[MANIACLab](https://maniaclab.uchicago.edu/), and he also operates its
reference deployment at the ATLAS Analysis Facility at the University of
Chicago. Any analysis facility can run it.

## 📖 Why a connection point is needed

AI assistants, such as Claude or Gemini, can use outside tools through the
Model Context Protocol, an open standard. At an analysis facility, a shared
computing centre for physics research, those tools are services that find
data, run computing jobs and open notebooks. Many of these services act only
for a known person, using that person's credentials: the certificates, keys
and sign-in tokens that prove who they are.

An assistant should not hold those credentials, because a mistake or misuse in
the assistant would then act with the person's full authority. The platform
holds the facility's side of the connection instead. It confirms each
person's identity with the facility's existing sign-in system and checks every
request against what the facility already permits that person, before the
request reaches a service. Where a service needs the person's credentials, the
platform supplies them on the facility's side, so they never reach the
assistant. The platform also keeps a record of every request.

## 📖 Who benefits

- **Researchers** do routine computing tasks by asking in ordinary language.
  At the reference deployment described below, these tasks include finding
  datasets and files, looking up how a dataset was produced, submitting and
  monitoring computing jobs, starting notebook servers and reading their own
  files, without changing them. Each facility chooses which services it
  connects.
- **Facility staff** control access to every connected service in one place,
  with the groups they already manage, and keep a record of every request. A
  new service is connected by configuration, without changing the platform's
  code. Where a facility turns it on, researchers can report a problem to
  facility staff, through their assistant or the facility's web portal. The
  report identifies each request that failed, and staff reply to it in the
  same place.
- **Other facilities** can run the same platform with their own sign-in
  system, access rules and services.
- **Developers of research tools** can offer a tool to a facility's
  researchers without building their own sign-in system or access rules.
  Where a tool needs to know who is asking, the platform can send it a signed
  statement of the person's identity, and the tool checks that statement to
  confirm that the request came through the platform.

## 📖 What it does not do

- It does not run an AI model, and it does not see the conversation between a
  researcher and the assistant. It sees only the requests the assistant sends
  to facility services.
- It does not give anyone new access. People can use only the services the
  facility already allows them to use.
- It does not provide computing or storage itself, and it does not by itself
  create credentials for external services. The facility's own services, and
  separate services that issue credentials, do that work. Some external
  services also require the researcher to connect their account at CERN (the
  European Organization for Nuclear Research) first.
- It does not decide which services a facility offers or who may use them.
  Each facility's staff make those decisions.

## 📋 About this work

- **Built by:** Giordon Stark, a member of
  [MANIACLab](https://maniaclab.uchicago.edu/), University of Chicago.
- **Reference deployment:** at the
  [ATLAS Analysis Facility at the University of Chicago](https://af.uchicago.edu/),
  which supports physicists on ATLAS, one of the large particle-physics
  experiments at CERN. Giordon Stark operates this deployment of the platform.
- **Can run at:** any analysis facility, with its own sign-in system, access
  rules and services.
- **Source code:** open source under the MIT License, at
  [github.com/maniaclab/af-mcp-platform](https://github.com/maniaclab/af-mcp-platform).
- **Further reading:** [Connecting a Client](connecting-a-client.md) for
  researchers, [Architecture](architecture.md) for the technical design,
  [Ecosystem](ecosystem.md) for the services the reference deployment
  connects, and the [MCP Design Guide](mcp-design.md) for developers of tools.
