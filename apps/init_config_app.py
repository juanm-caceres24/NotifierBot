"""CLI entrypoint to initialize local gitignored NotifierBot configurations."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from notifierbot.config import (
    DEFAULT_CONFIG_PATH,
    ConfigError,
    init_config_workspace,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="init_config_app.py",
        description="Initialize local gitignored NotifierBot configuration files from templates.",
    )
    parser.add_argument(
        "--config",
        default=str(DEFAULT_CONFIG_PATH),
        help=f"Target root configuration file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--with-demo",
        action="store_true",
        help="Copy and idempotently register the offline synthetic demo source + console channel",
    )
    parser.add_argument(
        "--copy-examples",
        action="store_true",
        help="Copy reference source and channel templates into configs/ without registering them",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing configuration files with clean template defaults",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress non-error output",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg_path = Path(args.config)

    try:
        result = init_config_workspace(
            cfg_path,
            with_demo=args.with_demo,
            copy_examples=args.copy_examples,
            force=args.force,
        )
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"I/O error: {exc}", file=sys.stderr)
        return 1

    if not args.quiet:
        print(f"NotifierBot configuration initialized at: {result.config_path}")
        for path in result.created_files:
            print(f"  [created]     {path}")
        for path in result.overwritten_files:
            print(f"  [overwritten] {path}")
        for path in result.skipped_files:
            print(f"  [kept]        {path}")
        if args.with_demo:
            if result.updated_notifier_json:
                print(f"  [updated]     Registered demo_synthetic -> console in {result.config_path}")
            else:
                print(f"  [unchanged]   Demo route already registered in {result.config_path}")
            print("Next step: ./scripts/run.sh --once")
        elif args.copy_examples:
            print("Next step: customize files in configs/ and register them in configs/notifier.json")
        else:
            print("Next step: run './scripts/init_config.sh --with-demo' or '--copy-examples'")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
