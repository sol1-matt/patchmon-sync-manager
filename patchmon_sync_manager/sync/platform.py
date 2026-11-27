"""Set the NetBox platform from the configurable platform_map."""
from __future__ import annotations

import logging
from fnmatch import fnmatch

from ..config import PlatformMapEntry
from ..netbox import NetBox, Target

log = logging.getLogger(__name__)


def resolve_platform(os_type: str, os_version: str, platform_map: list[PlatformMapEntry]) -> str | None:
    """Return the platform slug of the first map entry matching both globs (case-insensitive)."""
    os_type, os_version = (os_type or "").lower(), (os_version or "").lower()
    for entry in platform_map:
        if fnmatch(os_type, entry.os_type.lower()) and fnmatch(os_version, entry.os_version.lower()):
            return entry.platform
    return None


def sync_platform(nb: NetBox, target: Target, host: dict, platform_map: list[PlatformMapEntry]) -> None:
    slug = resolve_platform(host.get("os_type", ""), host.get("os_version", ""), platform_map)
    if not slug:
        log.debug("%s: no platform_map entry for %s %s", target.label, host.get("os_type"), host.get("os_version"))
        return
    current = target.obj.platform
    if current and current.slug == slug:
        return
    platform = nb.api.dcim.platforms.get(slug=slug)
    if not platform:
        log.warning("platform slug %r from platform_map does not exist in NetBox", slug)
        return

    def _do():
        target.obj.platform = platform.id
        target.obj.save()

    nb.write("platform", "update", f"{target.label} -> {slug}", _do)
