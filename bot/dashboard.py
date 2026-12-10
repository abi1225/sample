"""Local web dashboard: stdlib HTTP server, no extra dependencies.

    python -m bot serve -c config.toml --port 8787

Serves the single-page UI in ``web/`` and a tiny JSON API over
:class:`bot.state.LiveState`, with start/stop control of the engine thread.
The server binds to loopback by default; the bot itself never needs internet
access for this.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from bot import settings as settings_store
from bot.config import Config
from bot.engine import Engine
from bot.execution import build_broker
from bot.feeds import build_feed
from bot.state import LiveState
from bot.tradelog import details_path, read_rows, summarise

log = logging.getLogger("bot.dashboard")

WEB_ROOT = Path(__file__).resolve().parent.parent / "web"

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json",
}


class EngineController:
    """Runs one Engine in a background thread and restarts it on demand.

    The dashboard can change the venue (paper / live) and the lot size mid-session.
    A venue change rebuilds the broker, so the engine is restarted; a lot size change
    is applied to the running risk manager in place.
    """

    MODES = ("paper", "live")

    def __init__(
        self,
        config: Config,
        state: LiveState,
        settings_path: Path | None = None,
    ) -> None:
        self.base_config = config
        self.settings_path = Path(settings_path) if settings_path else None
        self.overrides = settings_store.load(self.settings_path)
        self.config = settings_store.apply_overrides(config, self.overrides)
        for note in settings_store.describe_overrides(config, self.overrides):
            log.warning(
                "saved setting %s (from %s - edit it there, not in the TOML)",
                note,
                self.settings_path,
            )
        self.state = state
        self.mode = self.config.execution.mode
        self.lots = self.config.risk.fixed_lots
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop: threading.Event | None = None
        self._engine: Engine | None = None

    def running(self) -> bool:
        thread = self._thread
        return bool(thread and thread.is_alive())

    def _config_for_run(self) -> Config:
        return replace(
            self.config,
            execution=replace(self.config.execution, mode=self.mode),
            risk=replace(self.config.risk, fixed_lots=self.lots),
        )

    def start(self) -> bool:
        with self._lock:
            if self.running():
                return False
            config = self._config_for_run()
            stop_event = threading.Event()
            engine = Engine(
                config,
                build_feed(config.feed, config.symbol),
                build_broker(
                    config.execution,
                    config.symbol,
                    mapping=config.mapping,
                    source=config.signal_instrument(),
                ),
                state=self.state,
                stop_event=stop_event,
            )
            self.state.set_controls(mode=self.mode, fixed_lots=self.lots)
            thread = threading.Thread(target=self._run, args=(engine,), name="engine", daemon=True)
            self._engine = engine
            self._thread = thread
            self._stop = stop_event
            thread.start()
            log.info("engine thread started (%s)", self.mode)
            return True

    def stop(self) -> bool:
        with self._lock:
            if not self.running() or self._stop is None:
                return False
            self._stop.set()
            log.info("engine stop requested")
            return True

    def set_mode(self, mode: str) -> dict:
        """Switch between the paper simulator and live MT5 execution."""
        mode = str(mode).strip().lower()
        if mode not in self.MODES:
            raise ValueError("mode must be 'paper' or 'live'")
        with self._lock:
            if mode == self.mode:
                return {"ok": True, "changed": False, "mode": self.mode, "restarted": False}
            was_running = self.running()
            self.mode = mode
            self.state.set_controls(mode=mode)
            if was_running and self._stop is not None:
                self._stop.set()
            log.info("mode -> %s (%s)", mode, "restarting engine" if was_running else "engine stopped")
        restarted = False
        if was_running:
            self._join()
            restarted = self.start()
        return {"ok": True, "changed": True, "mode": mode, "restarted": restarted}

    def set_lots(self, lots: float) -> dict:
        """0 = size from ``risk_per_trade_pct``; anything else is a fixed size."""
        try:
            value = float(lots)
        except (TypeError, ValueError) as exc:
            raise ValueError("lots must be a number (0 = auto)") from exc
        if not math.isfinite(value) or value < 0:
            raise ValueError("lots must be zero or more")
        with self._lock:
            self.lots = value
            engine = self._engine
            running = self.running()
        if engine is not None and running:
            engine.set_fixed_lots(value)
        self.state.set_controls(fixed_lots=value)
        log.info("lots -> %s", "auto" if value <= 0 else value)
        return {"ok": True, "lots": value}

    # -- settings -------------------------------------------------------------------
    def settings_payload(self) -> dict:
        return {
            "ok": True,
            "path": str(self.settings_path) if self.settings_path else "",
            "schema": settings_store.schema(self.config),
        }

    def apply_settings(self, values: dict) -> dict:
        """Validate, persist and apply a partial settings update.

        Risk gates (caps, sizing, martingale, spread) are pushed into a running
        engine immediately; signal and execution settings are used the next time the
        engine starts, because they are baked into the strategy and broker.
        """
        cleaned = settings_store.normalise(values or {})
        if not cleaned:
            raise ValueError("no settings to apply")
        with self._lock:
            merged = {**self.overrides, **cleaned}
            # Persist only what differs from the TOML file, so editing the config by
            # hand still takes effect for every setting not touched in the browser.
            base = settings_store.current(self.base_config)
            merged = {key: value for key, value in merged.items() if value != base.get(key)}
            settings_store.save(self.settings_path, merged)
            self.overrides = merged
            self.config = settings_store.apply_overrides(self.base_config, merged)
            engine = self._engine
            running = self.running()
            config = self._config_for_run()
        live_keys = sorted(key for key in cleaned if settings_store.BY_KEY[key].live)
        pending = sorted(key for key in cleaned if not settings_store.BY_KEY[key].live)
        if running and engine is not None and live_keys:
            engine.apply_limits(config)
        log.info("settings saved: %s", ", ".join(sorted(cleaned)))
        return {
            "ok": True,
            "saved": cleaned,
            "applied_live": live_keys if running else [],
            "restart_to_apply": pending,
        }

    def close_positions(self) -> dict:
        """Ask the engine to flatten at market on its next book update."""
        with self._lock:
            engine = self._engine
            running = self.running()
        if engine is None or not running:
            return {"ok": False, "error": "engine is not running - start it to close positions"}
        engine.request_close_all()
        log.info("manual close requested")
        return {"ok": True, "requested": True}

    def _join(self, timeout: float = 20.0) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _run(self, engine: Engine) -> None:
        try:
            engine.run()
        except Exception as exc:  # surface to the UI instead of dying silently
            log.exception("engine crashed")
            self.state.set_error(f"{type(exc).__name__}: {exc}")


import socket
import struct


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    # Reuse the port as soon as the previous process has closed, including the
    # TIME_WAIT window after an app close, so a restart on the same port works
    # immediately. A second live instance is still rejected before binding by
    # the port-in-use check in ``main``.
    allow_reuse_address = True

    def server_bind(self) -> None:
        # Avoid TIME_WAIT keeping the port busy after the bot is closed, so a
        # restart on the same port works immediately (Windows especially).
        try:
            self.socket.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
            )
        except (OSError, struct.error):
            pass
        super().server_bind()

    def __init__(
        self,
        address: tuple[str, int],
        config: Config,
        state: LiveState,
        web_root: Path = WEB_ROOT,
        settings_path: Path | None = None,
    ) -> None:
        super().__init__(address, DashboardHandler)
        self.config = config
        self.state = state
        self.web_root = Path(web_root)
        self.controller = EngineController(config, state, settings_path=settings_path)
        state.set_controls(mode=self.controller.mode, fixed_lots=self.controller.lots)

    def close(self) -> None:
        """Stop the engine thread and release the listening socket."""
        try:
            self.controller.stop()
        except Exception:
            pass
        try:
            self.controller._join()
        except Exception:
            pass
        self.server_close()

    def __enter__(self) -> "DashboardServer":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class DashboardHandler(BaseHTTPRequestHandler):
    server: DashboardServer
    server_version = "l2bot-dashboard/0.1"

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        path = urlparse(self.path).path
        if path == "/api/state":
            self._send_json(self.server.state.snapshot())
            return
        if path == "/api/health":
            self._send_json({"ok": True, "running": self.server.controller.running()})
            return
        if path == "/api/settings":
            self._send_json(self.server.controller.settings_payload())
            return
        if path == "/api/trades":
            self._send_json(self._trades_payload())
            return
        if path in ("/", "/index.html"):
            self._send_file("index.html")
            return
        self._send_file(path.lstrip("/"))

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        path = urlparse(self.path).path
        if path == "/api/settings":
            payload = self._read_json() or {}
            values = payload.get("values", payload)
            try:
                self._send_json(self.server.controller.apply_settings(values))
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        if path != "/api/engine":
            self._send_json({"ok": False, "error": "not found"}, status=404)
            return
        payload = self._read_json() or {}
        query = parse_qs(urlparse(self.path).query)
        action = payload.get("action") or (query.get("action") or [None])[0]
        controller = self.server.controller
        try:
            if action == "start":
                started = controller.start()
                self._send_json({"ok": True, "started": started, "running": controller.running()})
                return
            if action == "stop":
                stopped = controller.stop()
                self._send_json({"ok": True, "stopped": stopped})
                return
            if action == "mode":
                mode = payload.get("mode") or (query.get("mode") or [None])[0]
                if not mode:
                    self._send_json({"ok": False, "error": "mode is required (paper | live)"}, status=400)
                    return
                result = controller.set_mode(str(mode))
                result["running"] = controller.running()
                self._send_json(result)
                return
            if action == "lots":
                lots = payload.get("lots")
                if lots is None:
                    lots = (query.get("lots") or [None])[0]
                if lots is None:
                    self._send_json({"ok": False, "error": "lots is required (0 = auto)"}, status=400)
                    return
                self._send_json(controller.set_lots(lots))
                return
            if action == "close":
                result = controller.close_positions()
                self._send_json(result, status=200 if result.get("ok") else 409)
                return
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=400)
            return
        self._send_json(
            {"ok": False, "error": "action must be start, stop, mode, lots or close"},
            status=400,
        )

    # -- helpers -------------------------------------------------------------------
    def _trades_payload(self, limit: int = 500) -> dict:
        """Closed round trips, newest first, plus the headline numbers.

        Read from disk on every request rather than mirrored in memory: the detail
        log is the record, and it keeps trades taken before the dashboard opened.
        """
        target = details_path(self.server.config.logging.trade_log)
        rows = read_rows(target)
        rows.sort(key=lambda row: (row.get("exit_ts") or row.get("entry_ts") or ""), reverse=True)
        return {
            "ok": True,
            "path": str(target),
            "count": len(rows),
            "summary": summarise(rows),
            "trades": rows[:limit],
        }

    def _read_body(self) -> bytes:
        """Read the request body, supporting both Content-Length and chunked framing.

        Reverse proxies (and the dev-server preview tunnel) commonly re-send the
        body chunked, with no Content-Length header at all.
        """
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks: list[bytes] = []
            total = 0
            while True:
                line = self.rfile.readline(1024).strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                total += size
                if total > 65_536:
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)  # trailing CRLF
            return b"".join(chunks)

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return b""
        if length <= 0 or length > 4096:
            return b""
        return self.rfile.read(length)

    def _read_json(self) -> dict | None:
        body = self._read_body()
        if not body:
            return None
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return payload if isinstance(payload, dict) else None

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, name: str) -> None:
        root = self.server.web_root.resolve()
        target = (root / name).resolve()
        if root not in target.parents and target != root:
            self._send_json({"ok": False, "error": "forbidden"}, status=403)
            return
        if not target.is_file():
            self._send_json({"ok": False, "error": f"not found: {name}"}, status=404)
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", _CONTENT_TYPES.get(target.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # quieter than the stdlib default
        log.debug("%s - %s", self.address_string(), fmt % args)


def make_server(
    config: Config,
    host: str = "127.0.0.1",
    port: int = 8787,
    autostart: bool = True,
    web_root: Path = WEB_ROOT,
    settings_path: Path | None = None,
) -> DashboardServer:
    state = LiveState()
    state.configure(symbol=config.symbol.name, mode=config.execution.mode, feed=config.feed.type)
    server = DashboardServer((host, port), config, state, web_root=web_root, settings_path=settings_path)
    if autostart:
        server.controller.start()
    return server


def _port_in_use(host: str, port: int) -> bool:
    """True if something is already listening on ``host:port``."""
    if not port:
        return False
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def main(
    config: Config,
    host: str = "127.0.0.1",
    port: int = 8787,
    settings_path: Path | None = None,
) -> int:
    if _port_in_use(host, port):
        log.error(
            "dashboard: port %s:%s is already in use - close the other bot serve, or pass --port",
            host,
            port,
        )
        return 1
    try:
        server = make_server(config, host=host, port=port, settings_path=settings_path)
    except OSError as exc:
        log.error(
            "dashboard: cannot bind %s:%s (%s) - close the other bot serve, or pass --port",
            host,
            port,
            exc,
        )
        return 1
    bound_host, bound_port = server.server_address[:2]
    log.info("dashboard: http://%s:%s", bound_host, bound_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        server.controller.stop()
        server.controller._join()
        server.server_close()
    return 0
