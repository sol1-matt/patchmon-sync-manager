"""Create/update VM virtual disks from the partitions PatchMon reports."""
from __future__ import annotations

import re
from fnmatch import fnmatch

from loguru import logger as log

from ..batch import Batch
from ..config import VirtualDiskConfig
from ..netbox import NetBox, Target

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


def sync_disks(nb: NetBox, batch: Batch, target: Target, system: dict, cfg: VirtualDiskConfig) -> None:
    if target.kind != "vm":
        return
    wanted = wanted_disks(system.get("disk_details", []), cfg)
    existing = {d.name: d for d in nb.api.virtualization.virtual_disks.filter(virtual_machine_id=target.obj.id)}
    log.debug("{}: virtual disks wanted {} existing {}", target.label, wanted,
              {n: d.size for n, d in existing.items()})

    host = target.obj.name
    for name, size in wanted.items():
        disk = existing.get(name)
        if disk is None:
            batch.create("virtualization.virtual_disks", {
                "virtual_machine": target.obj.id, "name": name, "size": size,
                "description": "Managed by patchmon-sync-manager",
            }, area="virtual_disk", desc=f"{target.label} {name} {size}MB", host=host)
        elif disk.size != size:
            batch.update("virtualization.virtual_disks", disk.id, {"size": size},
                         area="virtual_disk", desc=f"{target.label} {name} {disk.size}->{size}MB", host=host)

    if cfg.remove_stale:
        for name, disk in existing.items():
            # Only remove mountpoint-named disks this tool would have created.
            if name in wanted or not name.startswith("/"):
                continue
            if not any(fnmatch(name, pat) for pat in cfg.ignore_mountpoints):
                batch.delete("virtualization.virtual_disks", disk.id,
                             area="virtual_disk", desc=f"{target.label} {name}", host=host)
