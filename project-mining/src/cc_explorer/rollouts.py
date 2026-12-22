"""How a rollout is stored on disk: the one place that knows.

Codex writes a session as `rollout-<timestamp>-<uuid>.jsonl`, replaces it with
`….jsonl.zst` once it has been idle for about a week, and restores the plain
file when the session is resumed. Either switch can happen between any two
operations here, so a path names the rollout, not its representation: opening
or stat-ing one follows it to whichever file exists.

Byte offsets always address the uncompressed JSONL. That is what Codex records
in `history_base.end_byte_offset`, and it keeps an offset valid across a switch.

Nothing here writes, and compressed data is only ever decoded as a stream.
"""

from __future__ import annotations

import io
import os
import sys
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, TypeVar, cast

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd

_PLAIN = ".jsonl"
_ZST = ".zst"
_BUFFER = 1 << 17

# The whole error, so a machine asking this one can recognise it.
ZSTD_NEEDED = (
    "cc-explorer needs the `zstd` program to search compressed Codex chats, and this "
    "server could not run it. Install zstd, make sure it is on the server's PATH, and "
    "try again."
)

T = TypeVar("T")


class RolloutDamaged(OSError):
    """A compressed rollout that stops decoding; what came before it is good."""


def is_compressed(path: Path) -> bool:
    return path.name.endswith(_PLAIN + _ZST)


def rollout_id(path: Path) -> str:
    """The UUID that ends a rollout's filename, however the file is stored."""
    return path.name.removesuffix(_ZST).removesuffix(_PLAIN)[-36:]


def rollout_names(names: Iterable[str]) -> list[str]:
    """The rollouts among one directory's filenames, each named once.

    Both representations exist for a moment during a switch; the plain one wins,
    as it does in Codex, because it is the one being appended to.
    """
    present = set(names)
    return sorted(
        name for name in present
        if name.endswith(_PLAIN)
        or (name.endswith(_PLAIN + _ZST) and name.removesuffix(_ZST) not in present)
    )


def _resolve(path: Path, use: Callable[[Path], T]) -> T:
    """Apply `use` to whichever representation exists, preferring the plain one."""
    plain = path.with_name(path.name.removesuffix(_ZST)) if is_compressed(path) else path
    # The last look at the plain file covers a restore that landed between the
    # first two. Its FileNotFoundError is the caller's: the rollout is gone.
    for candidate in (plain, plain.with_name(plain.name + _ZST)):
        try:
            return use(candidate)
        except FileNotFoundError:
            continue
    return use(plain)


def stored_at(path: Path) -> Path:
    """The file that holds this rollout right now, for a program that opens it itself.

    `path` unchanged when the rollout is gone: that is the reader's error to report.
    """
    def present(candidate: Path) -> Path:
        candidate.stat()
        return candidate

    try:
        return _resolve(path, present)
    except FileNotFoundError:
        return path


def stat_rollout(path: Path) -> os.stat_result:
    return _resolve(path, Path.stat)


def open_rollout(path: Path) -> BinaryIO:
    """Open a rollout's JSONL bytes for reading, seekable by JSONL offset.

    Seeking a compressed rollout decodes up to the target, so read forwards.
    Reads raise RolloutDamaged where a compressed file is truncated or corrupt.
    """
    def opened(candidate: Path) -> BinaryIO:
        stream = candidate.open("rb")
        if not is_compressed(candidate):
            return stream
        return cast(BinaryIO, io.BufferedReader(_Decoded(stream, candidate), _BUFFER))

    return _resolve(path, opened)


def measure(stream: BinaryIO) -> tuple[int, bool]:
    """(readable JSONL bytes, whether decoding stopped early); rewinds the stream."""
    size = 0
    damaged = False
    try:
        if isinstance(getattr(stream, "raw", None), _Decoded):
            while chunk := stream.read1(_BUFFER):  # type: ignore[attr-defined]
                size += len(chunk)
        else:
            size = stream.seek(0, os.SEEK_END)
    except RolloutDamaged:
        damaged = True
    stream.seek(0)
    return size, damaged


class _Decoded(io.RawIOBase):
    """ZstdFile with decoding failures raised as RolloutDamaged."""

    def __init__(self, source: BinaryIO, path: Path) -> None:
        self._source = source
        self._path = path
        self._zstd = zstd.ZstdFile(source)

    def _guard(self, operation: Callable[..., int], *args: object) -> int:
        try:
            return operation(*args)
        except (EOFError, zstd.ZstdError) as e:
            raise RolloutDamaged(f"{self._path}: {e}") from e

    def readinto(self, buffer) -> int:  # type: ignore[override]
        return self._guard(self._zstd.readinto1, buffer)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return self._guard(self._zstd.seek, offset, whence)

    def tell(self) -> int:
        return self._zstd.tell()

    def fileno(self) -> int:
        return self._source.fileno()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def close(self) -> None:
        if not self.closed:
            self._zstd.close()
            self._source.close()
        super().close()
