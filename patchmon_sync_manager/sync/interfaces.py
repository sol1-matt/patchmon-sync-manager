"""Create/update interfaces, MAC addresses and IP addresses from PatchMon network details.

Writes are queued on a Batch. New objects are referenced through Refs, so a new interface's MAC and IPs,
the primary MAC, and the primary IP are written in dependency order when the batch is flushed.
"""
from __future__ import annotations

import ipaddress
from fnmatch import fnmatch
from typing import Any

from loguru import logger as log

from ..batch import Batch, Ref
from ..netbox import NetBox, Target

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
    nb: NetBox, batch: Batch, target: Target, host: dict, network: dict, ignore: list[str], issues: list[dict]
) -> None:
    by_kind = {"virtual_machine_id": target.obj.id} if target.kind == "vm" else {"device_id": target.obj.id}
    iface_api = nb.api.virtualization.interfaces if target.kind == "vm" else nb.api.dcim.interfaces
    existing = {i.name: i for i in iface_api.filter(**by_kind)}

    wanted = []
    for pm_iface in network.get("network_interfaces") or []:
        name = pm_iface.get("name") or ""
        if not name or any(fnmatch(name, pat) for pat in ignore):
            log.debug("{}: interface {} ignored", target.obj.name, name)
            continue
        wanted.append(pm_iface)

    # One read each for this host's MACs and for every IP it reports (instead of one per interface/IP).
    macs_by_iface: dict[int, list[Any]] = {}
    if nb.version >= (4, 2) and any(p.get("macAddress") for p in wanted):
        for m in nb.api.dcim.mac_addresses.filter(**by_kind):
            macs_by_iface.setdefault(m.assigned_object_id, []).append(m)
    cidrs = [c for p in wanted for c in usable_addresses(p)]
    ips_by_address: dict[str, list[Any]] = {}
    if cidrs:
        for ip in nb.api.ipam.ip_addresses.filter(address=[c.split("/")[0] for c in cidrs]):
            ips_by_address.setdefault(ip.address.split("/")[0], []).append(ip)

    on_target: dict[str, int | Ref] = {}  # address -> IP id/Ref that will be on this host
    for pm_iface in wanted:
        nb_iface = existing.get(pm_iface["name"])
        iface_id = _sync_interface(batch, target, nb_iface, pm_iface)
        _sync_mac(nb, batch, target, nb_iface, iface_id, pm_iface, macs_by_iface)
        for cidr in usable_addresses(pm_iface):
            address = cidr.split("/")[0]
            ip_ref = _sync_ip(batch, target, nb_iface, iface_id, pm_iface["name"], cidr,
                              ips_by_address.get(address, []), issues)
            if ip_ref is not None:
                on_target[address] = ip_ref

    _sync_primary_ip(batch, target, host.get("ip") or "", on_target)


def _sync_interface(batch: Batch, target: Target, nb_iface: Any, pm_iface: dict) -> int | Ref:
    name = pm_iface["name"]
    enabled = (pm_iface.get("status") or "up") == "up"
    mtu = pm_iface.get("mtu") or None
    host = target.obj.name
    if nb_iface is None:
        payload: dict[str, Any] = {"name": name, "enabled": enabled, "description": DESCRIPTION}
        if mtu:
            payload["mtu"] = mtu
        if target.kind == "vm":
            payload["virtual_machine"] = target.obj.id
        else:
            payload["device"] = target.obj.id
            payload["type"] = DEVICE_IFACE_TYPES.get(pm_iface.get("type", ""), "other")
        return batch.create(target.interface_endpoint, payload, area="interface",
                            desc=f"{target.label} {name}", host=host)

    changes: dict[str, Any] = {}
    if nb_iface.enabled != enabled:
        changes["enabled"] = enabled
    if mtu and nb_iface.mtu != mtu:
        changes["mtu"] = mtu
    if changes:
        batch.update(target.interface_endpoint, nb_iface.id, changes, area="interface",
                     desc=f"{target.label} {name} {changes}", host=host)
    return nb_iface.id


