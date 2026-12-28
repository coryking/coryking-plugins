# Adapted from claude-code-log by Daniel Demmel (MIT License)
# https://github.com/daaain/claude-code-log
"""JSONL parsing into typed transcript entries.

Core functions:
- load_transcript(path) — parse a JSONL file into typed entries
- load_conversations(project_path) — find all JSONL files for a project,
  pooled across git worktrees
- extract_text — re-exported from models.py
"""

import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional, Protocol, Sequence, TypeVar, Union, cast

import orjson
from cachetools import LRUCache
from pydantic import BaseModel

from . import logs, work
from .rollouts import RolloutDamaged, open_rollout, stat_rollout, stored_at
from .utils import PrefixId
from .models import (
    AssistantTranscriptEntry,
    BaseTranscriptEntry,
    ContentItem,
    FileSnapshotEntry,
    HumanEntry,
    ImageContent,
    MetaEntry,
    ProgressEntry,
    QueueOperationTranscriptEntry,
    SummaryTranscriptEntry,
    SystemTranscriptEntry,
    TextContent,
    ThinkingContent,
    ToolResultContent,
    ToolResultEntry,
    ToolUseContent,
    TranscriptEntry,
    UserMessageModel,
)


# =============================================================================
# Content Item Creation
# =============================================================================

CONTENT_ITEM_CREATORS: dict[str, type[BaseModel]] = {
    "text": TextContent,
    "tool_result": ToolResultContent,
    "image": ImageContent,
    "tool_use": ToolUseContent,
    "thinking": ThinkingContent,
}

USER_CONTENT_TYPES: Sequence[str] = ("text", "tool_result", "image")
ASSISTANT_CONTENT_TYPES: Sequence[str] = ("text", "tool_use", "thinking")


def create_content_item(
    item_data: dict[str, Any],
    type_filter: Sequence[str] | None = None,
) -> ContentItem:
    """Create a ContentItem from raw data using the registry."""
    try:
        content_type = item_data.get("type", "")
        if type_filter is None or content_type in type_filter:
            model_class = CONTENT_ITEM_CREATORS.get(content_type)
            if model_class is not None:
                return cast(ContentItem, model_class.model_validate(item_data))
        return TextContent(type="text", text=str(item_data))
    except Exception:
        return TextContent(type="text", text=str(item_data))


def create_message_content(
    content_data: Any,
    type_filter: Sequence[str] | None = None,
) -> list[ContentItem]:
    """Normalize message content (string or list) into list[ContentItem]."""
    if isinstance(content_data, str):
        return [TextContent(type="text", text=content_data)]
    elif isinstance(content_data, list):
        result: list[ContentItem] = []
        for item in content_data:
            if isinstance(item, dict):
                result.append(create_content_item(item, type_filter))
            else:
                result.append(TextContent(type="text", text=str(item)))
        return result
    else:
        return [TextContent(type="text", text=str(content_data))]


# =============================================================================
# Transcript Entry Creation
# =============================================================================


class UnsupportedTranscriptType(ValueError):
    """A record type the conversation parser does not model (#61)."""


