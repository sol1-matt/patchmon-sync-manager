"""Entrypoint: python -m patchmon_sync_manager -c config.yaml"""
from __future__ import annotations

import argparse
import os

import uvicorn

from .app import create_app
from .config import load_config
from .logs import broadcaster, setup_logging


def main() -> None:
    parser = argparse.ArgumentParser(description="PatchMon -> NetBox webhook listener and sync service")
    parser.add_argument("-c", "--config", default=os.environ.get("PATCHMON_SYNC_MANAGER_CONFIG", "config.yaml"))
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL"),
                        help="override log.level from the config (DEBUG, INFO, WARNING, ...)")
    parser.add_argument("--debug", action="store_true",
                        default=os.environ.get("DEBUG", "").lower() in ("1", "true", "yes"),
                        help="debug mode: DEBUG level, file/line/module/function in every line, more detail")
    parser.add_argument("--log-file", default=os.environ.get("LOG_FILE"),
                        help="override log.file from the config")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.log_file:
        cfg.log.file = args.log_file
    setup_logging(cfg.log, "DEBUG" if args.debug else args.log_level)
    server = uvicorn.Server(uvicorn.Config(
        create_app(cfg),
        host=cfg.listen.host,
        port=cfg.listen.port,
        log_config=None,               # uvicorn logs go through loguru (see logs.setup_logging)
        timeout_graceful_shutdown=5,
    ))
    handle_exit = server.handle_exit

    def _handle_exit(sig, frame):
        broadcaster.close()            # end open /log/stream connections so shutdown is immediate
        handle_exit(sig, frame)

    server.handle_exit = _handle_exit
    try:
        server.run()
    except KeyboardInterrupt:  # uvicorn re-raises Ctrl-C after a clean shutdown
        pass


if __name__ == "__main__":
    main()
