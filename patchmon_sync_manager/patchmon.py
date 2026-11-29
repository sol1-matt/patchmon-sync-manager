"""Client for the PatchMon integration API (scoped credentials, Basic auth)."""
from __future__ import annotations

import time
from typing import Any

import httpx
from loguru import logger as log

from .config import PatchMonConfig


class PatchMonClient:
    def __init__(self, cfg: PatchMonConfig):
        self._client = httpx.Client(
            base_url=cfg.url.rstrip("/") + "/api/v1/api",
            auth=(cfg.token_key, cfg.token_secret),
            verify=cfg.verify_ssl,
            timeout=cfg.timeout,
            headers={"Accept": "application/json"},
        )

    def _get(self, path: str, **params: Any) -> Any:
        started = time.monotonic()
        resp = self._client.get(path, params=params or None)
        log.debug("PatchMon GET {} {} -> {} ({:.0f} ms, {} bytes)", path, params or "", resp.status_code,
                  (time.monotonic() - started) * 1000, len(resp.content))
        resp.raise_for_status()
        return resp.json()

    def list_hosts(self) -> list[dict]:
        return self._get("/hosts", include="stats").get("hosts", [])

    def host_info(self, host_id: str) -> dict:
        return self._get(f"/hosts/{host_id}/info")

    def host_system(self, host_id: str) -> dict:
        return self._get(f"/hosts/{host_id}/system")

    def host_network(self, host_id: str) -> dict:
        return self._get(f"/hosts/{host_id}/network")

    def host_packages(self, host_id: str, updates_only: bool = False) -> list[dict]:
        params = {"updates_only": "true"} if updates_only else {}
        return self._get(f"/hosts/{host_id}/packages", **params).get("packages", [])

    def close(self) -> None:
        self._client.close()
