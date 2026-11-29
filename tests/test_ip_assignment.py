from types import SimpleNamespace as NS

from patchmon_sync_manager.batch import Ref
from patchmon_sync_manager.netbox import Target
from patchmon_sync_manager.sync.interfaces import _sync_ip

VMIF = "virtualization.vminterface"


def vm_ip(address, iface_id, iface_name, vm_id, vm_name, ip_id=100):
    return NS(id=ip_id, address=address, assigned_object_type=VMIF, assigned_object_id=iface_id,
              assigned_object=NS(name=iface_name, virtual_machine=NS(id=vm_id, name=vm_name)))


def spare_ip(ip_id=200):
    return NS(id=ip_id, address="10.0.0.5/24", assigned_object_type=None, assigned_object_id=None,
              assigned_object=None)


class RecordingBatch:
    def __init__(self):
        self.ops = []

    def _op(self, action, endpoint, obj_id, payload, verb):
        self.ops.append((action, endpoint, obj_id, payload, verb))
        return Ref(NS(desc=f"{action} {endpoint}", area="ip_address", verb=verb))

    def create(self, endpoint, payload, *, area, desc, host=None, verb="create", after=None):
        return self._op("create", endpoint, None, payload, verb)

    def update(self, endpoint, obj_id, payload, *, area, desc, host=None, verb="update", after=None):
        return self._op("update", endpoint, obj_id, payload, verb)


TARGET = Target("vm", NS(id=1, name="web01"))
ETH0 = NS(id=10, name="eth0")
ASSIGN = {"assigned_object_type": VMIF, "assigned_object_id": 10}


def run(matches, nb_iface=ETH0, iface_id=10):
    batch, issues = RecordingBatch(), []
    result = _sync_ip(batch, TARGET, nb_iface, iface_id, "eth0", "10.0.0.5/24", matches, issues)
    return batch.ops, issues, result


def test_already_assigned_here():
    ops, issues, result = run([vm_ip("10.0.0.5/24", 10, "eth0", 1, "web01", ip_id=7)])
    assert ops == [] and issues == [] and result == 7


def test_moved_from_other_interface_on_same_host():
    ops, issues, result = run([vm_ip("10.0.0.5/24", 11, "eth1", 1, "web01", ip_id=7)])
    assert ops == [("update", "ipam.ip_addresses", 7, ASSIGN, "move")] and issues == []
    assert isinstance(result, Ref)


def test_same_host_preferred_over_unassigned_duplicate():
    ops, _, _ = run([spare_ip(), vm_ip("10.0.0.5/24", 11, "eth1", 1, "web01", ip_id=7)])
    assert ops == [("update", "ipam.ip_addresses", 7, ASSIGN, "move")]


def test_unassigned_is_assigned():
    ops, issues, _ = run([spare_ip()])
    assert ops == [("update", "ipam.ip_addresses", 200, ASSIGN, "assign")] and issues == []


def test_other_host_is_reported_not_moved():
    ops, issues, result = run([vm_ip("10.0.0.5/24", 20, "eth0", 2, "db01")])
    assert ops == [] and result is None
    assert issues == [{"type": "ip_mismatch", "host": "web01", "interface": "eth0", "ip": "10.0.0.5/24",
                       "netbox_ip": "10.0.0.5/24", "assigned_to": "VM db01 interface eth0", "assigned_host": "db01"}]


def test_fhrp_group_is_reported_not_moved():
    ip = NS(id=5, address="10.0.0.5/24", assigned_object_type="ipam.fhrpgroup", assigned_object_id=9,
            assigned_object=NS(name="VRRP 9"))
    ops, issues, _ = run([ip])
    assert ops == [] and issues[0]["assigned_to"] == "ipam.fhrpgroup #9"


def test_missing_is_created():
    ops, issues, _ = run([])
    assert len(ops) == 1 and ops[0][0] == "create" and ops[0][3]["address"] == "10.0.0.5/24" and issues == []


def test_new_interface_uses_its_ref():
    iface_ref = Ref(NS(desc="new iface", area="interface", verb="create"))
    ops, _, _ = run([spare_ip()], nb_iface=None, iface_id=iface_ref)
    assert ops[0][3]["assigned_object_id"] is iface_ref
