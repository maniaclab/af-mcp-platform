# Testing

This page is for contributors. Each broker test belongs to one of three tiers
— unit, integration or end-to-end ("e2e") — and the tier decides where the
test file goes and which task runs it. The page defines the tiers, the shared
test helpers and the suites outside `broker/tests/`, and shows how to run
each. For a local broker and portal, see
[Local development](local-development.md).

## 📋 Test tiers

| | unit | integration | e2e |
| --- | --- | --- | --- |
| Directory | `broker/tests/unit/` | `broker/tests/integration/` | `broker/tests/e2e/` |
| Marker | `unit` | `integration` | `e2e` |
| May | Exercise one module, or a few that collaborate, through plain calls; use fakes (in-memory stores, `httpx2.MockTransport`, `FakeVault`). | Boot the FastAPI app (`app_client`, `app_client_factory`, `TestClient`, `run_asgi_lifespan`); serve in-process ASGI or uvicorn backends and drive them with a real Model Context Protocol (MCP) client; run a local postgres or redis; spawn subprocesses (helm renders, scripts, uvicorn). | Run against a deployed broker with a real Keycloak token and real backend services. |
| Must not | Boot the broker app or its lifespan, start a server, spawn a subprocess, run a helm render, or need a postgres or redis binary. | Reach a network service the test did not start itself. | Use mocks, a fake JSON Web Key Set (JWKS) or in-process backends. A test that fakes the identity provider or runs its backend in process belongs in `integration/`, whatever its name. |
| Task | `test-unit` | `test-integration` | `test-e2e` |
| In `test`, `test-all` and CI | yes | yes | no |

Rules that apply across the tiers:

- **The directory sets the marker.** `pytest_collection_modifyitems` in
  `broker/tests/conftest.py` marks each collected test with its tier
  directory's name; no test carries a tier marker by hand.
  `broker/tests/unit/test_tier_markers.py` fails when a broker test carries
  another tier's marker or sits outside a tier directory.
  `broker/pyproject.toml` registers the markers and sets `--strict-markers`,
  so a misspelt marker is a collection error, not an empty selection.
- **Booting the app makes a test integration**, even when every backend
  behind it is a fake: the booted app is then the subject under test, and
  those are the tests that find wiring mistakes.
- **One subject, two tiers.** The main module sits in the tier most of its
  tests belong to; the rest go in a sibling module in the other directory,
  named `test_<subject>_unit.py` or `test_<subject>_integration.py` (for
  example `integration/test_usage_postgres.py` and
  `unit/test_usage_postgres_unit.py`).
- **Postgres and redis are local.** The `postgres_dsn` and
  `shared_state_url` fixtures start a throwaway server on `127.0.0.1` from the
  pixi `dev` environment's `initdb`, `pg_ctl` and `redis-server`, and raise a
  `RuntimeError` when a binary is missing, so run tests through `pixi run`.
- **Timeout.** Each test has a 300-second limit (pytest-timeout, `timeout`
  and `timeout_method = "thread"` in `broker/pyproject.toml`); on expiry it
  prints every thread's stack, so a hung test fails with a diagnosis instead
  of stalling the run.

## 🔧 Running a tier

1. While you change code, run the tier you touched, or one file:

    ```bash
    pixi run test-unit          # pytest broker/ -m unit -v -n auto
    pixi run test-integration   # pytest broker/ -m integration -v -n auto
    pixi run -e dev pytest broker/tests/unit/test_config.py -v
    ```

    Arguments after a task name are added to its pytest command:
    `pixi run test-unit -n 0` turns off parallel runs for debugging, and
    `-k <name>` selects tests by name.

2. Before you push, run the broker and skills tests together:

    ```bash
    pixi run test               # pytest broker/ skills/ -m 'not e2e' -v -n auto
    ```

    `pixi run check` runs `lint`, `typecheck` and `test` in one step.

3. To reproduce CI's "Broker tests" job (`.github/workflows/ci.yaml`), which
    adds the spikes and coverage:

    ```bash
    pixi run test-all           # pytest broker/ skills/ spikes/ -m 'not e2e' -v -n auto, with coverage
    ```

    `pixi run test-spikes` runs the spikes alone; `pixi run check-all` runs
    `lint-all` and `test-all`.

## 📋 Helpers shared between test modules

