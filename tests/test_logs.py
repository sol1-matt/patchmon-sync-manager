import asyncio

from fastapi.testclient import TestClient
from loguru import logger

from patchmon_sync_manager.app import create_app
from patchmon_sync_manager.config import Config, LogConfig
from patchmon_sync_manager.logs import (
    LogBroadcaster,
    active,
    broadcaster,
    setup_logging,
)


def test_broadcaster_backlog_and_subscribe():
    b = LogBroadcaster(capacity=3)
    sink_id = logger.add(b.sink, format="{level} {message}")
    try:
        async def run():
            loop, queue = b.subscribe()
            for i in range(5):
                logger.info("line {}", i)
            await asyncio.sleep(0)  # let call_soon_threadsafe deliveries run
            got = [queue.get_nowait()["text"] for _ in range(queue.qsize())]
            b.unsubscribe(loop, queue)
            return got

        got = asyncio.run(run())
    finally:
        logger.remove(sink_id)
    assert got == [f"INFO line {i}" for i in range(5)]
    backlog = b.backlog()
    assert [e["text"] for e in backlog] == ["INFO line 2", "INFO line 3", "INFO line 4"]  # capacity 3
    assert [e["text"] for e in b.backlog(after_id=backlog[1]["id"])] == ["INFO line 4"]


def test_debug_mode_adds_source_location(tmp_path):
    log_file = tmp_path / "app.log"
    setup_logging(LogConfig(file=str(log_file)), "DEBUG")
    try:
        assert active == {"level": "DEBUG", "debug": True}
        logger.debug("hello debug")
        logger.complete()  # flush the enqueued file sink
        text = log_file.read_text()
        assert "hello debug" in text
        assert "test_logs.py:" in text and "test_logs:test_debug_mode_adds_source_location" in text
        assert broadcaster.backlog()[-1]["text"].endswith("hello debug")

        setup_logging(LogConfig(file=str(log_file)), "INFO")
        logger.debug("hidden")
        logger.info("plain info")
        logger.complete()
        lines = log_file.read_text().splitlines()
        assert not any("hidden" in line for line in lines)
        assert lines[-1].endswith("| INFO     | test_logs - plain info")  # no file/line outside debug mode
    finally:
        logger.remove()


def test_log_page(tmp_path):
    cfg = Config.model_validate({
        "patchmon": {"url": "https://pm.invalid", "token_key": "k"},
        "netbox": {"url": "https://nb.invalid"},
        "state_dir": str(tmp_path),
    })
    r = TestClient(create_app(cfg)).get("/log")
    assert r.status_code == 200
    assert 'new EventSource("/log/stream")' in r.text
