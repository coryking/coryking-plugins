"""What one machine found, before anything is totalled, ranked or cut.

Searches and listings run in two steps. Every machine gathers these records from
its own history, and the machine that was asked combines them into one response
(`combine` in `responses.py`). Records therefore carry what a response drops:
full session ids, so that a chat held by two machines counts once.

Two releases may exchange these. Changing a field here means raising the number
in `remote.ANSWER_TOOL`.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypeVar

from pydantic import BaseModel

from .rollouts import stat_rollout

if TYPE_CHECKING:
    from .corpus import ProjectInfo
    from .search import PatternTriageResults

# How many examples a search shows per pattern. Each machine sends its own best
# ones, which always include the best ones overall.
MAX_EXAMPLES_PER_PATTERN = 10

Records = TypeVar("Records", bound=BaseModel)


@dataclass(frozen=True)
class Found(Generic[Records]):
    """One machine's records. `host` is None for the machine that was asked."""

    records: Records
    host: str | None = None


def without_chats(projects: Sequence[str] | None, seen: Iterable[str]) -> list[str]:
    """The requested projects, by path or name, that no chat was recorded in."""

    def normal(path: str) -> str:
        return os.path.realpath(os.path.expanduser(path))

    paths = set(seen)
    known = {normal(p) for p in paths} | {Path(p).name for p in paths}
    return [p for p in projects or [] if p not in known and normal(p) not in known]


class ChatMatches(BaseModel):
    """One pattern's matches in one chat."""

    harness: str
    session: str
    project: str
    written_at: float
    count: int
    example: str = ""
    example_at: datetime | None = None
    agent: str | None = None


class SearchRecords(BaseModel):
    projects: list[str]
    without_chats: list[str] = []
    excluded_current_session: str | None = None
    patterns: dict[str, list[ChatMatches]] = {}

    @staticmethod
    def matches(results: PatternTriageResults) -> dict[str, list[ChatMatches]]:
        def written_at(paths: Sequence[Path]) -> float:
            try:
                return max(stat_rollout(path).st_mtime for path in paths)
            except OSError:
                return 0.0

        found: dict[str, list[ChatMatches]] = {}
        for pattern, chats in results:
            ranked = sorted(chats, key=lambda r: r.count, reverse=True)
            found[pattern] = [
                ChatMatches(
                    harness=r.session.harness.value,
                    session=r.session.session_id.full,
                    project=r.session.project_path or "",
                    written_at=written_at([r.session.path]),
                    count=r.count,
                    **(
                        {
                            "example": r.example,
                            "example_at": r.example_at,
                            "agent": r.agent_id.full if r.agent_id else None,
                        }
                        if rank < MAX_EXAMPLES_PER_PATTERN
                        else {}
                    ),
                )
                for rank, r in enumerate(ranked)
                if r.count
            ]
        return found


class ProjectRecord(BaseModel):
    path: str
    chats: list[str]  # harness:session
    last_active: datetime | None = None


class ProjectRecords(BaseModel):
    projects: list[ProjectRecord]

    @classmethod
    def of(cls, projects: Iterable[ProjectInfo]) -> ProjectRecords:
        return cls(
            projects=[
                ProjectRecord(path=p.path, chats=sorted(p.chats), last_active=p.last_active)
                for p in projects
            ]
        )


def one_copy_each(
    found: Sequence[Found[SearchRecords]], pattern: str
) -> list[tuple[str | None, ChatMatches]]:
    """Every chat that matched, once, from the machine with its newest copy.

    A tie goes to the machine that was asked, which comes first.
    """
    best: dict[tuple[str, str], tuple[str | None, ChatMatches]] = {}
    for machine in found:
        for chat in machine.records.patterns.get(pattern, []):
            held = best.get((chat.harness, chat.session))
            if held is None or chat.written_at > held[1].written_at:
                best[chat.harness, chat.session] = (machine.host, chat)
    return list(best.values())


def found_nowhere(per_machine: Iterable[Sequence[str]]) -> list[str]:
    """What every machine reported missing, in the first one's order."""
    first, *others = per_machine
    return [item for item in first if all(item in other for other in others)]


def plain(arguments: Mapping[str, object]) -> dict[str, object]:
    """A tool call's arguments as JSON, without the ones left at None."""
    from pydantic_core import to_jsonable_python

    return {k: v for k, v in to_jsonable_python(dict(arguments)).items() if v is not None}
