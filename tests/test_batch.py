from types import SimpleNamespace as NS

import pytest

from patchmon_sync_manager.batch import Batch


class FakeRequestError(Exception):
    """Like pynetbox.RequestError: carries NetBox's error body on .error."""

    def __init__(self, error):
        super().__init__(error)
        self.error = error


class FakeEndpoint:
    """Bulk-capable endpoint: a bulk call fails as a whole if any item is bad (like NetBox's transaction)."""

    def __init__(self, name, log, bad=lambda item: False):
        self.name, self.log, self.bad = name, log, bad
        self.next_id = 1000

    def _check(self, items):
        for item in items:
            if self.bad(item):
                raise FakeRequestError({"name": [f"bad item {item}"]})

    def create(self, items, **_):
        self.log.append(("create", self.name, len(items)))
        self._check(items)
        out = []
        for _item in items:
            self.next_id += 1
            out.append(NS(id=self.next_id))
        return out

    def update(self, items, changelog_message=None):
        self.log.append(("update", self.name, len(items)))
        self._check(items)
        return [NS(id=i["id"]) for i in items]

    def delete(self, ids, changelog_message=None):
        self.log.append(("delete", self.name, len(ids)))
        self._check(ids)
        return True


class FakeNB:
    def __init__(self, dry_run=False, bad=None, stamp_endpoints=()):
        self.dry_run, self.version = dry_run, (4, 6)
        self.stamp_endpoints = set(stamp_endpoints)
        self.calls = []
        self.changes, self.counters = [], {}
        bad = bad or {}
        self.api = NS(
            dcim=NS(interfaces=FakeEndpoint("interfaces", self.calls, bad.get("interfaces", lambda i: False)),
                    mac_addresses=FakeEndpoint("macs", self.calls, bad.get("macs", lambda i: False)),
                    devices=FakeEndpoint("devices", self.calls, bad.get("devices", lambda i: False))),
            ipam=NS(ip_addresses=FakeEndpoint("ips", self.calls, bad.get("ips", lambda i: False))),
        )
        self.stats = NS(change=lambda area, action: self.changes.append((area, action)),
                        incr=lambda key, n=1: self.counters.__setitem__(key, self.counters.get(key, 0) + n))

    def batch(self):
        return Batch(self)

    def update_time_stamp(self, endpoint):
        return {"patchmon_sync_manager_update_time": "T"} if endpoint in self.stamp_endpoints else None


def test_bulk_calls_and_dependency_order():
    nb = FakeNB()
    b = nb.batch()
    ifaces = [b.create("dcim.interfaces", {"name": f"eth{i}", "device": 1}, area="interface", desc=f"eth{i}")
              for i in range(3)]
    ips = [b.create("ipam.ip_addresses", {"address": f"10.0.0.{i}/24", "assigned_object_id": ifaces[i]},
                    area="ip_address", desc=f"ip{i}") for i in range(3)]
    b.update("dcim.devices", 1, {"primary_ip4": ips[0]}, area="primary_ip", desc="primary")
    result = b.flush()
    # 3 interfaces in one call, then 3 IPs in one call, then the device update.
    assert nb.calls == [("create", "interfaces", 3), ("create", "ips", 3), ("update", "devices", 1)]
    assert result.ok == 7 and result.failed == [] and result.api_calls == 3
    assert all(r.id for r in ifaces + ips)


def test_one_bad_item_does_not_block_the_rest():
    nb = FakeNB(bad={"interfaces": lambda item: item.get("name") == "bad0"})
    b = nb.batch()
    good = b.create("dcim.interfaces", {"name": "eth0"}, area="interface", desc="eth0", host="h1")
    bad = b.create("dcim.interfaces", {"name": "bad0"}, area="interface", desc="bad0", host="h2")
    good_ip = b.create("ipam.ip_addresses", {"assigned_object_id": good}, area="ip_address", desc="ip-good")
    bad_ip = b.create("ipam.ip_addresses", {"assigned_object_id": bad}, area="ip_address", desc="ip-bad")
    result = b.flush()

    # Bulk create failed -> retried one at a time; dependents of the bad one are skipped, not attempted.
    assert nb.calls == [("create", "interfaces", 2), ("create", "interfaces", 1), ("create", "interfaces", 1),
                        ("create", "ips", 1)]
    assert good.done and good_ip.done and bad.failed and bad_ip.failed
    assert [(f["desc"], f["skipped"]) for f in result.failed] == [("bad0", False), ("ip-bad", True)]
    assert "bad" in result.failed[0]["error"] and result.failed[0]["host"] == "h2"
    assert nb.counters == {"netbox_write_failures": 1, "netbox_write_skipped": 1}