def _create_user_entry(data: dict[str, Any]) -> Union[HumanEntry, ToolResultEntry, MetaEntry]:
    """Create the appropriate user entry type based on flags.

    Split logic:
    - toolUseResult present → ToolResultEntry
    - isMeta=True → MetaEntry
    - otherwise → HumanEntry

    Special case: raw string content containing <task-notification> is
    classified as ToolResultEntry (subagent results delivered as raw strings
    without the toolUseResult flag).
    """
    data_copy = data.copy()

    # Normalize message content
    if "message" in data_copy and "content" in data_copy["message"]:
        data_copy["message"] = data_copy["message"].copy()
        data_copy["message"]["content"] = create_message_content(
            data_copy["message"]["content"],
            USER_CONTENT_TYPES,
        )

    # Parse list-type toolUseResult (MCP tool results)
    if "toolUseResult" in data_copy and isinstance(data_copy["toolUseResult"], list):
        tool_use_result = data_copy["toolUseResult"]
        if (
            tool_use_result
            and isinstance(tool_use_result[0], dict)
            and "type" in tool_use_result[0]
        ):
            data_copy["toolUseResult"] = [
                create_content_item(item)
                for item in tool_use_result
                if isinstance(item, dict)
            ]

    # Dispatch to the right entry type
    if data_copy.get("toolUseResult") is not None:
        return ToolResultEntry.model_validate(data_copy)

    if data_copy.get("isMeta"):
        return MetaEntry.model_validate(data_copy)

    # Check for task-notification in raw string content (subagent results
    # that arrive without the toolUseResult flag)
    raw_content = data_copy.get("message", {}).get("content", "")
    if isinstance(raw_content, str) and "<task-notification>" in raw_content:
        # Treat as tool result even though it lacks the flag
        data_copy["toolUseResult"] = raw_content
        return ToolResultEntry.model_validate(data_copy)

    return HumanEntry.model_validate(data_copy)


def _create_assistant_entry(data: dict[str, Any]) -> AssistantTranscriptEntry:
    """Create an AssistantTranscriptEntry from raw data."""
    data_copy = data.copy()
    if "message" in data_copy and "content" in data_copy["message"]:
        message_copy = data_copy["message"].copy()
        message_copy["content"] = create_message_content(
            message_copy["content"],
            ASSISTANT_CONTENT_TYPES,
        )
        data_copy["message"] = message_copy
    return AssistantTranscriptEntry.model_validate(data_copy)


def _create_queue_operation_entry(data: dict[str, Any]) -> QueueOperationTranscriptEntry:
    data_copy = data.copy()
    if "content" in data_copy and isinstance(data_copy["content"], list):
        data_copy["content"] = create_message_content(data_copy["content"])
    return QueueOperationTranscriptEntry.model_validate(data_copy)


def create_transcript_entry(data: dict[str, Any]) -> TranscriptEntry:
    """Create a typed TranscriptEntry from a JSON dictionary.

    Dispatches on the 'type' field. Unknown types raise ValueError.
    """
    entry_type = data.get("type")
    if entry_type == "user":
        return _create_user_entry(data)
    elif entry_type == "assistant":
        return _create_assistant_entry(data)
    elif entry_type == "summary":
        return SummaryTranscriptEntry.model_validate(data)
    elif entry_type == "system":
        return SystemTranscriptEntry.model_validate(data)
    elif entry_type == "queue-operation":
        return _create_queue_operation_entry(data)
    elif entry_type == "progress":
        return ProgressEntry.model_validate(data)
    elif entry_type == "file-history-snapshot":
        return FileSnapshotEntry.model_validate(data)
    else:
        raise UnsupportedTranscriptType(f"Unknown transcript entry type: {entry_type}")


# =============================================================================
# High-level API
# =============================================================================


@dataclass
class CachedTranscript:
    """Parsed transcript entries with the file mtime at parse time.

    `nbytes` is the entry's estimated heap cost (raw file size x the measured
    heap factor) — what the byte-capped cache charges for holding it.
    """

    mtime: float
    entries: list[TranscriptEntry]
    nbytes: int
    malformed: int = 0
    unsupported: int = 0


