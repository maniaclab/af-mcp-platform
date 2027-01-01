"""The ``af-mcp-broker`` command: the broker server, and the jobs the chart's CronJobs run with the broker's own image and the settings each job reads.

``af-mcp-broker`` (or ``af-mcp-broker serve``) starts the server. The job
subcommands each run one pass and exit:

- ``af-mcp-broker report daily [--force]`` enqueues the daily status report
  (reports/run.py);
- ``af-mcp-broker usage rollup`` runs one usage retention pass
  (usage/rollup.py);
- ``af-mcp-broker credmon sync`` runs one HTCondor credmon cycle
  (wiring/credmon_job.py);
- ``af-mcp-broker token sweep`` sweeps expired records from the Vault token
  registry (token_sweep.py);
- ``af-mcp-broker offboarding sweep`` removes the stored credentials of users
  who have left the platform (wiring/offboarding_job.py).

A job subcommand loads ``Settings`` from the environment as the server does,
configures the same JSON logging, and exits with the job's exit code. It does
not run the server's startup check (``Settings.validate_server_settings``),
so it needs none of the settings only the server reads.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import uvicorn

from af_mcp_broker.config import Settings
from af_mcp_broker.logging import configure_logging
from af_mcp_broker.reports.run import run_daily_report
from af_mcp_broker.token_sweep import run_token_sweep
from af_mcp_broker.usage.rollup import run_usage_rollup
from af_mcp_broker.wiring.credmon_job import run_credmon_sync
from af_mcp_broker.wiring.offboarding_job import run_offboarding_sweep

if TYPE_CHECKING:
    from collections.abc import Sequence

# The file Containerfile.broker's CMD passes as --log-config: uvicorn's own
# lifecycle lines are JSON like the broker's, whichever way it is started.
UVICORN_LOG_CONFIG = Path(__file__).with_name("uvicorn_log_config.json")


def _serve() -> None:
    uvicorn.run(
        "af_mcp_broker.app:app",
        host="0.0.0.0",  # noqa: S104 -- container entrypoint; network exposure is restricted by the chart's NetworkPolicy
        port=8080,
        log_config=str(UVICORN_LOG_CONFIG),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="af-mcp-broker")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="run the broker server (the default)")
    report = commands.add_parser("report", help="send a scheduled report")
    reports = report.add_subparsers(dest="job", required=True)
    daily = reports.add_parser(
        "daily", help="enqueue the daily status report for REPORT_DAILY_CHANNELS"
    )
    daily.add_argument(
        "--force",
        action="store_true",
        help="enqueue it even if today's report was already sent (a test resend)",
    )
    usage = commands.add_parser("usage", help="maintain the usage store")
    usage.add_subparsers(dest="job", required=True).add_parser(
        "rollup",
        help="fold raw usage rows past USAGE_RETENTION_DAYS into the daily rollup",
    )
    credmon = commands.add_parser("credmon", help="the HTCondor credmon storer")
    credmon.add_subparsers(dest="job", required=True).add_parser(
        "sync", help="store every qualifying user's top tokens in credd once"
    )
    token = commands.add_parser("token", help="maintain the token registry")
    token.add_subparsers(dest="job", required=True).add_parser(
        "sweep", help="remove expired records from the Vault token registry"
    )
    offboarding = commands.add_parser(
        "offboarding", help="remove what users who left the platform hold"
    )
    offboarding.add_subparsers(dest="job", required=True).add_parser(
        "sweep",
        help="remove the stored credentials, PATs and client approvals of users "
        "gone for OFFBOARDING_GRACE_DAYS (only logs them while OFFBOARDING_DRY_RUN)",
    )
    return parser


async def _run_job(args: argparse.Namespace, settings: Settings) -> int:
    match (args.command, args.job):
        case ("usage", "rollup"):
            return await run_usage_rollup(settings)
        case ("credmon", "sync"):
            return await run_credmon_sync(settings)
        case ("token", "sweep"):
            return await run_token_sweep(settings)
        case ("offboarding", "sweep"):
            return await run_offboarding_sweep(settings)
        case _:
            return await run_daily_report(settings, force=args.force)


def main(argv: Sequence[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    if args.command in (None, "serve"):
        _serve()
        return
    settings = Settings()
    configure_logging(settings.log_level)
    sys.exit(asyncio.run(_run_job(args, settings)))


if __name__ == "__main__":
    main()
