"""Environment / broker diagnostics: does this account actually give Level 2 XAUUSD?

Run before anything else on a new account:

    python -m bot doctor -c config.toml
"""

from __future__ import annotations

import platform
import sys
import time

from bot.config import Config
from bot.feeds.mt5_dom import import_mt5
from bot.symbols import broker_candidates, mapped_broker, resolve_instrument


def run(config: Config) -> int:
    print(f"python           : {sys.version.split()[0]} ({platform.system()})")
    print(
        f"symbol (config)  : {config.symbol.name!r} "
        f"broker_symbol={config.symbol.broker_symbol!r}"
    )

    try:
        mt5 = import_mt5()
    except Exception as exc:
        print(f"MetaTrader5      : NOT AVAILABLE - {exc}")
        print("\nVerdict: install the bot on Windows next to a running MT5 terminal.")
        return 1

    print(f"MetaTrader5 pkg  : {mt5.__version__}")
    if not mt5.initialize():
        print(f"initialize()     : FAILED {mt5.last_error()}")
        print("\nVerdict: open MT5, log into the account, enable algorithmic trading.")
        return 1

    problems = 0
    try:
        terminal = mt5.terminal_info()
        account = mt5.account_info()
        if account is None:
            print(f"account_info()   : FAILED {mt5.last_error()}")
            print("  ! MT5 accepted initialize() but is not answering account requests")
            print("  ! open the terminal, log in, enable Algo Trading, then rerun doctor")
            return 1
        print(
            f"account          : {account.login} {account.server} "
            f"equity={account.equity:.2f} {account.currency} leverage=1:{account.leverage}"
        )
        if terminal:
            print(
                f"terminal         : build {terminal.build} "
                f"trade_allowed={terminal.trade_allowed} connected={terminal.connected}"
            )
            if not terminal.trade_allowed:
                print("  ! algorithmic trading is disabled in the terminal settings")
                problems += 1

        # -- which symbol is gold on THIS account? -------------------------------
        preferred = config.symbol.broker_symbol or config.symbol.name
        source = config.signal_instrument()
        server = str(getattr(account, "server", "") or "") if account else ""
        login = int(getattr(account, "login", 0) or 0) if account else 0
        block_key = config.mapping.block(server=server, login=login)[0]
        print(f"mapping          : {config.mapping.summary()}")
        print(f"mapping block    : {block_key or '(none - using fallbacks)'}")
        try:
            instrument = resolve_instrument(
                mt5,
                source=source,
                mapping=config.mapping,
                preferred=preferred,
                server=server,
                login=login,
            )
        except LookupError as exc:
            print(f"symbol resolve   : FAILED - {exc}")
            print(f"\nVerdict: add [mapping.\"{server or 'default'}\"] {source!r} = \"<symbol>\".")
            return 1
        symbol = instrument.broker_symbol
        print(f"symbol resolved  : {symbol}  ({instrument.origin})")
        if instrument.origin != "mapping":
            print(
                f"  note: from {instrument.origin}, not from a [mapping] block. Pin it with"
                f"\n        [mapping.\"{server or 'default'}\"]\n        {source!r} = {symbol!r}"
            )
            problems += 1

        if not mt5.symbol_select(symbol, True):
            print(f"symbol_select    : FAILED {mt5.last_error()}")
            return 1

        info = mt5.symbol_info(symbol)
        if info is None:
            print(f"symbol_info      : FAILED {mt5.last_error()}")
            return 1

        # These are the numbers the bot sizes from once it connects.
        print(
            f"contract         : digits={info.digits} point={info.point} "
            f"tick_size={info.trade_tick_size} tick_value={info.trade_tick_value} "
            f"lot_step={info.volume_step} min={info.volume_min} max={info.volume_max}"
        )
        tick_size = info.trade_tick_size or info.point or 0.0
        if tick_size > 0 and info.point:
            print(
                f"spread           : {info.spread} points "
                f"({info.spread * info.point / tick_size:.1f} ticks)"
            )
        else:
            print(f"spread           : {info.spread} points (tick size unknown)")
            problems += 1
        print(
            f"fills            : bitmask={info.filling_mode} "
            f"(FOK={bool(info.filling_mode & 1)} IOC={bool(info.filling_mode & 2)})"
        )

        # -- is the market actually open? ----------------------------------------
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            print("tick             : NONE (market closed?)")
            problems += 1
        else:
            stamp = max(
                float(getattr(tick, "time_msc", 0) or 0) / 1000.0,
                float(getattr(tick, "time", 0) or 0),
            )
            age = time.time() - stamp if stamp else float("inf")
            state = "fresh" if age <= 90 else "STALE - market closed or disconnected"
            print(f"tick             : bid={tick.bid} ask={tick.ask} age={age:.0f}s ({state})")
            if age > 90:
                problems += 1
            if tick.bid and tick.ask and tick_size > 0:
                print(
                    f"live spread      : {(tick.ask - tick.bid) / tick_size:.1f} ticks "
                    "(the gate now checks this, not the signal venue)"
                )
        print(f"trade_mode       : {info.trade_mode} (4 = full trading)")

        # -- Depth of Market test ------------------------------------------------
        if not mt5.market_book_add(symbol):
            print(f"market_book_add  : FAILED {mt5.last_error()}")
            print(
                "\nVerdict: this broker publishes NO Level 2 for "
                f"{symbol}. Use feed.type = 'hyperliquid' (free gold perp depth)."
            )
            return 1

        try:
            polls = _poll_dom(mt5, symbol)
        finally:
            mt5.market_book_release(symbol)

        if polls is None or not polls:
            print("market_book_get  : empty (no depth events arrived)")
            problems += 1
        else:
            first = polls[0]
            sizes = {round(float(getattr(i, "volume_real", 0.0) or i.volume), 4) for i in first}
            bids = sum(1 for i in first if int(i.type) in (2, 4))
            asks = sum(1 for i in first if int(i.type) in (1, 3))
            print(
                f"depth            : {len(first)} levels ({bids} bid / {asks} ask), "
                f"distinct sizes={len(sizes)}, updates in 3s={len(polls)}"
            )
            if not sizes or sizes == {0.0}:
                print("  ! all depth sizes are zero -> synthetic ladder, no real liquidity")
                problems += 1
            elif len(sizes) <= 2 and len(first) > 4:
                print("  ! near-constant sizes across levels -> likely a synthetic ladder")
                problems += 1
            if bids == 0 or asks == 0:
                print("  ! one side of the book is empty")
                problems += 1

        print()
        if problems:
            print(
                "Verdict: fix the warnings above; the DOM is missing or synthetic, so do\n"
                "not build signals on it. Use feed.type = 'hyperliquid' for the signal and\n"
                "MT5 only for execution."
            )
            return 1
        print("Verdict: the broker appears to publish a two-sided Depth of Market.")
        print("Still compare its sizes with a real venue feed before trusting it.")
        return 0
    finally:
        mt5.shutdown()


