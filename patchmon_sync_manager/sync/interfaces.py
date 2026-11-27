"""Create/update interfaces, MAC addresses and IP addresses from PatchMon network details."""
from __future__ import annotations

import ipaddress
import logging
from fnmatch import fnmatch
from typing import Any

from ..netbox import NetBox, Target

log = logging.getLogger(__name__)

DESCRIPTION = "Managed by patchmon-sync-manager"
# PatchMon agent interface types -> NetBox dcim interface types (devices only; VM interfaces have no type).
DEVICE_IFACE_TYPES = {"ethernet": "other", "wifi": "other-wireless", "bridge": "bridge"}


def usable_addresses(iface: dict) -> list[str]:
    """Return CIDR strings for an interface, skipping loopback and link-local addresses."""
    result = []
    for addr in iface.get("addresses") or []:
        try:
            ip = ipaddress.ip_address(addr.get("address", ""))
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local:
            continue
        netmask = addr.get("netmask") or ("/32" if ip.version == 4 else "/128")
        result.append(f"{ip}{netmask}")
    return result


def sync_interfaces(
    nb: NetBox, target: Target, host: dict, network: dict, ignore: list[str], issues: list[str]
) -> None:
    if target.kind == "vm":
        iface_ep = nb.api.virtualization.interfaces
        existing = {i.name: i for i in iface_ep.filter(virtual_machine_id=target.obj.id)}
    else:
        iface_ep = nb.api.dcim.interfaces
        existing = {i.name: i for i in iface_ep.filter(device_id=target.obj.id)}

    for pm_iface in network.get("network_interfaces") or []:
        name = pm_iface.get("name") or ""
        if not name or any(fnmatch(name, pat) for pat in ignore):
            continue
        nb_iface = existing.get(name)
        nb_iface = _sync_interface(nb, target, iface_ep, nb_iface, pm_iface)
        if nb_iface is None:
            continue  # dry-run create
        _sync_mac(nb, target, nb_iface, pm_iface.get("macAddress") or "")
        for cidr in usable_addresses(pm_iface):
            _sync_ip(nb, target, nb_iface, cidr, issues)

    _sync_primary_ip(nb, target, host.get("ip") or "")


def _sync_interface(nb: NetBox, target: Target, iface_ep: Any, nb_iface: Any, pm_iface: dict) -> Any:
    name = pm_iface["name"]
    enabled = (pm_iface.get("status") or "up") == "up"
    mtu = pm_iface.get("mtu") or None
    if nb_iface is None:
        payload: dict[str, Any] = {"name": name, "enabled": enabled, "description": DESCRIPTION}
        if mtu:
            payload["mtu"] = mtu
        if target.kind == "vm":
            payload["virtual_machine"] = target.obj.id
        else:
            payload["device"] = target.obj.id
            payload["type"] = DEVICE_IFACE_TYPES.get(pm_iface.get("type", ""), "other")
        return nb.write("interface", "create", f"{target.label} {name}", lambda: iface_ep.create(**payload))

    changes: dict[str, Any] = {}
    if nb_iface.enabled != enabled:
        changes["enabled"] = enabled
    if mtu and nb_iface.mtu != mtu:
        changes["mtu"] = mtu
    if changes:
        nb.write("interface", "update", f"{target.label} {name} {changes}", lambda: nb_iface.update(changes))
    return nb_iface


def _sync_mac(nb: NetBox, target: Target, nb_iface: Any, mac: str) -> None:
    if not mac:
        return
    mac = mac.upper()
    label = f"{target.label} {nb_iface.name} {mac}"

    if nb.version < (4, 2):
        if (nb_iface.mac_address or "").upper() != mac:
            nb.write("mac_address", "update", label, lambda: nb_iface.update({"mac_address": mac}))
        return

    primary = getattr(nb_iface, "primary_mac_address", None)
    if primary and (primary.mac_address or "").upper() == mac:
        return
    id_filter = {"vminterface_id" if target.kind == "vm" else "interface_id": nb_iface.id}
    mac_obj = next(
        (m for m in nb.api.dcim.mac_addresses.filter(**id_filter) if (m.mac_address or "").upper() == mac),
        None,
    )
    if mac_obj is None:
        mac_obj = nb.write(
            "mac_address", "create", label,
            lambda: nb.api.dcim.mac_addresses.create(
                mac_address=mac,
                assigned_object_type=target.interface_type,
                assigned_object_id=nb_iface.id,
                description=DESCRIPTION,
            ),
        )
    if mac_obj is not None:
        nb.write(
            "mac_address", "set-primary", label,
            lambda: nb_iface.update({"primary_mac_address": mac_obj.id}),
        )


def _sync_ip(nb: NetBox, target: Target, nb_iface: Any, cidr: str, issues: list[str]) -> None:
    address = cidr.split("/")[0]
    matches = list(nb.api.ipam.ip_addresses.filter(address=address))
    for ip in matches:
        if ip.assigned_object_type == target.interface_type and ip.assigned_object_id == nb_iface.id:
            return  # already assigned here

    assign = {"assigned_object_type": target.interface_type, "assigned_object_id": nb_iface.id}
    unassigned = [ip for ip in matches if not ip.assigned_object_id]
    if unassigned:
        ip = unassigned[0]
        nb.write("ip_address", "assign", f"{ip.address} -> {target.label} {nb_iface.name}", lambda: ip.update(assign))
        return
    if matches:
        owner = nb.ip_owner(matches[0])
        owner_label = owner.label if owner else f"{matches[0].assigned_object_type} #{matches[0].assigned_object_id}"
        msg = f"{target.obj.name}: IP {cidr} on {nb_iface.name} is already assigned to {owner_label}; not moved"
        log.warning(msg)
        issues.append(msg)
        return
    nb.write(
        "ip_address", "create", f"{cidr} on {target.label} {nb_iface.name}",
        lambda: nb.api.ipam.ip_addresses.create(address=cidr, status="active", description=DESCRIPTION, **assign),
    )


def _sync_primary_ip(nb: NetBox, target: Target, primary: str) -> None:
    if not primary or target.obj.primary_ip4:
        return
    try:
        if ipaddress.ip_address(primary).version != 4:
            return
    except ValueError:
        return
    for ip in nb.api.ipam.ip_addresses.filter(address=primary):
        owner = nb.ip_owner(ip)
        if owner and owner.kind == target.kind and owner.obj.id == target.obj.id:
            nb.write(
                "primary_ip", "update", f"{target.label} primary_ip4={ip.address}",
                lambda ip=ip: target.obj.update({"primary_ip4": ip.id}),
            )
            return
