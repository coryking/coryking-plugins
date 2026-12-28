"""Corpus identity layer — sessions known by filename alone, plus the raw-byte
scanners that prefilter them.

NO transcript parsing happens in this module. Everything here is built from
directory listings, filename structure, and raw-byte scans (ripgrep or a
streaming regex fallback). Promotion to a parsed session happens exactly once,
in `search.SessionInfo.load(ref)` — the invariant that bounds memory by
construction is that nothing holds a `list[SessionInfo]` for an unbounded
scope; callers hold `list[SessionRef]` and promote only the refs a prefilter
or an explicit id selected.

Prefilter semantics: the scanners match against RAW JSONL BYTES, while the
matcher of record (`search._entry_matches`) matches against EXTRACTED text
(post system-XML-stripping, blocks joined with real newlines). Raw bytes are a
superset of extracted text EXCEPT where JSON string escaping rewrites
characters (newline/tab/quote/backslash become \\n \\t \\" \\\\) — a pattern
that needs to match one of those can miss in raw bytes what the matcher finds
in extracted text. `raw_patterns` has the scanner look for plain text those
patterns require instead, and sends one without any to the scan-all path, so
the prefilter can only ever over-select, never drop a true hit.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from re import _parser  # type: ignore[attr-defined]
from typing import Any, Callable, Iterable, Iterator, Optional, Protocol, Sequence

import orjson
from fastmcp.exceptions import ToolError

from . import logs, work
from ._project_visibility import is_hidden_path
from ._claude_paths import encodes
from .parser import best_copy_first, report_damaged
from .providers import Harness, parse_harnesses, providers_for
from .providers.base import ProviderSession, project_identity
from .providers.claude import ClaudeProvider
from .providers.codex import CodexProvider
from .rollouts import (
    ZSTD_NEEDED,
    RolloutDamaged,
    is_compressed,
    open_rollout,
    stat_rollout,
    stored_at,
)
from .subagents import resolve_subagents_dir
from .utils import PrefixId


# Sentinel for sessions/projects with no timestamp: sorts last under newest-first.
# tz-aware so it never collides with aware timestamps in a sort key.
EPOCH = datetime.min.replace(tzinfo=timezone.utc)

# Ids shorter than this never match as prefixes — the floor that keeps a stray
# short id from sweeping the corpus, especially via the destructive tools
# (rewind, delete). `resolve.py` raises the user-facing too-short error;
# narrowing here just skips them.
MIN_ID_LEN = 6


# =============================================================================
# Project resolution
# =============================================================================


def settle_project(project: str) -> str:
    """A selector that means the same on every machine, and to every harness.

    A path becomes its project's own: absolute, and the repository rather than
    one of its worktrees, because that is what chats are filed under. A name
    stays a name.
    """
    if _is_project_name(project):
        return project
    return project_identity(str(Path(project).expanduser()))[0]


def projects_by_selector(projects: Sequence[str]) -> dict[str, list[str]]:
    """The project paths each selector covers.

    A name covers EVERY project in the corpus that has it: a clone, a deleted
    worktree, or a directory that only exists on the machine the history came
    from. A name unknown to the corpus means ~/projects/<name>, without
    requiring that directory to exist; transcripts outlive working directories.
    """
    known = discover_projects() if any(map(_is_project_name, projects)) else []
    return {
        project: (
            sorted({p.path for p in known if p.name == project})
            or [str(Path.home() / "projects" / project)]
        )
        if _is_project_name(project)
        else [settle_project(project)]
        for project in projects
    }


def resolve_projects(projects: Optional[Sequence[str]] = None) -> list[str]:
    """Every project path a list of selectors covers, once each, in order.

    Empty / None ⇒ every project on disk, flattened across git worktrees.
    """
    if not projects:
        return [p.path for p in discover_projects()]
    covered = projects_by_selector(projects).values()
    return list(dict.fromkeys(path for paths in covered for path in paths))


def resolve_project(project: str) -> str:
    """The one directory a selector names, for tools that write into it."""
    if not _is_project_name(project):
        return project
    matches = resolve_projects([project])
    if len(matches) > 1:
        raise ValueError(
            f"Ambiguous project name {project!r}; use an explicit path: " + ", ".join(matches)
        )
    return matches[0]


def _is_project_name(project: str) -> bool:
    return (
        project not in {".", "..", "~"}
        and "/" not in project
        and "\\" not in project
    )


# =============================================================================
# Project discovery (cross-project) — enumerate ~/.claude/projects, flatten
# worktrees back into their repo so one logical project is one entry.
# =============================================================================


# Claude Code dispatch creates linked worktrees under a fixed in-repo location.
# Two conventions have shipped: the current `<repo>/.claude/worktrees/<name>` and
# the older `<repo>/.claude-worktrees/<name>`. The path *structure* alone names
# the repo — everything before the marker segment is the main worktree root.
_WORKTREE_MARKERS = ("/.claude/worktrees/", "/.claude-worktrees/")


def _repo_root_from_worktree_path(cwd: str) -> Optional[str]:
    """Recover a repo root from a Claude-dispatch worktree cwd by path structure.

    `git worktree list` is the authoritative pooling source, but it only knows
    about worktrees that still exist on disk: a pruned/deleted worktree leaves its
    transcripts behind under `~/.claude/projects/` with no live git entry, so the
    shell-out returns nothing and the orphaned sessions float as their own
    fragment "project" (labeled with the worktree basename). The dispatch path
    convention is stable, so we can fold those orphans back by string structure
    alone — no git, no disk access. Returns None when cwd is not a dispatch
    worktree (the caller then falls back to git / cwd-as-repo).
    """
    for marker in _WORKTREE_MARKERS:
        idx = cwd.find(marker)
        if idx > 0:
            return cwd[:idx]
    return None


@dataclass
class ProjectInfo:
    """A logical project discovered on disk, pooled across its git worktrees.

    `path` is the canonical main-worktree path (the git repo root); `encoded_dirs`
    are every `~/.claude/projects/<encoded>/` directory that pools into it (main
    plus linked worktrees). `chats` and `last_active` come from those dirs' file
    names and modification times, with no transcript parse.
    """

    path: str
    name: str
    encoded_dirs: list[Path] = field(default_factory=list)
    chats: set[str] = field(default_factory=set)  # harness:session
    last_active: Optional[datetime] = None


def _cwd_from_transcripts(jsonls: list[Path], scan_lines: int = 20) -> Optional[str]:
    """Recover a project's real cwd from its transcripts.

    The encoded dir name is a one-way sanitization (non-alphanumeric → '-'), so
    the real path can't be un-mangled — it has to be read back out of a
    transcript. Entries carry `cwd` (BaseTranscriptEntry); leading lines are
    sometimes summaries without one, so scan the first `scan_lines` of each file
    in deterministic (sorted) order until a 'cwd' key turns up. Cheap by design:
    no full parse, and normally the first cwd ends it.

    A transcript imported from another directory records that one's cwd, so a cwd
    the directory's name encodes is preferred over the first.
    """
    first: Optional[str] = None
    for jsonl in jsonls:
        directory = jsonl.parents[2] if "subagents" in jsonl.parts else jsonl.parent
        try:
            with open(jsonl, "r", encoding="utf-8", errors="replace") as f:
                for _ in range(scan_lines):
                    line = f.readline()
                    if not line:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = orjson.loads(line)
                    except orjson.JSONDecodeError:
                        continue
                    cwd = data.get("cwd") if isinstance(data, dict) else None
                    if isinstance(cwd, str) and cwd:
                        if encodes(directory.name, cwd):
                            return cwd
                        first = first or cwd
        except OSError:
            continue
    return first


def discover_projects(harnesses: Optional[list[str]] = None) -> list[ProjectInfo]:
    """Enumerate every project under ~/.claude/projects, flattening worktrees.

    Each encoded dir is mapped to its real cwd (read from a transcript), then
    pooled into its git repo's main worktree via the same `_get_worktree_paths`
    machinery `load_conversations` uses for single-project pooling. Git calls are
    cached per repo (siblings prepopulated from one `git worktree list`). cwds
    not inside a git repo pool under themselves.

    Returns ProjectInfo list sorted by `last_active` (newest first). Dirs with no
    parsable cwd are skipped.
    """
    from ._claude_paths import (
        _canonicalize_path,
        _get_projects_dir,
        _get_worktree_paths,
    )

    enabled = parse_harnesses(harnesses)
    projects_dir = _get_projects_dir()
    if Harness.claude in enabled:
        try:
            encoded_dirs = [d for d in projects_dir.iterdir() if d.is_dir()]
        except OSError:
            encoded_dirs = []
    else:
        encoded_dirs = []

    # cwd → main-worktree path, cached. Siblings from one `git worktree list`
    # are prepopulated so each repo shells out at most once.
    main_cache: dict[str, str] = {}

    def main_worktree(cwd: str) -> str:
        canonical = _canonicalize_path(cwd)
        if canonical in main_cache:
            return main_cache[canonical]
        worktrees = _get_worktree_paths(canonical)
        if not worktrees:
            # git knows nothing (no repo, or a pruned worktree whose transcripts
            # outlived it). Fold a dispatch worktree back into its repo by path
            # structure; otherwise the cwd pools under itself. Canonicalize the
            # recovered root so it pools under the SAME key the main worktree uses
            # (which also goes through _canonicalize_path) — an uncanonicalized
            # root would float as its own fragment project.
            recovered = _repo_root_from_worktree_path(canonical)
            root = _canonicalize_path(recovered) if recovered else canonical
            main_cache[canonical] = root
            return root
        main = worktrees[0]
        for wt in worktrees:
            main_cache.setdefault(wt, main)
        main_cache[canonical] = main
        return main

    pooled: dict[str, ProjectInfo] = {}
    marked = lru_cache(maxsize=None)(is_hidden_path)
    for enc in encoded_dirs:
        # One sorted enumeration of the dir, reused for cwd recovery + counts.
        jsonls = sorted(enc.glob("*.jsonl"))
        if not jsonls:
            continue
        cwd = _cwd_from_transcripts(jsonls)
        if not cwd:
            continue
        repo = main_worktree(cwd)
        if marked(cwd) or marked(repo):
            continue

        proj = pooled.get(repo)
        if proj is None:
            proj = ProjectInfo(path=repo, name=Path(repo).name)
            pooled[repo] = proj
        proj.encoded_dirs.append(enc)

        for jsonl in jsonls:
            proj.chats.add(f"{Harness.claude.value}:{jsonl.stem}")
            try:
                mtime = datetime.fromtimestamp(jsonl.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
            if proj.last_active is None or mtime > proj.last_active:
                proj.last_active = mtime

    # Codex stores rollouts in one date-partitioned tree rather than one encoded
    # directory per project.  Its session metadata carries the authoritative cwd.
    codex_refs = CodexProvider().discover_sessions() if Harness.codex in enabled else []
    for ref in codex_refs:
        repo = main_worktree(ref.project_path)
        proj = pooled.get(repo)
        if proj is None:
            proj = ProjectInfo(path=repo, name=Path(repo).name)
            pooled[repo] = proj
        proj.chats.add(f"{Harness.codex.value}:{ref.session_id.full}")
        try:
            mtime = datetime.fromtimestamp(stat_rollout(ref.path).st_mtime, tz=timezone.utc)
        except OSError:
            continue
        if proj.last_active is None or mtime > proj.last_active:
            proj.last_active = mtime

    result = list(pooled.values())
    result.sort(key=lambda p: p.last_active or EPOCH, reverse=True)
    return result


# =============================================================================
# Session identity
# =============================================================================


@dataclass
class TranscriptSource:
    """One searchable transcript file within a session's corpus.

    `agent_id` is None for the main session transcript and the subagent's id for
    a `subagents/agent-*.jsonl` body (including workflow-orchestrated orphans).
    """

    agent_id: Optional[PrefixId]
    path: Path
    harness: Harness = Harness.claude
    paths: tuple[Path, ...] = ()
    # The same transcript's other files, and whether this one ranks behind them.
    other_copies: tuple[Path, ...] = ()
    is_other_copy: bool = False


@dataclass(frozen=True)
class SessionRef:
    """A session known by filename alone — the cheap identity half of the old
    SessionInfo. Everything on it comes from directory structure; deriving
    title/counts/stats requires promotion via `search.SessionInfo.load(ref)`.

    Replaces the `_ArtifactSession` shadow type the MCP layer grew to dodge
    the full-parse cost of SessionInfo.
    """

    session_id: PrefixId
    path: Path
    project_path: str
    worktree: Optional[str] = None
    harness: Harness = Harness.claude
    paths: tuple[Path, ...] = ()
    # The same Claude session in other project directories (`best_copy_first`).
    # They can hold turns and agents this one lacks, so searches cover them all;
    # `path` is the one shown when a conversation is read in order.
    copies: tuple["SessionRef", ...] = ()
    # Copies outside the projects asked for: not searched, only mentioned.
    elsewhere: tuple["SessionRef", ...] = ()

    @property
    def held_at(self) -> list[Path]:
        """This transcript's path and its copies'."""
        return [self.path, *(copy.path for copy in self.copies)]

    def transcript_files(self) -> list[Path]:
        """Every copy's main transcript plus every on-disk subagent transcript.

        A pure filename walk (no meta.json or provenance reads — this feeds the
        raw-byte prefilter, which may over-include; conversion artifacts are
        excluded later by the matcher of record, not here).
        """
        if self.harness is Harness.codex:
            return list(self.paths or (self.path,))
        files = [self.path, *(copy.path for copy in self.copies if copy.path.exists())]
        for path in self.held_at:
            subdir = resolve_subagents_dir(path)
            if subdir.is_dir():
                files.extend(sorted(subdir.rglob("agent-*.jsonl")))
        return files


def _one_ref_each(sessions: Iterable[ProviderSession]) -> list[SessionRef]:
    """One ref per session id, whose copies are folded into it."""
    held: dict[tuple[Harness, str], list[SessionRef]] = {}
    for session in sessions:
        held.setdefault((session.harness, session.session_id.full), []).append(
            SessionRef(
                session_id=session.session_id,
                path=session.path,
                paths=session.paths,
                project_path=session.project_path,
                worktree=session.worktree,
                harness=session.harness,
            )
        )
    refs: list[SessionRef] = []
    for copies in held.values():
        # Of equally good copies the main worktree's leads, whatever order the
        # disk listed them in.
        best, *others = best_copy_first(
            sorted(copies, key=lambda c: (c.worktree is not None, c.project_path))
        )
        refs.append(replace(best, copies=tuple(others)))
    return refs


def _shown_within(refs: Iterable[SessionRef], in_scope: Callable[[SessionRef], bool]) -> list[SessionRef]:
    """The refs in scope: those with any copy that is, shown as that copy.

    Its copies out of scope become `elsewhere`. When all that is in scope is a
    session's agents, `path` does not exist.
    """
    within = []
    for ref in refs:
        copies = [replace(ref, copies=()), *ref.copies]
        scoped = [copy for copy in copies if in_scope(copy)]
        if not scoped:
            continue
        shown = next((copy for copy in scoped if copy.path.exists()), scoped[0])
        within.append(replace(
            shown,
            copies=tuple(copy for copy in scoped if copy is not shown),
            elsewhere=tuple(copy for copy in copies if copy not in scoped),
        ))
    return within


@dataclass
class Corpus:
    """The SessionRefs in scope for one tool call. Built from dir listings only."""

    refs: list[SessionRef]

    @classmethod
    def discover(
        cls,
        projects: Optional[list[str]] = None,
        harnesses: Optional[list[str]] = None,
    ) -> "Corpus":
        """Every session across the selected projects (omit/empty ⇒ all projects).

        Pools across git worktrees per project (load_conversations). One session
        is one ref however many directories hold it, with the rest as `copies`.
        """
        selected_projects = resolve_projects(projects)
        refs = _one_ref_each(
            session
            for provider in providers_for(harnesses)
            for session in provider.discover_sessions(selected_projects)
        )
        if projects:
            # The listing is already in scope; the copies it led to may not be.
            def in_scope(copy: SessionRef) -> bool:
                return copy.project_path in selected_projects

            refs = [
                shown
                for ref in refs
                for shown in (_shown_within([ref], in_scope) if ref.copies else [ref])
            ]
        return cls(refs)

    @classmethod
    def find(
        cls,
        ids: Sequence[str],
        projects: Optional[Sequence[str]] = None,
        harnesses: Optional[list[str]] = None,
        agents: bool = False,
        only_there: bool = False,
    ) -> "Corpus":
        """The sessions with these ids or prefixes, read straight from disk.

        Ids name files, so finding a chat never needs the list of all of them,
        which takes seconds. Nothing is remembered between calls that could hide
        a chat created, moved or deleted since.

        `agents` also takes subagent ids and yields the sessions holding them.
        Ids shorter than MIN_ID_LEN never match an agent; `resolve.py` raises the
        error about them.

        `projects` says which session is meant. All of it is then in the answer,
        wherever its copies are, led by the copy in those projects. With
        `only_there`, as for a file about to be changed, the others stay
        `elsewhere`.
        """
        names = {p for p in projects or () if _is_project_name(p)}
        paths = {settle_project(p) for p in projects or ()} - names
        # A name covers every project that has it, and ~/projects/<name>.
        paths |= {settle_project(str(Path.home() / "projects" / name)) for name in names}

        wanted = list(ids)
        found: list[ProviderSession] = []
        for provider in providers_for(harnesses):
            holding = (
                provider.sessions_running([i for i in wanted if len(i) >= MIN_ID_LEN])
                if agents and isinstance(provider, ClaudeProvider)
                else []
            )
            found += provider.find_sessions([*wanted, *holding], sorted(paths))
            # A full id names one session, so no other harness has it.
            exact = {session.session_id.full for session in found}
            wanted = [i for i in wanted if i not in exact]
            if not wanted:
                break
        refs = _one_ref_each(found)
        if not projects:
            return cls(refs)
        within = _shown_within(
            refs, lambda ref: ref.project_path in paths or Path(ref.project_path).name in names
        )
        if only_there:
            return cls(within)
        whole = []
        for ref in within:
            shown, *others = [replace(ref, copies=(), elsewhere=()), *ref.copies, *ref.elsewhere]
            if not shown.path.exists():  # that project has only its agents
                shown, *others = best_copy_first([shown, *others])
            whole.append(replace(shown, copies=tuple(others)))
        return cls(whole)

    def written_since(self, after: datetime) -> "Corpus":
        """Refs still being written at or after `after`, subagents included.

        This is all that `after` means to a search: a session last written
        before it cannot hold anything newer, and one that can is searched
        whole. No file is opened. Syncing preserves modification times, and a
        rewrite only moves them later, so this errs toward keeping.
        """
        lo_ts = after.timestamp()

        def written(ref: SessionRef) -> bool:
            # The session's own transcript is nearly always its newest file, so
            # its subagents are only listed when it is too old.
            return any(map(recent, ref.paths or (ref.path,))) or any(
                map(recent, ref.transcript_files())
            )

        def recent(path: Path) -> bool:
            try:
                return stat_rollout(path).st_mtime >= lo_ts
            except OSError:
                return False

        return Corpus([r for r in self.refs if written(r)])

    def newest_first(self) -> "Corpus":
        """The same refs ordered by last write, most recent first."""

        def written(ref: SessionRef) -> float:
            try:
                return stat_rollout(ref.path).st_mtime
            except OSError:
                return 0.0

        return Corpus(sorted(self.refs, key=written, reverse=True))

    def matching_files(
        self, raw_patterns: Sequence[str]
    ) -> list[tuple[SessionRef, list[Path]]]:
        """(ref, its transcript files that match) for refs with at least one hit.

        FILE-granular, and matched against RAW JSONL BYTES with no `rg_safe`
        gate — so the patterns must be authored against the on-disk JSON, not
        against extracted text. (The gate exists to stop a USER regex, written
        for extracted text, from false-negativing on JSON string escaping; a
        pattern we wrote against the raw encoding has no such gap.) Callers
        that hand user input here are wrong; use `candidate_refs`.

        The file granularity is what keeps a scoped scan honest: a session
        whose error lives in one subagent body should not drag its main
        transcript and twenty siblings through the parser.

        Raises ScannerError when the scan can't be trusted — the caller decides
        whether to fall back to everything.
        """
        logs.count_chats(len(self.refs))
        ref_files: list[tuple[SessionRef, list[Path]]] = []
        files: list[Path] = []
        for ref in self.refs:
            tf = ref.transcript_files()
            ref_files.append((ref, tf))
            files.extend(tf)
        if not files or not raw_patterns:
            return []

        hits = make_scanner().files_with_match(raw_patterns, files)
        return [
            (ref, matched)
            for ref, tf in ref_files
            if (matched := [f for f in tf if f in hits])
        ]

    def matching_lines(
        self, patterns: Sequence[str]
    ) -> Optional[list[tuple[SessionRef, dict[Path, list[int]]]]]:
        """(ref, {file: byte offsets of matching lines}) for refs with a hit.

        LINE-granular prefilter for cross-session search: a JSONL line is one
        entry, so only these lines need parsing. A superset of the matching
        entries, by the same argument as `candidate_refs`.

        Returns None when a line-level answer can't be trusted — a pattern
        without `raw_patterns`, no rg on PATH, or a scan failure — and the caller
        falls back to the file-level path.
        """
        raw = raw_patterns(patterns)
        if not raw:
            return None
        logs.count_chats(len(self.refs))
        rg = _rg_path()
        if rg is None:
            return None
        ref_files = [(ref, ref.transcript_files()) for ref in self.refs]
        files = [f for _, tf in ref_files for f in tf]
        try:
            hits = RgScanner(rg).lines_with_match(raw, files)
        except ScannerError as e:
            logs.warning("line prefilter failed; reading whole files", reason=str(e))
            return None
        return [
            (ref, matched)
            for ref, tf in ref_files
            if (matched := {f: hits[f] for f in tf if f in hits})
        ]

    def candidate_refs(self, patterns: Sequence[str]) -> list[SessionRef]:
        """Refs that MAY match any pattern — a superset by construction.

        The raw-byte prefilter (rg, or the streaming Python fallback when rg is
        missing) runs on `raw_patterns`; a pattern that has none — or a scanner
        failure — forces scan-all, where every ref is a candidate.
        The typed matcher (`search._entry_matches`) remains the matcher of
        record over whatever this returns.
        """
        if not self.refs or not patterns:
            return list(self.refs)
        raw = raw_patterns(patterns)
        if raw is None:
            return list(self.refs)

        try:
            return [ref for ref, _ in self.matching_files(raw)]
        except ScannerError as e:
            logs.warning("prefilter failed; reading every transcript", reason=str(e))
            return list(self.refs)


# =============================================================================
# Scanners — file-level raw-byte prefilter
# =============================================================================


class ScannerError(Exception):
    """A scanner could not produce a trustworthy candidate set — callers fall
    back to scan-all (memory-safe now that the parse cache is bounded).

    The message is logged, so it must not quote the patterns: rg's own error
    text and a subprocess timeout both do.
    """


class Scanner(Protocol):
    def files_with_match(
        self, patterns: Sequence[str], files: Sequence[Path]
    ) -> set[Path]: ...


# Regex constructs that can FALSE-NEGATIVE against raw JSONL bytes. JSON string
# encoding rewrites newline/tab/CR/quote/backslash into two-char escapes, and a
# physical JSONL line is one whole entry (line anchors mean something entirely
# different than in extracted text). Patterns matching any of these route to
# the scan-all path instead of the prefilter:
#   "            literal quote (raw has \")
#   \\           literal backslash (raw has \\\\)
#   \s \S        whitespace classes (a real newline in extracted text is a
#                two-char \n in raw bytes)
#   \n \r \t     escaped whitespace literals
#   \W \D        negated classes that match newline
#   \A \Z        string anchors
#   \x \u \0-\9  hex/unicode escapes and backreferences
#   [^           negated character class (matches newline)
#   ^ $          line anchors
#   (?           groups with flags/lookaround (also rust-regex limits)
#   bare .       a bare `.` (including `.?`/`.{n}`) matches exactly one char,
#                so it can require matching one byte where raw bytes hold a
#                two-char JSON escape. `.*`/`.+` are fine — they can absorb the
#                extra byte — and an escaped `\.` is fine too, since a literal
#                dot byte is never rewritten by JSON string escaping.
_RG_UNSAFE = re.compile(
    r'"'
    r"|\\[snrtSWDAZux0-9]"
    r"|\\\\"
    r"|\[\^"
    r"|[\^$]"
    r"|\(\?"
    r"|(?<!\\)\.(?![*+])"
)


def rg_safe(pattern: str) -> bool:
    """True when a raw-byte prefilter cannot drop a true hit for this pattern
    because of JSON string escaping (see the module docstring)."""
    return not _RG_UNSAFE.search(pattern)


def raw_patterns(patterns: Sequence[str]) -> Optional[list[str]]:
    """Patterns for the raw bytes that find every line these can match, or None.

    An rg-unsafe pattern is replaced by plain text its matches must contain:
    `foo\\s+barbaz` by `barbaz`. Reading everything is the alternative, and that
    takes minutes where a scan takes seconds. One piece of text only, because
    extracted text can hold an entry's fields in another order than the file.
    """
    raw: list[str] = []
    for pattern in patterns:
        if rg_safe(pattern):
            raw.append(pattern)
            continue
        try:
            texts = _required_text(_parser.parse(pattern, re.IGNORECASE))
        except (re.error, RecursionError):
            return None
        if texts is None:
            return None
        raw += map(re.escape, texts)
    return raw


_MIN_TEXT = 2  # shorter text is on nearly every line


def _required_text(parsed: Iterable[tuple[Any, Any]]) -> Optional[list[str]]:
    """Texts of which every match contains at least one, or None if unknown."""
    options: list[list[str]] = []
    run = ""
    for op, value in [*parsed, (None, None)]:
        # Only characters that JSON writes as themselves.
        if op is _parser.LITERAL and " " <= chr(value) <= "~" and chr(value) not in '"\\/':
            run += chr(value)
            continue
        if len(run) >= _MIN_TEXT:
            options.append([run])
        run = ""
        inner: Optional[list[str]] = None
        if op is _parser.BRANCH:
            branches = [_required_text(branch) for branch in value[1]]
            if all(branches):
                inner = [text for branch in branches for text in branch or ()]
        elif op is _parser.SUBPATTERN:
            inner = _required_text(value[3])
        elif op is _parser.ATOMIC_GROUP:
            inner = _required_text(value)
        elif op in (_parser.MAX_REPEAT, _parser.MIN_REPEAT, _parser.POSSESSIVE_REPEAT):
            inner = _required_text(value[2]) if value[0] else None
        if inner:
            options.append(inner)
    # The longest text is the likeliest to be rare.
    return max(options, key=lambda texts: min(map(len, texts)), default=None)


@lru_cache(maxsize=1)
def _rg_path() -> Optional[str]:
    return shutil.which("rg")


# Cumulative argv chars of file paths per rg invocation. Linux ARG_MAX is ~2 MB;
# this leaves generous headroom for the command itself and the environment.
_ARGV_BUDGET = 400_000

# Decoded bytes handed to rg per write when a damaged rollout is piped in.
_PIPE_CHUNK = 1 << 17

_SCAN_LIMIT = 300.0  # seconds one rg run may take


class RgScanner:
    """File-level prefilter via ripgrep over raw JSONL bytes.

    One logical scan may fan out over several rg invocations (file lists are
    passed as argv, batched under _ARGV_BUDGET — rg has no --files-from). Exit
    code 0/1 = matched/none; anything else raises ScannerError (a pattern the
    rust regex engine rejects, or an I/O failure mid-scan whose partial output
    can't be trusted as a superset).

    Compressed rollouts go through `rg --search-zip`, which runs the `zstd`
    program. Without it rg searches the compressed bytes and reports "no match",
    so a missing `zstd` is an error here. rg names the files that fail to unpack;
    what is readable of each is decoded here and searched on its own.
    """

    def __init__(self, rg: str) -> None:
        self._rg = rg

    def files_with_match(
        self, patterns: Sequence[str], files: Sequence[Path]
    ) -> set[Path]:
        return set(self._run(["--files-with-matches"], patterns, files))

    def lines_with_match(
        self, patterns: Sequence[str], files: Sequence[Path]
    ) -> dict[Path, list[int]]:
        """{file: byte offset of each matching line} — one offset per line.

        `--max-columns 1` drops the line text from rg's output: transcript lines
        run to megabytes, and only the offset is needed. rg still matches, no
        matter how large the line is; `--byte-offset` without `--only-matching`
        reports the line's start, which is where the parser seeks.
        """
        flags = ["--byte-offset", "--no-heading", "--with-filename", "--max-columns", "1"]
        return self._run(flags, patterns, files)

    def _run(
        self, flags: list[str], patterns: Sequence[str], files: Sequence[Path]
    ) -> dict[Path, list[int]]:
        """{file: offsets rg printed for it, if `flags` ask for any}, for files that match."""
        if not files or not patterns:
            return {}

        # --text: otherwise one NUL byte makes rg stop at the file's first match
        # and print a sentence in place of the offsets.
        command = [
            self._rg, *flags, "--threads", str(work.SCAN_THREADS),
            "--null", "--text", "--ignore-case", "--no-config",
        ]
        for p in patterns:
            command += ["--regexp", p]

        # Asked of the disk, not the name: a rollout may have switched between plain
        # and compressed since it was listed, and rg fails a batch over a missing file.
        # Several listed paths can lead to one file, which rg must be given once.
        listed: dict[str, list[Path]] = {}
        for f in dict.fromkeys(files):
            listed.setdefault(str(stored_at(f)), []).append(f)
        plain = [name for name in listed if not is_compressed(Path(name))]
        compressed = [name for name in listed if is_compressed(Path(name))]

        found: dict[Path, list[int]] = {}

        def keep(rows: Iterable[tuple[str, int | None]]) -> None:
            for name, offset in rows:
                for f in listed.get(name, ()):
                    offsets = found.setdefault(f, [])
                    if offset is not None:
                        offsets.append(offset)

        if compressed:
            _require_zstd()
            # A rejected pattern exits like a damaged file, so rule it out first.
            code, _, _ = self._call([*command, "--", "-"])
            if code not in (0, 1):
                raise ScannerError(f"rg exited {code}")
        for batch in _batches(plain):
            code, output, _ = self._call([*command, "--", *batch])
            if code not in (0, 1):
                raise ScannerError(f"rg exited {code}")
            keep(_rows(output))
        for batch in _batches(compressed):
            code, output, errors = self._call([*command, "--search-zip", "--", *batch])
            failed = _failed_files(errors, batch) if code == 2 else set()
            if code not in (0, 1) and not failed:
                raise ScannerError(f"rg exited {code}")
            keep(row for row in _rows(output) if row[0] not in failed)
            for name in failed:
                output = self._search_readable_part([*command, "--", "-"], Path(name))
                keep((name, offset) for _, offset in _rows(output))
        return found

    @staticmethod
    def _call(command: list[str]) -> tuple[int, str, str]:
        """rg's exit status, output and errors, with nothing on its stdin.

        The errors can quote the patterns, so they must not be logged.
        """
        deadline = time.monotonic() + _SCAN_LIMIT
        try:
            rg = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            )
        except OSError as e:
            raise ScannerError(str(e))
        with rg:
            try:
                while True:
                    work.check()
                    try:
                        output, errors = rg.communicate(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() > deadline:
                            raise ScannerError("rg took too long") from None
            except BaseException:
                rg.kill()
                raise
        return rg.returncode, os.fsdecode(output), os.fsdecode(errors)

    @staticmethod
    def _search_readable_part(command: list[str], path: Path) -> str:
        """rg's output for one rollout, decoded here as far as it can be."""
        try:
            # rg's output goes to a file so that neither side can block the other.
            with open_rollout(path) as stream, tempfile.TemporaryFile() as output:
                rg = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.DEVNULL
                )
                assert rg.stdin is not None
                try:
                    # read1, so the text before the damage is searched, not discarded.
                    while chunk := stream.read1(_PIPE_CHUNK):  # type: ignore[attr-defined]
                        work.check()
                        rg.stdin.write(chunk)
                except RolloutDamaged:
                    report_damaged(path)
                except BrokenPipeError:
                    pass  # rg stopped at its first match
                except BaseException:
                    rg.kill()
                    raise
                finally:
                    rg.communicate()
                if rg.returncode not in (0, 1):
                    raise ScannerError(f"rg exited {rg.returncode}")
                output.seek(0)
                return os.fsdecode(output.read())
        except FileNotFoundError:
            return ""  # deleted since it was listed
        except OSError as e:
            raise ScannerError(str(e))