| What | Where |
| --- | --- |
| Fixtures | `broker/tests/conftest.py` (the only `conftest.py` under `broker/tests/`) |
| Fakes and builders shared by several modules | Plain modules beside it, for example `vault_fakes.py` (`FakeVault`), `x509_fakes.py` (`FakeX509Store`, `FakeVomsClient`), `signing_keys.py` and `broker_state_helpers.py` |
| Helpers for one subject | A `*_support.py` module named after the test module it serves |
| Data files | `broker/tests/data/` |

A module never imports from a `test_*` module
(`broker/tests/unit/test_no_cross_test_imports.py` enforces it). With no
`__init__.py` under `broker/tests/`, every test module's basename is unique
across the tier directories.

## 📋 Tests outside `broker/tests/`

| Suite | What it tests | Run by |
| --- | --- | --- |
| `skills/af-mcp-builder/tests/` | The skill's scripts. `test_audit_unit.py` runs in process; `test_audit_integration.py` and `test_example_server.py` start fixture MCP servers as local subprocesses; `test_score_trigger_results.py` runs a script as a subprocess. | `test`, `test-all` |
| `spikes/` | Validation spikes; `credential-isolation/` exercises the real `CredentialCache` in process. | `test-spikes`, `test-all` |

Neither suite gets a tier marker, so `test-unit` and `test-integration` do
not run them.

## The e2e tier

The e2e tier is reserved for tests that an operator runs against a deployed
broker after a release.

### 📋 Variables

The tests skip, and `-rs` names the missing variable, when a required one is
unset:

| Variable | Meaning |
| --- | --- |
| `E2E_BROKER_URL` | Required. The broker's base URL, for example `https://mcp.example.org`, or its MCP endpoint URL (a trailing `/mcp` is dropped). A local broker started with the dev auth bypass also works. |
| `MCP_BEARER_TOKEN` | Required. A Keycloak access token or a personal access token (PAT) for that broker. The dev auth bypass ignores the token, so any placeholder works there. |
| `E2E_TOOL` | Optional. A read-only tool that takes no arguments, to require in `tools/list` and to call. Default: the gateway's own `af_whoami`. Name a backend's tool (for example `rucio_whoami`) to prove the broker reaches that backend. |
| `E2E_TIMEOUT` | Optional. Seconds the client waits for one MCP response. Default: 60. The first `tools/list` waits on every backend, so keep it above the broker's `MCP_LIST_TIMEOUT_SECONDS` (default 10). |

### 🔧 Running the e2e tests

1. Prepare the account that `MCP_BEARER_TOKEN` belongs to: it must be in a
   group that grants the permission the tool in `E2E_TOOL` requires, and it
   must have linked the identities and unlocked any credential that tool
   needs. Either failure reports that account's state in the deployment, not
   a test bug: "Authorization denied" means no group of the account grants
   the permission, and "not linked" means an identity is not linked.
2. Read the token without echoing it, so it never reaches shell history or a
    file:

    ```bash
    read -s -p "Bearer token: " MCP_BEARER_TOKEN
    export MCP_BEARER_TOKEN
    ```

3. Run the tier:

    ```bash
    E2E_BROKER_URL=https://mcp.example.org pixi run test-e2e
    ```

    The task runs `pytest broker/ -m e2e -v -rs -s`; `-s` prints the visible
    tools grouped by service.

### 📋 What the flow checks

`broker/tests/e2e/test_mcp_flow.py` does what a real MCP client does, over the
wire through the `fastmcp` client:

| Test | Checks |
| --- | --- |
| `test_initialize_handshake` | The MCP initialize handshake completes. |
| `test_tools_list_is_entitlement_filtered` | `tools/list` contains `af_whoami`; the rest of the list reflects the caller's groups. |
| `test_read_only_tool_call` | `E2E_TOOL` is listed, and one `tools/call` of it with no arguments returns a result that is not an error and carries content: structured content, or at least one non-empty content block such as text. |

A failing step ends with a `hint:` line for each known cause: an unlinked
identity, an x509 credential that needs unlocking, a missing permission, no
POSIX identity for an x509 service, an unknown tool prefix, nothing answering
at the URL, an untrusted TLS certificate, nothing serving `/mcp/`, a timeout,
and a rejected token (401).
