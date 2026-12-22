"""Shared formatting utilities for cc-explorer output."""

from __future__ import annotations

import textwrap
import threading
import time
from collections.abc import Callable
from typing import Any, Generic, Hashable, TypeVar

T = TypeVar("T")


class SharedScan(Generic[T]):
    """Lets simultaneous callers share one scan of the disk, never an old one.

    A caller only gets a scan that began after it asked, so whatever was on disk
    when it asked is in its answer. A burst therefore costs at most two scans:
    the one already running when most of it arrived, and the next. A scan that
    fails is its own caller's failure; the next one waiting starts afresh.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: tuple[Hashable, float, T] | None = None

    def get(self, key: Hashable, scan: Callable[[], T]) -> T:
        asked = time.monotonic()
        with self._lock:
            if self._latest is None or self._latest[0] != key or self._latest[1] <= asked:
                began = time.monotonic()
                self._latest = (key, began, scan())
            return self._latest[2]


def smart_truncate(text: str, width: int, placeholder: str = "...") -> str:
    """Truncate text to width, preferring word boundaries.

    width=0 means no truncation (return as-is).
    Tries textwrap.shorten first (word-boundary break). If that collapses
    to just the placeholder (single long token, no spaces), falls back to
    a hard character cut.
    """
    if not width or len(text) <= width:
        return text
    if 0 < width < len(placeholder):
        return text[:width]
    result = textwrap.shorten(text, width=width, placeholder=placeholder)
    if result != placeholder:
        return result
    # Fallback: hard cut (no word boundary found)
    return text[: width - len(placeholder)] + placeholder


# Whitespace collapse can only ever SHRINK a string, so bounding the input to a
# generous multiple of the wanted width is safe and keeps the cost proportional
# to the window rather than to the input.
_COLLAPSE_SLACK = 8


def collapse_ws(text: str, limit: int) -> str:
    """Whitespace-collapsed leading slice, bounded BEFORE it is normalized.

    `" ".join(text.split())[:limit]` normalizes the WHOLE string to read a
    `limit`-char window — on a 540 KB tool result that is ~96x slower than
    necessary, and tool results are exactly where huge strings live. Slicing
    first is equivalent for any input whose leading `limit * 8` chars are not
    overwhelmingly whitespace, and bounded regardless of input size.
    """
    return " ".join(text[: limit * _COLLAPSE_SLACK].split())[:limit]



def same_id(a: str, b: str) -> bool:
    """Whether two ids name the same thing, when either may be a prefix."""
    if len(a) >= 36 and len(b) >= 36:
        return a == b
    return a.startswith(b) or b.startswith(a)


class PrefixId(str):
    """UUID value object with prefix matching and short display.

    str subclass — drop-in wherever str is used. Stores the full value
    internally but displays/serializes as the first 8 characters, or in full
    for a time-ordered (version 7) UUID: those begin with the creation time, so
    Codex sessions started within about a minute share their first 8.

    Equality: if either side is shorter than a full UUID (36 chars),
    does prefix matching via startswith. Both full → exact match.

    Hash: based on first 8 chars so dict[PrefixId] lookups work with
    both full UUIDs and short prefixes.
    """

    def __new__(cls, value: str = "") -> PrefixId:
        # Explicit signature so pyright sees PrefixId(str) -> PrefixId
        # rather than inheriting str.__new__'s return type.
        return super().__new__(cls, value)

    @property
    def full(self) -> str:
        """The complete value as originally provided."""
        return super().__str__()

    @property
    def short(self) -> str:
        """The value for display: 8 chars when those can identify it."""
        val = self.full
        if len(val) == 36 and val[14] == "7":
            return val
        return val[:8] if val else "--------"

    @property
    def is_prefix(self) -> bool:
        """True if this value is shorter than a full UUID."""
        return len(self.full) < 36

    def __str__(self) -> str:
        return self.short

    def __repr__(self) -> str:
        return f"PrefixId({self.full!r})"

    def __format__(self, format_spec: str) -> str:
        return format(self.short, format_spec)

    def __eq__(self, other) -> bool:
        if not isinstance(other, str):
            return NotImplemented
        a = self.full
        b = other.full if isinstance(other, PrefixId) else other
        return same_id(a, b)

    def __ne__(self, other) -> bool:
        result = self.__eq__(other)
        if result is NotImplemented:
            return result
        return not result

    def __hash__(self) -> int:
        return hash(self.full[:8])

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type: Any, handler: Any) -> Any:
        from pydantic_core import core_schema

        return core_schema.no_info_plain_validator_function(
            cls._pydantic_validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda v: (v if isinstance(v, PrefixId) else cls(str(v))).short,
                info_arg=False,
            ),
        )

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any) -> dict:
        return {"type": "string", "description": "UUID or UUID prefix (8+ chars)."}

    @classmethod
    def _pydantic_validate(cls, value: Any) -> PrefixId:
        if isinstance(value, PrefixId):
            return value
        if isinstance(value, str):
            return cls(value)
        raise ValueError(f"Expected str or PrefixId, got {type(value)}")