def _require_zstd() -> None:
    """Fail the call unless `zstd` runs: a broken one would go as unnoticed as none."""
    try:
        works = subprocess.run(
            ["zstd", "--version"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        works = False
    if not works:
        raise ToolError(ZSTD_NEEDED)


# A filename, then the offset when offsets were asked for. The filename comes first
# because it may hold anything but NUL, line breaks included.
_ROW = re.compile(r"([^\0]*)\0(?:(\d+):[^\n]*\n)?")


def _rows(output: str) -> Iterator[tuple[str, int | None]]:
    for name, offset in _ROW.findall(output):
        yield name, int(offset) if offset else None


def _failed_files(errors: str, batch: Sequence[str]) -> set[str]:
    """The files rg's messages are about; none if any message is about something else."""
    failed = set()
    for message in re.split(r"^rg: ", errors, flags=re.MULTILINE)[1:]:
        name = re.match(r".*?\.jsonl\.zst(?=: )", message, re.DOTALL)
        if name is None:
            return set()
        failed.add(name[0])
    return failed if failed <= set(batch) else set()


def _batches(paths: Sequence[str]) -> Iterator[list[str]]:
    batch: list[str] = []
    size = 0
    for path in paths:
        batch.append(path)
        size += len(path) + 1
        if size >= _ARGV_BUDGET:
            yield batch
            batch, size = [], 0
    if batch:
        yield batch


class PyScanner:
    """Streaming line-regex fallback when rg is unavailable.

    Same raw-byte semantics as RgScanner (superset for rg-safe patterns).
    Parses nothing, retains nothing — one line in memory at a time. A file
    that vanished between listing and opening is skipped (a gone file can't
    be parsed later either, so "no match" is consistent); any other open/read
    failure raises ScannerError so the caller falls back to scan-all instead
    of silently under-selecting.
    """

    def files_with_match(
        self, patterns: Sequence[str], files: Sequence[Path]
    ) -> set[Path]:
        try:
            compiled = [re.compile(p, re.IGNORECASE) for p in patterns]
        except re.error as e:
            raise ScannerError("pattern failed to compile") from e
        hits: set[Path] = set()
        for f in files:
            try:
                with open_rollout(f) as fh:
                    for raw in fh:
                        work.check()
                        line = raw.decode("utf-8", errors="replace")
                        if any(rx.search(line) for rx in compiled):
                            hits.add(f)
                            break
            except FileNotFoundError:
                continue
            except RolloutDamaged:
                report_damaged(f)
            except OSError as e:
                raise ScannerError(str(e))
        return hits


def make_scanner() -> Scanner:
    """rg when it's on PATH (it ships with Claude Code, so it always should be),
    the streaming Python fallback otherwise."""
    rg = _rg_path()
    return RgScanner(rg) if rg else PyScanner()
