"""Stopping work nobody is waiting for, and limiting how much runs at once.

Reading history happens in threads, which Python cannot cancel. So every tool
call carries a stop flag, and the loops that read transcripts look at it: a call
that is cancelled, or whose client hung up, ends within moments. Without that it
would go on reading for as long as the search takes, with no one to answer.

Every Claude or Codex session runs its own server, so the limit on big searches
is kept with file locks, which cover the whole machine and end with the process.
"""

from __future__ import annotations

import asyncio
import fcntl
import io
import os
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TypeVar

from fastmcp.exceptions import ToolError
from platformdirs import user_cache_path

from . import logs

T = TypeVar("T")

_CORES = os.cpu_count() or 1
# A big search keeps one core busy in Python, and ripgrep's threads besides.
SEARCHES_AT_ONCE = max(1, _CORES // 4)
SCAN_THREADS = max(1, _CORES // 2)
_LOOK_AGAIN = 0.2  # seconds between tries for a free place


class Stopped(BaseException):
    """The call this thread works for has ended.

    Not an Exception, so code that skips unreadable records does not catch it.
    """


class Call:
    """One tool call in progress."""

    def __init__(self) -> None:
        self.flag = threading.Event()
        self.task: asyncio.Task | None = None

    def stop(self) -> None:
        self.flag.set()
        if self.task is not None:
            self.task.cancel()


_current: ContextVar[Call | None] = ContextVar("cc_explorer_work", default=None)
_calls: set[Call] = set()


def current() -> Call | None:
    return _current.get()


def check() -> None:
    """Raise Stopped if nobody is waiting for this work any more."""
    if (call := _current.get()) is not None and call.flag.is_set():
        raise Stopped


async def stoppable(run: Callable[[], Awaitable[T]]) -> T:
    """Await `run()`; when that is cancelled, stop the threads it started too."""
    call = Call()

    async def body() -> T:
        _current.set(call)  # this task's own context, which its threads copy
        return await run()

    call.task = asyncio.create_task(body())
    # Its outcome may arrive after everyone has left.
    call.task.add_done_callback(lambda t: t.cancelled() or t.exception())
    _calls.add(call)
    try:
        # wait() leaves the task running when this is cancelled. Cancelling it
        # directly would not reach a thread that anyio shields until it returns.
        await asyncio.wait({call.task})
    except asyncio.CancelledError:
        call.stop()
        raise
    finally:
        _calls.discard(call)
    if call.flag.is_set():
        raise ToolError("The call was stopped before it finished.")
    return call.task.result()


def stop_all() -> None:
    for call in list(_calls):
        call.stop()


class HangUpNotice(io.BufferedReader):
    """Standard input that reports its end.

    The MCP library reacts to a closed input by waiting for calls in progress,
    so a search whose session is gone would run to its end first.
    """

    def __init__(self, raw: io.RawIOBase, ended: Callable[[], None]) -> None:
        super().__init__(raw)
        self._ended = ended

    def read1(self, size: int = -1, /) -> bytes:
        data = super().read1(size)
        if not data:
            self._ended()
        return data


@asynccontextmanager
async def big_search(places: Path | None = None) -> AsyncIterator[None]:
    """Wait for one of this machine's places for a big search, then hold it.

    Never held while waiting for another machine: two that search each other
    would wait forever. A machine without a usable cache directory has no limit.
    """
    held = None
    asked = time.monotonic()
    try:
        directory = places or user_cache_path("cc-explorer", appauthor=False) / "searches"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            while (held := _free_place(directory)) is None:
                await asyncio.sleep(_LOOK_AGAIN)
        except OSError:
            pass
        if stats := logs.current_call():
            stats.queued = round(time.monotonic() - asked, 3)
        yield
    finally:
        if held is not None:
            os.close(held)


def _free_place(directory: Path) -> int | None:
    """A descriptor holding the lock on a free place, or None when all are taken."""
    for number in range(SEARCHES_AT_ONCE):
        place = os.open(directory / f"{number}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(place, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return place
        except BlockingIOError:
            os.close(place)
        except BaseException:
            os.close(place)
            raise
    return None
