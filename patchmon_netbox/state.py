"""Small JSON persistence helpers for the pending-package cache and sync report."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, default=str)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


class State:
    """Pending-update snapshots per PatchMon host id, and the latest sync report."""

    def __init__(self, state_dir: str | Path):
        self.dir = Path(state_dir)
        self._lock = threading.Lock()
        self._pending_path = self.dir / "pending.json"
        self._report_path = self.dir / "report.json"
        self.pending: dict[str, dict] = read_json(self._pending_path, {})
        self.report: dict = read_json(self._report_path, {})

    def set_pending(self, host_id: str, packages: list[dict], when: str) -> None:
        snap = {
            "taken": when,
            "packages": {
                p["name"]: {
                    "current": p.get("current_version"),
                    "available": p.get("available_version"),
                    "security": bool(p.get("is_security_update")),
                }
                for p in packages
            },
        }
        with self._lock:
            self.pending[host_id] = snap
            write_json_atomic(self._pending_path, self.pending)

    def get_pending(self, host_id: str) -> dict | None:
        with self._lock:
            return self.pending.get(host_id)

    def set_report(self, report: dict) -> None:
        with self._lock:
            self.report = report
            write_json_atomic(self._report_path, report)

    def update_report_host(self, host_entry: dict) -> None:
        """Merge a single-host sync result into the stored report."""
        with self._lock:
            hosts = [h for h in self.report.get("unmatched", []) if h.get("id") != host_entry["id"]]
            if host_entry.get("status") != "matched":
                hosts.append(host_entry)
            self.report["unmatched"] = hosts
            write_json_atomic(self._report_path, self.report)
