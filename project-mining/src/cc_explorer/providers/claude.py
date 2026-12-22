"""Claude Code filesystem provider."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

from .._claude_paths import (
    _canonicalize_path,
    _get_projects_dir,
    _get_worktree_paths,
    _sanitize_path,
    encodes,
)
from .._project_visibility import is_hidden_path
from ..models import TranscriptEntry
from ..parser import (
    directory_names,
    dispatch_worktree_name,
    first_timestamp,
    load_conversations,
    load_entries_at,
    load_transcript,
    transcripts_naming_cwd,
    with_agents,
)
from ..utils import PrefixId, SharedScan, same_id
from .base import Harness, ProviderSession


_Names = dict[Path, tuple[set[str], set[str]]]
_names: SharedScan[_Names] = SharedScan()
_agents: SharedScan[list[tuple[str, str]]] = SharedScan()


def _stored_names() -> _Names:
    """`directory_names` of every project directory on disk now."""
    root = _get_projects_dir()

    def scan() -> _Names:
        try:
            directories = [d for d in root.iterdir() if d.is_dir()]
        except OSError:
            return {}
        return {directory: directory_names(directory) for directory in directories}

    return _names.get(root, scan)


def _stored_agents() -> list[tuple[str, str]]:
    """(transcript filename, session id) of every subagent on disk now."""

    def scan() -> list[tuple[str, str]]:
        return [
            (name, session_id)
            for directory, (_, folders) in _stored_names().items()
            for session_id in folders
            for _, _, names in os.walk(directory / session_id / "subagents")
            for name in names
            if name.startswith("agent-") and name.endswith(".jsonl")
        ]

    return _agents.get(_get_projects_dir(), scan)


def _project_of(directory: Path) -> tuple[str, str | None] | None:
    """(project, worktree name) of a transcript directory; None when it has no
    readable path to say, or is hidden from cc-explorer."""
    from ..corpus import _cwd_from_transcripts, _repo_root_from_worktree_path

    cwd = _cwd_from_transcripts(transcripts_naming_cwd(directory))
    if not cwd:
        return None
    canonical = _canonicalize_path(cwd)
    worktrees = _get_worktree_paths(canonical)
    if worktrees:
        project = _canonicalize_path(worktrees[0])
        # An imported transcript records where it came from, so the directory's
        # own name says which worktree this is, when git still knows it.
        checkout = next(
            (w for w in worktrees if encodes(directory.name, w)),
            max(
                (w for w in worktrees if Path(canonical).is_relative_to(w)),
                key=len,
                default=worktrees[0],
            ),
        )
        worktree = (
            dispatch_worktree_name(directory.name, project)
            if checkout == worktrees[0]
            else Path(checkout).name
        )
    else:
        checkout = canonical
        recovered = _repo_root_from_worktree_path(canonical)
        project = _canonicalize_path(recovered) if recovered else canonical
        worktree = Path(canonical).name if recovered else None
    if any(map(is_hidden_path, {cwd, checkout, project})):
        return None
    # An encoded name that is neither this path's nor inside the project belongs to
    # somewhere none of its transcripts mention, which may be a hidden place.
    name = directory.name
    if name.startswith("-") and not (
        encodes(name, cwd) or encodes(name, checkout) or name.startswith(f"{_sanitize_path(project)}-")
    ):
        return None
    return project, worktree


def _directories_of(projects: Sequence[str]) -> Callable[[Path], tuple[str, str | None] | None]:
    """Says which of these projects a transcript directory is named for, and which
    of its worktrees. Its transcripts may have been imported and say otherwise."""
    checkouts: list[tuple[str, str, str | None]] = []
    for project in projects:
        worktrees = _get_worktree_paths(project)
        if any(map(is_hidden_path, (project, *worktrees[:1]))):
            continue
        checkouts.append((project, project, None))
        checkouts += [
            (path, project, Path(path).name)
            for path in worktrees[1:]
            if not is_hidden_path(path)
        ]

    def owner(directory: Path) -> tuple[str, str | None] | None:
        return next(
            ((project, worktree) for path, project, worktree in checkouts
             if encodes(directory.name, path)),
            None,
        )

    return owner


class ClaudeProvider:
    harness = Harness.claude

    def discover_sessions(
        self, projects: Sequence[str] | None = None
    ) -> list[ProviderSession]:
        refs: list[ProviderSession] = []
        for project in projects or ():
            for session_id, conversation in load_conversations(project).items():
                refs.extend(ProviderSession(
                    session_id=(session_id if isinstance(session_id, PrefixId)
                                else PrefixId(session_id)),
                    paths=(copy.path,),
                    project_path=project,
                    worktree=copy.worktree,
                    harness=self.harness,
                ) for copy in (conversation, *conversation.copies))
        return refs + self._copies_elsewhere(refs)

    def _copies_elsewhere(self, listed: Sequence[ProviderSession]) -> list[ProviderSession]:
        """Copies of listed sessions in directories the listing did not cover:
        another project's, or one that isn't named for a project."""
        wanted = {ref.session_id.full for ref in listed}
        covered = {ref.path for ref in listed}
        if not wanted:
            return []
        refs: list[ProviderSession] = []
        for directory, (transcripts, folders) in _stored_names().items():
            here = {
                name for name in wanted & (transcripts | folders)
                if directory / f"{name}.jsonl" not in covered
            }
            here = (here & transcripts) | with_agents(directory, here - transcripts)
            if here and (owner := _project_of(directory)):
                refs += self._in_directory(directory, here, owner)
        return refs

    def _in_directory(
        self, directory: Path, sessions: Iterable[str], owner: tuple[str, str | None]
    ) -> list[ProviderSession]:
        return [
            ProviderSession(
                session_id=PrefixId(session_id),
                paths=(directory / f"{session_id}.jsonl",),
                project_path=owner[0],
                worktree=owner[1],
                harness=self.harness,
            )
            for session_id in sorted(sessions)
        ]

    def find_sessions(
        self, ids: Sequence[str], selected: Sequence[str] = ()
    ) -> list[ProviderSession]:
        refs: list[ProviderSession] = []
        with_transcript: set[str] = set()
        selected_owner = _directories_of(selected)
        for directory, names in _stored_names().items():
            transcripts, folders = (
                {name for name in group if any(same_id(name, wanted) for wanted in ids)}
                for group in names
            )
            agents_only = with_agents(directory, folders - transcripts)
            if not (transcripts or agents_only):
                continue
            owner = selected_owner(directory) or _project_of(directory)
            if not owner:
                continue
            with_transcript |= transcripts
            refs += self._in_directory(directory, transcripts | agents_only, owner)
        return [ref for ref in refs if ref.session_id.full in with_transcript]

    def sessions_running(self, agent_ids: Sequence[str]) -> list[str]:
        """Ids of the sessions holding a subagent with one of these ids or prefixes."""
        prefixes = tuple(f"agent-{agent_id}" for agent_id in agent_ids)
        if not prefixes:
            return []
        return sorted({session for name, session in _stored_agents() if name.startswith(prefixes)})

    def load_transcript(self, paths: Sequence[Path]) -> list[TranscriptEntry]:
        return load_transcript(paths[-1]) if paths else []

    def load_entries_at(
        self, paths: Sequence[Path], offsets: Mapping[Path, Sequence[int]]
    ) -> list[TranscriptEntry]:
        if not paths or not offsets.get(paths[-1]):
            return []
        return load_entries_at(paths[-1], offsets[paths[-1]])

    def first_timestamp(self, paths: Sequence[Path]) -> datetime | None:
        return first_timestamp(paths[-1]) if paths else None


    def discover_usage(self, selectors=None):
        from .claude_usage import discover
        return discover(selectors)

    def load_usage(self, session: ProviderSession, snapshots=None):
        from .claude_usage import load
        return load(session, snapshots)