@dataclass
class ParserDiagnostics:
    """One operation's counts; retain paths for deduplication, never raw records."""

    malformed: int = 0
    unsupported: int = 0
    # Compressed transcripts that could only be read in part, or not at all.
    damaged: set[Path] = field(default_factory=set)
    # Transcripts left out altogether: they would not open, or their header does
    # not say whose they are.
    unreadable: set[Path] = field(default_factory=set)
    _paths: set[Path] = field(default_factory=set)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, path: Path, malformed: int, unsupported: int) -> None:
        if not (malformed or unsupported):
            return
        with self._lock:
            if path in self._paths:
                return
            self._paths.add(path)
            self.malformed += malformed
            self.unsupported += unsupported
            if os.environ.get("CC_EXPLORER_PARSER_DEBUG") == "1":
                logs.info(
                    "skipped transcript lines in one file",
                    path=str(path), malformed=malformed, unsupported=unsupported,
                )

    def report(self) -> None:
        if self._paths:
            # Constant shape; CC_EXPLORER_PARSER_DEBUG=1 adds per-file details.
            # Record types this parser does not use are routine; broken lines are not.
            (logs.warning if self.malformed else logs.info)(
                "skipped transcript lines",
                transcripts=len(self._paths),
                malformed=self.malformed,
                unsupported=self.unsupported,
            )
        if self.damaged:
            logs.warning(
                "compressed transcripts damaged; only the part before the damage was read",
                transcripts=len(self.damaged),
                examples=[str(path) for path in sorted(self.damaged)[:5]],
            )
        if self.unreadable:
            logs.warning(
                "transcripts skipped because they could not be read",
                transcripts=len(self.unreadable),
                examples=[str(path) for path in sorted(self.unreadable)[:5]],
            )


_diagnostics: ContextVar[ParserDiagnostics | None] = ContextVar(
    "parser_diagnostics", default=None
)


@contextmanager
def collect_parser_diagnostics() -> Iterator[ParserDiagnostics]:
    """Aggregate a batch into one logged summary, including on failure.

    MCP middleware owns the outer scope. ContextVars propagate into FastMCP's
    sync worker threads and keep concurrent requests independent. Library
    callers can wrap their own batches; nested scopes share the outer counts.
    Cached reads participate so warm and cold requests report the same facts.
    """
    existing = _diagnostics.get()
    if existing is not None:
        yield existing
        return
    diagnostics = ParserDiagnostics()
    token = _diagnostics.set(diagnostics)
    try:
        yield diagnostics
    finally:
        _diagnostics.reset(token)
        diagnostics.report()


def report_damaged(path: Path) -> None:
    """Count a compressed transcript that stopped decoding before its end."""
    with collect_parser_diagnostics() as diagnostics:
        with diagnostics._lock:
            # However it was reached: a chat counts once.
            diagnostics.damaged.add(stored_at(path).resolve())


def report_unreadable(path: Path) -> None:
    """Count a transcript that was skipped because it could not be read."""
    with collect_parser_diagnostics() as diagnostics:
        with diagnostics._lock:
            diagnostics.unreadable.add(path)


# Parsed pydantic entry graphs occupy ~1.8x the raw file bytes on the heap
# (measured against the real corpus: a 3.13 GB corpus parsed to a 5.5 GB RSS).
# Used to charge cache entries by estimated heap cost without walking the
# object graph.
_HEAP_FACTOR = 1.8

_DEFAULT_CACHE_MB = 200


def _cache_max_bytes() -> int:
    """Cache cap in bytes (CC_EXPLORER_CACHE_MB env, default 200 MB).

    Only a positive value is honored; an unparseable or non-positive override
    falls back to the default rather than silently disabling the cache or
    unbounding it.
    """
    raw = os.environ.get("CC_EXPLORER_CACHE_MB")
    if raw:
        try:
            mb = float(raw)
            if mb > 0:
                return int(mb * 1024 * 1024)
        except ValueError:
            pass
    return _DEFAULT_CACHE_MB * 1024 * 1024


