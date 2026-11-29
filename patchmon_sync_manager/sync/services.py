"""Create/remove NetBox services from service templates, driven by installed packages."""
from __future__ import annotations

from fnmatch import fnmatch
from typing import Any

from loguru import logger as log

from ..batch import Batch
from ..config import ServiceMapEntry
from ..netbox import NetBox, Target


def wanted_templates(installed: list[str], service_map: list[ServiceMapEntry]) -> dict[str, list[str]]:
    """Template name -> installed packages that triggered it."""
    result: dict[str, list[str]] = {}
    for entry in service_map:
        hits = sorted({pkg for pkg in installed for pat in entry.packages if fnmatch(pkg, pat)})
        if hits:
            result[entry.service_template] = hits
    return result


def _existing_services(nb: NetBox, target: Target) -> list[Any]:
    if nb.version >= (4, 3):
        return list(nb.api.ipam.services.filter(parent_object_type=target.object_type, parent_object_id=target.obj.id))
    key = "virtual_machine_id" if target.kind == "vm" else "device_id"
    return list(nb.api.ipam.services.filter(**{key: target.obj.id}))


def _parent_payload(nb: NetBox, target: Target) -> dict:
    if nb.version >= (4, 3):
        return {"parent_object_type": target.object_type, "parent_object_id": target.obj.id}
    return {"virtual_machine" if target.kind == "vm" else "device": target.obj.id}


def sync_services(
    nb: NetBox, batch: Batch, target: Target, installed: list[str], service_map: list[ServiceMapEntry], cache: dict
) -> None:
    wanted = wanted_templates(installed, service_map)
    managed_names = {e.service_template for e in service_map}
    existing = {s.name: s for s in _existing_services(nb, target)}
    log.debug("{}: services wanted {} existing {}", target.obj.name, wanted, sorted(existing))

    for name, pkgs in wanted.items():
        if name in existing:
            continue
        key = f"service_template:{name}"
        if key not in cache:
            cache[key] = nb.api.ipam.service_templates.get(name=name)
        tmpl = cache[key]
        if tmpl is None:
            log.warning("service template {!r} from service_map does not exist in NetBox", name)
            continue
        payload = {
            "name": tmpl.name,
            "protocol": tmpl.protocol.value if hasattr(tmpl.protocol, "value") else tmpl.protocol,
            "ports": list(tmpl.ports),
            "description": f"Detected by patchmon-sync-manager (packages: {', '.join(pkgs)})"[:200],
            **_parent_payload(nb, target),
        }
        batch.create("ipam.services", payload, area="service", desc=f"{target.label} {name}", host=target.obj.name)

    # Remove only services named after a mapped template whose packages are gone.
    for name, svc in existing.items():
        if name in managed_names and name not in wanted:
            batch.delete("ipam.services", svc.id, area="service", desc=f"{target.label} {name}", host=target.obj.name)
