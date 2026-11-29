import asyncio
from types import SimpleNamespace

from patchmon_sync_manager.batch import FlushResult
from patchmon_sync_manager.config import Config
from patchmon_sync_manager.netbox import Target
from patchmon_sync_manager.state import State
from patchmon_sync_manager.stats import Stats
from patchmon_sync_manager.webhook import WebhookProcessor


class FakePM:
    def __init__(self):
        self.pending = [
            {"name": "curl", "current_version": "8.0", "available_version": "8.1", "is_security_update": False},
            {"name": "openssl", "current_version": "3.0.1", "available_version": "3.0.2", "is_security_update": True},
        ]

    def host_info(self, host_id):
        return {"id": host_id, "friendly_name": "web01"}

    def host_packages(self, host_id, updates_only=False):
        return list(self.pending)


class FakeNB:
    def __init__(self):
        self.target = Target("vm", SimpleNamespace(name="web01", id=7, custom_fields={}))
        self.journals, self.fields = [], []

    def find_by_name(self, name):
        return self.target if name == "web01" else None

    def record_patch(self, target, comments, field, value):
        self.journals.append((target, comments, "success"))
        self.fields.append((field, value))
        return FlushResult(ok=2)


def make(tmp_path):
    cfg = Config.model_validate({
        "patchmon": {"url": "https://pm.invalid", "token_key": "k"},
        "netbox": {"url": "https://nb.invalid"},
        "webhook": {"post_run_delay": 0, "enrol_sync_delay": 0},
        "state_dir": str(tmp_path),
    })
    pm, nb = FakePM(), FakeNB()
    state, stats = State(tmp_path), Stats(tmp_path)
    syncer = SimpleNamespace(calls=[], run_host=lambda hid: syncer.calls.append(hid))
    return WebhookProcessor(cfg, pm, nb, state, stats, syncer), pm, nb, syncer


def test_patch_all_flow(tmp_path):
    proc, pm, nb, _ = make(tmp_path)

    async def run():
        # patch_run_started refreshes the snapshot...
        proc.dispatch({"event_type": "patch_run_started", "metadata": {"host_id": "h1", "host_name": "web01"}})
        await asyncio.gather(*proc._tasks)
        # ...the patch run applies openssl only...
        pm.pending = [p for p in pm.pending if p["name"] == "curl"]
        proc.dispatch({"event_type": "patch_run_completed", "title": "Patch Run Completed - web01",
                       "reference": {"type": "patch_run", "id": "run-9"},
                       "metadata": {"host_id": "h1", "host_name": "web01", "patch_type": "patch_all",
                                    "dry_run": False, "stage": "completed"}})
        await asyncio.gather(*proc._tasks)

    asyncio.run(run())
    assert len(nb.journals) == 1
    _, comments, kind = nb.journals[0]
    assert kind == "success"
    assert "| openssl | 3.0.1 | 3.0.2 | yes |" in comments
    assert "curl" not in comments
    assert nb.fields[0][0] == "last_patched"


def test_enrol_sync_debounced(tmp_path):
    proc, _, _, syncer = make(tmp_path)

    async def run():
        proc.dispatch({"event_type": "host_enrolled", "metadata": {"host_id": "h2", "host_name": "new01"}})
        proc.dispatch({"event_type": "host_enrolled", "metadata": {"host_id": "h2", "host_name": "new01"}})
        await asyncio.gather(*proc._tasks, return_exceptions=True)

    asyncio.run(run())
    assert syncer.calls == ["h2"]