class TranscriptCache:
    """Byte-capped LRU of parsed transcripts, keyed by resolved path.

    Entries are charged their estimated heap cost via `CachedTranscript.nbytes`,
    so total retained memory stays near the cap regardless of how much of the
    corpus a tool call touches. This replaces the unbounded module dict that
    retained every transcript ever parsed — one cross-project search over a
    ~3 GB corpus left a 5.5 GB process behind. Staleness is the caller's
    concern (compare mtime); a single transcript larger than the whole cap is
    served uncached rather than erroring.
    """

    def __init__(self, max_bytes: int) -> None:
        self._lru: LRUCache[Path, CachedTranscript] = LRUCache(
            maxsize=max_bytes, getsizeof=lambda v: v.nbytes
        )
        # cachetools.LRUCache mutates its recency order on both get and put, and
        # isn't thread-safe; FastMCP dispatches sync tools on a thread pool
        # (anyio.to_thread), so concurrent tool calls can otherwise corrupt the
        # LRU bookkeeping.
        self._lock = threading.Lock()

    def get(self, path: Path) -> Optional[CachedTranscript]:
        with self._lock:
            return self._lru.get(path)

    def put(self, path: Path, value: CachedTranscript) -> None:
        with self._lock:
            try:
                self._lru[path] = value
            except ValueError:
                # Value alone exceeds the cache cap — serve it uncached.
                pass


_cache = TranscriptCache(_cache_max_bytes())


# Structural header line types that are part of the wire format but are not
# conversation data: session mode/permission/title/prompt headers, worktree and
# PR bookkeeping, and our own conversion-provenance sentinel. Skipped silently
# (they are expected in well-formed files). #61 owns harvesting provenance from
# these and unsupported records; #80 owns diagnostics, not their exposure.
_STRUCTURAL_LINE_TYPES = frozenset(
    {
        "mode",
        "permission-mode",
        "custom-title",
        "ai-title",
        "last-prompt",
        "attachment",
        "agent-name",
        "relocated",
        "worktree-state",
        "pr-link",
        "x-converter-provenance",
    }
)


def load_transcript(path: Path) -> list[TranscriptEntry]:
    """Load a JSONL file into typed transcript entries.

    Caches results by (path, mtime) — the MCP server is a persistent process,
    so the cache lives across tool calls. Re-parses only when the file changes.
    The cache is byte-capped (CC_EXPLORER_CACHE_MB, default 200 MB), so a
    corpus-wide operation can't accumulate the whole corpus in memory.

    Structural headers stay silent. Malformed and unsupported records have
    separate counts, aggregated by MCP call (or collect_parser_diagnostics for
    library batches). An individual library load has its own summary.
    """
    with collect_parser_diagnostics() as diagnostics:
        cached = _load_transcript(path)
        diagnostics.record(path.resolve(), cached.malformed, cached.unsupported)
        return cached.entries


def _load_transcript(path: Path) -> CachedTranscript:
    resolved = path.resolve()
    mtime = stat_rollout(resolved).st_mtime

    cached = _cache.get(resolved)
    if cached is not None and cached.mtime == mtime:
        return cached

    entries: list[TranscriptEntry] = []
    malformed = 0
    unsupported = 0
    nbytes = 0
    with open_rollout(resolved) as f:
        while True:
            work.check()
            try:
                line = f.readline()
            except RolloutDamaged:
                report_damaged(resolved)
                break
            if not line:
                break
            nbytes += len(line)
            try:
                entry = parse_line(line)
            except UnsupportedTranscriptType:
                unsupported += 1
                continue
            except MalformedLine:
                malformed += 1
                continue
            if entry is not None:
                entries.append(entry)

    cached = CachedTranscript(
        mtime=mtime,
        entries=entries,
        nbytes=int(nbytes * _HEAP_FACTOR),
        malformed=malformed,
        unsupported=unsupported,
    )
    _cache.put(resolved, cached)
    return cached


class MalformedLine(ValueError):
    """A JSONL line that is not a well-formed transcript record."""


