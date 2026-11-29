"""Set the NetBox platform from the configurable platform_map."""
from __future__ import annotations

from fnmatch import fnmatch

from loguru import logger as log

from ..batch import Batch
from ..config import PlatformMapEntry
from ..netbox import NetBox, Target


def resolve_platform(os_type: str, os_version: str, platform_map: list[PlatformMapEntry]) -> str | None:
    """Return the platform slug of the first map entry matching both globs (case-insensitive)."""
    os_type, os_version = (os_type or "").lower(), (os_version or "").lower()
    for entry in platform_map:
        if fnmatch(os_type, entry.os_type.lower()) and fnmatch(os_version, entry.os_version.lower()):
            return entry.platform
    return None


def sync_platform(
    nb: NetBox, batch: Batch, target: Target, host: dict, platform_map: list[PlatformMapEntry], cache: dict
) -> None:
    slug = resolve_platform(host.get("os_type", ""), host.get("os_version", ""), platform_map)
    if not slug:
        log.debug("{}: no platform_map entry for {} {}", target.label, host.get("os_type"), host.get("os_version"))
        return
    current = target.obj.platform
    log.debug("{}: platform_map -> {} (current {})", target.label, slug, current.slug if current else None)
    if current and current.slug == slug:
        return
    key = f"platform:{slug}"
    if key not in cache:
        cache[key] = nb.api.dcim.platforms.get(slug=slug)
    platform = cache[key]
    if not platform:
        log.warning("platform slug {!r} from platform_map does not exist in NetBox", slug)
        return
    batch.update(target.endpoint, target.obj.id, {"platform": platform.id},
                 area="platform", desc=f"{target.label} -> {slug}", host=target.obj.name)
