"""What a result leaves out.

Callers trust a result to cover everything their arguments asked for. Whatever
finds that some history was not searched says so here, as a sentence about what
is missing; the server puts those first in the result. The cause belongs in the
log, not in the sentence.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from . import logs

_notes: ContextVar[dict[str, None] | None] = ContextVar("missing_history", default=None)


def note(sentence: str, logged: bool = True) -> None:
    """Report missing history. `logged` adds where the log with the cause is."""
    if (notes := _notes.get()) is not None:
        notes[f"{sentence} Log: {logs.log_location()}" if logged else sentence] = None


def carry(sentences: list[str]) -> None:
    """Report what another machine said its own answer was missing."""
    for sentence in sentences:
        note(sentence, logged=False)


@contextmanager
def collect() -> Iterator[dict[str, None] | None]:
    """Collect one call's notes. Yields None inside a call already collecting."""
    if _notes.get() is not None:
        yield None
        return
    notes: dict[str, None] = {}
    token = _notes.set(notes)
    try:
        yield notes
    finally:
        _notes.reset(token)