def _sync_mac(nb: NetBox, batch: Batch, target: Target, nb_iface: Any, iface_id: int | Ref, pm_iface: dict,
              macs_by_iface: dict[int, list[Any]]) -> None:
    mac = (pm_iface.get("macAddress") or "").upper()
    if not mac:
        return
    label = f"{target.label} {pm_iface['name']} {mac}"
    host = target.obj.name

    if nb.version < (4, 2):
        if nb_iface is None or (nb_iface.mac_address or "").upper() != mac:
            batch.update(target.interface_endpoint, iface_id, {"mac_address": mac},
                         area="mac_address", desc=label, host=host)
        return

    if nb_iface is not None:
        primary = getattr(nb_iface, "primary_mac_address", None)
        if primary and (primary.mac_address or "").upper() == mac:
            return
        mac_obj = next((m for m in macs_by_iface.get(nb_iface.id, []) if (m.mac_address or "").upper() == mac), None)
    else:
        mac_obj = None

    mac_id: int | Ref
    if mac_obj is not None:
        mac_id = mac_obj.id
    else:
        mac_id = batch.create("dcim.mac_addresses", {
            "mac_address": mac,
            "assigned_object_type": target.interface_type,
            "assigned_object_id": iface_id,
            "description": DESCRIPTION,
        }, area="mac_address", desc=label, host=host)
    batch.update(target.interface_endpoint, iface_id, {"primary_mac_address": mac_id},
                 area="mac_address", verb="set-primary", desc=label, host=host)


def _sync_ip(batch: Batch, target: Target, nb_iface: Any, iface_id: int | Ref, iface_name: str, cidr: str,
             matches: list[Any], issues: list[dict]) -> int | Ref | None:
    """Make sure the IP is assigned to this interface. Returns the IP's id/Ref when it will be on this host.
    - already here: nothing to do
    - on another interface of the same host: move it (safe - same host)
    - unassigned: assign it
    - on a different host (or a non-host object such as an FHRP group): leave it, report an IP mismatch
    - not in NetBox: create it"""
    host = target.obj.name
    if nb_iface is not None:
        for ip in matches:
            if ip.assigned_object_type == target.interface_type and ip.assigned_object_id == nb_iface.id:
                return ip.id  # already assigned here

    assign = {"assigned_object_type": target.interface_type, "assigned_object_id": iface_id}
    placed = [(ip, NetBox.ip_assignment(ip)) for ip in matches]

    same_host = [(ip, a) for ip, a in placed if a and a["kind"] == target.kind and a["id"] == target.obj.id]
    if same_host:
        ip, a = same_host[0]
        return batch.update("ipam.ip_addresses", ip.id, assign, area="ip_address", verb="move",
                            desc=f"{ip.address} on {target.label}: {a['interface']} -> {iface_name}", host=host)

    unassigned = [ip for ip, a in placed if a is None]
    if unassigned:
        ip = unassigned[0]
        return batch.update("ipam.ip_addresses", ip.id, assign, area="ip_address", verb="assign",
                            desc=f"{ip.address} -> {target.label} {iface_name}", host=host)

    if placed:
        ip, a = placed[0]
        log.warning("IP mismatch: {} {} on {} is assigned in NetBox to {}; not moved",
                    host, cidr, iface_name, a["label"])
        issues.append({"type": "ip_mismatch", "host": host, "interface": iface_name, "ip": cidr,
                       "netbox_ip": ip.address, "assigned_to": a["label"], "assigned_host": a["name"]})
        return None

    return batch.create("ipam.ip_addresses", {"address": cidr, "status": "active", "description": DESCRIPTION,
                                              **assign},
                        area="ip_address", desc=f"{cidr} on {target.label} {iface_name}", host=host)


def _sync_primary_ip(batch: Batch, target: Target, primary: str, on_target: dict[str, int | Ref]) -> None:
    """Set primary_ip4 from the PatchMon IP when the object has none and that IP is (or will be) on it."""
    if not primary or target.obj.primary_ip4:
        return
    try:
        if ipaddress.ip_address(primary).version != 4:
            return
    except ValueError:
        return
    ip_ref = on_target.get(primary)
    if ip_ref is None:
        return
    # The IP must be assigned to this host first, so wait for its create/assign/move if there is one.
    batch.update(target.endpoint, target.obj.id, {"primary_ip4": ip_ref}, area="primary_ip",
                 desc=f"{target.label} primary_ip4={primary}", host=target.obj.name,
                 after=[ip_ref] if isinstance(ip_ref, Ref) else [])
