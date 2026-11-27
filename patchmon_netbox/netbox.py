"""pynetbox wrapper: object lookup, version handling, journal entries and dry-run aware writes."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable

import pynetbox
import requests

from .config import NetBoxConfig
from .stats import Stats

log = logging.getLogger(__name__)

VM_TYPE = "virtualization.virtualmachine"
DEVICE_TYPE = "dcim.device"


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
    def label(self) -> str:
        return f"{'VM' if self.kind == 'vm' else 'device'} {self.obj.name} (#{self.obj.id})"


class NetBox:
    def __init__(self, cfg: NetBoxConfig, stats: Stats, dry_run: bool = False):
        self.api = pynetbox.api(cfg.url.rstrip("/"), token=cfg.token)
        if not cfg.verify_ssl:
            session = requests.Session()
            session.verify = False
            self.api.http_session = session
        self.stats = stats
        self.dry_run = dry_run
        self._version: tuple[int, int] | None = None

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

    def write(self, area: str, action: str, description: str, func: Callable[[], Any]) -> Any:
        """Run a NetBox write unless in dry-run mode; record it either way."""
        if self.dry_run:
            log.info("[dry-run] %s %s: %s", area, action, description)
            self.stats.change(area, f"{action}(dry-run)")
            return None
        log.info("%s %s: %s", area, action, description)
        result = func()
        self.stats.change(area, action)
        return result

    # ---------------------------------------------------------------- lookup
    def find_by_name(self, name: str) -> Target | None:
        """Exact name match, virtual machines first, then devices."""
        if not name:
            return None
        vms = list(self.api.virtualization.virtual_machines.filter(name=name))
        if len(vms) == 1:
            return Target("vm", vms[0])
        devs = list(self.api.dcim.devices.filter(name=name))
        if len(devs) == 1:
            return Target("device", devs[0])
        if len(vms) + len(devs) > 1:
            log.warning("name %r is ambiguous in NetBox (%d VMs, %d devices)", name, len(vms), len(devs))
        return None

    def find_owner_by_ip(self, ip: str) -> Target | None:
        """Find the VM or device that owns an IP address (by interface assignment)."""
        if not ip:
            return None
        for addr in self.api.ipam.ip_addresses.filter(address=ip):
            owner = self.ip_owner(addr)
            if owner:
                return owner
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

    # ---------------------------------------------------------------- writes
    def add_journal(self, target: Target, comments: str, kind: str = "success") -> None:
        self.write(
            "journal", "create", f"{target.label} ({kind})",
            lambda: self.api.extras.journal_entries.create(
                assigned_object_type=target.object_type,
                assigned_object_id=target.obj.id,
                kind=kind,
                comments=comments,
            ),
        )

    def set_custom_field(self, target: Target, field: str, value: Any) -> None:
        current = (target.obj.custom_fields or {}).get(field)
        if current == value:
            return

        def _do():
            target.obj.custom_fields[field] = value
            target.obj.save()

        self.write("custom_field", "update", f"{target.label} {field}={value}", _do)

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
        self.write(
            "custom_field", "create", f"custom field {name} (datetime)",
            lambda: self.api.extras.custom_fields.create(**payload),
        )

    def refresh(self, target: Target) -> Target:
        ep = self.api.virtualization.virtual_machines if target.kind == "vm" else self.api.dcim.devices
        return Target(target.kind, ep.get(target.obj.id))
