"""Sync orchestration: iterate PatchMon hosts, match them to NetBox, update each enabled area."""
from __future__ import annotations

import threading
import time

from loguru import logger as log

from ..batch import Batch, FlushResult
from ..config import Config
from ..logs import log_failure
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


class Syncer:
    def __init__(self, cfg: Config, pm: PatchMonClient, nb: NetBox, state: State, stats: Stats):
        self.cfg, self.pm, self.nb, self.state, self.stats = cfg, pm, nb, state, stats
        self._lock = threading.Lock()  # one sync (full or single host) at a time
        self._stop = threading.Event()

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def stop(self) -> None:
        """Ask a running sync to finish its current host and stop (server shutdown)."""
        self._stop.set()

    def wait_idle(self, timeout: float) -> bool:
        """Wait for a running sync to finish; True if idle within the timeout."""
        if self._lock.acquire(timeout=timeout):
            self._lock.release()
            return True
        return False

    # ------------------------------------------------------------------ entry points
    def run_full(self) -> dict:
        with self._lock:
            started = time.monotonic()
            when = utcnow_iso()
            hosts = self.pm.list_hosts()
            self.nb.load_update_time_field(self.cfg.update_time_field)  # picks up changes made in NetBox
            log.info("full sync started: {} PatchMon hosts{}", len(hosts),
                     " (dry run)" if self.cfg.sync.dry_run else "")
            counts = {"total": len(hosts), "matched": 0, "unmatched": 0, "name_mismatch": 0, "errors": 0}
            unmatched, issues = [], []
            cache: dict = {}
            batch = self.nb.batch()
            writes = FlushResult()
            every = max(1, self.cfg.sync.flush_every_hosts)
            for done, host in enumerate(hosts):
                if self._stop.is_set():
                    writes.extend(batch.flush())  # write what was planned for the hosts already done
                    log.warning("full sync stopped after {}/{} hosts: shutting down; last report kept",
                                done, len(hosts))
                    return self.state.report
                status, entry = self._sync_one(host, batch, issues, cache)
                counts[status] = counts.get(status, 0) + 1
                if entry:
                    unmatched.append(entry)
                if (done + 1) % every == 0 and len(batch):
                    writes.extend(batch.flush())
            writes.extend(batch.flush())

            duration = round(time.monotonic() - started, 1)
            report = {"generated": when, "duration_seconds": duration, "counts": counts,
                      "unmatched": unmatched, "issues": issues, "dry_run": self.cfg.sync.dry_run,
                      "writes": {"ok": writes.ok, "failed": len(writes.failed), "api_calls": writes.api_calls},
                      "write_failures": writes.failed}
            self.state.set_report(report)
            self.stats.incr("full_syncs")
            self.stats.set_last_sync({"time": when, "duration_seconds": duration, **counts,
                                      "writes_ok": writes.ok, "writes_failed": len(writes.failed)})
            ok = counts["errors"] == 0 and not writes.failed
            done_word = "planned (dry run)" if self.cfg.sync.dry_run else "ok"
            self.stats.event("sync", f"full sync: {counts['matched']}/{counts['total']} matched, "
                             f"{counts['unmatched']} unmatched, {counts['name_mismatch']} name mismatch, "
                             f"{counts['errors']} errors, {writes.ok} NetBox writes {done_word}, "
                             f"{len(writes.failed)} failed/skipped in {duration}s", ok=ok)
            for entry in unmatched:
                if entry["status"] == "name_mismatch":
                    log.warning("name mismatch: PatchMon {!r} <-> NetBox {} {!r} (matched by IP {})",
                                entry["friendly_name"], entry["netbox_candidate_type"],
                                entry["netbox_candidate"], entry["ip"])
                elif entry["status"] == "unmatched":
                    log.warning("unmatched PatchMon host {!r} ({})", entry["friendly_name"], entry["ip"])
            log.info("full sync done in {}s: {} NetBox writes {}, {} failed/skipped, {} write API calls",
                     duration, writes.ok, done_word, len(writes.failed), writes.api_calls)
            self.stats.save()
            return report

    def run_host(self, host_id: str) -> dict | None:
        with self._lock:
            if self._stop.is_set():
                return None
            host = next((h for h in self.pm.list_hosts() if h.get("id") == host_id), None)
            if host is None:
                self.stats.event("enrol-sync", f"host {host_id} not found in PatchMon", ok=False)
                return None
            issues: list[dict] = []
            batch = self.nb.batch()
            status, entry = self._sync_one(host, batch, issues, {})
            writes = batch.flush()
            self.state.update_report_host(entry or {"id": host_id, "status": status})
            self.stats.incr("host_syncs")
            extra = []
            if issues:
                extra.append(f"{len(issues)} issues")
            if writes.failed:
                extra.append(f"{len(writes.failed)} writes failed/skipped")
            self.stats.event("enrol-sync", f"{host.get('friendly_name')}: {status}, {writes.ok} writes ok"
                             + (f" ({', '.join(extra)})" if extra else ""),
                             ok=status != "errors" and not writes.failed)
            self.stats.save()
            return entry

    # ------------------------------------------------------------------ per host
    def _sync_one(self, host: dict, batch: Batch, issues: list[dict], cache: dict) -> tuple[str, dict | None]:
        name = host.get("friendly_name")
        try:
            log.debug("{} (id {}, hostname {}, ip {}, {} {}): matching", name, host.get("id"), host.get("hostname"),
                      host.get("ip"), host.get("os_type"), host.get("os_version"))
            match = match_host(self.nb, host)
            log.debug("{}: {}", name, match.status if match.target is None else f"matched {match.target.label}")
            if match.status != "matched":
                return match.status, match.report_entry(host)
            self._update_target(match.target, host, batch, issues, cache)
            return "matched", None
        except Exception as exc:  # keep going with other hosts
            log_failure("sync failed for {}", name)
            self.stats.event("sync", f"{name}: {exc}", ok=False)
            return "errors", {"id": host.get("id"), "friendly_name": name, "hostname": host.get("hostname"),
                              "ip": host.get("ip"), "status": "error", "error": str(exc)}

    def _update_target(self, target: Target, host: dict, batch: Batch, issues: list[dict], cache: dict) -> None:
        """Read PatchMon details and queue the NetBox changes for this host on the batch."""
        toggles = self.cfg.sync
        host_id = host["id"]

        # Always refresh the pending-updates snapshot: used to work out what a patch_all run updated.
        packages = self.pm.host_packages(host_id)
        pending = [p for p in packages if p.get("needs_update")]
        log.debug("{}: {} installed packages, {} pending updates", target.obj.name, len(packages), len(pending))
        self.state.set_pending(host_id, pending, utcnow_iso())

        if toggles.platform:
            sync_platform(self.nb, batch, target, host, self.cfg.platform_map, cache)
        if toggles.resources or toggles.virtual_disks:
            system = self.pm.host_system(host_id)
            log.debug("{}: system cpu_cores={} ram_installed={}GB disks={}", target.obj.name, system.get("cpu_cores"),
                      system.get("ram_installed"), [d.get("mountpoint") for d in system.get("disk_details") or []])
            if toggles.resources:
                sync_resources(batch, target, system)
            if toggles.virtual_disks:
                sync_disks(self.nb, batch, target, system, self.cfg.virtual_disks)
        if toggles.interfaces:
            network = self.pm.host_network(host_id)
            log.debug("{}: interfaces {}", target.obj.name,
                      [i.get("name") for i in network.get("network_interfaces") or []])
            sync_interfaces(self.nb, batch, target, host, network, self.cfg.interfaces.ignore, issues)
        if toggles.services:
            installed = [p["name"] for p in packages if p.get("name")]
            sync_services(self.nb, batch, target, installed, self.cfg.service_map, cache)