def _print_persist(block_key: str, wanted: dict[str, str]) -> None:
    """Show the TOML lines that make the tested mapping permanent."""
    if not wanted:
        return
    block = block_key or "default"
    header = "[mapping.default]" if block == "default" else f'[mapping."{block}"]'
    print("\nto persist, add to your config:")
    print(header)
    for source, broker in wanted.items():
        print(f'"{source}" = "{broker}"')


def show_symbols(
    config: Config,
    overrides: list[tuple[str, str]] | None = None,
    account: str = "",
) -> int:
    """Show every account block, the one this account uses, and the broker's symbols.

    ``overrides`` are ``(instrument, broker_symbol)`` pairs to try for the selected
    account - the real one when a terminal is present, or ``--account`` when not.
    """
    source = config.signal_instrument()
    preferred = config.symbol.broker_symbol or config.symbol.name
    wanted = dict(overrides or {})  # keeps the last --set per instrument

    print(f"feed              : {config.feed.type}")
    print(f"signal instrument : {source}")
    if config.mapping.accounts:
        for key, block in config.mapping.accounts.items():
            entries = ", ".join(f"{k} -> {v}" for k, v in block.items()) or "empty"
            print(f"block {key!r:<22}: {entries}")
    else:
        print("blocks            : (none) - falls back to detection")

    server = account
    try:
        mt5 = import_mt5()
    except Exception:
        key, block = config.mapping.block(server=server)
        print("terminal          : not available here - run this on the Windows box to verify")
        print(f"account block     : {key or '(none - using fallbacks)'}")
        used = dict(block)
        used.update(wanted)
        print(f"would use         : {mapped_broker(used, source) or preferred}")
        _print_persist(key, wanted)
        return 0

    if not mt5.initialize():
        print(f"initialize()      : FAILED {mt5.last_error()}")
        return 1
    try:
        info_account = mt5.account_info()
        if info_account is None:
            print(f"account_info()    : FAILED {mt5.last_error()}")
            print("  ! open the terminal, log in, enable Algo Trading, then rerun doctor")
            return 1
        server = str(getattr(info_account, "server", "") or "") or server
        login = int(getattr(info_account, "login", 0) or 0)
        print(f"account           : {login} {server}")
        key, block = config.mapping.block(server=server, login=login)
        print(f"account block     : {key or '(none - using fallbacks)'}")

        used = dict(block)
        used.update(wanted)
        try:
            instrument = resolve_instrument(mt5, source=source, mapping=used, preferred=preferred)
        except LookupError as exc:
            print(f"resolve           : FAILED - {exc}")
            _print_persist(key, wanted)
            return 1
        print(f"resolved          : {instrument.broker_symbol}  ({instrument.origin})")

        info = mt5.symbol_info(instrument.broker_symbol)
        if info is not None:
            print(
                "contract          : "
                f"tick_size={info.trade_tick_size} tick_value={info.trade_tick_value} "
                f"min={info.volume_min} step={info.volume_step} digits={info.digits}"
            )
        else:
            print("contract          : symbol_info() returned None")

        print("\ngold-like symbols at this broker:")
        for name, desc, score in broker_candidates(mt5):
            print(f"  {name:<16} {score:>3}  {desc[:52]}")

        _print_persist(key, wanted)
        return 0
    finally:
        mt5.shutdown()


def _poll_dom(mt5, symbol: str, seconds: float = 3.0, interval: float = 0.1):
    seen = []
    deadline = time.time() + seconds
    while time.time() < deadline:
        items = mt5.market_book_get(symbol)
        if items:
            seen.append(items)
        time.sleep(interval)
    return seen