def test_updates_to_same_object_are_merged():
    nb = FakeNB()
    b = nb.batch()
    b.update("dcim.devices", 5, {"platform": 3}, area="platform", desc="p")
    b.update("dcim.devices", 5, {"custom_fields": {"a": 1}}, area="cf", desc="a")
    b.update("dcim.devices", 5, {"custom_fields": {"b": 2}}, area="cf", desc="b")
    b.update("dcim.devices", 6, {"platform": 3}, area="platform", desc="p6")
    captured = []
    real_update = nb.api.dcim.devices.update
    nb.api.dcim.devices.update = lambda items, **kw: (captured.extend(items), real_update(items, **kw))[1]
    result = b.flush()
    assert result.ok == 4 and nb.calls == [("update", "devices", 2)]
    assert {"id": 5, "platform": 3, "custom_fields": {"a": 1, "b": 2}} in captured


def test_dry_run_makes_no_calls_but_resolves_dependents():
    nb = FakeNB(dry_run=True)
    b = nb.batch()
    iface = b.create("dcim.interfaces", {"name": "eth0"}, area="interface", desc="eth0")
    mac = b.create("dcim.mac_addresses", {"assigned_object_id": iface}, area="mac_address", desc="mac")
    b.update("dcim.interfaces", iface, {"primary_mac_address": mac}, area="mac_address", verb="set-primary",
             desc="mac")
    result = b.flush()
    assert nb.calls == [] and result.ok == 3 and result.failed == []
    assert ("mac_address", "set-primary(dry-run)") in nb.changes


@pytest.mark.parametrize("n", [900])
def test_large_batches_are_chunked(n):
    nb = FakeNB()
    b = nb.batch()
    for i in range(n):
        b.create("dcim.interfaces", {"name": f"eth{i}"}, area="interface", desc=str(i))
    assert b.flush().ok == n
    assert nb.calls == [("create", "interfaces", 400), ("create", "interfaces", 400), ("create", "interfaces", 100)]


def test_failed_chunk_is_halved_until_only_bad_items_remain():
    nb = FakeNB(bad={"interfaces": lambda item: item.get("name") == "eth5"})
    b = nb.batch()
    refs = [b.create("dcim.interfaces", {"name": f"eth{i}"}, area="interface", desc=f"eth{i}") for i in range(8)]
    result = b.flush()
    sizes = [n for _, _, n in nb.calls]
    # 8 fails -> [0-3] ok, [4-7] fails -> [4,5] fails -> [4] ok, [5] fails; [6,7] ok
    assert sizes == [8, 4, 4, 2, 1, 1, 2]
    assert result.ok == 7 and [f["desc"] for f in result.failed] == ["eth5"]
    assert [r.failed for r in refs] == [i == 5 for i in range(8)]


def test_failure_logs_whole_object():
    from loguru import logger
    lines = []
    sink = logger.add(lines.append, format="{message}")
    try:
        nb = FakeNB(bad={"interfaces": lambda item: True})
        b = nb.batch()
        b.create("dcim.interfaces", {"name": "eth0", "device": 7}, area="interface", desc="eth0", host="h1")
        b.flush()
    finally:
        logger.remove(sink)
    detail = next(line for line in lines if "failed object" in line)
    assert "'endpoint': 'dcim.interfaces'" in detail and "'host': 'h1'" in detail and "'device': 7" in detail


