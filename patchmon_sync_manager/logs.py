"""Logging via loguru: console, optional rotating file, and an in-memory broadcaster for /log."""
from __future__ import annotations

import asyncio
import inspect
import logging
import sys
import threading
from collections import deque
from pathlib import Path

from loguru import logger

from .config import LogConfig

CONSOLE_FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | <level>{level: <8}</level> | "
    "<cyan>{name}</cyan> - <level>{message}</level>"
)
PLAIN_FORMAT = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name} - {message}"

# Debug mode: add the source file and line, plus the full module path and function, to every line.
DEBUG_CONSOLE_FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | <level>{level: <8}</level> | "
    "<cyan>{file}:{line}</cyan> | <cyan>{name}:{function}</cyan> - <level>{message}</level>"
)
DEBUG_PLAIN_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {file}:{line} | {name}:{function} - {message}"
)

# Chatty libraries: keep their warnings, drop per-request info lines (shown in debug mode).
QUIET_LOGGERS = {"httpx": "WARNING", "httpcore": "WARNING", "urllib3": "WARNING"}
DEBUG_LIBRARY_LEVELS = {"httpx": "INFO", "httpcore": "INFO", "urllib3": "INFO"}


class InterceptHandler(logging.Handler):
    """Send stdlib logging (uvicorn, httpx, urllib3, ...) to loguru."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        frame, depth = inspect.currentframe(), 0
        while frame and (depth == 0 or frame.f_code.co_filename == logging.__file__):
            frame = frame.f_back
            depth += 1
        logger.opt(depth=depth, exception=record.exc_info).log(level, record.getMessage())


class LogBroadcaster:
    """Loguru sink that keeps recent lines and fans new ones out to /log/stream subscribers."""

    def __init__(self, capacity: int = 1000):
        self._lock = threading.Lock()
        self._buffer: deque[dict] = deque(maxlen=capacity)
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._seq = 0

    def resize(self, capacity: int) -> None:
        with self._lock:
            self._buffer = deque(self._buffer, maxlen=capacity)

    def sink(self, message) -> None:
        record = message.record
        with self._lock:
            self._seq += 1
            entry = {
                "id": self._seq,
                "time": record["time"].isoformat(timespec="milliseconds"),
                "level": record["level"].name,
                "text": str(message).rstrip("\n"),
            }
            self._buffer.append(entry)
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(_offer, queue, entry)
            except RuntimeError:  # loop closed
                self.unsubscribe(loop, queue)

    def backlog(self, after_id: int = 0) -> list[dict]:
        with self._lock:
            return [e for e in self._buffer if e["id"] > after_id]

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue]:
        sub = (asyncio.get_running_loop(), asyncio.Queue(maxsize=1000))
        with self._lock:
            self._subscribers.add(sub)
        return sub

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.discard((loop, queue))

    def close(self) -> None:
        """End every open stream (sends a None sentinel) so server shutdown isn't held up."""
        with self._lock:
            subscribers = list(self._subscribers)
            self._subscribers.clear()
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(_offer, queue, None)
            except RuntimeError:
                pass


def _offer(queue: asyncio.Queue, entry: dict | None) -> None:
    try:
        queue.put_nowait(entry)
    except asyncio.QueueFull:  # slow viewer: drop rather than block logging
        if entry is None:  # the close sentinel must get through
            queue.get_nowait()
            queue.put_nowait(None)


broadcaster = LogBroadcaster()
active = {"level": "INFO", "debug": False}  # what setup_logging configured, for the /log page


def log_failure(message: str, *args) -> None:
    """Log the exception being handled. Connection and API errors are one line unless in debug mode;
    anything else (likely a bug) always gets a full traceback."""
    import httpx
    import pynetbox
    import requests

    exc = sys.exc_info()[1]
    expected = isinstance(exc, (httpx.HTTPError, requests.RequestException, pynetbox.RequestError))
    if active["debug"] or not expected:
        logger.opt(depth=1).exception(message, *args)
    else:
        logger.opt(depth=1).error(message + ": {}: {}", *args, type(exc).__name__, exc)


def is_debug(cfg: LogConfig, level_override: str | None = None) -> bool:
    return (level_override or cfg.level).upper() in ("DEBUG", "TRACE")


def setup_logging(cfg: LogConfig, level_override: str | None = None) -> None:
    """Configure loguru sinks. DEBUG (or TRACE) level switches on debug mode:
    source location in every line, extra detail, and tracebacks with variable values."""
    level = (level_override or cfg.level).upper()
    debug = is_debug(cfg, level_override)
    active.update(level=level, debug=debug)
    console_fmt = DEBUG_CONSOLE_FORMAT if debug else CONSOLE_FORMAT
    plain_fmt = DEBUG_PLAIN_FORMAT if debug else PLAIN_FORMAT
    # diagnose shows variable values in tracebacks - debug only, as they can include secrets.
    common = {"level": level, "backtrace": debug, "diagnose": debug}

    logger.remove()
    logger.add(sys.stdout, format=console_fmt, **common)
    if cfg.file:
        Path(cfg.file).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        logger.add(
            cfg.file,
            format=plain_fmt,
            rotation=cfg.rotation,
            retention=cfg.retention,
            compression=cfg.compression,
            serialize=cfg.serialize,
            enqueue=True,
            **common,
        )
    broadcaster.resize(cfg.buffer_lines)
    # /log is reachable over HTTP: never show traceback variable values there (they can include tokens).
    logger.add(broadcaster.sink, format=plain_fmt, colorize=False, **{**common, "diagnose": False})

    logging.basicConfig(handlers=[InterceptHandler()], level=0, force=True)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"):
        std = logging.getLogger(name)
        std.handlers = []
        std.propagate = True
    for name, lvl in (DEBUG_LIBRARY_LEVELS if debug else QUIET_LOGGERS).items():
        logging.getLogger(name).setLevel(lvl)

    if debug:
        logger.debug("debug logging enabled (level {})", level)
    if cfg.file:
        logger.info("logging to {} (rotation {}, retention {})", cfg.file, cfg.rotation, cfg.retention)
