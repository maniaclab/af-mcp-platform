"""``python -m af_mcp_broker`` (the ``af-mcp-broker`` command) starts uvicorn with the same log config the container image does, and runs the scheduled jobs' subcommands."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import uvicorn
from uvicorn_startup_logs_support import _container_log_config_args

from af_mcp_broker import __main__ as entrypoint

if TYPE_CHECKING:
    from af_mcp_broker.config import Settings


@pytest.mark.parametrize("argv", [[], ["serve"]])
def test_main_starts_uvicorn_with_the_container_log_config(
    monkeypatch: pytest.MonkeyPatch, argv: list[str]
) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))

    entrypoint.main(argv)

    [kwargs] = calls
    assert ["--log-config", kwargs["log_config"]] == _container_log_config_args()


@pytest.mark.parametrize(("flags", "force"), [([], False), (["--force"], True)])
def test_report_daily_runs_the_report_and_exits_with_its_code(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], force: bool
) -> None:
    runs: list[bool] = []

    async def _run(settings: Settings, *, force: bool) -> int:
        runs.append(force)
        return 3

    monkeypatch.setattr(entrypoint, "run_daily_report", _run)
    monkeypatch.setattr(entrypoint, "configure_logging", lambda level: None)

    with pytest.raises(SystemExit) as exited:
        entrypoint.main(["report", "daily", *flags])

    assert exited.value.code == 3
    assert runs == [force]


@pytest.mark.parametrize(
    ("argv", "runner"),
    [
        (["usage", "rollup"], "run_usage_rollup"),
        (["token", "sweep"], "run_token_sweep"),
        (["credmon", "sync"], "run_credmon_sync"),
        (["offboarding", "sweep"], "run_offboarding_sweep"),
    ],
)
def test_a_job_command_runs_its_job_and_exits_with_its_code(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], runner: str
) -> None:
    runs: list[Settings] = []

    async def _run(settings: Settings) -> int:
        runs.append(settings)
        return 3

    monkeypatch.setattr(entrypoint, runner, _run)
    monkeypatch.setattr(entrypoint, "configure_logging", lambda level: None)

    with pytest.raises(SystemExit) as exited:
        entrypoint.main(argv)

    assert exited.value.code == 3
    assert len(runs) == 1


def test_an_unknown_command_is_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exited:
        entrypoint.main(["report", "weekly"])

    assert exited.value.code == 2
    assert "invalid choice" in capsys.readouterr().err
