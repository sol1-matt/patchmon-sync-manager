"""PatchMon webhook handling: signature verification, journal composition and event dispatch."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
from datetime import datetime, timezone

from loguru import logger as log

from .config import Config
from .logs import log_failure
from .netbox import NetBox
from .patchmon import PatchMonClient
from .state import State
from .stats import Stats, utcnow_iso
from .sync import Syncer

SIGNATURE_HEADER = "X-PatchMon-Signature"


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """PatchMon sends 'sha256=<hex hmac-sha256 of raw body>' when a signing secret is set."""
    if not secret:
        return True
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def diff_updated(before: dict | None, after_pending: list[dict]) -> list[dict]:
    """Packages pending in the snapshot but no longer pending after the run."""
    if not before:
        return []
    still = {p["name"] for p in after_pending}
    return [
        {"name": name, "from": info.get("current"), "to": info.get("available"), "security": info.get("security")}
        for name, info in sorted(before.get("packages", {}).items())
        if name not in still
    ]


def compose_journal(payload: dict, updated: list[dict] | None, snapshot_time: str | None) -> str:
    meta = payload.get("metadata") or {}
    lines = [f"### {payload.get('title') or 'Patch run completed'}", ""]
    if meta.get("policy_name"):
        lines.append(f"**Policy:** {meta['policy_name']}  ")
    patch_type = meta.get("patch_type", "")
    lines.append(f"**Patch type:** {'all packages' if patch_type == 'patch_all' else 'selected packages'}  ")
    ref = payload.get("reference") or {}
    if ref.get("id"):
        lines.append(f"**PatchMon run:** `{ref['id']}`  ")
    lines.append("")

    if updated:
        lines += ["| Package | From | To | Security |", "|---|---|---|---|"]
        for p in updated:
            lines.append(f"| {p['name']} | {p.get('from') or ''} | {p.get('to') or ''} | "
                         f"{'yes' if p.get('security') else ''} |")
        lines.append("")
        lines.append(f"{len(updated)} package(s) updated.")
        if snapshot_time:
            lines.append(f"_Versions are from the pending-update snapshot taken {snapshot_time}._")
    elif meta.get("packages"):
        lines.append("**Packages:** " + ", ".join(f"`{p}`" for p in meta["packages"]))
    else:
        lines.append(payload.get("message") or "All available updates were applied.")
        lines.append("")
        lines.append("_The individual packages could not be determined (no pending-update snapshot was "
                     "available, or the agent had not re-reported yet)._")

    link = payload.get("app_link") or meta.get("app_link")
    if link:
        lines += ["", f"[View in PatchMon]({link})"]
    return "\n".join(lines)


class WebhookProcessor:
    def __init__(self, cfg: Config, pm: PatchMonClient, nb: NetBox, state: State, stats: Stats, syncer: Syncer):
        self.cfg, self.pm, self.nb, self.state, self.stats, self.syncer = cfg, pm, nb, state, stats, syncer
        self._enrol_tasks: dict[str, asyncio.Task] = {}
        self._tasks: set[asyncio.Task] = set()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def dispatch(self, payload: dict) -> str:
        """Called from the request handler; schedules work and returns a short status string."""
        event = payload.get("event_type") or "unknown"
        meta = payload.get("metadata") or {}
        self.stats.incr(f"webhook.{event}")
        log.debug("webhook payload: event={} severity={} reference={} metadata={}",
                  event, payload.get("severity"), payload.get("reference"), meta)
        result = self._dispatch(event, meta, payload)
        log.info("webhook {} for {}: {}", event, meta.get("host_name") or "-", result)
        return result

    def _dispatch(self, event: str, meta: dict, payload: dict) -> str:

        if event == "test":
            self.stats.event("webhook", "test event received")
            return "test ok"
        if event == "patch_run_started":
            if meta.get("dry_run"):
                return "dry run ignored"
            self._spawn(self._snapshot_pending(meta.get("host_id"), meta.get("host_name")))
            return "snapshot scheduled"
        if event == "patch_run_completed":
            if meta.get("dry_run"):
                self.stats.event("webhook", f"dry run completed on {meta.get('host_name')} - ignored")
                return "dry run ignored"
            self._spawn(self._handle_completed(payload))
            return "journal scheduled"
        if event == "host_enrolled":
            self._schedule_enrol_sync(meta.get("host_id"), meta.get("host_name"))
            return "sync scheduled"
        return "ignored"

    # --------------------------------------------------------------- patch_run_started
    async def _snapshot_pending(self, host_id: str | None, host_name: str | None) -> None:
        if not host_id:
            return
        try:
            pending = await asyncio.to_thread(self.pm.host_packages, host_id, True)
            self.state.set_pending(host_id, pending, utcnow_iso())
            log.info("pending-update snapshot for {}: {} packages", host_name, len(pending))
        except Exception as exc:
            log_failure("snapshot failed for {}", host_name)
            self.stats.event("webhook", f"pending snapshot failed for {host_name}: {exc}", ok=False)

    # --------------------------------------------------------------- patch_run_completed
    async def _handle_completed(self, payload: dict) -> None:
        meta = payload.get("metadata") or {}
        host_id, host_name = meta.get("host_id"), meta.get("host_name")
        patched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        # Take the "before" snapshot now, before any sync can overwrite it.
        before = self.state.get_pending(host_id) if host_id else None
        try:
            friendly = host_name
            if host_id:
                info = await asyncio.to_thread(self.pm.host_info, host_id)
                friendly = info.get("friendly_name") or host_name

            target = await asyncio.to_thread(self.nb.find_by_name, friendly or "")
            if target is None:
                self.stats.event("webhook", f"patch_run_completed for {friendly}: no NetBox object named "
                                 f"{friendly!r}; journal not written", ok=False)
                return

            updated: list[dict] | None = None
            log.debug("{}: NetBox target {}, snapshot {} ({} pending packages)", friendly, target.label,
                      before.get("taken") if before else "none",
                      len(before.get("packages", {})) if before else 0)
            if meta.get("patch_type") == "patch_all" and before and host_id:
                # Give the agent time to send a fresh package report after patching.
                log.debug("{}: waiting {}s for the agent to re-report", friendly, self.cfg.webhook.post_run_delay)
                await asyncio.sleep(self.cfg.webhook.post_run_delay)
                after = await asyncio.to_thread(self.pm.host_packages, host_id, True)
                updated = diff_updated(before, after)
                log.debug("{}: {} still pending after run, {} updated: {}", friendly, len(after), len(updated),
                          [u["name"] for u in updated])
                self.state.set_pending(host_id, after, utcnow_iso())
            elif meta.get("packages") and before:
                wanted = set(meta["packages"])
                updated = [{"name": n, "from": i.get("current"), "to": i.get("available"),
                            "security": i.get("security")}
                           for n, i in sorted(before.get("packages", {}).items()) if n in wanted]
                # Packages not in the snapshot still get listed (without versions).
                known = {u["name"] for u in updated}
                updated += [{"name": n} for n in sorted(wanted - known)]

            comments = compose_journal(payload, updated, before.get("taken") if before else None)
            log.debug("{}: journal entry:\n{}", friendly, comments)
            result = await asyncio.to_thread(self.nb.record_patch, target, comments,
                                             self.cfg.last_patched_field, patched_at)
            failed = {f["area"]: f["error"] for f in result.failed}
            if "journal" not in failed:
                self.stats.incr("journal_entries")
            count = f"{len(updated)} packages" if updated else "packages unknown"
            parts = [f"journal {'FAILED: ' + failed['journal'] if 'journal' in failed else 'written'}",
                     f"{self.cfg.last_patched_field} "
                     f"{'FAILED: ' + failed['custom_field'] if 'custom_field' in failed else 'set'}"]
            self.stats.event("webhook", f"patch_run_completed for {target.label} ({count}): {', '.join(parts)}",
                             ok=not failed)
        except Exception as exc:
            log_failure("patch_run_completed handling failed for {}", host_name)
            self.stats.event("webhook", f"patch_run_completed for {host_name} failed: {exc}", ok=False)
        finally:
            self.stats.save()

    # --------------------------------------------------------------- host_enrolled
    def _schedule_enrol_sync(self, host_id: str | None, host_name: str | None) -> None:
        if not host_id:
            return
        existing = self._enrol_tasks.get(host_id)
        if existing and not existing.done():
            existing.cancel()  # restart the timer instead of stacking syncs
        self.stats.pending_enrol_syncs.add(host_name or host_id)
        self.stats.event("webhook", f"host_enrolled: {host_name} - sync in {self.cfg.webhook.enrol_sync_delay}s")
        self._enrol_tasks[host_id] = self._spawn(self._enrol_sync(host_id, host_name))

    async def _enrol_sync(self, host_id: str, host_name: str | None) -> None:
        try:
            await asyncio.sleep(self.cfg.webhook.enrol_sync_delay)
        except asyncio.CancelledError:
            return
        try:
            await asyncio.to_thread(self.syncer.run_host, host_id)
        except Exception as exc:
            log_failure("enrolment sync failed for {}", host_name)
            self.stats.event("enrol-sync", f"{host_name}: {exc}", ok=False)
        finally:
            self.stats.pending_enrol_syncs.discard(host_name or host_id)
            self._enrol_tasks.pop(host_id, None)
