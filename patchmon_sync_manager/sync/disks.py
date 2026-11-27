"""Create/update VM virtual disks from the partitions PatchMon reports."""
from __future__ import annotations

import logging
import re
from fnmatch import fnmatch

from ..config import VirtualDiskConfig
from ..netbox import NetBox, Target

log = logging.getLogger(__name__)

_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*GB", re.IGNORECASE)


def parse_size_mb(size: str) -> int | None:
    """PatchMon reports e.g. '19.52GB (4.10GB used, 14.42GB free, 22.1% used)'."""
    m = _SIZE_RE.match(size or "")
    if not m:
        return None
    return int(round(float(m.group(1)) * 1024))


def wanted_disks(disk_details: list[dict], cfg: VirtualDiskConfig) -> dict[str, int]:
    """Map of disk name (mountpoint) -> size in MB, excluding ignored mountpoints."""
    result: dict[str, int] = {}
    for disk in disk_details or []:
        mount = disk.get("mountpoint") or ""
        if not mount or any(fnmatch(mount, pat) for pat in cfg.ignore_mountpoints):
            continue
        size = parse_size_mb(disk.get("size", ""))
        if size is not None:
            result[mount] = size
    return result


def sync_disks(nb: NetBox, target: Target, system: dict, cfg: VirtualDiskConfig) -> None:
    if target.kind != "vm":
        return
    wanted = wanted_disks(system.get("disk_details", []), cfg)
    existing = {d.name: d for d in nb.api.virtualization.virtual_disks.filter(virtual_machine_id=target.obj.id)}

    for name, size in wanted.items():
        disk = existing.get(name)
        if disk is None:
            nb.write(
                "virtual_disk", "create", f"{target.label} {name} {size}MB",
                lambda name=name, size=size: nb.api.virtualization.virtual_disks.create(
                    virtual_machine=target.obj.id, name=name, size=size,
                    description="Managed by patchmon-sync-manager",
                ),
            )
        elif disk.size != size:
            nb.write(
                "virtual_disk", "update", f"{target.label} {name} {disk.size}->{size}MB",
                lambda disk=disk, size=size: disk.update({"size": size}),
            )

    if cfg.remove_stale:
        for name, disk in existing.items():
            # Only remove mountpoint-named disks this tool would have created.
            if name in wanted or not name.startswith("/"):
                continue
            if not any(fnmatch(name, pat) for pat in cfg.ignore_mountpoints):
                nb.write("virtual_disk", "delete", f"{target.label} {name}", disk.delete)