def parse_line(line: str | bytes) -> Optional[TranscriptEntry]:
    """Parse one JSONL line into its typed entry — one line is one entry.

    Returns None for blank lines and structural headers. Raises
    UnsupportedTranscriptType for record types the parser does not model and
    MalformedLine for anything else that fails to parse.
    """
    if isinstance(line, bytes):
        line = line.decode("utf-8", errors="replace")
    line = line.strip()
    if not line:
        return None
    try:
        data = orjson.loads(line)
    except orjson.JSONDecodeError:
        raise MalformedLine("invalid JSON")
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("type"), str)
        or not data["type"]
    ):
        raise MalformedLine("record without a type")
    if data["type"] in _STRUCTURAL_LINE_TYPES:
        return None
    try:
        return create_transcript_entry(data)
    except UnsupportedTranscriptType:
        raise
    except Exception as e:
        raise MalformedLine(str(e))


def load_entries_at(path: Path, offsets: Sequence[int]) -> list[TranscriptEntry]:
    """Parse only the lines that start at `offsets` (byte offsets, any order).

    The line-level counterpart of `load_transcript` for cross-session search:
    a raw-byte scan names the matching lines and only those get parsed.
    Unparseable lines are skipped — the same lines `load_transcript` drops —
    and counted in the parser diagnostics (for the lines read, not the file).
    Bypasses the transcript cache (it holds whole files, and these are not).
    """
    entries: list[TranscriptEntry] = []
    malformed = 0
    unsupported = 0
    with open(path, "rb") as f:
        for offset in sorted(set(offsets)):
            work.check()
            f.seek(offset)
            try:
                entry = parse_line(f.readline())
            except UnsupportedTranscriptType:
                unsupported += 1
                continue
            except MalformedLine:
                malformed += 1
                continue
            if entry is not None:
                entries.append(entry)
    with collect_parser_diagnostics() as diagnostics:
        diagnostics.record(path.resolve(), malformed, unsupported)
    return entries


def first_timestamp(path: Path) -> Optional[datetime]:
    """Timestamp of the first timestamped entry — `SessionInfo.first_timestamp`
    read from the head of the file instead of a full parse."""
    with open(path, "rb") as f:
        for line in f:
            try:
                entry = parse_line(line)
            except (UnsupportedTranscriptType, MalformedLine):
                continue
            if isinstance(entry, BaseTranscriptEntry):
                return entry.timestamp
    return None


def is_message(entry: Optional[TranscriptEntry]) -> bool:
    """Whether someone said or did something in this entry; a chat with none is empty."""
    return isinstance(entry, (HumanEntry, AssistantTranscriptEntry)) and bool(
        entry.display(truncate=0)
    )


def _has_messages(path: Path) -> bool:
    with open(path, "rb") as f:
        for line in f:
            try:
                if is_message(parse_line(line)):
                    return True
            except (UnsupportedTranscriptType, MalformedLine):
                continue
    return False


class _HasPath(Protocol):
    @property
    def path(self) -> Path: ...


_Located = TypeVar("_Located", bound=_HasPath)


@dataclass(frozen=True)
class ConversationRef:
    """A located JSONL conversation, plus which worktree it came from.

    `worktree=None` means the session belongs to the main worktree of the
    project (the one `git worktree list` reports first — the repo root).
    `worktree="<name>"` is the basename of a linked worktree directory
    (e.g. `"happy-lehmann"` for `<project>/.claude-worktrees/happy-lehmann`).
    Claude Desktop dispatch creates these as real git worktrees, so they
    appear in `git worktree list` automatically.
    """

    path: Path
    worktree: Optional[str]
    # The same session in this project's other directories, best copy first.
    copies: tuple["ConversationRef", ...] = ()


def best_copy_first(copies: Iterable[_Located]) -> list[_Located]:
    """Order one session's copies: the newest that has a conversation in it leads.

    One id can be in several project directories. The desktop app imports a
    transcript into a worktree's directory and carries on from it, and leaves
    stubs without a conversation behind; a directory can also hold only the
    session's agents, and then its `path` does not exist. No copy can be assumed
    to contain the others.
    """
    first_of: dict[Path, _Located] = {}
    for copy in copies:
        first_of.setdefault(copy.path, copy)
    copies = list(first_of.values())
    if len(copies) < 2:
        return copies

    def rank(copy: _Located) -> tuple[bool, float]:
        try:
            return _has_messages(copy.path), copy.path.stat().st_mtime
        except OSError:
            return False, 0.0

    return sorted(copies, key=rank, reverse=True)


