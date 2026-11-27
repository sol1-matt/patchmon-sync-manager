"""Entrypoint: python -m patchmon_sync_manager -c config.yaml"""
from __future__ import annotations

import argparse
import logging
import os

import uvicorn

from .app import create_app
from .config import load_config


def main() -> None:
    parser = argparse.ArgumentParser(description="PatchMon -> NetBox webhook listener and sync service")
    parser.add_argument("-c", "--config", default=os.environ.get("PATCHMON_SYNC_MANAGER_CONFIG", "config.yaml"))
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"))
    args = parser.parse_args()

    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)
    uvicorn.run(create_app(cfg), host=cfg.listen.host, port=cfg.listen.port, log_level=args.log_level.lower())


if __name__ == "__main__":
    main()
