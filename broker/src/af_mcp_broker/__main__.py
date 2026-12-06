"""The ``af-mcp-broker`` command: the broker server, and the jobs the chart's CronJobs run with the broker's own image and environment.

``af-mcp-broker`` (or ``af-mcp-broker serve``) starts the server.
``af-mcp-broker report daily [--force]`` enqueues the daily status report
(reports/run.py). A job subcommand loads ``Settings`` from the environment
as the server does, configures the same JSON logging, and exits with the
job's exit code.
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
    reports = report.add_subparsers(dest="report", required=True)
    daily = reports.add_parser(
        "daily", help="enqueue the daily status report for REPORT_DAILY_CHANNELS"
    )
    daily.add_argument(
        "--force",
        action="store_true",
        help="enqueue it even if today's report was already sent (a test resend)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    if args.command in (None, "serve"):
        _serve()
        return
    settings = Settings()
    configure_logging(settings.log_level)
    sys.exit(asyncio.run(run_daily_report(settings, force=args.force)))


if __name__ == "__main__":
    main()
