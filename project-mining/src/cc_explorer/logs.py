"""cc-explorer's log: what failed, and how long calls took.

Every Claude or Codex session runs its own server, so many processes append to
one file. The operating system rotates it (see INSTALLATION.md); nothing here
renames or deletes it, and a log that cannot be written never fails a call.

Conversations are private: log events and counts, never tool arguments, search
patterns, exception messages that may quote them, or transcript text.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from importlib.metadata import version as package_version
from logging.handlers import WatchedFileHandler
from pathlib import Path
from typing import Any, TextIO

from platformdirs import user_log_path

_logger = logging.getLogger("cc_explorer")


def log_path() -> Path:
    return user_log_path("cc-explorer", appauthor=False) / "cc-explorer.log"


def log_location() -> str:
    """Where a reader finds this log: `hostname:path`."""
    path = str(log_path())
    home = str(Path.home())
    if path.startswith(home + os.sep):
        path = "~" + path[len(home):]
    return f"{socket.gethostname().split('.')[0]}:{path}"


class _JsonLines(logging.Formatter):
    def __init__(self) -> None:
        super().__init__()
        self._version = package_version("cc-explorer")

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created).astimezone().isoformat(),
            "level": record.levelname.lower(),
            "pid": record.process,
            "version": self._version,
            "msg": record.getMessage(),
            **getattr(record, "fields", {}),
        }
        return json.dumps(entry, ensure_ascii=False, default=str)


class _SharedLog(WatchedFileHandler):
    """WatchedFileHandler, private to the user and unable to fail its caller."""

    def _open(self) -> TextIO:
        # The large buffer makes each record one write, which is what keeps
        # records from different processes whole.
        return open(
            self.baseFilename, "a", buffering=1 << 20, encoding="utf-8",
            opener=lambda path, flags: os.open(path, flags, 0o600),
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except OSError:
            pass  # reopening after a rotation is outside handleError's reach

    def handleError(self, record: logging.LogRecord) -> None:
        pass


def configure(path: Path | None = None) -> None:
    """Send cc-explorer's events to its log file. Without one, they go nowhere."""
    path = path or log_path()
    for handler in list(_logger.handlers):
        _logger.removeHandler(handler)
        handler.close()
    _logger.setLevel(logging.INFO)
    _logger.propagate = False
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handler: logging.Handler = _SharedLog(path, encoding="utf-8", delay=True)
    except OSError:
        handler = logging.NullHandler()
    handler.setFormatter(_JsonLines())
    _logger.addHandler(handler)


def _event(level: int, msg: str, fields: dict[str, Any]) -> None:
    _logger.log(level, msg, extra={"fields": fields})


def info(msg: str, **fields: Any) -> None:
    _event(logging.INFO, msg, fields)


def warning(msg: str, **fields: Any) -> None:
    _event(logging.WARNING, msg, fields)


def error(msg: str, exc: BaseException | None = None, **fields: Any) -> None:
    """Log a failure. An exception contributes its type and stack, not its message."""
    if exc is not None:
        fields |= {"error": type(exc).__name__, "stack": traceback.format_tb(exc.__traceback__)}
    _event(logging.ERROR, msg, fields)


def without(text: str, private: set[str]) -> str:
    """`text` with each private string replaced, as written or as quoted in code."""
    forms = {
        form
        for value in private
        if len(value) > 2
        for form in (value, json.dumps(value)[1:-1], repr(value)[1:-1])
    }
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, "<private>")
    return text


# =============================================================================
# Timing: one line per tool call
# =============================================================================


@dataclass
class CallStats:
    """What one tool call did, filled in by the layers that do it."""

    chats: int | None = None
    queued: float | None = None  # seconds spent waiting for other searches here
    hosts: dict[str, dict[str, Any]] = field(default_factory=dict)

    def host(self, name: str, **measured: Any) -> None:
        self.hosts.setdefault(name, {}).update(measured)


_call: ContextVar[CallStats | None] = ContextVar("cc_explorer_call", default=None)


def current_call() -> CallStats | None:
    return _call.get()


def count_chats(number: int) -> None:
    """Record how many chats this call looked through, at its widest."""
    if (stats := _call.get()) is not None:
        stats.chats = max(stats.chats or 0, number)


@contextmanager
def timed_call(tool: str) -> Iterator[dict[str, Any]]:
    """Log how long a tool call took. The caller may add fields to the yielded dict."""
    stats = CallStats()
    fields: dict[str, Any] = {}
    token = _call.set(stats)
    began = time.monotonic()
    outcome = "ok"
    try:
        yield fields
    except BaseException as exc:
        outcome = type(exc).__name__
        raise
    finally:
        _call.reset(token)
        measured = {
            "chats": stats.chats,
            "queued_seconds": stats.queued,
            "hosts": stats.hosts or None,
            **fields,
        }
        info(
            "tool call",
            tool=tool,
            outcome=outcome,
            seconds=round(time.monotonic() - began, 3),
            **{key: value for key, value in measured.items() if value is not None},
        )