def directory_names(directory: Path) -> tuple[set[str], set[str]]:
    """(ids with a transcript in a project directory, names of its folders)."""
    transcripts: set[str] = set()
    folders: set[str] = set()
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.endswith(".jsonl"):
                    transcripts.add(entry.name.removesuffix(".jsonl"))
                elif entry.is_dir():
                    folders.add(entry.name)
    except OSError:
        pass  # deleted since it was listed
    return transcripts, folders


def with_agents(directory: Path, sessions: Iterable[str]) -> set[str]:
    """Which of these sessions have a folder of agents in a project directory."""
    return {name for name in sessions if (directory / name / "subagents").is_dir()}


def load_conversations(project_path: str) -> dict[PrefixId, ConversationRef]:
    """Find all JSONL conversation files for a project, pooled across worktrees.

    Returns {session_id: ConversationRef} where session_id is the UUID from
    the filename. Sessions from every git worktree of the project are merged
    into one pool — the main worktree gets `worktree=None`, linked worktrees
    get labeled with their directory basename.

    Path resolution (long-path hash suffixes, Bun/Node hash mismatches,
    CLAUDE_CONFIG_DIR) and the `git worktree list --porcelain` shell-out that
    discovers worktree paths come from `_claude_paths`, our vendored copy of
    the Claude Code CLI's directory-naming logic. See that module's header for
    provenance and the "check for updates" recipe.

    When git is unavailable or `project_path` is not inside a repo, falls
    back to scanning the single project directory (all sessions get
    `worktree=None`).
    """
    from cc_explorer._claude_paths import (
        _canonicalize_path,
        _find_project_dir,
        _get_worktree_paths,
    )
    from cc_explorer._project_visibility import is_hidden_path

    project_path_resolved = str(Path(project_path).expanduser().resolve())
    canonical = _canonicalize_path(project_path_resolved)
    if is_hidden_path(canonical):
        return {}

    # Worktree paths from `git worktree list --porcelain`. The main worktree
    # is always first in git's output — we use that ordering to decide which
    # sessions are "main" (worktree=None) vs labeled.
    worktree_paths = _get_worktree_paths(canonical)
    if worktree_paths and is_hidden_path(worktree_paths[0]):
        return {}

    # Fallback: no git / not a repo / scan failed → single-dir behavior.
    if not worktree_paths:
        claude_dir = _find_project_dir(canonical)
        if claude_dir is None or not claude_dir.exists():
            return {}
        return {
            PrefixId(jsonl.stem): ConversationRef(path=jsonl, worktree=None)
            for jsonl in claude_dir.glob("*.jsonl")
        }

    held: dict[str, list[ConversationRef]] = {}
    with_transcript: set[str] = set()

    def hold(directory: Path, worktree: Optional[str]) -> None:
        transcripts, folders = directory_names(directory)
        with_transcript.update(transcripts)
        for session_id in transcripts | with_agents(directory, folders - transcripts):
            held.setdefault(session_id, []).append(
                ConversationRef(directory / f"{session_id}.jsonl", worktree)
            )

    seen_dirs: set[Path] = set()
    for i, wt_path in enumerate(worktree_paths):
        if is_hidden_path(wt_path):
            continue
        claude_dir = _find_project_dir(wt_path)
        if claude_dir is None or not claude_dir.exists():
            continue
        seen_dirs.add(claude_dir)
        label: Optional[str] = None if i == 0 else Path(wt_path).name
        hold(claude_dir, label)

    # Fold in orphaned dispatch-worktree dirs: a pruned/deleted worktree leaves
    # its transcripts under ~/.claude/projects/ with no live `git worktree list`
    # entry, so the loop above never reaches them. They belong to this repo by
    # path structure — recover and merge them so every tool (search, listing,
    # activity) sees the full session population, not just live worktrees.
    for enc_dir, wt_cwd, wt_name in _orphan_worktree_dirs(canonical, seen_dirs):
        if is_hidden_path(wt_cwd):
            continue
        hold(enc_dir, wt_name)

    result: dict[PrefixId, ConversationRef] = {}
    for session_id in with_transcript:
        best, *others = best_copy_first(held[session_id])
        result[PrefixId(session_id)] = replace(best, copies=tuple(others))
    return result


