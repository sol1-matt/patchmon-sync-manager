"""pynetbox wrapper: object lookup, version handling, and batched (bulk) writes."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import pynetbox
import requests
from loguru import logger as log

from .batch import Batch, FlushResult
from .config import NetBoxConfig
from .stats import Stats

VM_TYPE = "virtualization.virtualmachine"
DEVICE_TYPE = "dcim.device"
# Endpoints this tool writes -> NetBox object type (for the update-time custom field).
ENDPOINT_OBJECT_TYPES = {
    "virtualization.virtual_machines": VM_TYPE,
    "dcim.devices": DEVICE_TYPE,
    "virtualization.interfaces": "virtualization.vminterface",
    "dcim.interfaces": "dcim.interface",
    "dcim.mac_addresses": "dcim.macaddress",
    "ipam.ip_addresses": "ipam.ipaddress",
    "virtualization.virtual_disks": "virtualization.virtualdisk",
    "ipam.services": "ipam.service",
}


def _log_response(resp: requests.Response, *args, **kwargs) -> None:
    """requests hook: one debug line per NetBox API call."""
    log.debug("NetBox {} {} -> {} ({:.0f} ms)", resp.request.method, resp.request.path_url, resp.status_code,
              resp.elapsed.total_seconds() * 1000)


def run_marker(run_id: str) -> str:
    """The line written into a journal entry that identifies the PatchMon patch run."""
    return f"**PatchMon run:** `{run_id}`"


@dataclass
class Target:
    """A matched NetBox object: a virtual machine or a device."""

    kind: str  # "vm" | "device"
    obj: Any

    @property
    def object_type(self) -> str:
        return VM_TYPE if self.kind == "vm" else DEVICE_TYPE

    @property
    def interface_type(self) -> str:
        return "virtualization.vminterface" if self.kind == "vm" else "dcim.interface"

    @property
    def endpoint(self) -> str:
        return "virtualization.virtual_machines" if self.kind == "vm" else "dcim.devices"

    @property
    def interface_endpoint(self) -> str:
        return "virtualization.interfaces" if self.kind == "vm" else "dcim.interfaces"

    @property
    def label(self) -> str:
        return f"{'VM' if self.kind == 'vm' else 'device'} {self.obj.name} (#{self.obj.id})"


class NetBox:
    def __init__(self, cfg: NetBoxConfig, stats: Stats, dry_run: bool = False):
        self.api = pynetbox.api(cfg.url.rstrip("/"), token=cfg.token)
        session = requests.Session()
        session.verify = cfg.verify_ssl
        session.hooks["response"].append(_log_response)
        self.api.http_session = session
        self.stats = stats
        self.dry_run = dry_run
        self._version: tuple[int, int] | None = None
        self.update_time_field = ""                 # set by load_update_time_field()
        self.update_time_types: set[str] = set()    # object types the field is assigned to
        self._update_field_outcome: tuple | None = None

    # ---------------------------------------------------------------- basics
    @property
    def version(self) -> tuple[int, int]:
        if self._version is None:
            raw = self.api.status().get("netbox-version", "0.0")
            parts = [int("".join(c for c in p if c.isdigit()) or 0) for p in raw.split(".")[:2]]
            self._version = (parts[0], parts[1] if len(parts) > 1 else 0)
        return self._version

    def status(self) -> dict:
        return self.api.status()

    def batch(self) -> Batch:
        """Queue writes and send them in bulk with flush(); see batch.py."""
        return Batch(self)

    # ---------------------------------------------------------------- lookup
    def find_by_name(self, name: str) -> Target | None:
        """Exact name match, virtual machines first, then devices."""
        if not name:
            return None
        vms = list(self.api.virtualization.virtual_machines.filter(name=name))
        if len(vms) == 1:
            log.debug("name {!r} matched VM #{}", name, vms[0].id)
            return Target("vm", vms[0])
        devs = list(self.api.dcim.devices.filter(name=name))
        if len(devs) == 1:
            log.debug("name {!r} matched device #{}", name, devs[0].id)
            return Target("device", devs[0])
        log.debug("name {!r}: {} VMs, {} devices - no unique match", name, len(vms), len(devs))
        if len(vms) + len(devs) > 1:
            log.warning("name {!r} is ambiguous in NetBox ({} VMs, {} devices)", name, len(vms), len(devs))
        return None

    def find_owner_by_ip(self, ip: str) -> Target | None:
        """Find the VM or device that owns an IP address (by interface assignment)."""
        if not ip:
            return None
        for addr in self.api.ipam.ip_addresses.filter(address=ip):
            owner = self.ip_owner(addr)
            if owner:
                log.debug("IP {} ({}) belongs to {}", ip, addr.address, owner.label)
                return owner
        log.debug("IP {} is not assigned to any VM or device in NetBox", ip)
        return None

    def ip_owner(self, addr: Any) -> Target | None:
        iface = addr.assigned_object
        if not iface:
            return None
        if addr.assigned_object_type == "virtualization.vminterface" and iface.virtual_machine:
            return Target("vm", self.api.virtualization.virtual_machines.get(iface.virtual_machine.id))
        if addr.assigned_object_type == "dcim.interface" and iface.device:
            return Target("device", self.api.dcim.devices.get(iface.device.id))
        return None

    @staticmethod
    def ip_assignment(addr: Any) -> dict | None:
        """Describe where an IP is assigned, from the nested data (no extra API calls).
        kind is "vm" or "device" for host interfaces, None for anything else (e.g. an FHRP group)."""
        if not addr.assigned_object_id:
            return None
        iface = addr.assigned_object
        parent, kind = None, None
        if addr.assigned_object_type == "virtualization.vminterface" and iface is not None:
            parent, kind = iface.virtual_machine, "vm"
        elif addr.assigned_object_type == "dcim.interface" and iface is not None:
            parent, kind = iface.device, "device"
        if parent is None:
            return {"kind": None, "id": None, "name": None, "interface": None,
                    "label": f"{addr.assigned_object_type} #{addr.assigned_object_id}"}
        return {"kind": kind, "id": parent.id, "name": parent.name, "interface": iface.name,
                "label": f"{'VM' if kind == 'vm' else 'device'} {parent.name} interface {iface.name}"}

    # ---------------------------------------------------------------- writes
    def record_patch(self, target: Target, comments: str, field: str, value: Any) -> FlushResult:
        """Journal entry + last_patched in one batch; one failing doesn't stop the other."""
        b = self.batch()
        b.create("extras.journal_entries", {
            "assigned_object_type": target.object_type,
            "assigned_object_id": target.obj.id,
            "kind": "success",
            "comments": comments,
        }, area="journal", desc=f"{target.label} (success)", host=target.obj.name)
        b.update(target.endpoint, target.obj.id, {"custom_fields": {field: value}},
                 area="custom_field", desc=f"{target.label} {field}={value}", host=target.obj.name)
        return b.flush()

    def patch_run_recorded(self, target: Target, run_id: str) -> bool:
        """True if the object's journal already has an entry for this PatchMon run (see compose_journal)."""
        marker = run_marker(run_id)
        entries = self.api.extras.journal_entries.filter(
            assigned_object_type=target.object_type, assigned_object_id=target.obj.id, q=run_id)
        return any(marker in (e.comments or "") for e in entries)

    def load_update_time_field(self, name: str) -> None:
        """Find the (manually created) update-time custom field and the object types it's assigned to.
        It is only written on those types: NetBox rejects a write that includes an unassigned custom field.
        Logs only when the outcome changes, so it can be called at the start of every sync."""
        problem = None
        field, types = "", set()
        if name:
            cf = self.api.extras.custom_fields.get(name=name)
            cf_type = getattr(getattr(cf, "type", None), "value", getattr(cf, "type", None))
            if cf is None:
                problem = "not found in NetBox - create it by hand (type Date & time, see README)"
            elif cf_type != "datetime":
                problem = f"is type {cf_type!r}, not Date & time"
            else:
                assigned = set(getattr(cf, "object_types", None) or getattr(cf, "content_types", None) or [])
                field, types = name, assigned & set(ENDPOINT_OBJECT_TYPES.values())
        outcome = (field, frozenset(types), problem)
        if outcome != self._update_field_outcome:
            self._update_field_outcome = outcome
            if problem:
                log.warning("custom field {!r} {} - update times won't be recorded", name, problem)
            elif field:
                unassigned = sorted(set(ENDPOINT_OBJECT_TYPES.values()) - types)
                log.info("custom field {!r} will be set on: {}{}", name, ", ".join(sorted(types)) or "nothing",
                         f" (not assigned to: {', '.join(unassigned)})" if unassigned else "")
        self.update_time_field, self.update_time_types = field, types

    def update_time_stamp(self, endpoint: str) -> dict | None:
        """custom_fields to add to a create/update on this endpoint, or None if the field doesn't apply."""
        if self.update_time_field and ENDPOINT_OBJECT_TYPES.get(endpoint) in self.update_time_types:
            return {self.update_time_field: datetime.now(timezone.utc).isoformat(timespec="seconds")}
        return None

    def ensure_last_patched_field(self, name: str) -> None:
        if self.api.extras.custom_fields.get(name=name):
            return
        # NetBox 4.0 renamed content_types to object_types.
        payload: dict[str, Any] = {
            "name": name,
            "label": "Last patched",
            "type": "datetime",
            "description": "Time of the last successful PatchMon patch run",
        }
        if self.version >= (4, 0):
            payload["object_types"] = [DEVICE_TYPE, VM_TYPE]
        else:
            payload["content_types"] = [DEVICE_TYPE, VM_TYPE]
        b = self.batch()
        b.create("extras.custom_fields", payload, area="custom_field", desc=f"custom field {name} (datetime)")
        b.flush()

    def refresh(self, target: Target) -> Target:
        ep = self.api.virtualization.virtual_machines if target.kind == "vm" else self.api.dcim.devices
        return Target(target.kind, ep.get(target.obj.id))
