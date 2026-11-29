import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from patchmon_sync_manager.app import create_app
from patchmon_sync_manager.config import Config


def make_client(tmp_path, **extra):
    cfg = Config.model_validate({
        "patchmon": {"url": "https://pm.invalid", "token_key": "k", "token_secret": "s"},
        "netbox": {"url": "https://nb.invalid", "token": "t"},
        "webhook": {"signing_secret": "s3cret"},
        "state_dir": str(tmp_path),
        **extra,
    })
    app = create_app(cfg)  # lifespan (sync loop) does not run without a context manager
    return TestClient(app), app


def post(client, payload, secret="s3cret"):
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/webhook", content=body, headers={"X-PatchMon-Signature": sig,
                                                          "Content-Type": "application/json"})


def test_webhook_signature_and_dispatch(tmp_path):
    client, app = make_client(tmp_path)
    assert post(client, {"event_type": "test"}, secret="wrong").status_code == 401
    r = post(client, {"event_type": "test"})
    assert r.status_code == 200 and r.json()["result"] == "test ok"
    r = post(client, {"event_type": "patch_run_completed", "metadata": {"dry_run": True}})
    assert r.json()["result"] == "dry run ignored"
    r = post(client, {"event_type": "host_down"})
    assert r.json()["result"] == "ignored"
    counters = app.state.stats.snapshot()["counters"]
    assert counters["webhook.rejected_signature"] == 1
    assert counters["webhook.test"] == 1


def test_status_page_renders_when_backends_down(tmp_path):
    client, _ = make_client(tmp_path)
    r = client.get("/")
    assert r.status_code == 200
    assert "Unreachable" in r.text
    data = client.get("/status").json()
    assert data["connectivity"]["netbox"]["ok"] is False
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["sync_running"] is False and "last_sync" in h and "counters" in h


def test_status_basic_auth(tmp_path):
    client, _ = make_client(tmp_path, status={"basic_auth": {"username": "a", "password": "b"}})
    assert client.get("/status").status_code == 401
    assert client.get("/health").status_code == 200
    assert client.get("/report", auth=("a", "b")).status_code == 200
