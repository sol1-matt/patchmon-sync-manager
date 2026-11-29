"""Queued NetBox writes, flushed as bulk API calls with per-object failure isolation.

Sync code queues creates/updates/deletes instead of writing immediately. Each queued operation returns a
Ref that later operations can use as a value (e.g. a new interface's id in an IP's assigned_object_id) or
as the object id to update. flush() runs operations in dependency rounds, grouping each round by
(endpoint, action) into bulk calls of up to 400. NetBox runs a bulk request in one transaction, so when a bulk call
fails it is split in half and each half retried, recursively, until only the bad items fail; only their
dependents are skipped.
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from loguru import logger as log

if TYPE_CHECKING:
    from .netbox import NetBox

CHUNK = 400  # items per bulk call; a failing chunk is halved until only bad items remain
CHANGELOG_MESSAGE = "patchmon-sync-manager"


class Ref:
    """Result of a queued operation: the object id once it has run."""

    _dry_ids = itertools.count(-1, -1)  # placeholder ids for dry-run creates

    def __init__(self, op: Op):
        self.op = op
        self.id: int | None = None
        self.record: Any = None
        self.error: str | None = None

    @property
    def done(self) -> bool:
        return self.id is not None

    @property
    def failed(self) -> bool:
        return self.error is not None

    def __repr__(self) -> str:
        return f"Ref({self.op.desc!r}, id={self.id}, error={self.error!r})"


@dataclass
class Op:
    endpoint: str              # "app.endpoint", e.g. "dcim.interfaces"
    action: str                # create | update | delete
    payload: dict              # may contain Ref values (resolved at flush)
    obj_id: int | Ref | None   # update/delete target
    area: str                  # stats/report grouping, e.g. "interface"
    verb: str                  # what it means, e.g. "create", "move", "set-primary"
    desc: str
    host: str | None
    after: list[Ref] = field(default_factory=list)
    ref: Ref = field(init=False)

    def __post_init__(self):
        self.ref = Ref(self)

    def deps(self) -> list[Ref]:
        refs = list(self.after)
        if isinstance(self.obj_id, Ref):
            refs.append(self.obj_id)
        refs.extend(_refs_in(self.payload))
        return refs


def _refs_in(value: Any) -> list[Ref]:
    if isinstance(value, Ref):
        return [value]
    if isinstance(value, dict):
        return [r for v in value.values() for r in _refs_in(v)]
    if isinstance(value, (list, tuple)):
        return [r for v in value for r in _refs_in(v)]
    return []


def _resolve(value: Any) -> Any:
    if isinstance(value, Ref):
        return value.id
    if isinstance(value, dict):
        return {k: _resolve(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v) for v in value]
    return value


def _merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for k, v in extra.items():
        if k == "custom_fields" and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        else:
            out[k] = v
    return out


def _error_text(exc: Exception) -> str:
    err = getattr(exc, "error", None)  # pynetbox.RequestError carries the NetBox response body
    return str(err if err else exc)[:500]


@dataclass
class FlushResult:
    ok: int = 0
    failed: list[dict] = field(default_factory=list)   # includes skipped dependents
    api_calls: int = 0

    def extend(self, other: FlushResult) -> None:
        self.ok += other.ok
        self.failed += other.failed
        self.api_calls += other.api_calls


class Batch:
    def __init__(self, nb: NetBox):
        self.nb = nb
        self._ops: list[Op] = []

    def __len__(self) -> int:
        return len(self._ops)

    # ----------------------------------------------------------------- queueing
    def create(self, endpoint: str, payload: dict, *, area: str, desc: str, host: str | None = None,
               verb: str = "create", after: list[Ref] | None = None) -> Ref:
        return self._add(Op(endpoint, "create", payload, None, area, verb, desc, host, after or []))

    def update(self, endpoint: str, obj_id: int | Ref, payload: dict, *, area: str, desc: str,
               host: str | None = None, verb: str = "update", after: list[Ref] | None = None) -> Ref:
        return self._add(Op(endpoint, "update", payload, obj_id, area, verb, desc, host, after or []))

    def delete(self, endpoint: str, obj_id: int | Ref, *, area: str, desc: str, host: str | None = None,
               after: list[Ref] | None = None) -> Ref:
        return self._add(Op(endpoint, "delete", {}, obj_id, area, "delete", desc, host, after or []))

    def _add(self, op: Op) -> Ref:
        self._ops.append(op)
        return op.ref

    # ----------------------------------------------------------------- flushing
    def flush(self) -> FlushResult:
        result = FlushResult()
        pending, self._ops = self._ops, []
        while pending:
            ready, waiting = [], []
            for op in pending:
                deps = op.deps()
                failed_dep = next((d for d in deps if d.failed), None)
                if failed_dep is not None:
                    self._fail(op, f"skipped: depends on failed {failed_dep.op.area} {failed_dep.op.verb} "
                                   f"({failed_dep.op.desc})", result)
                elif all(d.done for d in deps):
                    ready.append(op)
                else:
                    waiting.append(op)
            if not ready:
                for op in waiting:  # unreachable unless a Ref was never queued in this batch
                    self._fail(op, "skipped: dependency was never run", result)
                break
            groups: dict[tuple[str, str], list[Op]] = {}
            for op in ready:
                groups.setdefault((op.endpoint, op.action), []).append(op)
            for (endpoint, action), ops in groups.items():
                self._run_group(endpoint, action, ops, result)
            pending = waiting
        if result.failed:
            log.warning("NetBox writes: {} ok, {} failed or skipped ({} API calls)",
                        result.ok, len(result.failed), result.api_calls)
        elif result.ok:
            log.debug("NetBox writes: {} ok ({} API calls)", result.ok, result.api_calls)
        return result

    def _run_group(self, endpoint: str, action: str, ops: list[Op], result: FlushResult) -> None:
        # Several updates to the same object in one round (e.g. platform + memory) become one item.
        items: list[tuple[list[Op], dict, int | None]] = []
        if action == "update":
            by_id: dict[int, tuple[list[Op], dict]] = {}
            for op in ops:
                oid = _resolve(op.obj_id)
                prev_ops, prev_payload = by_id.get(oid, ([], {}))
                by_id[oid] = (prev_ops + [op], _merge(prev_payload, _resolve(op.payload)))
            items = [(o, p, oid) for oid, (o, p) in by_id.items()]
        else:
            items = [([op], _resolve(op.payload), _resolve(op.obj_id)) for op in ops]

        # Record when this tool last changed the object (custom field, if set up in NetBox for this type).
        stamp = self.nb.update_time_stamp(endpoint) if action in ("create", "update") else None
        if stamp:
            items = [(o, _merge(p, {"custom_fields": stamp}), oid) for o, p, oid in items]

        if self.nb.dry_run:
            for group_ops, _payload, oid in items:
                for op in group_ops:
                    log.info("[dry-run] {} {}: {}", op.area, op.verb, op.desc)
                    self.nb.stats.change(op.area, f"{op.verb}(dry-run)")
                    self._succeed(op, oid if oid is not None else next(Ref._dry_ids), None, result)
            return

        ep = self._endpoint(endpoint)
        for start in range(0, len(items), CHUNK):
            self._send(ep, endpoint, action, items[start:start + CHUNK], result)

    def _send(self, ep: Any, endpoint: str, action: str, chunk: list[tuple[list[Op], dict, int | None]],
              result: FlushResult) -> None:
        """Send a chunk as one bulk call. If it fails, halve it and send each half, recursing until only
        the failing items are left (each then fails on its own)."""
        try:
            records = self._call(ep, action, [(p, oid) for _, p, oid in chunk])
            result.api_calls += 1
        except Exception as exc:
            result.api_calls += 1
            if len(chunk) == 1:
                group_ops, payload, oid = chunk[0]
                for op in group_ops:
                    self._fail(op, _error_text(exc), result, sent={"obj_id": oid, "payload": payload})
                return
            mid = len(chunk) // 2
            log.debug("bulk {} {} of {} failed ({}); retrying as halves of {} and {}",
                      action, endpoint, len(chunk), _error_text(exc)[:200], mid, len(chunk) - mid)
            self._send(ep, endpoint, action, chunk[:mid], result)
            self._send(ep, endpoint, action, chunk[mid:], result)
            return
        for i, (group_ops, _payload, oid) in enumerate(chunk):
            rec = records[i] if records else None
            for op in group_ops:
                self._succeed(op, oid, rec, result, log_it=True)

    def _call(self, ep: Any, action: str, items: list[tuple[dict, int | None]]) -> list | None:
        msg = CHANGELOG_MESSAGE if self.nb.version >= (4, 4) else None
        if action == "create":
            data = [dict(p, changelog_message=msg) if msg else p for p, _ in items]
            return ep.create(data)
        if action == "update":
            return ep.update([{"id": oid, **p} for p, oid in items], changelog_message=msg)
        if action == "delete":
            ep.delete([oid for _, oid in items], changelog_message=msg)
            return None
        raise ValueError(action)

    def _endpoint(self, path: str) -> Any:
        app, name = path.split(".", 1)
        return getattr(getattr(self.nb.api, app), name)

    def _succeed(self, op: Op, oid: int | None, record: Any, result: FlushResult, log_it: bool = False) -> None:
        op.ref.id = oid if oid is not None else getattr(record, "id", None)
        op.ref.record = record
        result.ok += 1
        if log_it:
            log.info("{} {}: {}", op.area, op.verb, op.desc)
            self.nb.stats.change(op.area, op.verb)

    def _fail(self, op: Op, error: str, result: FlushResult, sent: dict | None = None) -> None:
        op.ref.error = error
        skipped = error.startswith("skipped:")
        (log.warning if skipped else log.error)("NetBox {} {} {}: {}", op.area, op.verb,
                                                "skipped" if skipped else "failed", f"{op.desc} - {error}")
        if not skipped:
            # The whole queued operation, plus exactly what was sent, so the failure can be reproduced.
            detail = {k: v for k, v in op.__dict__.items() if k != "ref"}
            log.error("NetBox {} {} failed object: {} sent: {}", op.area, op.verb, detail, sent)
        self.nb.stats.incr("netbox_write_skipped" if skipped else "netbox_write_failures")
        result.failed.append({"host": op.host, "area": op.area, "action": op.verb, "desc": op.desc,
                              "error": error, "skipped": skipped})
