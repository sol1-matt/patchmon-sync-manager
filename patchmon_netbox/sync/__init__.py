"""Sync orchestration: iterate PatchMon hosts, match them to NetBox, update each enabled area."""
from __future__ import annotations

import logging
import threading
import time

from ..config import Config
from ..matching import match_host
from ..netbox import NetBox, Target
from ..patchmon import PatchMonClient
from ..state import State
from ..stats import Stats, utcnow_iso
from .disks import sync_disks
from .interfaces import sync_interfaces
from .platform import sync_platform
from .resources import sync_resources
from .services import sync_services

log = logging.getLogger(__name__)


class Syncer:
    def __init__(self, cfg: Config, pm: PatchMonClient, nb: NetBox, state: State, stats: Stats):
        self.cfg, self.pm, self.nb, self.state, self.stats = cfg, pm, nb, state, stats
        self._lock = threading.Lock()  # one sync (full or single host) at a time

    # ------------------------------------------------------------------ entry points
    def run_full(self) -> dict:
        with self._lock:
            started = time.monotonic()
            when = utcnow_iso()
            hosts = self.pm.list_hosts()
            counts = {"total": len(hosts), "matched": 0, "unmatched": 0, "name_mismatch": 0, "errors": 0}
            unmatched, issues = [], []
            templates_cache: dict = {}
            for host in hosts:
                status, entry = self._sync_one(host, issues, templates_cache)
                counts[status] = counts.get(status, 0) + 1
                if entry:
                    unmatched.append(entry)

            duration = round(time.monotonic() - started, 1)
            report = {"generated": when, "duration_seconds": duration, "counts": counts,
                      "unmatched": unmatched, "issues": issues, "dry_run": self.cfg.sync.dry_run}
            self.state.set_report(report)
            self.stats.incr("full_syncs")
            self.stats.set_last_sync({"time": when, "duration_seconds": duration, **counts})
            ok = counts["errors"] == 0
            self.stats.event("sync", f"full sync: {counts['matched']}/{counts['total']} matched, "
                             f"{counts['unmatched']} unmatched, {counts['name_mismatch']} name mismatch, "
                             f"{counts['errors']} errors in {duration}s", ok=ok)
            for entry in unmatched:
                if entry["status"] == "name_mismatch":
                    log.warning("name mismatch: PatchMon %r <-> NetBox %s %r (matched by IP %s)",
                                entry["friendly_name"], entry["netbox_candidate_type"],
                                entry["netbox_candidate"], entry["ip"])
                elif entry["status"] == "unmatched":
                    log.warning("unmatched PatchMon host %r (%s)", entry["friendly_name"], entry["ip"])
            self.stats.save()
            return report

    def run_host(self, host_id: str) -> dict | None:
        with self._lock:
            host = next((h for h in self.pm.list_hosts() if h.get("id") == host_id), None)
            if host is None:
                self.stats.event("enrol-sync", f"host {host_id} not found in PatchMon", ok=False)
                return None
            issues: list[str] = []
            status, entry = self._sync_one(host, issues, {})
            self.state.update_report_host(entry or {"id": host_id, "status": status})
            self.stats.incr("host_syncs")
            self.stats.event("enrol-sync", f"{host.get('friendly_name')}: {status}"
                             + (f" ({len(issues)} issues)" if issues else ""), ok=status != "errors")
            self.stats.save()
            return entry

    # ------------------------------------------------------------------ per host
    def _sync_one(self, host: dict, issues: list[str], templates_cache: dict) -> tuple[str, dict | None]:
        name = host.get("friendly_name")
        try:
            match = match_host(self.nb, host)
            if match.status != "matched":
                return match.status, match.report_entry(host)
            self._update_target(match.target, host, issues, templates_cache)
            return "matched", None
        except Exception as exc:  # keep going with other hosts
            log.exception("sync failed for %s", name)
            self.stats.event("sync", f"{name}: {exc}", ok=False)
            return "errors", {"id": host.get("id"), "friendly_name": name, "hostname": host.get("hostname"),
                              "ip": host.get("ip"), "status": "error", "error": str(exc)}

    def _update_target(self, target: Target, host: dict, issues: list[str], templates_cache: dict) -> None:
        toggles = self.cfg.sync
        host_id = host["id"]

        # Always refresh the pending-updates snapshot: used to work out what a patch_all run updated.
        packages = self.pm.host_packages(host_id)
        pending = [p for p in packages if p.get("needs_update")]
        self.state.set_pending(host_id, pending, utcnow_iso())

        if toggles.platform:
            sync_platform(self.nb, target, host, self.cfg.platform_map)
        if toggles.resources or toggles.virtual_disks:
            system = self.pm.host_system(host_id)
            if toggles.resources:
                sync_resources(self.nb, target, system)
            if toggles.virtual_disks:
                sync_disks(self.nb, target, system, self.cfg.virtual_disks)
        if toggles.interfaces:
            network = self.pm.host_network(host_id)
            sync_interfaces(self.nb, target, host, network, self.cfg.interfaces.ignore, issues)
        if toggles.services:
            installed = [p["name"] for p in packages if p.get("name")]
            sync_services(self.nb, target, installed, self.cfg.service_map, templates_cache)
