"""Set vCPUs and memory on virtual machines from PatchMon system details."""
from __future__ import annotations

from ..batch import Batch
from ..netbox import Target


def sync_resources(batch: Batch, target: Target, system: dict) -> None:
    if target.kind != "vm":
        return  # NetBox devices have no CPU/memory fields
    changes: dict = {}
    cpus = system.get("cpu_cores") or 0
    if cpus and float(target.obj.vcpus or 0) != float(cpus):
        changes["vcpus"] = cpus
    ram_gb = system.get("ram_installed") or 0
    if ram_gb:
        memory_mb = int(round(float(ram_gb) * 1024))
        if target.obj.memory != memory_mb:
            changes["memory"] = memory_mb
    if not changes:
        return
    batch.update(target.endpoint, target.obj.id, changes,
                 area="resources", desc=f"{target.label} {changes}", host=target.obj.name)