def transcripts_naming_cwd(directory: Path) -> list[Path]:
    """The files to read a project directory's real path from: its sessions', or
    its agents' when the sessions' own transcripts are elsewhere."""
    return sorted(directory.glob("*.jsonl")) or sorted(
        directory.glob("*/subagents/agent-*.jsonl")
    )


def dispatch_worktree_name(directory_name: str, repo_root: str) -> Optional[str]:
    """The dispatch worktree of `repo_root` a project directory is named for, as
    far as the encoded name can spell it. None when it is not named for one."""
    from cc_explorer._claude_paths import _sanitize_path

    # What both /.claude/worktrees/ and /.claude-worktrees/ encode to.
    prefix = _sanitize_path(repo_root) + "--claude-worktrees-"
    return directory_name.removeprefix(prefix) if directory_name.startswith(prefix) else None


def _orphan_worktree_dirs(
    repo_root: str, seen_dirs: set[Path]
) -> list[tuple[Path, str, str]]:
    """Encoded project dirs for dispatch worktrees of `repo_root` that git missed.

    Scans ~/.claude/projects for dirs whose recovered cwd path-folds into
    `repo_root` via the `.claude/worktrees` convention but weren't already
    discovered through `git worktree list` (pruned/deleted worktrees). Returns
    (encoded_dir, worktree_cwd, worktree_name) tuples. Cheap: a prefix-gated dir
    scan plus a shallow transcript read per candidate, no git.

    Known accepted limitations:
    - Hash-truncated sanitized names: for very deep repo paths the encoded dir
      name is hash-truncated, defeating the `prefix + "-"` startswith gate, so
      such orphans aren't recovered (accepted — they're rare and the gate keeps
      the scan cheap).
    - Orphan recovery requires a functional git main worktree: the repo root is
      recovered from the worktree path structure, so a repo whose main worktree
      no longer exists has nothing to pool the orphans back into.
    """
    from cc_explorer._claude_paths import (
        _canonicalize_path,
        _get_projects_dir,
        _sanitize_path,
    )
    from cc_explorer.corpus import _cwd_from_transcripts, _repo_root_from_worktree_path

    prefix = _sanitize_path(repo_root)
    projects_dir = _get_projects_dir()
    try:
        candidates = [
            d
            for d in projects_dir.iterdir()
            if d.is_dir() and d not in seen_dirs and d.name.startswith(prefix + "-")
        ]
    except OSError:
        return []

    out: list[tuple[Path, str, str]] = []
    for d in candidates:
        cwd = _cwd_from_transcripts(transcripts_naming_cwd(d))
        if not cwd:
            continue
        wt_root = _repo_root_from_worktree_path(cwd)
        if wt_root is not None and _canonicalize_path(wt_root) == repo_root:
            out.append((d, cwd, Path(cwd).name))
        elif _canonicalize_path(cwd) == repo_root and (
            name := dispatch_worktree_name(d.name, repo_root)
        ):
            # Its transcripts were imported from the main worktree and say so.
            out.append((d, cwd, name))
    return out


# extract_text and _strip_system_xml moved to models.py
from .models import extract_text  # noqa: F401 — re-export for external consumers
