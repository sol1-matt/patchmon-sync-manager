"""Thread-safe activity counters and a ring buffer of recent events, persisted to JSON."""
from __future__ import annotations

import threading
import time
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path

from .state import read_json, write_json_atomic

RECENT_EVENTS = 50


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Stats:
    def __init__(self, state_dir: str | Path):
        self._path = Path(state_dir) / "stats.json"
        self._lock = threading.Lock()
        self.started = time.time()
        saved = read_json(self._path, {})
        self.counters: Counter[str] = Counter(saved.get("counters", {}))
        self.netbox_changes: Counter[str] = Counter(saved.get("netbox_changes", {}))
        self.recent: deque[dict] = deque(saved.get("recent", []), maxlen=RECENT_EVENTS)
        self.last_sync: dict | None = saved.get("last_sync")
        self.next_sync: float | None = None
        self.pending_enrol_syncs: set[str] = set()

    def incr(self, key: str, n: int = 1) -> None:
        with self._lock:
            self.counters[key] += n

    def change(self, area: str, action: str) -> None:
        with self._lock:
            self.netbox_changes[f"{area}.{action}"] += 1

    def event(self, kind: str, summary: str, ok: bool = True) -> None:
        with self._lock:
            self.recent.appendleft({"time": utcnow_iso(), "kind": kind, "summary": summary, "ok": ok})
            if not ok:
                self.counters["errors"] += 1

    def set_last_sync(self, info: dict) -> None:
        with self._lock:
            self.last_sync = info

    def save(self) -> None:
        with self._lock:
            data = {
                "counters": dict(self.counters),
                "netbox_changes": dict(self.netbox_changes),
                "recent": list(self.recent),
                "last_sync": self.last_sync,
            }
        write_json_atomic(self._path, data)

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "uptime_seconds": int(time.time() - self.started),
                "counters": dict(sorted(self.counters.items())),
                "netbox_changes": dict(sorted(self.netbox_changes.items())),
                "recent": list(self.recent),
                "last_sync": self.last_sync,
                "next_sync": (
                    datetime.fromtimestamp(self.next_sync, timezone.utc).isoformat(timespec="seconds")
                    if self.next_sync else None
                ),
                "pending_enrol_syncs": sorted(self.pending_enrol_syncs),
            }
