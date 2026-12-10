"""Command line entry point.

    python -m bot doctor -c config.toml     # is this broker's Level 2 real?
    python -m bot run    -c config.toml     # start the engine
"""

from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import replace
from pathlib import Path

from bot import settings as settings_store
from bot.config import Config, ConfigError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bot", description="XAUUSD Level 2 trading bot")
    sub = parser.add_subparsers(dest="command", required=True)

    aliases = {"analyse": ["analyze"]}
    for name, help_text in (
        ("run", "start the trading engine in the foreground"),
        ("serve", "start the engine plus the local web dashboard"),
        ("doctor", "check platform, account and Depth of Market quality"),
        ("symbols", "show or test the signal -> broker symbol mapping"),
        ("analyse", "summarise the per-trade detail log (session, exit reason, score)"),
    ):
        p = sub.add_parser(name, help=help_text, aliases=aliases.get(name, ()))
        p.add_argument("-c", "--config", default="config.toml", help="path to the TOML config")
        if name == "run":
            p.add_argument("--paper", action="store_true", help="force paper execution")
            p.add_argument("--live", action="store_true", help="force live MT5 execution")
        if name == "run":
            p.add_argument(
                "--csv",
                default="",
                metavar="PATH",
                help="replay this book CSV instead of the configured feed (forward test)",
            )
        if name in ("run", "serve"):
            p.add_argument(
                "--lots",
                type=float,
                default=None,
                metavar="LOTS",
                help="fixed lot size for every order (default: size from risk_per_trade_pct)",
            )
        if name == "serve":
            p.add_argument("--host", default="127.0.0.1", help="bind address (use 0.0.0.0 in a VM)")
            p.add_argument("--port", type=int, default=8787, help="dashboard port")
        if name == "analyse":
            p.add_argument(
                "--file",
                default="",
                metavar="PATH",
                help="detail CSV to read (default: <trade_log stem>_details.csv)",
            )
        if name == "symbols":
            p.add_argument(
                "--set",
                action="append",
                default=[],
                metavar="SOURCE=BROKER",
                help="test a mapping for the selected account (repeatable)",
            )
            p.add_argument(
                "--account",
                default="",
                help="account server name to preview when no terminal is available",
            )

    args = parser.parse_args(argv)

    try:
        config = Config.load(args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    file_config = config
    overrides: dict = {}
    if args.command == "run":
        # Settings saved in the dashboard (or by hand) live next to the config;
        # layer them on so a `run`/bat start honours them instead of the TOML
        # defaults.
        settings_path = Path(args.config).with_suffix(".settings.json")
        overrides = settings_store.load(settings_path)
        config = settings_store.apply_overrides(config, overrides)
        if getattr(args, "paper", False) or getattr(args, "live", False):
            mode = "live" if args.live else "paper"
            config = replace(config, execution=replace(config.execution, mode=mode))

    if getattr(args, "csv", ""):
        config = replace(
            config,
            feed=replace(
                config.feed, type="csv", csv_path=args.csv, replay_speed=0.0, loop_replay=False
            ),
        )

    lots = getattr(args, "lots", None)
    if lots is not None:
        if not lots > 0:
            print(f"--lots must be greater than 0 (got {lots})", file=sys.stderr)
            return 2
        config = replace(config, risk=replace(config.risk, fixed_lots=lots))

    logging.basicConfig(
        level=getattr(logging, config.logging.level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    # Mirror all bot activity to a separate log file so a run can be reviewed
    # after the fact (skips, blocks, trend state, fills, exits) without the
    # console. Append mode so restarts keep history.
    log_path = config.logging.log_file or ""
    if not log_path:
        log_path = str(Path(config.logging.trade_log).with_suffix(".log"))
    log_file = Path(log_path)
    if log_file.parent and str(log_file.parent):
        log_file.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
    file_handler.setLevel(getattr(logging, config.logging.level.upper(), logging.INFO))
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    )
    logging.getLogger().addHandler(file_handler)
    logging.getLogger("bot.settings").info("activity log: %s", log_file)

    # Dedicated file for feed diagnostics (fetches, outages, retries, gaps).
    feed_log_path = config.logging.feed_log or ""
    if not feed_log_path:
        feed_log_path = str(Path(config.logging.trade_log).with_name(Path(config.logging.trade_log).stem + "_feed.log"))
    feed_log_file = Path(feed_log_path)
    if feed_log_file.parent and str(feed_log_file.parent):
        feed_log_file.parent.mkdir(parents=True, exist_ok=True)
    feed_handler = logging.FileHandler(feed_log_file, mode="a", encoding="utf-8")
    feed_handler.setLevel(getattr(logging, config.logging.level.upper(), logging.INFO))
    feed_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    )
    # Attach only to the parent so child records propagate once (no duplicates).
    logging.getLogger("bot.feeds").addHandler(feed_handler)
    logging.getLogger("bot.settings").info("feed log: %s", feed_log_file)

    for note in settings_store.describe_overrides(file_config, overrides):
        logging.getLogger("bot.settings").warning("saved setting %s", note)

    if args.command == "doctor":
        from bot.doctor import run as doctor

        return doctor(config)

    if args.command in ("analyse", "analyze"):
        from bot.analysis import run as analyse

        return analyse(config, args.file or None)

    if args.command == "symbols":
        from bot.doctor import show_symbols

        overrides: list[tuple[str, str]] = []
        for raw in args.set:
            if "=" not in raw:
                print(f"bad --set {raw!r} (expected SOURCE=BROKER)", file=sys.stderr)
                return 2
            source, broker = raw.split("=", 1)
            overrides.append((source.strip(), broker.strip()))
        return show_symbols(config, overrides, args.account)

    if args.command == "serve":
        from bot.dashboard import main as serve

        # Settings edited in the browser live next to the config they override.
        settings_path = Path(args.config).with_suffix(".settings.json")
        return serve(config, host=args.host, port=args.port, settings_path=settings_path)

    from bot.engine import Engine
    from bot.execution import build_broker
    from bot.feeds import build_feed

    feed = build_feed(config.feed, config.symbol)
    broker = build_broker(
        config.execution,
        config.symbol,
        mapping=config.mapping,
        source=config.signal_instrument(),
    )
    Engine(config, feed, broker).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
