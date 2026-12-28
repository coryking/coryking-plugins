"""Direct-filesystem provider for Codex rollout transcripts."""

from __future__ import annotations

import json
import os
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

import orjson

from .. import work
from .._codex_resume import NOISE_PREFIXES
from .._project_visibility import is_hidden_path
from ..models import (
    AssistantMessageModel,
    AssistantTranscriptEntry,
    HumanEntry,
    TextContent,
    ThinkingContent,
    ToolResultContent,
    ToolResultEntry,
    ToolUseContent,
    TranscriptEntry,
    UserMessageModel,
)
from ..parser import report_damaged, report_unreadable
from ..rollouts import RolloutDamaged, open_rollout, rollout_id, rollout_names, stat_rollout
from ..utils import PrefixId, SharedScan, same_id
from .base import Harness, ProviderSession, project_identity as shared_project_identity

# A rollout's header with what identified the file it was read from: one entry per
# rollout on disk. Reading them all takes seconds and few ever change.
_Stamp = tuple[int, int, int]
_headers: dict[str, tuple[_Stamp, "_RolloutMeta"]] = {}

# Session headers can carry the model's instructions and tool definitions, which
# are most of their size and nothing here reads.
_UNREAD_HEADER_FIELDS = ("base_instructions", "dynamic_tools")


@dataclass(frozen=True)
class _RolloutMeta:
    rollout_id: str
    thread_id: str
    path: Path
    cwd: str
    history_base_id: str | None
    history_base_offset: int | None
    history_start_ordinal: int | None
    payload: dict[str, Any] = field(default_factory=dict)  # less the model's instructions

    @property
    def parent_thread_id(self) -> str | None:
        source = self.payload.get("source")
        subagent = source.get("subagent") if isinstance(source, dict) else None
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        parent = self.payload.get("parent_thread_id") or (
            spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
        )
        return parent if isinstance(parent, str) else None

    @property
    def repository_url(self) -> str | None:
        git = self.payload.get("git")
        url = git.get("repository_url") if isinstance(git, dict) else None
        return url if isinstance(url, str) else None


def _stamp(stat: os.stat_result) -> _Stamp:
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def rollout_identity(
    metas: Iterable[_RolloutMeta],
) -> Callable[[str], tuple[str, str | None]]:
    """`project_identity`, also folding deleted Codex worktrees into their repo.

    Codex checks a repo out at `<home>/worktrees/<id>/<repo name>`, a path that
    does not say where the repo is. Once the worktree is deleted git can't say
    either, so match its recorded remote and name to a project that has both.
    """
    resolve = lru_cache(maxsize=None)(shared_project_identity)
    cwds_by_repo: dict[str, set[str]] = defaultdict(set)
    repos_by_cwd: dict[str, set[str]] = defaultdict(set)
    for meta in metas:
        if meta.repository_url:
            cwds_by_repo[meta.repository_url].add(meta.cwd)
            repos_by_cwd[meta.cwd].add(meta.repository_url)

    def worktree_name(path: str) -> str | None:
        _, marker, rest = path.partition("/.codex/worktrees/")
        parts = rest.split("/")
        return parts[1] if marker and len(parts) > 1 else None

    # Asked per cwd, because resolving one runs git and a lookup needs only a few.
    @lru_cache(maxsize=None)
    def identity(cwd: str) -> tuple[str, str | None]:
        project, worktree = resolve(cwd)
        if not (name := worktree_name(project)):
            return project, worktree
        for repository in sorted(repos_by_cwd[cwd]):
            candidates = {
                candidate
                for other in cwds_by_repo[repository]
                if worktree_name(candidate := resolve(other)[0]) is None
                and Path(candidate).name == name
            }
            if len(candidates) == 1:
                return candidates.pop(), name
        return project, worktree

    return identity


def with_ancestors(metas: Sequence[_RolloutMeta], threads: set[str]) -> list[_RolloutMeta]:
    """Every rollout of these threads and of the threads their history came from."""
    by_thread: dict[str, list[_RolloutMeta]] = defaultdict(list)
    for meta in metas:
        by_thread[meta.thread_id].append(meta)
    thread_by_rollout = {meta.rollout_id: meta.thread_id for meta in metas}
    reached: set[str] = set()
    pending = list(threads)
    while pending:
        thread = pending.pop()
        if thread in reached:
            continue
        reached.add(thread)
        for meta in by_thread.get(thread, ()):
            pending.extend(_ancestors(meta, thread_by_rollout))
    return [meta for meta in metas if meta.thread_id in reached]


