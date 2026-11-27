"""FastAPI application: webhook listener, status page and periodic sync loop."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates

from .config import Config
from .netbox import NetBox
from .patchmon import PatchMonClient
from .state import State
from .stats import Stats, utcnow_iso
from .sync import Syncer
from .webhook import SIGNATURE_HEADER, WebhookProcessor, verify_signature

log = logging.getLogger(__name__)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


class Health:
    """Connectivity checks against NetBox and PatchMon, cached for check_ttl seconds."""

    def __init__(self, nb: NetBox, pm: PatchMonClient, ttl: int):
        self.nb, self.pm, self.ttl = nb, pm, ttl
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
                "netbox": self._check(lambda: {"version": self.nb.status().get("netbox-version")}),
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
    health = Health(nb, pm, cfg.status.check_ttl)

    async def startup_checks() -> None:
        try:
            await asyncio.to_thread(nb.ensure_last_patched_field, cfg.last_patched_field)
            for entry in cfg.platform_map:
                if not await asyncio.to_thread(nb.api.dcim.platforms.get, slug=entry.platform):
                    log.warning("platform_map: platform slug %r does not exist in NetBox", entry.platform)
            for entry in cfg.service_map:
                if not await asyncio.to_thread(nb.api.ipam.service_templates.get, name=entry.service_template):
                    log.warning("service_map: service template %r does not exist in NetBox", entry.service_template)
            log.info("NetBox %s.%s reachable; startup checks done", *nb.version)
        except Exception as exc:
            log.exception("startup checks failed")
            stats.event("startup", f"startup checks failed: {exc}", ok=False)

    async def sync_loop() -> None:
        await startup_checks()
        while True:
            try:
                await asyncio.to_thread(syncer.run_full)
            except Exception as exc:
                log.exception("full sync failed")
                stats.event("sync", f"full sync failed: {exc}", ok=False)
                stats.save()
            stats.next_sync = time.time() + cfg.sync_interval
            await asyncio.sleep(cfg.sync_interval)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if cfg.sync.dry_run:
            log.warning("sync.dry_run is enabled - no changes will be written to NetBox")
        loop_task = asyncio.create_task(sync_loop())
        yield
        loop_task.cancel()
        stats.save()
        pm.close()

    app = FastAPI(title="patchmon-sync-manager", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.stats, app.state.syncer, app.state.processor = stats, syncer, processor

    security = HTTPBasic(auto_error=False)

    def require_auth(creds: HTTPBasicCredentials | None = Depends(security)) -> None:
        ba = cfg.status.basic_auth
        if ba is None:
            return
        if creds is None or not (
            secrets.compare_digest(creds.username, ba.username) and secrets.compare_digest(creds.password, ba.password)
        ):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, headers={"WWW-Authenticate": "Basic"})

    @app.get("/health")
    async def health_check():
        return {"status": "ok"}

    @app.post("/webhook")
    async def webhook(request: Request):
        body = await request.body()
        if not verify_signature(cfg.webhook.signing_secret, body, request.headers.get(SIGNATURE_HEADER)):
            stats.incr("webhook.rejected_signature")
            stats.event("webhook", f"rejected: bad signature from {request.client.host if request.client else '?'}",
                        ok=False)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid signature")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid JSON")
        result = processor.dispatch(payload)
        code = status.HTTP_202_ACCEPTED if result.endswith("scheduled") else status.HTTP_200_OK
        return JSONResponse({"result": result}, status_code=code)

    def status_data(force: bool = False) -> dict:
        report = state.report or {}
        return {
            "connectivity": health.get(force),
            "dry_run": cfg.sync.dry_run,
            "sync_interval": cfg.sync_interval,
            "stats": stats.snapshot(),
            "report": {
                "generated": report.get("generated"),
                "counts": report.get("counts", {}),
                "unmatched": report.get("unmatched", []),
                "issues": report.get("issues", []),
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

    @app.post("/sync", dependencies=[Depends(require_auth)])
    async def trigger_sync(request: Request):
        async def _run():
            try:
                await asyncio.to_thread(syncer.run_full)
            except Exception as exc:
                log.exception("manual sync failed")
                stats.event("sync", f"manual sync failed: {exc}", ok=False)
        processor._spawn(_run())
        stats.event("sync", "manual sync requested")
        if "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
        return JSONResponse({"result": "sync scheduled"}, status_code=status.HTTP_202_ACCEPTED)

    return app