def test_update_time_stamped_only_where_field_applies():
    nb = FakeNB(stamp_endpoints={"dcim.interfaces", "dcim.devices"})
    sent = []
    for ep in (nb.api.dcim.interfaces, nb.api.ipam.ip_addresses, nb.api.dcim.devices):
        real_create, real_update = ep.create, ep.update
        ep.create = lambda items, _r=real_create, **kw: (sent.extend(items), _r(items, **kw))[1]
        ep.update = lambda items, _r=real_update, **kw: (sent.extend(items), _r(items, **kw))[1]
    b = nb.batch()
    b.create("dcim.interfaces", {"name": "eth0"}, area="interface", desc="eth0")
    b.create("ipam.ip_addresses", {"address": "10.0.0.1/24"}, area="ip_address", desc="ip")
    b.update("dcim.devices", 1, {"custom_fields": {"last_patched": "P"}}, area="cf", desc="lp")
    b.delete("dcim.interfaces", 9, area="interface", desc="old")
    b.flush()
    by_key = {item.get("name") or item.get("address") or item.get("id"): item for item in sent}
    assert by_key["eth0"]["custom_fields"] == {"patchmon_sync_manager_update_time": "T"}
    assert "custom_fields" not in by_key["10.0.0.1/24"]  # field not assigned to IP addresses
    assert by_key[1]["custom_fields"] == {"last_patched": "P", "patchmon_sync_manager_update_time": "T"}
    assert "description" not in by_key["eth0"]


def test_load_update_time_field():
    from patchmon_sync_manager.netbox import NetBox

    def nb_with(cf):
        nb = NetBox.__new__(NetBox)
        nb.update_time_field, nb.update_time_types, nb._update_field_outcome = "", set(), None
        nb.field_reports = {}
        nb.api = NS(extras=NS(custom_fields=NS(get=lambda name: cf)))
        return nb

    name = "patchmon_sync_manager_update_time"
    nb = nb_with(None)
    nb.load_update_time_field(name)
    assert nb.update_time_stamp("dcim.devices") is None

    nb = nb_with(NS(type=NS(value="text"), object_types=["dcim.device"]))
    nb.load_update_time_field(name)
    assert nb.update_time_stamp("dcim.devices") is None

    nb = nb_with(NS(type=NS(value="datetime"), object_types=["dcim.device", "ipam.ipaddress", "dcim.site"]))
    nb.load_update_time_field(name)
    assert nb.update_time_types == {"dcim.device", "ipam.ipaddress"}
    assert list(nb.update_time_stamp("dcim.devices")) == [name]
    assert nb.update_time_stamp("ipam.ip_addresses") is not None
    assert nb.update_time_stamp("dcim.interfaces") is None


def test_custom_field_status_for_panel():
    from patchmon_sync_manager.netbox import NetBox
    fields = {
        "last_patched": NS(type=NS(value="datetime"), object_types=["virtualization.virtualmachine"]),
        "patchmon_sync_manager_update_time": None,
    }
    nb = NetBox.__new__(NetBox)
    nb.update_time_field, nb.update_time_types, nb._update_field_outcome = "", set(), None
    nb.field_reports = {}
    nb.api = NS(extras=NS(custom_fields=NS(get=lambda name: fields[name])))
    lp, ut = nb.check_custom_fields("last_patched", "patchmon_sync_manager_update_time")
    assert lp["status"] == "error" and lp["assigned"] == ["Virtual machine"] and lp["unassigned"] == ["Device"]
    assert ut["status"] == "error" and ut["exists"] is False and "missing" in ut["summary"]

    fields["patchmon_sync_manager_update_time"] = NS(type=NS(value="text"), object_types=["dcim.device"])
    assert nb.check_custom_fields("last_patched", "patchmon_sync_manager_update_time")[1]["status"] == "error"
    fields["patchmon_sync_manager_update_time"] = NS(type=NS(value="datetime"), object_types=["dcim.device"])
    ut = nb.check_custom_fields("last_patched", "patchmon_sync_manager_update_time")[1]
    assert ut["status"] == "error" and ut["assigned"] == ["Device"] and "IP address" in ut["unassigned"]
    assert "IP address" in ut["summary"]
    fields["patchmon_sync_manager_update_time"] = NS(type=NS(value="datetime"), object_types=[
        "virtualization.virtualmachine", "dcim.device", "virtualization.vminterface", "dcim.interface",
        "dcim.macaddress", "ipam.ipaddress", "virtualization.virtualdisk", "ipam.service"])
    ut = nb.check_custom_fields("last_patched", "patchmon_sync_manager_update_time")[1]
    assert ut["status"] == "ok" and ut["unassigned"] == []
