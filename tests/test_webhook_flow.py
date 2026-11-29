import asyncio
from types import SimpleNamespace

from patchmon_sync_manager.batch import FlushResult
from patchmon_sync_manager.config import Config
from patchmon_sync_manager.netbox import Target
from patchmon_sync_manager.state import State
from patchmon_sync_manager.stats import Stats
from patchmon_sync_manager.webhook import WebhookProcessor

H1 = "da233532-a170-4653-a4f4-e5afc207a26c"
H2 = "59298aa1-bc7f-4a87-b47d-d2c1376f88cf"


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

    def patch_run_recorded(self, target, run_id):
        return any(f"**PatchMon run:** `{run_id}`" in c for _, c, _ in self.journals)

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
        proc.dispatch({"event_type": "patch_run_started", "metadata": {"host_id": H1, "host_name": "web01"}})
        await asyncio.gather(*proc._tasks)
        # ...the patch run applies openssl only...
        pm.pending = [p for p in pm.pending if p["name"] == "curl"]
        proc.dispatch({"event_type": "patch_run_completed", "title": "Patch Run Completed - web01",
                       "reference": {"type": "patch_run", "id": "run-9"},
                       "metadata": {"host_id": H1, "host_name": "web01", "patch_type": "patch_all",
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
        proc.dispatch({"event_type": "host_enrolled", "metadata": {"host_id": H2, "host_name": "new01"}})
        proc.dispatch({"event_type": "host_enrolled", "metadata": {"host_id": H2, "host_name": "new01"}})
        await asyncio.gather(*proc._tasks, return_exceptions=True)

    asyncio.run(run())
    assert syncer.calls == [H2]


def test_patch_run_not_recorded_twice(tmp_path):
    proc, _, nb, _ = make(tmp_path)
    proc.cfg.webhook.post_run_delay = 0
    completed = {"event_type": "patch_run_completed", "reference": {"type": "patch_run", "id": "run-42"},
                 "metadata": {"host_id": H1, "host_name": "web01", "patch_type": "patch_package",
                              "packages": ["curl"]}}

    async def run():
        # A replay while the first is still being handled is dropped straight away...
        assert proc.dispatch(completed) == "journal scheduled"
        assert proc.dispatch(completed) == "duplicate ignored"
        await asyncio.gather(*proc._tasks)
        # ...and a later replay finds the run in the NetBox journal.
        assert proc.dispatch(completed) == "journal scheduled"
        await asyncio.gather(*proc._tasks)
        # A different run is still written.
        assert proc.dispatch({**completed, "reference": {"id": "run-43"}}) == "journal scheduled"
        await asyncio.gather(*proc._tasks)

    asyncio.run(run())
    assert len(nb.journals) == 2
    assert "`run-42`" in nb.journals[0][1] and "`run-43`" in nb.journals[1][1]
    assert proc.stats.counters["webhook.duplicate_patch_run"] == 2
