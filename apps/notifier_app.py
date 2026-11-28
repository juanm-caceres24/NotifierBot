"""Main CLI entrypoint for running NotifierBot."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from notifierbot import __version__
from notifierbot.config import (
    DEFAULT_CONFIG_PATH,
    ConfigError,
    bootstrap_minimal_config,
    load_config,
)
from notifierbot.runtime import NotifierRunner


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="notifier_app.py",
        description="Run the NotifierBot event ingestion, routing, and notification engine.",
    )
    parser.add_argument(
        "config",
        nargs="?",
        default=None,
        help=f"Path to root JSON configuration file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Format and route events without sending outbound network notifications or updating state",
    )
    parser.add_argument(
        "--test-send",
        action="store_true",
        help="Send one diagnostic test notification to every enabled channel and exit",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Poll all enabled pull sources once and exit cleanly",
    )
    parser.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Stop cleanly after completing N poll cycles",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress INFO logs (WARNING and ERROR only)",
    )
    parser.add_argument(
        "--log-level",
        default=None,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Override configured runtime.log_level",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"NotifierBot {__version__}",
    )
    return parser


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
        force=True,
    )
    for handler in logging.getLogger().handlers:
        if handler.formatter is not None:
            handler.formatter.converter = time.gmtime


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.max_cycles is not None and args.max_cycles < 1:
        parser.error("--max-cycles must be >= 1")

    used_default = args.config is None
    cfg_path = DEFAULT_CONFIG_PATH if used_default else Path(args.config)

    bootstrapped = False
    if not cfg_path.exists():
        # Auto-bootstrap a minimal empty config only for the default configs/notifier.json path
        is_exact_default = used_default or cfg_path.parts == DEFAULT_CONFIG_PATH.parts
        if is_exact_default:
            try:
                bootstrapped = bootstrap_minimal_config(cfg_path)
            except OSError as exc:
                print(f"I/O error bootstrapping config '{cfg_path}': {exc}", file=sys.stderr)
                return 1
        else:
            print(f"Configuration error: file not found: {cfg_path}", file=sys.stderr)
            return 2

    try:
        config = load_config(cfg_path)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    effective_level = args.log_level or ("WARNING" if args.quiet else config.runtime.log_level)
    _configure_logging(effective_level)
    logger = logging.getLogger("notifierbot.cli")

    if bootstrapped:
        logger.info(
            "Auto-created minimal configuration at '%s' (0 sources, 0 channels, 0 routes).",
            cfg_path,
        )

    try:
        runner = NotifierRunner(config)
    except (OSError, RuntimeError) as exc:
        print(f"Runtime initialization error: {exc}", file=sys.stderr)
        return 1

    if args.test_send:
        if not runner.channels:
            logger.warning(
                "No enabled channels configured in '%s'. Nothing to send.", cfg_path
            )
            return 0
        results = runner.send_test_notification(dry_run=args.dry_run)
        failed = 0
        for res in results:
            if res.ok:
                status_label = "dry-run" if res.skipped else f"ok (status={res.status_code or 'local'})"
                logger.info("Test notification channel=%s: %s", res.channel_id, status_label)
            else:
                failed += 1
                logger.error("Test notification channel=%s FAILED: %s", res.channel_id, res.error)
        return 1 if failed > 0 else 0

    try:
        return runner.run_forever(
            dry_run=args.dry_run,
            once=args.once,
            max_cycles=args.max_cycles,
        )
    except (OSError, RuntimeError) as exc:
        print(f"Runtime error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
