"""Mimir MCP server entry point."""

from __future__ import annotations
import hmac
import logging
import os
import signal
import threading
import time
from pathlib import Path
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Config, load as load_config
from .store import VectorStore
from .indexer import sync, start_watcher, is_indexing
from .tools import register_tools
from . import usage, version_check


def build_app(mcp: FastMCP, cfg: Config) -> Starlette:
    """HTTP app with the Host header and Bearer token checks; register custom routes first.

    Serve the returned object: every streamable_http_app() call creates a new app
    without the middleware added here.
    """
    app = mcp.streamable_http_app()

    # Host header check — defense against DNS-rebinding attacks against the
    # loopback-only server (a page in the browser resolves an attacker-controlled
    # domain to 127.0.0.1 and calls this server as if it were same-origin).
    # Only enforced in loopback mode: with another bind_host the Host header is
    # unpredictable (any interface address, name or proxy), and auth_token is
    # mandatory there (see the startup check in main()).
    if cfg.bind_host == "127.0.0.1":
        allowed_hosts = {
            f"127.0.0.1:{cfg.port}", f"localhost:{cfg.port}", f"[::1]:{cfg.port}",
        }

        class HostCheckMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request: Request, call_next):
                if request.headers.get("host", "") not in allowed_hosts:
                    return JSONResponse(
                        {"error": "forbidden", "detail": "Invalid Host header"},
                        status_code=403,
                    )
                return await call_next(request)

        app.add_middleware(HostCheckMiddleware)

    # Bearer token check on every request except /health.
    # When auth_token is None/empty, auth is disabled (loopback only).
    if cfg.auth_token:
        expected = f"Bearer {cfg.auth_token}".encode()

        class AuthMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request: Request, call_next):
                if request.url.path == "/health":
                    return await call_next(request)
                # Bytes: compare_digest raises on non-ASCII str
                auth = request.headers.get("Authorization", "").encode("latin-1")
                if not hmac.compare_digest(auth, expected):
                    return JSONResponse(
                        {"error": "unauthorized", "detail": "Invalid or missing Bearer token"},
                        status_code=401,
                    )
                return await call_next(request)

        app.add_middleware(AuthMiddleware)

    return app


def main() -> None:
    import uvicorn

    cfg = load_config()

    if cfg.bind_host != "127.0.0.1" and not cfg.auth_token:
        raise RuntimeError(
            f"Refusing to start: bind_host={cfg.bind_host!r} exposes the server beyond "
            "localhost, but MIMIR_AUTH_TOKEN is not set. Set MIMIR_AUTH_TOKEN or use "
            "bind_host=127.0.0.1."
        )

    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.WARNING),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    log = logging.getLogger(__name__)
    log.warning("Starting mimir server on port %d (pid %d)", cfg.port, os.getpid())

    # Usage log — one JSON line per MCP tool call, separate from server.log, for
    # offline analysis of real usage patterns (written by usage.TrackedFastMCP).
    usage.setup(str(cfg.usage_log_file), cfg.usage_log_detail, cfg.max_log_mb, cfg.max_log_files)

    # Validate required directories exist
    if not cfg.index_dir.exists():
        raise RuntimeError(f"MIMIR_INDEX_DIR does not exist: {cfg.index_dir}")
    if not cfg.write_dir.exists():
        raise RuntimeError(f"MIMIR_WRITE_DIR does not exist: {cfg.write_dir}")

    cfg.chroma_dir.mkdir(parents=True, exist_ok=True)

    # Write own PID so mimir.sh can reliably stop/status us
    # MIMIR_PID_FILE is always set by mimir.sh to $APP_DIR/server.pid; fallback covers direct invocation.
    _pid_path = os.environ.get("MIMIR_PID_FILE")
    pid_file = Path(_pid_path) if _pid_path else cfg.log_file.parent / "server.pid"
    pid_file.write_text(str(os.getpid()))

    store = VectorStore(cfg.chroma_dir, cfg.model)

    # Initial sync in background so HTTP server starts immediately
    def _initial_sync():
        try:
            n = sync(cfg.index_dir, store, cfg.write_dir)
            if n is not None:
                log.warning("Startup sync: %d notes updated", n)
        except Exception:
            log.exception("Startup sync failed")

    threading.Thread(target=_initial_sync, daemon=True).start()
    version_check.start_update_checks(cfg.upgrade_check, cfg.upgrade_check_interval)

    # FastMCP derives its own Host header check from `host`: only loopback names are
    # accepted with the default 127.0.0.1, so it must know the real bind address.
    mcp = usage.TrackedFastMCP("mimir", host=cfg.bind_host, port=cfg.port)

    _last_activity = [time.monotonic()]

    def touch():
        _last_activity[0] = time.monotonic()

    register_tools(mcp, cfg, store, touch)

    # Health endpoint
    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        idle = round(time.monotonic() - _last_activity[0])
        return JSONResponse({
            "status": "indexing" if is_indexing() else "ok",
            "pid": os.getpid(),
            "ip_add": cfg.bind_host,
            "port": cfg.port,
            "notes": store.count_files(),
            "chunks": store.count(),
            "idle_seconds": idle,
            "idle_timeout": cfg.idle_timeout,
            **version_check.status(),
        })

    app = build_app(mcp, cfg)
    if cfg.auth_token:
        log.warning("Bearer token auth enabled (skip /health)")

    # Idle shutdown monitor
    def _shutdown_monitor():
        if cfg.idle_timeout == 0:
            return
        while True:
            time.sleep(60)
            if time.monotonic() - _last_activity[0] >= cfg.idle_timeout:
                os.kill(os.getpid(), signal.SIGTERM)
                return

    threading.Thread(target=_shutdown_monitor, daemon=True).start()

    # Periodic sync — safety net for filesystems where inotify is unreliable (e.g. NTFS via WSL)
    def _sync_worker():
        if cfg.sync_interval == 0:
            return
        log = logging.getLogger(__name__)
        while True:
            time.sleep(cfg.sync_interval)
            n = sync(cfg.index_dir, store, cfg.write_dir)
            if n:
                log.info("Periodic sync: %d note(s) updated", n)

    threading.Thread(target=_sync_worker, daemon=True).start()

    # File watcher for auto-reindexing
    observer = start_watcher(cfg.index_dir, store, cfg.write_dir)

    try:
        uvicorn.run(
            app,
            host=cfg.bind_host,
            port=cfg.port,
            log_level=cfg.log_level.lower(),
        )
    finally:
        observer.stop()
        observer.join()


if __name__ == "__main__":
    main()
