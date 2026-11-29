import hashlib
import hmac
from types import SimpleNamespace

from patchmon_sync_manager.config import (
    PlatformMapEntry,
    ServiceMapEntry,
    VirtualDiskConfig,
)
from patchmon_sync_manager.matching import match_host
from patchmon_sync_manager.netbox import Target
from patchmon_sync_manager.sync.disks import parse_size_mb, wanted_disks
from patchmon_sync_manager.sync.interfaces import usable_addresses
from patchmon_sync_manager.sync.platform import resolve_platform
from patchmon_sync_manager.sync.services import wanted_templates
from patchmon_sync_manager.webhook import (
    compose_journal,
    diff_updated,
    verify_signature,
)


def sign(secret, body):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_signature():
    body = b'{"event_type":"test"}'
    assert verify_signature("s3cret", body, sign("s3cret", body))
    assert not verify_signature("s3cret", body, sign("other", body))
    assert not verify_signature("s3cret", body, None)
    assert not verify_signature("s3cret", body, "deadbeef")
    assert not verify_signature("", body, None)  # no secret configured: nothing is verified


PLATFORMS = [
    PlatformMapEntry(os_type="Debian*", os_version="13*", platform="debian-13"),
    PlatformMapEntry(os_type="Debian*", os_version="12*", platform="debian-12"),
    PlatformMapEntry(os_type="Ubuntu*", os_version="24.04*", platform="ubuntu-24-04"),
]


def test_platform_map():
    assert resolve_platform("Debian", "13 (trixie)", PLATFORMS) == "debian-13"
    assert resolve_platform("debian", "12.7", PLATFORMS) == "debian-12"
    assert resolve_platform("Ubuntu", "24.04 LTS", PLATFORMS) == "ubuntu-24-04"
    assert resolve_platform("Ubuntu", "22.04 LTS", PLATFORMS) is None


def test_disks():
    assert parse_size_mb("19.52GB (4.10GB used, 14.42GB free, 22.1% used)") == round(19.52 * 1024)
    assert parse_size_mb("garbage") is None
    details = [
        {"name": "/dev/sda1", "size": "10.00GB (1GB used)", "mountpoint": "/"},
        {"name": "/dev/sda2", "size": "0.50GB (0.1GB used)", "mountpoint": "/boot"},
        {"name": "/dev/sda3", "size": "0.50GB (0.1GB used)", "mountpoint": "/boot/efi"},
        {"name": "/dev/sdb1", "size": "100.00GB", "mountpoint": "/var/lib/postgresql"},
    ]
    assert wanted_disks(details, VirtualDiskConfig(ignore_mountpoints=["/boot*"])) == {
        "/": 10240, "/var/lib/postgresql": 102400,
    }


SERVICES = [
    ServiceMapEntry(service_template="Apache2", packages=["apache2", "apache2-*"]),
    ServiceMapEntry(service_template="PostgreSQL", packages=["postgresql-[0-9]*"]),
    ServiceMapEntry(service_template="SMTP", packages=["exim4-daemon-*", "postfix"]),
    ServiceMapEntry(service_template="RDP", packages=["xrdp"]),
]


def test_service_map():
    installed = ["apache2-bin", "postgresql-16", "postgresql-common", "exim4-daemon-light", "bash"]
    assert wanted_templates(installed, SERVICES) == {
        "Apache2": ["apache2-bin"],
        "PostgreSQL": ["postgresql-16"],
        "SMTP": ["exim4-daemon-light"],
    }


def test_usable_addresses():
    iface = {"addresses": [
        {"address": "10.0.0.5", "family": "inet", "netmask": "/24"},
        {"address": "fe80::1", "family": "inet6", "netmask": "/64"},
        {"address": "127.0.0.1", "family": "inet", "netmask": "/8"},
        {"address": "2001:db8::5", "family": "inet6", "netmask": "/64"},
    ]}
    assert usable_addresses(iface) == ["10.0.0.5/24", "2001:db8::5/64"]


def test_diff_updated():
    before = {"taken": "t", "packages": {
        "openssl": {"current": "3.0.1", "available": "3.0.2", "security": True},
        "curl": {"current": "8.0", "available": "8.1", "security": False},
        "kernel": {"current": "6.1", "available": "6.2", "security": False},
    }}
    after = [{"name": "kernel"}]  # still pending (held back)
    assert diff_updated(before, after) == [
        {"name": "curl", "from": "8.0", "to": "8.1", "security": False},
        {"name": "openssl", "from": "3.0.1", "to": "3.0.2", "security": True},
    ]
    assert diff_updated(None, after) == []


def test_compose_journal():
    payload = {"title": "Patch Run Completed - web01", "reference": {"type": "patch_run", "id": "run-1"},
               "metadata": {"patch_type": "patch_all", "policy_name": "Weekly"}, "app_link": "https://pm/x"}
    text = compose_journal(payload, [{"name": "curl", "from": "8.0", "to": "8.1", "security": False}], "2026-01-01")
    assert "| curl | 8.0 | 8.1 |  |" in text
    assert "Weekly" in text and "run-1" in text and "[View in PatchMon](https://pm/x)" in text
    fallback = compose_journal({"message": "Patch run completed", "metadata": {"patch_type": "patch_all"}}, None, None)
    assert "could not be determined" in fallback
    pkgs = compose_journal({"metadata": {"patch_type": "patch_package", "packages": ["nginx"]}}, None, None)
    assert "`nginx`" in pkgs


class FakeNB:
    def __init__(self, by_name=None, by_ip=None):
        self.by_name, self.by_ip = by_name or {}, by_ip or {}

    def find_by_name(self, name):
        return self.by_name.get(name)

    def find_owner_by_ip(self, ip):
        return self.by_ip.get(ip)


def test_matching():
    vm = Target("vm", SimpleNamespace(name="web01", id=1))
    other = Target("device", SimpleNamespace(name="web01.example.com", id=2, url="https://nb/api/dcim/devices/2/"))
    nb = FakeNB(by_name={"web01": vm}, by_ip={"10.0.0.9": other})

    assert match_host(nb, {"friendly_name": "web01", "ip": "10.0.0.5"}).target is vm

    mm = match_host(nb, {"id": "h2", "friendly_name": "web-01", "ip": "10.0.0.9"})
    assert mm.status == "name_mismatch" and mm.target is None
    entry = mm.report_entry({"id": "h2", "friendly_name": "web-01", "ip": "10.0.0.9"})
    assert entry["netbox_candidate"] == "web01.example.com"

    assert match_host(nb, {"friendly_name": "nope", "ip": "10.9.9.9"}).status == "unmatched"


def test_sync_interval_is_minutes(tmp_path):
    import pytest

    from patchmon_sync_manager.config import load_config
    base = "patchmon: {url: http://pm, token_key: k}\nnetbox: {url: http://nb}\n"
    p = tmp_path / "c.yaml"
    p.write_text(base)
    assert load_config(p).sync_interval_seconds == 3600
    p.write_text(base + "sync_interval_minutes: 15\n")
    assert load_config(p).sync_interval_seconds == 900
    p.write_text(base + "sync_interval: 3600\n")
    with pytest.raises(ValueError, match="sync_interval_minutes"):
        load_config(p)