def _ancestors(meta: _RolloutMeta, thread_by_rollout: Mapping[str, str]) -> list[str]:
    history_thread = thread_by_rollout.get(meta.history_base_id) if meta.history_base_id else None
    return [
        ancestor
        for ancestor in (history_thread, meta.payload.get("forked_from_id"), meta.parent_thread_id)
        if isinstance(ancestor, str)
    ]


def excluded_threads(
    metas: Sequence[_RolloutMeta],
    identity: Callable[[str], tuple[str, str | None]],
) -> set[str]:
    """Find threads excluded by project markers or inherited history."""
    marked = lru_cache(maxsize=None)(is_hidden_path)
    excluded = {
        meta.thread_id for meta in metas
        if marked(meta.cwd) or marked(identity(meta.cwd)[0])
    }
    if not excluded:
        return excluded

    # One logical thread can have several physical heads. A marked head hides
    # the whole thread, including continuations and forks stored elsewhere.
    thread_by_rollout = {meta.rollout_id: meta.thread_id for meta in metas}
    descendants: dict[str, set[str]] = defaultdict(set)
    for meta in metas:
        for ancestor in _ancestors(meta, thread_by_rollout):
            descendants[ancestor].add(meta.thread_id)
    pending = list(excluded)
    while pending:
        children = descendants[pending.pop()] - excluded
        excluded.update(children)
        pending.extend(children)
    return excluded


