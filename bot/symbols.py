"""Resolve a logical instrument to whatever the broker calls it.

The same spot-gold contract is ``XAUUSD`` at Exness, ``GOLD`` at XM, ``XAUUSDm``
on an XM micro account, and ``XAUUSD.a`` / ``GOLD#`` / ``XAUUSD.raw`` elsewhere.
Demo and live servers of one broker often disagree too, so nothing in the strategy
may depend on the broker's spelling. The config names a *preferred* symbol and this
module asks the terminal which symbol actually exists.

    resolved, candidates = resolve_gold_symbol(mt5, "XAUUSD")
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Suffixes brokers append to the base name of the instrument.
SUFFIXES = (
    "", ".a", ".b", ".c", ".i", ".m", ".pro", ".raw", ".ecn", ".stp", ".std",
    ".cash", ".spot", ".mini", ".micro", "-ECN", "-PRO", "#", "m", "c", "a",
)

# Base names the same instrument is sold under.
BASE_NAMES = ("XAUUSD", "GOLD", "GOLDUSD", "XAU/USD")

_OTHER_METALS = ("XAG", "XPT", "XPD")  # silver, platinum, palladium
_OTHER_QUOTES = ("EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD", "CNH", "MXN", "TRY")


def _compact(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (name or "").upper())


def gold_score(name: str, description: str = "") -> int:
    """Rank how likely ``name`` is spot gold quoted in USD. ``0`` means not gold."""
    key = _compact(name)
    if not key:
        return 0
    if any(metal in key for metal in _OTHER_METALS):
        return 0
    if any(quote in key for quote in _OTHER_QUOTES):
        return 0
    if "XAUUSD" in key:
        return 100
    if key.startswith("GOLD"):
        return 90
    if "XAU" in key and "USD" in key:
        return 80
    words = (description or "").lower()
    if "gold" in words and ("us dollar" in words or "usd" in words):
        return 60
    return 0


def _strip_suffix(name: str) -> str:
    """``XAUUSD.raw`` -> ``XAUUSD``; leaves names without a known suffix alone."""
    stem = re.sub(
        r"([.\-_#](?:raw|ecn|stp|pro|std|cash|spot|mini|micro))$", "", name, flags=re.I
    )
    if stem and stem != name:
        return stem
    for suffix in ("m", "c", "a", "i", "b", "#"):
        if name.endswith(suffix) and len(name) > len(suffix) + 3:
            return name[: -len(suffix)]
    return name


def probe_order(preferred: str = "") -> list[str]:
    """Names to try, most specific first."""
    bases: list[str] = []
    if preferred:
        bases.append(preferred)
        stem = _strip_suffix(preferred)
        if stem and stem != preferred:
            bases.append(stem)
    bases.extend(BASE_NAMES)

    out: list[str] = []
    seen: set[str] = set()
    for base in bases:
        for suffix in SUFFIXES:
            name = base + suffix
            if name.lower() in seen:
                continue
            seen.add(name.lower())
            out.append(name)
    return out


def _exists(mt5: Any, name: str) -> bool:
    try:
        if mt5.symbol_info(name) is not None:
            return True
    except Exception:
        return False
    try:
        return bool(mt5.symbol_select(name, True)) and mt5.symbol_info(name) is not None
    except Exception:
        return False


def resolve_gold_symbol(mt5: Any, preferred: str = "") -> tuple[str | None, list[str]]:
    """Return ``(resolved_name, gold_like_candidates)``.

    Resolution order:

    1. the configured name (or its variants) if the terminal knows it,
    2. otherwise the best-ranked gold symbol the terminal lists.

    ``(None, [...])`` means this broker does not offer spot gold in USD.
    """
    available: dict[str, str] = {}
    try:
        for sym in mt5.symbols_get() or ():
            name = str(getattr(sym, "name", "") or "")
            if name:
                available[name] = str(getattr(sym, "description", "") or "")
    except Exception:
        available = {}

    # 1. Trust the configured name, but only if the terminal actually has it.
    for probe in probe_order(preferred)[: len(SUFFIXES) + 2]:
        if probe in available or _exists(mt5, probe):
            return probe, sorted(available)

    # 2. Fall back to the terminal's own symbol list.
    ranked = sorted(
        ((gold_score(name, desc), name) for name, desc in available.items()),
        key=lambda item: (-item[0], len(item[1]), item[1]),
    )
    names = [name for score, name in ranked if score > 0]
    if names:
        return names[0], names
    return None, names


# --------------------------------------------------------------- instrument map
@dataclass(frozen=True)
class BrokerInstrument:
    """Which broker symbol carries a signal instrument, and why."""

    source: str        # the signal venue's id, e.g. "xyz:GOLD"
    broker_symbol: str  # the trade venue's id, e.g. "XAUUSD"
    origin: str        # "mapping" | "config" | "auto"


@dataclass(frozen=True)
class SymbolMap:
    """Every account's instrument -> broker symbols, from one ``[mapping]`` table.

    Blocks are keyed by what MT5 reports for the account: the server name, the
    login, ``"server:login"``, or ``"default"`` for anything not listed.
    """

    accounts: dict[str, dict[str, str]]

    @staticmethod
    def empty() -> "SymbolMap":
        return SymbolMap({})

    @staticmethod
    def from_flat(flat: dict[str, str] | None) -> "SymbolMap":
        """Wrap a plain instrument -> symbol table as the ``default`` block."""
        return SymbolMap({"default": dict(flat)} if flat else {})

    def __bool__(self) -> bool:
        return any(self.accounts.values())

    def block(self, *, server: str = "", login: int | str = 0) -> tuple[str, dict[str, str]]:
        """The block for this account, as ``(key as written, symbols)``.

        Matching ignores case and tries ``"server:login"``, then the server name,
        then the login, then ``"default"``. Returns ``("", {})`` if nothing fits.
        """
        normalized = {k.strip().lower(): (k, v) for k, v in self.accounts.items()}
        candidates = (
            f"{server}:{login}" if server and login else "",
            server,
            str(login) if login else "",
            "default",
        )
        for candidate in candidates:
            key = (candidate or "").strip().lower()
            if key and key in normalized:
                return normalized[key]
        return "", {}

    def summary(self) -> str:
        if not self.accounts:
            return "(empty - falls back to detection)"
        return ", ".join(f'{k} ({len(v)})' for k, v in self.accounts.items())


def validate_block(raw: dict[str, Any], where: str = "[mapping]") -> dict[str, str]:
    """Validate one account block: instrument id -> broker symbol."""
    clean: dict[str, str] = {}
    for source, broker in raw.items():
        key = str(source).strip()
        if not key:
            raise ValueError(f"{where}: instrument ids must be non-empty")
        if not isinstance(broker, str):
            raise ValueError(f'{where}: {key!r} must be a symbol name string, e.g. "GOLD"')
        clean[key] = broker.strip()
    return clean


def validate_mapping(raw: dict[str, Any] | None) -> SymbolMap:
    """Validate ``[mapping]``: per-account blocks, or the legacy flat form.

    ``[mapping]`` with plain ``"instrument" = "symbol"`` lines is shorthand for
    ``[mapping.default]``, so single-account configs keep working.
    """
    if raw is None:
        return SymbolMap.empty()
    if not isinstance(raw, dict):
        raise ValueError("[mapping] must be a table")
    if not raw:
        return SymbolMap.empty()

    tables = {name: block for name, block in raw.items() if isinstance(block, dict)}
    if tables:
        if len(tables) != len(raw):
            raise ValueError(
                "[mapping] mixes account blocks with flat instrument lines; put the "
                "fallback under [mapping.default] instead"
            )
        accounts: dict[str, dict[str, str]] = {}
        seen: dict[str, str] = {}
        for name, block in raw.items():
            key = str(name).strip()
            if not key:
                raise ValueError("[mapping] account keys must be non-empty")
            if key.lower() in seen:
                raise ValueError(
                    f"[mapping] {seen[key.lower()]!r} and {key!r} name the same account"
                )
            seen[key.lower()] = key
            accounts[key] = validate_block(block, f'[mapping."{key}"]')
        return SymbolMap(accounts)

    return SymbolMap({"default": validate_block(raw)})


def mapped_broker(mapping: dict[str, str] | None, source: str) -> str | None:
    """The explicit entry for ``source`` (case and spaces ignored), if any."""
    if not mapping or not source:
        return None
    key = _compact(source)
    for candidate, broker in mapping.items():
        if _compact(candidate) == key and broker:
            return broker
    return None


def select_block(
    mapping: "SymbolMap | dict[str, str] | None", *, server: str = "", login: int | str = 0
) -> tuple[str, dict[str, str]]:
    """``(block key, symbols)`` for an account, accepting a bare table too."""
    if mapping is None:
        return "", {}
    if isinstance(mapping, SymbolMap):
        return mapping.block(server=server, login=login)
    if any(isinstance(value, dict) for value in mapping.values()):
        # The TOML shape (account -> symbols), not a single account block.
        return validate_mapping(mapping).block(server=server, login=login)
    return "", dict(mapping)


def broker_candidates(mt5: Any, limit: int = 15) -> list[tuple[str, str, int]]:
    """Gold-like symbols this terminal offers, as ``(name, description, score)``."""
    out: list[tuple[str, str, int]] = []
    try:
        for sym in mt5.symbols_get() or ():
            name = str(getattr(sym, "name", "") or "")
            desc = str(getattr(sym, "description", "") or "")
            score = gold_score(name, desc)
            if name and score:
                out.append((name, desc, score))
    except Exception:
        return []
    out.sort(key=lambda item: (-item[2], len(item[0]), item[0]))
    return out[:limit]


def resolve_instrument(
    mt5: Any | None,
    *,
    source: str,
    mapping: "SymbolMap | dict[str, str] | None" = None,
    preferred: str = "",
    allow_auto: bool = True,
    server: str = "",
    login: int | str = 0,
) -> BrokerInstrument:
    """Decide which broker symbol belongs to ``source`` for this account.

    Precedence: the account's manual ``[mapping]`` block, then ``[symbol]
    broker_symbol``, then auto-detection. A mapping that names a symbol the terminal
    does not have is an error rather than a fallback - mapping is a deliberate act,
    and a typo must not silently trade a different instrument.
    """
    key, symbols = select_block(mapping, server=server, login=login)
    where = f'[mapping."{key}"]' if key else "[mapping]"
    mapped = mapped_broker(symbols, source)
    if mapped:
        if mt5 is None or _exists(mt5, mapped):
            return BrokerInstrument(source, mapped, "mapping")
        raise LookupError(
            f"{where} {source!r} = {mapped!r}, but the broker has no such symbol. "
            f"Gold-like symbols it does have: {[n for n, _, _ in broker_candidates(mt5)]}"
        )

    if preferred and (mt5 is None or _exists(mt5, preferred)):
        return BrokerInstrument(source, preferred, "config")

    if not allow_auto:
        raise LookupError(
            f"no mapping entry for {source!r} and auto-detection is disabled; set "
            f"[symbol] broker_symbol or add [mapping.default] {source!r} = "
            f'"<broker symbol>"'
        )

    resolved, candidates = resolve_gold_symbol(mt5, preferred)
    if resolved is None:
        raise LookupError(
            f"could not resolve {source!r} to a broker symbol; "
            f"gold-like candidates: {candidates[:8]}"
        )
    return BrokerInstrument(source, resolved, "auto")
