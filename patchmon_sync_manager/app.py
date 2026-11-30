"""FastAPI application: webhook listener, status page and periodic sync loop."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from loguru import logger as log

from .config import Config
from .logs import active as log_active
from .logs import broadcaster, log_failure
from .netbox import NetBox
from .patchmon import PatchMonClient
from .state import State
from .stats import Stats, utcnow_iso
from .sync import Syncer
from .webhook import SIGNATURE_HEADER, WebhookProcessor, verify_signature

SSE_KEEPALIVE = 15  # seconds between keepalive comments on /log/stream
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _same(a: str, b: str) -> bool:
    """Constant-time compare (as bytes, so non-ASCII input is a mismatch rather than an error)."""
    return secrets.compare_digest(a.encode(), b.encode())


class BodyTooLarge(Exception):
    pass


async def read_body(request: Request, limit: int) -> bytes:
    """Read the request body, refusing anything over limit bytes (without buffering more than that)."""
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > limit:
        raise BodyTooLarge
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise BodyTooLarge
    return bytes(body)


class Health:
    """Connectivity checks against NetBox and PatchMon, cached for check_ttl seconds."""

    def __init__(self, nb: NetBox, pm: PatchMonClient, ttl: int, field_names: tuple[str, str]):
        self.nb, self.pm, self.ttl, self.field_names = nb, pm, ttl, field_names
        self._cache: dict | None = None
        self._at = 0.0

    def _check(self, func) -> dict:
        started = time.monotonic()
        try:
            detail = func()
            return {"ok": True, "latency_ms": int((time.monotonic() - started) * 1000), **detail}
        except Exception as exc:
            return {"ok": False, "latency_ms": int((time.monotonic() - started) * 1000), "error": str(exc)[:300]}

    def get(self, force: bool = False) -> dict:
        if force or self._cache is None or time.monotonic() - self._at > self.ttl:
            self._cache = {
                "checked": utcnow_iso(),
                "netbox": self._check(lambda: {"version": self.nb.status().get("netbox-version"),
                                               "custom_fields": self.nb.check_custom_fields(*self.field_names)}),
                "patchmon": self._check(lambda: {"host_count": len(self.pm.list_hosts())}),
            }
            self._at = time.monotonic()
        return self._cache


def create_app(cfg: Config) -> FastAPI:
    stats = Stats(cfg.state_dir)
    state = State(cfg.state_dir)
    pm = PatchMonClient(cfg.patchmon)
    nb = NetBox(cfg.netbox, stats, dry_run=cfg.sync.dry_run)
    syncer = Syncer(cfg, pm, nb, state, stats)
    processor = WebhookProcessor(cfg, pm, nb, state, stats, syncer)
    health = Health(nb, pm, cfg.status.check_ttl, (cfg.last_patched_field, cfg.update_time_field))

    async def startup_checks() -> None:
        try:
            await asyncio.to_thread(nb.ensure_last_patched_field, cfg.last_patched_field)
            await asyncio.to_thread(nb.load_update_time_field, cfg.update_time_field)
            for entry in cfg.platform_map:
                if not await asyncio.to_thread(nb.api.dcim.platforms.get, slug=entry.platform):
                    log.warning("platform_map: platform slug {!r} does not exist in NetBox", entry.platform)
            for entry in cfg.service_map:
                if not await asyncio.to_thread(nb.api.ipam.service_templates.get, name=entry.service_template):
                    log.warning("service_map: service template {!r} does not exist in NetBox", entry.service_template)
            log.info("NetBox {}.{} reachable; startup checks done", *nb.version)
        except Exception as exc:
            log_failure("startup checks failed")
            stats.event("startup", f"startup checks failed: {exc}", ok=False)

    async def sync_loop() -> None:
        await startup_checks()
        while True:
            try:
                await asyncio.to_thread(syncer.run_full)
            except Exception as exc:
                log_failure("full sync failed")
                stats.event("sync", f"full sync failed: {exc}", ok=False)
                stats.save()
            stats.next_sync = time.time() + cfg.sync_interval_seconds
            await asyncio.sleep(cfg.sync_interval_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if cfg.sync.dry_run:
            log.warning("sync.dry_run is enabled - no changes will be written to NetBox")
        if not cfg.webhook.signing_secret:
            if cfg.webhook.allow_unsigned:
                log.warning("webhook.signing_secret is not set and webhook.allow_unsigned is true - "
                            "ANY webhook is accepted; anyone who can reach /webhook can write NetBox journals")
            else:
                log.warning("webhook.signing_secret is not set - all webhooks will be rejected until it is")
        if cfg.status.basic_auth is None and not cfg.status.api_token:
            log.warning("status.basic_auth and status.api_token are not set - the status pages, /log and "
                        "/sync are open to anyone who can reach {}:{}", cfg.listen.host, cfg.listen.port)
        loop_task = asyncio.create_task(sync_loop())
        yield
        syncer.stop()
        loop_task.cancel()
        # Let an in-flight sync finish its current host before closing the API clients.
        if not await asyncio.to_thread(syncer.wait_idle, 30):
            log.warning("sync still running after 30s; closing anyway")
        stats.save()
        pm.close()

    app = FastAPI(title="patchmon-sync-manager", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.stats, app.state.syncer, app.state.processor = stats, syncer, processor

    security = HTTPBasic(auto_error=False)

    def require_auth(request: Request, creds: HTTPBasicCredentials | None = Depends(security)) -> None:
        """Basic auth (browsers) or "Authorization: Bearer <api_token>" (scripts). Open when neither is set."""
        ba, token = cfg.status.basic_auth, cfg.status.api_token
        if ba is None and not token:
            return
        scheme, _, value = request.headers.get("authorization", "").partition(" ")
        if token and scheme.lower() == "bearer" and _same(value.strip(), token):
            return
        if ba and creds and _same(creds.username, ba.username) and _same(creds.password, ba.password):
            return
        raise HTTPException(status.HTTP_401_UNAUTHORIZED,
                            headers={"WWW-Authenticate": 'Basic realm="patchmon-sync-manager"' if ba else "Bearer"})

    @app.get("/health")
    async def health_check():
        """Liveness plus sync summary. No auth, so aggregate numbers only: no host names, no backend checks."""
        snap = stats.snapshot()
        last = snap["last_sync"]
        age = None
        if last and last.get("time"):
            try:
                age = int(time.time() - datetime.fromisoformat(last["time"]).timestamp())
            except ValueError:
                pass
        return {
            "status": "ok",
            "dry_run": cfg.sync.dry_run,
            "uptime_seconds": snap["uptime_seconds"],
            "sync_running": syncer.running,
            "sync_interval_minutes": cfg.sync_interval_minutes,
            "last_sync": last,
            "last_sync_age_seconds": age,
            "next_sync": snap["next_sync"],
            "counters": snap["counters"],
            "netbox_changes": snap["netbox_changes"],
        }

    @app.post("/webhook")
    async def webhook(request: Request):
        client = request.client.host if request.client else "?"
        try:
            body = await read_body(request, cfg.webhook.max_body_bytes)
        except BodyTooLarge:
            log.warning("webhook rejected: body from {} larger than webhook.max_body_bytes ({})",
                        client, cfg.webhook.max_body_bytes)
            stats.incr("webhook.rejected_too_large")
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "body too large")
        log.debug("webhook from {}: {} bytes, signature header {}", client,
                  len(body), "present" if request.headers.get(SIGNATURE_HEADER) else "missing")
        if not cfg.webhook.signing_secret and not cfg.webhook.allow_unsigned:
            log.warning("webhook from {} rejected: webhook.signing_secret is not set", client)
            stats.incr("webhook.rejected_no_secret")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "webhook signing secret not configured")
        if cfg.webhook.signing_secret and not verify_signature(cfg.webhook.signing_secret, body,
                                                               request.headers.get(SIGNATURE_HEADER)):
            log.warning("webhook rejected: bad or missing signature from {}", client)
            stats.incr("webhook.rejected_signature")
            stats.event("webhook", f"rejected: bad signature from {client}", ok=False)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid JSON")
        if not isinstance(payload, dict):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "expected a JSON object")
        result = processor.dispatch(payload)
        if result.startswith("rejected"):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, result)
        code = status.HTTP_202_ACCEPTED if result.endswith("scheduled") else status.HTTP_200_OK
        return JSONResponse({"result": result}, status_code=code)

    def status_data(force: bool = False) -> dict:
        report = state.report or {}
        return {
            "connectivity": health.get(force),
            "dry_run": cfg.sync.dry_run,
            "sync_interval_minutes": cfg.sync_interval_minutes,
            "stats": stats.snapshot(),
            "report": {
                "generated": report.get("generated"),
                "counts": report.get("counts", {}),
                "unmatched": report.get("unmatched", []),
                "issues": report.get("issues", []),
                "writes": report.get("writes"),
                "write_failures": report.get("write_failures", []),
            },
        }

    @app.get("/status", dependencies=[Depends(require_auth)])
    async def status_json(refresh: bool = False):
        return await asyncio.to_thread(status_data, refresh)

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_auth)])
    async def status_page(request: Request, refresh: bool = False):
        data = await asyncio.to_thread(status_data, refresh)
        return templates.TemplateResponse(request, "status.html", {"d": data})

    @app.get("/report", dependencies=[Depends(require_auth)])
    async def report():
        return state.report

    @app.get("/log", response_class=HTMLResponse, dependencies=[Depends(require_auth)])
    async def log_page(request: Request):
        return templates.TemplateResponse(request, "log.html", {"dry_run": cfg.sync.dry_run,
                                                                 "log_file": cfg.log.file, **log_active})

    @app.get("/log/stream", dependencies=[Depends(require_auth)])
    async def log_stream(request: Request):
        """Server-Sent Events: recent lines, then new lines as they are logged."""
        try:
            after = int(request.headers.get("last-event-id", "0"))
        except ValueError:
            after = 0
        loop, queue = broadcaster.subscribe()

        def frame(entry: dict) -> str:
            return f"id: {entry['id']}\ndata: {json.dumps(entry)}\n\n"

        async def events():
            try:
                yield "retry: 3000\n\n"
                last = after
                for entry in broadcaster.backlog(after):
                    last = entry["id"]
                    yield frame(entry)
                while not await request.is_disconnected():
                    try:
                        entry = await asyncio.wait_for(queue.get(), SSE_KEEPALIVE)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if entry is None:  # server shutting down
                        break
                    if entry["id"] > last:  # skip lines already sent in the backlog
                        last = entry["id"]
                        yield frame(entry)
            finally:
                broadcaster.unsubscribe(loop, queue)

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/sync", dependencies=[Depends(require_auth)])
    async def trigger_sync(request: Request):
        async def _run():
            try:
                await asyncio.to_thread(syncer.run_full)
            except Exception as exc:
                log_failure("manual sync failed")
                stats.event("sync", f"manual sync failed: {exc}", ok=False)
        processor._spawn(_run())
        stats.event("sync", "manual sync requested")
        if "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
        return JSONResponse({"result": "sync scheduled"}, status_code=status.HTTP_202_ACCEPTED)

    return app