class CodexProvider:
    """Discover and parse Codex rollouts without starting Codex itself."""

    harness = Harness.codex

    def __init__(self, codex_home: Path | None = None) -> None:
        configured = os.environ.get("CODEX_HOME")
        self.home = (codex_home or (Path(configured) if configured else Path.home() / ".codex"))
        # Other rollout-format stores, such as an app that keeps its own agent
        # transcripts in Codex's format: searched beside the Codex home.
        extra = os.environ.get("CC_EXPLORER_CODEX_HOMES", "") if codex_home is None else ""
        self.extra_homes = [Path(p).expanduser() for p in extra.split(os.pathsep) if p]

    def _rollout_paths(self) -> Iterable[str]:
        for home in (self.home, *self.extra_homes):
            for root_name in ("sessions", "archived_sessions"):
                root = home / root_name
                for directory, _, names in os.walk(root):
                    yield from (os.path.join(directory, name) for name in rollout_names(names))

    _scans: SharedScan[tuple[list[_RolloutMeta], list[Path]]] = SharedScan()

    def _all_metas(self) -> list[_RolloutMeta]:
        """The header of every rollout on disk now, re-reading only changed files."""

        def scan() -> tuple[list[_RolloutMeta], list[Path]]:
            paths = list(self._rollout_paths())
            for gone in set(list(_headers)).difference(paths):
                _headers.pop(gone, None)
            metas: list[_RolloutMeta] = []
            unreadable: list[Path] = []
            for name in paths:
                # Nearly every file is unchanged, so look before building a Path.
                held = _headers.get(name)
                try:
                    if held is not None and held[0] == _stamp(os.stat(name)):
                        metas.append(held[1])
                        continue
                except OSError:
                    pass  # it may have been compressed or restored since
                path = Path(name)
                meta, unusable = self._header(path)
                if meta is not None:
                    metas.append(meta)
                elif unusable:
                    unreadable.append(path)
            return metas, unreadable

        metas, unreadable = self._scans.get((self.home, *self.extra_homes), scan)
        # Reported here, not in the scan: every caller sharing it is missing them.
        for path in unreadable:
            report_unreadable(path)
        return metas

    @classmethod
    def _read_meta(cls, path: Path) -> _RolloutMeta | None:
        """The rollout's header, or None for one that says nothing usable.

        Without it nobody can tell whose chat the file is, so it is left out of
        every search; unless it is simply new or gone, that is reported.
        """
        meta, unusable = cls._header(path)
        if unusable:
            report_unreadable(path)
        return meta

    @classmethod
    def _header(cls, path: Path) -> tuple[_RolloutMeta | None, bool]:
        """(header, whether the file is unusable), from memory if unchanged."""
        try:
            stat = stat_rollout(path)
        except FileNotFoundError:
            return None, False  # deleted since it was listed
        except OSError:
            return None, True
        stamp = _stamp(stat)
        held = _headers.get(str(path))
        if held is not None and held[0] == stamp:
            return held[1], False
        meta, unusable = cls._parse_header(path)
        if meta is not None:
            _headers[str(path)] = (stamp, meta)
        return meta, unusable

    @staticmethod
    def _parse_header(path: Path) -> tuple[_RolloutMeta | None, bool]:
        line = b""
        try:
            with open_rollout(path) as stream:
                line = stream.readline()
            data = orjson.loads(line)
            if data["type"] != "session_meta":
                raise ValueError("no session header")
            payload = data["payload"]
            thread_id = payload.get("id") or payload.get("session_id")
            cwd = payload["cwd"]
            if not isinstance(thread_id, str) or not isinstance(cwd, str):
                raise ValueError("incomplete session header")
            history = payload.get("history_base")
            history = history if isinstance(history, dict) else {}
            history_base = history.get("thread_id")
            for name in _UNREAD_HEADER_FIELDS:
                payload.pop(name, None)
            meta = _RolloutMeta(
                # Rollout id is the filename UUID. SessionMeta.id is the stable
                # logical thread id and can survive a revert to a new rollout.
                rollout_id=rollout_id(path),
                thread_id=thread_id,
                path=path,
                cwd=str(Path(cwd).expanduser().resolve()),
                history_base_id=history_base if isinstance(history_base, str) else None,
                history_base_offset=history.get("end_byte_offset"),
                history_start_ordinal=payload.get("subagent_history_start_ordinal"),
                payload=payload,
            )
            return meta, False
        except FileNotFoundError:
            return None, False  # deleted since it was listed
        except OSError:  # including damage before the header ends
            return None, True
        except (ValueError, LookupError, AttributeError, TypeError):
            # Without its newline, the first line is still being written.
            return None, line.endswith(b"\n")

    def discover_sessions(self, projects: Sequence[str] | None = None) -> list[ProviderSession]:
        wanted = (
            {str(Path(p).expanduser().resolve()) for p in projects}
            if projects
            else None
        )
        metas = self._all_metas()
        identity = rollout_identity(metas)
        return [
            session for session in self._sessions(metas, identity)
            if wanted is None or session.project_path in wanted
        ]

    def find_sessions(self, ids: Sequence[str], selected: Sequence[str] = ()) -> list[ProviderSession]:
        metas = self._all_metas()
        threads = {
            thread for thread in {meta.thread_id for meta in metas}
            if any(same_id(thread, wanted) for wanted in ids)
        }
        if not threads:
            return []
        # The thread id is in the header, not always in the filename: a revert
        # writes a new rollout for the same thread.
        return [
            session
            for session in self._sessions(with_ancestors(metas, threads), rollout_identity(metas))
            if session.session_id.full in threads
        ]

    def _sessions(
        self,
        metas: list[_RolloutMeta],
        identity: Callable[[str], tuple[str, str | None]],
    ) -> list[ProviderSession]:
        """One session per visible thread. `metas` must include all its ancestors."""
        excluded = excluded_threads(metas, identity)
        metas = [meta for meta in metas if meta.thread_id not in excluded]
        by_id = {meta.rollout_id: meta for meta in metas}

        def lineage(meta: _RolloutMeta) -> tuple[Path, ...]:
            chain: list[Path] = []
            seen: set[str] = set()
            current: _RolloutMeta | None = meta
            while current is not None and current.rollout_id not in seen:
                seen.add(current.rollout_id)
                chain.append(current.path)
                current = by_id.get(current.history_base_id) if current.history_base_id else None
            chain.reverse()
            return tuple(chain)

        # A revert can write a newer rollout for the same stable thread id.
        # Present one logical session, selecting its newest physical head while
        # retaining every rollout in `by_id` for history-base traversal.
        heads: dict[str, tuple[float, _RolloutMeta]] = {}
        for meta in metas:
            try:
                mtime = stat_rollout(meta.path).st_mtime
            except OSError:
                continue  # deleted since its metadata was read
            prior = heads.get(meta.thread_id)
            if prior is None or mtime > prior[0]:
                heads[meta.thread_id] = (mtime, meta)

        return [
            ProviderSession(
                session_id=PrefixId(meta.thread_id),
                paths=lineage(meta),
                project_path=identity(meta.cwd)[0],
                worktree=identity(meta.cwd)[1],
                harness=self.harness,
            )
            for _, meta in heads.values()
        ]

    def _plan(
        self, paths: Sequence[Path]
    ) -> tuple[str, str, list[tuple[Path, int | None, int | None]]]:
        """Which bytes of which rollouts belong to a session.

        Returns (thread_id, cwd, [(path, byte_limit, start_ordinal)]). A revert
        chain reads each earlier rollout only up to where its successor forked
        (the successor's history-base byte offset). A subagent rollout may point
        at its parent's history for model context; that inherited prefix is not
        part of the child session, so only the child's own file is read.
        """
        if not paths:
            return "", "", []
        metas = [self._read_meta(path) for path in paths]
        if metas and metas[-1] is not None and metas[-1].history_start_ordinal is not None:
            paths = paths[-1:]
            metas = metas[-1:]
        limits: list[int | None] = [None] * len(paths)
        for index in range(1, len(paths)):
            child = metas[index]
            if child is not None:
                limits[index - 1] = child.history_base_offset

        thread_id = next((m.thread_id for m in reversed(metas) if m), "")
        cwd = next((m.cwd for m in reversed(metas) if m), "")
        plan = [
            (path, limit, meta.history_start_ordinal if meta is not None else None)
            for path, limit, meta in zip(paths, limits, metas)
        ]
        return thread_id, cwd, plan

    @staticmethod
    def _in_window(data: Any, start_ordinal: int | None) -> bool:
        """Whether a decoded rollout line belongs to the session's own history."""
        if not isinstance(data, dict):
            return False
        # A child rollout's own session_meta sits before its history
        # cutoff; it describes the child, so it is never inherited prefix.
        return (
            start_ordinal is None
            or data.get("type") == "session_meta"
            or data.get("ordinal", 0) >= start_ordinal
        )

    @staticmethod
    def _lines(path: Path, byte_limit: int | None) -> Iterator[tuple[int, bytes]]:
        """(byte offset, line) pairs up to the limit, or to where a file is damaged."""
        offset = 0
        with open_rollout(path) as stream:
            while byte_limit is None or offset < byte_limit:
                work.check()
                try:
                    line = stream.readline()
                except RolloutDamaged:
                    report_damaged(path)
                    return
                if not line:
                    return
                yield offset, line
                offset += len(line)

    @classmethod
    def _records(
        cls, path: Path, byte_limit: int | None, start_ordinal: int | None
    ) -> Iterator[dict[str, Any]]:
        """Parsed records of one rollout within its planned byte/ordinal window."""
        for _, line in cls._lines(path, byte_limit):
            try:
                data = orjson.loads(line)
            except orjson.JSONDecodeError:
                continue
            if cls._in_window(data, start_ordinal):
                yield data

    def _first_turn_context(
        self, path: Path, byte_limit: int | None, start_ordinal: int | None
    ) -> int | None:
        """Byte offset of the first in-window turn_context record, or None.

        User messages before it are harness scaffolding (see `_iter_file`).
        A raw-byte probe, so only candidate lines are decoded.
        """
        for offset, line in self._lines(path, byte_limit):
            if b'"type":"turn_context"' not in line and b'"type": "turn_context"' not in line:
                continue
            try:
                data = orjson.loads(line)
            except orjson.JSONDecodeError:
                continue
            if self._in_window(data, start_ordinal) and data.get("type") == "turn_context":
                return offset
        return None

    def session_records(self, paths: Sequence[Path]) -> list[dict[str, Any]]:
        """Every raw rollout record belonging to a session, in order.

        The raw-record view of the same selection load_transcript parses —
        conversion renders from these rather than from normalized entries.
        """
        _, _, plan = self._plan(paths)
        return [data for path, limit, start in plan for data in self._records(path, limit, start)]

    def load_transcript(self, paths: Sequence[Path]) -> list[TranscriptEntry]:
        thread_id, cwd, plan = self._plan(paths)
        entries: list[TranscriptEntry] = []
        for path, limit, start in plan:
            entries.extend(self._iter_file(path, thread_id, cwd, limit, start))
        return entries

    def load_entries_at(
        self, paths: Sequence[Path], offsets: Mapping[Path, Sequence[int]]
    ) -> list[TranscriptEntry]:
        """`load_transcript` restricted to the lines starting at `offsets`.

        Honors the same plan: revert-chain byte limits, the child-history
        ordinal window, and the turn_context gate on user messages.
        """
        thread_id, cwd, plan = self._plan(paths)
        entries: list[TranscriptEntry] = []
        for path, limit, start in plan:
            wanted = sorted(
                o for o in set(offsets.get(path, ())) if limit is None or o < limit
            )
            if not wanted:
                continue
            gate = self._first_turn_context(path, limit, start)
            with open_rollout(path) as stream:
                for offset in wanted:
                    work.check()
                    try:
                        stream.seek(offset)
                        line = stream.readline()
                    except RolloutDamaged:
                        report_damaged(path)
                        break
                    if b'"response_item"' not in line:
                        continue  # no other record type becomes an entry
                    try:
                        data = orjson.loads(line)
                    except orjson.JSONDecodeError:
                        continue
                    if not self._in_window(data, start):
                        continue
                    entry = self._normalize(
                        data, thread_id, cwd, allow_user=gate is None or gate < offset
                    )
                    if entry is not None:
                        entries.append(entry)
        return entries

    def has_turn(self, paths: Sequence[Path], turn: str) -> bool:
        """Whether a session can hold a turn id, without building its entries.

        Turn ids are derived (`_uuid`), so no text search can find one.
        """
        thread_id, _, plan = self._plan(paths)
        return any(
            data.get("type") == "response_item" and self._uuid(thread_id, data) == turn
            for path, limit, start in plan
            for data in self._records(path, limit, start)
        )

    def first_timestamp(self, paths: Sequence[Path]) -> datetime | None:
        thread_id, cwd, plan = self._plan(paths)
        for path, limit, start in plan:
            for entry in self._iter_file(path, thread_id, cwd, limit, start):
                return entry.timestamp
        return None

    def _iter_file(
        self,
        path: Path,
        thread_id: str,
        cwd: str,
        byte_limit: int | None,
        start_ordinal: int | None,
    ) -> Iterator[TranscriptEntry]:
        # Codex injects environment/AGENTS.md text as user messages before the
        # first turn_context; when a rollout has one, user items before it are
        # scaffolding, not the human.
        turn_context_seen = (
            self._first_turn_context(path, byte_limit, start_ordinal) is None
        )
        for data in self._records(path, byte_limit, start_ordinal):
            if data.get("type") == "turn_context":
                turn_context_seen = True
                continue
            entry = self._normalize(
                data, thread_id, cwd, allow_user=turn_context_seen
            )
            if entry is not None:
                yield entry

    @staticmethod
    def _text_blocks(content: Any) -> str:
        if isinstance(content, str):
            return content
        if not isinstance(content, list):
            return ""
        return "\n".join(
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        )

    @staticmethod
    def _uuid(thread_id: str, data: dict[str, Any]) -> PrefixId:
        payload = data.get("payload") or {}
        identity = payload.get("id") or payload.get("call_id") or data.get("ordinal")
        return PrefixId(str(uuid.uuid5(uuid.NAMESPACE_URL, f"codex:{thread_id}:{identity}")))

    @staticmethod
    def _tool_input(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
                return parsed if isinstance(parsed, dict) else {"input": parsed}
            except json.JSONDecodeError:
                return {"input": value}
        return {"input": value}

    def _base(self, data: dict[str, Any], thread_id: str, cwd: str) -> dict[str, Any]:
        payload = data.get("payload") or {}
        return {
            "uuid": self._uuid(thread_id, data),
            "timestamp": data.get("timestamp") or datetime.min.isoformat(),
            "sessionId": thread_id,
            "cwd": cwd,
            "entrypoint": "sdk-cli" if payload.get("source") == "exec" else "cli",
        }

    def _normalize(
        self,
        data: dict[str, Any],
        thread_id: str,
        cwd: str,
        *,
        allow_user: bool = True,
    ) -> TranscriptEntry | None:
        if data.get("type") != "response_item":
            return None
        payload = data.get("payload") or {}
        kind = payload.get("type")
        base = self._base(data, thread_id, cwd)

        if kind == "message":
            role = payload.get("role")
            content = payload.get("content")
            if role == "user" and isinstance(content, list):
                # Codex injects environment, AGENTS.md, and skill text as user
                # message items; that is harness scaffolding, not the human.
                content = [
                    item for item in content
                    if not (
                        isinstance(item, dict)
                        and isinstance(item.get("text"), str)
                        and item["text"].lstrip().startswith(NOISE_PREFIXES)
                    )
                ]
            text = self._text_blocks(content)
            if not text or role not in {"user", "assistant"}:
                return None
            if role == "user":
                if not allow_user:
                    return None
                # An embedding app can send the human's words
                # inside a large context envelope and records the words alone.
                editor = data.get("editor")
                said = editor.get("question_text") if isinstance(editor, dict) else None
                if isinstance(said, str) and said.strip():
                    text = f"{said}\n\n[+ editor context]"
                return HumanEntry(
                    **base,
                    type="user",
                    message=UserMessageModel(
                        role="user", content=[TextContent(type="text", text=text)]
                    ),
                )
            return self._assistant(base, [TextContent(type="text", text=text)])

        if kind == "agent_message":
            text = self._text_blocks(payload.get("content"))
            # Retain the orchestration event even when its source has no text.
            # HumanEntry's teammate rendering makes that limitation explicit;
            # an unavailable payload must not silently erase the DM itself.
            author = payload.get("author") or "agent"
            recipient = payload.get("recipient") or "agent"
            wrapped = (
                f'<teammate-message teammate_id="{author}">'
                f"{text}</teammate-message>"
            )
            return HumanEntry(
                **base,
                type="user",
                agentName=str(recipient),
                message=UserMessageModel(
                    role="user", content=[TextContent(type="text", text=wrapped)]
                ),
            )

        if kind == "reasoning":
            summary = self._text_blocks(payload.get("summary"))
            if not summary and isinstance(payload.get("summary"), str):
                summary = payload["summary"]
            return self._assistant(
                base, [ThinkingContent(type="thinking", thinking=summary)]
            ) if summary else None

        if kind in {"function_call", "custom_tool_call", "local_shell_call"}:
            name = payload.get("name") or kind
            raw_input = payload.get("arguments", payload.get("input", payload.get("action", {})))
            return self._assistant(base, [ToolUseContent(
                type="tool_use",
                id=PrefixId(str(payload.get("call_id") or base["uuid"].full)),
                name=str(name),
                input=self._tool_input(raw_input),
            )])

        if kind in {"function_call_output", "custom_tool_call_output", "local_shell_call_output"}:
            output = payload.get("output", "")
            if not isinstance(output, str):
                output = json.dumps(output, ensure_ascii=False)
            is_error = payload.get("is_error") or payload.get("status") == "failed"
            return ToolResultEntry(
                **base,
                type="user",
                message=UserMessageModel(role="user", content=[ToolResultContent(
                    type="tool_result",
                    tool_use_id=PrefixId(str(payload.get("call_id") or "")),
                    content=output,
                    is_error=bool(is_error),
                )]),
                toolUseResult=output,
            )
        return None

    @staticmethod
    def _assistant(base: dict[str, Any], content: list[Any]) -> AssistantTranscriptEntry:
        return AssistantTranscriptEntry(
            **base,
            type="assistant",
            message=AssistantMessageModel(
                id=base["uuid"].full,
                type="message",
                role="assistant",
                model="codex",
                content=content,
            ),
        )

    def discover_usage(self, selectors=None):
        from .codex_usage import discover
        return discover(self.home)

    def load_usage(self, session: ProviderSession, snapshots=None):
        from .codex_usage import load
        return load(session, snapshots)
