"""What a result leaves out.

Callers trust a result to cover everything their arguments asked for. Whatever
finds that some history was not searched says so here, as a sentence about what
is missing; the server puts those first in the result. The cause belongs in the
log, not in the sentence.

A sentence on a result that is not missing anything teaches callers to ignore
them, so a tool that found exactly what was named says `settled`.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from . import logs


@dataclass
class Coverage:
    notes: dict[str, None] = field(default_factory=dict)
    # Everything named was found, so chats elsewhere that could not be read
    # take nothing away from the answer.
    settled: bool = False


_current: ContextVar[Coverage | None] = ContextVar("missing_history", default=None)


def note(sentence: str, logged: bool = True) -> None:
    """Report missing history. `logged` adds where the log with the cause is."""
    if (coverage := _current.get()) is not None:
        coverage.notes[f"{sentence} Log: {logs.log_location()}" if logged else sentence] = None


def carry(sentences: Iterable[str]) -> None:
    """Report what another machine said its own answer was missing."""
    for sentence in sentences:
        note(sentence, logged=False)


def settled() -> None:
    if (coverage := _current.get()) is not None:
        coverage.settled = True


@contextmanager
def collect() -> Iterator[Coverage | None]:
    """Collect one call's notes. Yields None inside a call already collecting."""
    if _current.get() is not None:
        yield None
        return
    token = _current.set(coverage := Coverage())
    try:
        yield coverage
    finally:
        _current.reset(token)
