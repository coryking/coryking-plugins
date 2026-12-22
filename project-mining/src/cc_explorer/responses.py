"""Pydantic response models for cc-explorer MCP tools.

FastMCP auto-generates output schemas from return type annotations.
These models ARE the output documentation — field names, types, and
descriptions appear in the tool schema the agent sees.

Conversation text in chats arrays uses pipe-delimited entry line format:
  turn_id|timestamp|role|full_length|display
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Sequence

from pydantic import BaseModel, ConfigDict, Field

from . import coverage
from .formatting import format_entry_line, format_session_date, render_trace
from .providers import Harness
from .records import (
    MAX_EXAMPLES_PER_PATTERN,
    Found,
    ProjectRecords,
    SearchRecords,
    found_nowhere,
    one_copy_each,
)
from .resolve import NotHere
from .utils import PrefixId, smart_truncate

if TYPE_CHECKING:
    from .failures import FailureSurvey
    from .models import TranscriptStats
    from .search import MatchHit, SessionInfo
    from .subagents import SubagentInfo


_LONG_AGO = datetime.min.replace(tzinfo=timezone.utc)


def _note_projects_without_chats(found: Sequence[Found[Any]]) -> None:
    """A misspelled project must not read as one where nothing matched."""
    for project in found_nowhere([machine.records.without_chats for machine in found]):
        coverage.note(
            f"No chats were found for project {project!r}, so nothing was searched for it.",
            logged=False,
        )


def _first_copy_each(found: Sequence[Found[Any]], held: Callable[[Any], dict[str, Any]]) -> dict[str, Any]:
    """What the machines found by full id, each from the first that has it."""
    return {
        full: item.model_copy(update={"host": machine.host})
        for machine in reversed(found)
        for full, item in held(machine.records).items()
    }


class SparseModel(BaseModel):
    """Base for response models — omits None values in serialization."""

    model_config = ConfigDict(populate_by_name=True)

    def model_dump(self, **kwargs):
        kwargs.setdefault("exclude_none", True)
        return super().model_dump(**kwargs)

    def model_dump_json(self, **kwargs):
        kwargs.setdefault("exclude_none", True)
        return super().model_dump_json(**kwargs)


# =============================================================================
# Shared sub-models
# =============================================================================


class SessionSummary(SparseModel):
    """Summary of a single conversation session."""

    identity: str | None = Field(default=None, description="Full harness-qualified accounting identity; avoids ambiguous UUID prefixes.")
    session: PrefixId = Field(description="Session identifier — pass this back as the `session` param to other tools.")
    harness: Harness = Field(description="Harness that wrote this transcript: claude or codex.")
    project: str | None = Field(default=None, description="Project this session belongs to — pass to the `projects` param to scope other tools to it. Useful when results span projects.")
    host: str | None = Field(default=None, description="Machine this came from. Absent for the one answering.")
    date: datetime | None = Field(default=None, description="Timestamp of first message.")
    last_active: datetime | None = Field(default=None, description="Timestamp of last message.")
    title: str | None = Field(default=None, description="Auto-generated title from first human message.")
    worktree: str | None = Field(
        default=None,
        description="Git worktree name this session lived in. Absent for the main worktree; present (e.g. 'happy-lehmann') for linked worktrees, which includes Claude Desktop dispatched sessions under `.claude-worktrees/`. Labeled sessions are often programmatically dispatched rather than interactively typed — calibrate signal accordingly.",
    )
    messages: int = Field(description="Total message count (human + assistant turns). Teammate DMs (agent-team orchestration) ARE counted here but NOT in `user_turns`, so a team-worker session legitimately shows user_turns=0 with a high message_count — check `team` to tell that apart from autonomous fan-out.")
    user_turns: int = Field(description="Human prompts — how many times the user actually spoke. A small number against many agents or messages flags a single prompt that fanned out into a long autonomous run. EXCLUDES teammate-injected turns (agent-team orchestration DMs, see `team`) AND interrupt sentinels (mid-turn esc, not a prompt): in a worker session most user-role turns are peer/orchestrator DMs, not human attention, so they don't count here. Aligned with the activity timeline's human_turns.")
    team: str | None = Field(default=None, description="Agent-team name (teamName) when this session is a team worker, else absent. Its user-role turns are mostly teammate-injected (orchestration), not human-typed — see `user_turns`.")
    team_role: str | None = Field(default=None, description="This worker's role in the team (agentName), e.g. 'reviewer-3'. Absent outside agent-team sessions.")
    agents: int = Field(description="Subagents dispatched directly by the parent transcript (Task/Agent/TaskCreate blocks). Top-down view — does NOT count workflow-orchestrated agents.")
    agents_present: int = Field(description="Full discovered subagent population — direct dispatches plus on-disk orphans (notably workflow-orchestrated agents). Matches list_session_agents' total_agents. When this exceeds `agents`, the session ran workflows. The min_agents filter matches on this number.")
    context_tokens: int = Field(description="Lightweight last observed request input estimate; not exact context occupancy. Use get_usage_report for consumption accounting.")
    compactions: int | None = Field(
        default=None,
        description="Context compactions detected in this session (a >30% drop from peak input tokens). Absent when there were none. A nonzero count means the early conversation was summarized away: the session can no longer quote its own beginning, so anything it says about how it started is reconstruction, not recall — verify that part against the transcript rather than asking the session.",
    )
    output_tokens: int = Field(description="Lightweight sum of browsing assistant-record output; may include streaming fragments. Use get_usage_report for reconciled execution consumption.")
    tools: int = Field(description="Total tool_use invocations.")
    is_current: bool | None = Field(
        default=None,
        description="True for the calling conversation itself — the session you are reading this from. Absent for every other session. Use it to skip yourself.",
    )
    is_conversion_artifact: bool | None = Field(
        default=None,
        description="True when this session is a conversion artifact — copied here via convert_session, not an original conversation. Its content duplicates the source transcript. Remove with delete_conversions (converted sessions are managed manually). Absent for normal sessions.",
    )

    @classmethod
    def from_session_info(cls, s: SessionInfo, is_current: bool = False) -> SessionSummary:
        return cls(
            session=s.session_id,
            identity=f"{s.harness.value}:{s.session_id.full}",
            harness=s.harness,
            project=s.project_path,
            date=s.first_timestamp,
            last_active=s.last_timestamp,
            title=s.title,
            worktree=s.worktree,
            messages=s.message_count,
            user_turns=s.user_turns,
            team=s.team,
            team_role=s.team_role,
            agents=s.stats.agent_count,
            agents_present=s.agents_present,
            context_tokens=s.stats.context_tokens,
            compactions=s.stats.compaction_count or None,
            output_tokens=s.stats.output_tokens,
            tools=s.stats.tool_use_count,
            is_current=is_current or None,
            is_conversion_artifact=s.is_conversion_artifact or None,
        )


# =============================================================================
# list_projects
# =============================================================================


class ProjectSummary(SparseModel):
    """One logical project on disk, pooled across its git worktrees."""

    path: str = Field(description="Canonical project path (git repo root) — pass to the `projects` param of other tools to scope to it.")
    name: str = Field(description="Project basename, for display.")
    sessions: int = Field(description="Number of conversation transcripts, summed across the project's worktrees.")
    last_active: datetime | None = Field(default=None, description="Most recent transcript modification time.")
    host: str | None = Field(default=None, description="The only machine with chats from this project, when that is not the one answering.")


class ProjectListResponse(SparseModel):
    """Every project cc-explorer can see, worktrees flattened into one entry each."""

    total: int = Field(description="Number of projects returned.")
    projects: list[ProjectSummary] = Field(description="Projects, most recently active first.")

    @classmethod
    def combine(
        cls, found: Sequence[Found[ProjectRecords]], arguments: dict[str, Any]
    ) -> ProjectListResponse:
        chats: dict[str, set[str]] = {}
        active: dict[str, list[datetime]] = {}
        hosts: dict[str, list[str | None]] = {}
        for machine in found:
            for project in machine.records.projects:
                chats.setdefault(project.path, set()).update(project.chats)
                hosts.setdefault(project.path, []).append(machine.host)
                active.setdefault(project.path, [])
                if project.last_active:
                    active[project.path].append(project.last_active)
        projects = [
            ProjectSummary(
                path=path,
                name=Path(path).name,
                sessions=len(ids),
                last_active=max(active[path], default=None),
                host=hosts[path][0] if len(hosts[path]) == 1 else None,
            )
            for path, ids in chats.items()
        ]
        projects.sort(key=lambda p: p.last_active or _LONG_AGO, reverse=True)
        return cls(total=len(projects), projects=projects)


# =============================================================================
# list_project_sessions
# =============================================================================


class SessionRecords(BaseModel):
    """One machine's sessions, for `SessionListResponse.combine`."""

    sessions: list[SessionSummary]
    without_chats: list[str] = []

    @classmethod
    def of(
        cls,
        sessions: Sequence[SessionInfo],
        current_session: str | None = None,
        without_chats: Sequence[str] = (),
    ) -> SessionRecords:
        return cls(
            sessions=[
                SessionSummary.from_session_info(
                    s, is_current=current_session is not None and s.session_id == current_session
                )
                for s in sessions
            ],
            without_chats=list(without_chats),
        )


class SessionListResponse(SparseModel):
    """List of sessions with stats."""

    total: int = Field(description="Number of sessions returned.")
    sessions: list[SessionSummary] = Field(description="Session summaries, most recent first.")

    @classmethod
    def combine(
        cls, found: Sequence[Found[SessionRecords]], arguments: dict[str, Any]
    ) -> SessionListResponse:
        _note_projects_without_chats(found)
        best: dict[str, SessionSummary] = {}
        for machine in found:
            for session in machine.records.sessions:
                held = best.get(session.identity or "")
                if held is None or (session.last_active or _LONG_AGO) > (held.last_active or _LONG_AGO):
                    best[session.identity or ""] = session.model_copy(update={
                        "host": machine.host,
                        # Only its own machine knows which session is asking.
                        "is_current": session.is_current or (held.is_current if held else None),
                    })
        sessions = sorted(best.values(), key=lambda s: s.date or _LONG_AGO, reverse=True)
        return cls(total=len(sessions), sessions=sessions)


# =============================================================================
# search_projects
# =============================================================================


class SearchHitExample(SparseModel):
    """One example hit for a pattern, tagged with where it lives.

    `project` and `agent` are what make a cross-project, subagent-aware search
    actionable: they tell you which project to switch to and whether the hit was
    inside a subagent body — so you can follow up with `grep_session` (scoped to
    that project) or `get_agent_detail`.
    """

    project: str = Field(description="Project the hit lives in — pass to the `projects` param of other tools to scope to it.")
    harness: Harness = Field(description="Harness that wrote the matching transcript.")
    session: PrefixId = Field(description="Session containing the hit.")
    host: str | None = Field(default=None, description="Machine this came from. Absent for the one answering.")
    date: str | None = Field(default=None, description="When the message shown was sent (YYYY-MM-DD).")
    agent: PrefixId | None = Field(
        default=None,
        description="Subagent body the hit was in, if any. Absent for the main transcript.",
    )
    excerpt: str = Field(description="The session's most recent match, centered on the hit.")


class PatternMatch(SparseModel):
    """Results for a single search pattern across every searched project."""

    pattern: str = Field(description="The regex pattern that was searched.")
    hits: int = Field(description="Total match count across all projects/sessions.")
    projects: int = Field(description="Number of distinct projects containing matches.")
    sessions: int = Field(description="Number of sessions containing matches.")
    examples: list[SearchHitExample] | None = Field(
        default=None,
        description="Example hits (project/session/agent tagged), spread across projects, capped to avoid token bloat.",
    )


class SearchProjectsResponse(SparseModel):
    """Pattern-centric search results across one or more projects.

    Summary first: `total_hits` / `projects_searched` up top, then patterns
    sorted by hit count, each carrying the projects + sessions it landed in.
    This is the cross-project recall surface (#21): omit `projects` to search
    everything and find which project a remembered conversation lives in.
    """

    total_hits: int = Field(description="Total matches across all patterns and projects.")
    projects_searched: int = Field(description="How many projects were searched.")
    matches: list[PatternMatch] = Field(
        description="Patterns with hits, sorted by hit count descending. Zero-hit patterns omitted."
    )
    excluded_current_session: PrefixId | None = Field(
        default=None,
        description="The calling conversation was excluded from this search (it would otherwise match itself). Absent when nothing was excluded. Pass include_current_session=true to search it too.",
    )

    @classmethod
    def combine(
        cls, found: Sequence[Found[SearchRecords]], arguments: dict[str, Any]
    ) -> SearchProjectsResponse:
        """Total, rank and cut the matches of every machine, once."""
        _note_projects_without_chats(found)
        caller = next((m.records.caller for m in found if m.records.caller), None)
        excluded = any(m.records.excluded_caller for m in found)
        matches: list[PatternMatch] = []
        for pattern in dict.fromkeys(p for machine in found for p in machine.records.patterns):
            chats = one_copy_each(found, pattern)
            if caller:  # another machine may hold a copy of the session asking
                others = [held for held in chats if held[1].session != caller]
                excluded |= len(others) < len(chats)
                chats = others
            if not chats:
                continue
            # Hottest sessions first; examples capped to bound tokens.
            chats.sort(key=lambda held: held[1].count, reverse=True)
            examples = [
                SearchHitExample(
                    project=chat.project,
                    harness=Harness(chat.harness),
                    session=PrefixId(chat.session),
                    host=host,
                    date=format_session_date(chat.example_at) or None,
                    agent=PrefixId(chat.agent) if chat.agent else None,
                    excerpt=chat.example,
                )
                for host, chat in chats
                if chat.example
            ][:MAX_EXAMPLES_PER_PATTERN]
            matches.append(
                PatternMatch(
                    pattern=pattern,
                    hits=sum(chat.count for _, chat in chats),
                    projects=len({chat.project for _, chat in chats if chat.project}),
                    sessions=len(chats),
                    examples=examples or None,
                )
            )
        matches.sort(key=lambda m: m.hits, reverse=True)
        return cls(
            total_hits=sum(m.hits for m in matches),
            projects_searched=len({p for machine in found for p in machine.records.projects}),
            matches=matches,
            excluded_current_session=PrefixId(caller) if caller and excluded else None,
        )



class MatchBlock(SparseModel):
    """A single match with surrounding context turns.

    `before` and `after` are context turns (pipe-delimited entry lines) on
    either side of the match. `match` is the matching entry itself, rendered
    with a centered excerpt when truncated. The shared output budget may shorten
    it further; follow its turn id with read_turn for the complete source.
    """

    agent: PrefixId | None = Field(
        default=None,
        description="Subagent body this match came from (a `subagents/agent-*.jsonl` transcript). Absent when the match is in the main session transcript. Pass it to get_agent_detail to inspect that agent.",
    )
    copy_path: str | None = Field(
        default=None,
        description="Set when this match is only in another copy of the transcript, a separate history from the one browse_session shows for the id. Pass it to browse_session as `session` to read that copy.",
    )
    before: list[str] = Field(
        default_factory=list,
        description="Context turns before the match (pipe-delimited entry lines).",
    )
    match: str = Field(
        description="The matching entry (pipe-delimited entry line). Initially centered on the hit; the shared excerpt budget may shorten it further. The full_length field retains the original entry length.",
    )
    after: list[str] = Field(
        default_factory=list,
        description="Context turns after the match (pipe-delimited entry lines).",
    )

    @property
    def excerpt_chars(self) -> int:
        """Rendered line characters, excluding JSON framing and metadata."""
        return sum(map(len, self.before)) + len(self.match) + sum(map(len, self.after))

    def bound_match(self, max_chars: int) -> MatchBlock | None:
        """Keep a source locator from an oversized first block when it fits.

        Context is dropped first. Further shortening changes only the display
        field; turn id, timestamp, role and original full_length stay intact.
        A budget too small for that prefix cannot carry an actionable excerpt.
        """
        if max_chars <= 0:
            return None
        line = self.match
        if len(line) > max_chars:
            fields = line.split("|", 4)
            if len(fields) != 5:
                return None
            prefix = "|".join(fields[:4]) + "|"
            available = max_chars - len(prefix)
            if available < 0:
                return None
            display = (
                smart_truncate(fields[4], available)
                if available >= 3 else "." * available
            )
            line = prefix + display
        return self.model_copy(update={"before": [], "match": line, "after": []})


class GrepPatternResult(SparseModel):
    """Per-pattern results within a single session.

    Mirrors `search_projects`'s per-pattern shape so you can see at a glance
    which terms landed (`hits`) and which were dead weight. The actual context
    blocks live in `matches`.
    """

    pattern: str = Field(description="The regex pattern that was searched.")
    hits: int = Field(description="Total matches in this session for this pattern.")
    showing: int = Field(description="Number of match blocks returned after limit and the shared excerpt budget.")
    overflow: str | None = Field(
        default=None,
        description="Hint when limits or the shared excerpt budget omitted blocks or shortened excerpts — narrow this pattern or use read_turn.",
    )
    matches: list[MatchBlock] = Field(
        default_factory=list,
        description="Match blocks in chronological order. Empty list for zero-hit patterns.",
    )


class GrepSessionResponse(SparseModel):
    """Matches for one or more patterns within a single session.

    Pattern-centric: each input pattern gets its own hit count and match list,
    so you can tell which terms are productive without re-running. Zero-hit
    patterns are kept in the response (with `hits: 0`) so you see them as
    dead weight rather than guessing why they're missing.
    """

    output_truncated: bool | None = Field(
        default=None,
        description="True when the shared excerpt-character budget omitted blocks or shortened context/display. Hit counts remain complete. Budget counts before/match/after string characters, excluding JSON framing and metadata.",
    )
    session: PrefixId = Field(description="Session identifier.")
    harness: Harness = Field(description="Harness that wrote this transcript.")
    host: str | None = Field(default=None, description="Machine this came from. Absent for the one answering.")
    project: str | None = Field(
        default=None,
        description="Project this session belongs to. Present when the session was located across projects.",
    )
    worktree: str | None = Field(
        default=None,
        description="Git worktree name this session lived in, if not the main one. Labeled sessions are often dispatch-driven rather than interactively typed.",
    )
    patterns: list[GrepPatternResult] = Field(
        description="Per-pattern results, sorted by hit count descending.",
    )

    @property
    def excerpt_chars(self) -> int:
        return sum(block.excerpt_chars for pattern in self.patterns for block in pattern.matches)

    def bound_excerpts(self, max_chars: int) -> GrepSessionResponse:
        """Mutate and return self with at most max_chars of excerpt strings.

        The budget spans every pattern; metadata and JSON framing are excluded.
        Preserve full hit counts and input ordering. If the first available
        block is oversized, keep its match locator with shortened display when
        possible; subsequent oversized blocks are omitted.
        """
        if max_chars < 0:
            raise ValueError("max_chars must be non-negative")
        remaining = max_chars
        have_excerpt = False
        for pattern in self.patterns:
            kept: list[MatchBlock] = []
            reduced = False
            for block in pattern.matches:
                if remaining > 0 and block.excerpt_chars <= remaining:
                    kept.append(block)
                    remaining -= block.excerpt_chars
                    have_excerpt = True
                    continue
                reduced = True
                if not have_excerpt and remaining > 0:
                    bounded = block.bound_match(remaining)
                    if bounded is not None:
                        kept.append(bounded)
                        remaining -= bounded.excerpt_chars
                        have_excerpt = True
            pattern.matches = kept
            pattern.showing = len(kept)
            if reduced:
                pattern.overflow = "excerpt budget reached; narrow this pattern or use read_turn for specific entries"
                self.output_truncated = True
        return self

    @classmethod
    def from_pattern_results(
        cls,
        session_id: str,
        results: list[tuple[str, list[MatchHit], int]],
        truncate: int,
        hide: frozenset[str] = frozenset(),
        worktree: str | None = None,
        project: str | None = None,
        harness: Harness = Harness.claude,
    ) -> GrepSessionResponse:
        """Build response from a list of (pattern, matches, total_hits) tuples."""

        pattern_results: list[GrepPatternResult] = []
        for pattern, matches, total in results:
            compiled = re.compile(pattern, re.IGNORECASE)
            match_blocks: list[MatchBlock] = []
            for match in matches:
                before = [
                    format_entry_line(e, truncate=truncate, hide=hide)
                    for e in match.context_before
                ]
                match_line = format_entry_line(
                    match.entry, truncate=truncate, hide=hide, center_pattern=compiled
                )
                after = [
                    format_entry_line(e, truncate=truncate, hide=hide)
                    for e in match.context_after
                ]
                match_blocks.append(
                    MatchBlock(
                        agent=match.agent_id,
                        copy_path=str(match.copy) if match.copy else None,
                        before=before,
                        match=match_line,
                        after=after,
                    )
                )

            overflow = None
            if len(matches) < total:
                overflow = "narrow this pattern or use read_turn for specific entries"

            pattern_results.append(
                GrepPatternResult(
                    pattern=pattern,
                    hits=total,
                    showing=len(matches),
                    overflow=overflow,
                    matches=match_blocks,
                )
            )

        pattern_results.sort(key=lambda p: p.hits, reverse=True)
        return cls(
            session=PrefixId(session_id),
            harness=harness,
            project=project,
            worktree=worktree,
            patterns=pattern_results,
        )


class GrepRecords(BaseModel):
    """One machine's matches in the requested sessions, before any size limit."""

    sessions: dict[str, GrepSessionResponse]  # by full session id
    not_found: list[str]


class GrepSessionsResponse(SparseModel):
    """Pattern matches across multiple sessions in a single call.

    The fan-out version of `grep_session`: same per-pattern shape per session,
    but you pass N sessions and N patterns and get back one entry per session
    that had at least one hit. Sessions with zero matches across all patterns
    are omitted (intentionally — `not_found` is the way to distinguish a typo
    from an empty result).
    """

    output_truncated: bool | None = Field(
        default=None,
        description="True when the shared excerpt-character budget shortened or omitted excerpts across sessions. Session identities and hit counts remain complete. Budget counts before/match/after string characters, excluding JSON framing and metadata.",
    )
    sessions: list[GrepSessionResponse] = Field(
        description="Per-session results, in the order the caller passed them. Only sessions with at least one match across the given patterns are included.",
    )
    not_found: list[str] | None = Field(
        default=None,
        description="Session prefixes the caller passed that did not resolve to any session. Present only when at least one prefix failed to resolve and at least one resolved — when every prefix fails the tool raises ToolError instead.",
    )

    @classmethod
    def combine(
        cls, found: Sequence[Found[GrepRecords]], arguments: dict[str, Any]
    ) -> GrepSessionsResponse:
        requested = [PrefixId(session) for session in arguments["sessions"]]
        missing = found_nowhere([machine.records.not_found for machine in found])
        if len(missing) == len(requested):
            raise NotHere(f"No sessions matched: {', '.join(missing)}")
        sessions = _first_copy_each(found, lambda records: records.sessions)
        order = sorted(
            sessions, key=lambda full: next(i for i, r in enumerate(requested) if r == full)
        )
        return cls(
            sessions=[sessions[full] for full in order], not_found=missing or None
        ).bound_excerpts(
            arguments["max_chars"]
        )

    def bound_excerpts(self, max_chars: int) -> GrepSessionsResponse:
        """Mutate and return self, sharing one excerpt budget across sessions."""
        if max_chars < 0:
            raise ValueError("max_chars must be non-negative")
        remaining = max_chars
        for session in self.sessions:
            session.bound_excerpts(remaining)
            remaining -= session.excerpt_chars
            if session.output_truncated:
                self.output_truncated = True
        return self


# =============================================================================
# read_turn
# =============================================================================


class ReadTurnResponse(SparseModel):
    """A specific moment in a conversation at full fidelity."""

    session: PrefixId | None = Field(default=None, description="Session identifier.")
    harness: Harness | None = Field(default=None, description="Harness that wrote this transcript.")
    project: str | None = Field(
        default=None,
        description="Project this session belongs to. Present when the turn was located across projects.",
    )
    worktree: str | None = Field(
        default=None,
        description="Git worktree name this session lived in, if not the main one.",
    )
    agent: PrefixId | None = Field(
        default=None,
        description="Subagent body this turn lives in (a `subagents/agent-*.jsonl` transcript). Absent when the turn is in the main session transcript.",
    )
    turn: PrefixId = Field(description="Turn identifier.")
    chats: list[str] = Field(
        description="Pipe-delimited entry lines: turn_id|timestamp|role|full_length|display. Full untruncated text unless truncate was set.",
    )

    @classmethod
    def from_entries(
        cls,
        session_info: Optional[SessionInfo],
        turn: str,
        entries: list,
        truncate: int,
        hide: frozenset[str] = frozenset(),
        agent_id: Optional[PrefixId] = None,
    ) -> ReadTurnResponse:

        chats = [format_entry_line(e, truncate=truncate, hide=hide) for e in entries]

        return cls(
            session=PrefixId(session_info.session_id) if session_info else None,
            harness=session_info.harness if session_info else None,
            project=session_info.project_path if session_info else None,
            worktree=session_info.worktree if session_info else None,
            agent=agent_id,
            turn=PrefixId(turn),
            chats=chats,
        )


# =============================================================================
# browse_session
# =============================================================================


class BrowseSessionResponse(SparseModel):
    """First or last N conversation turns from a session."""

    session: PrefixId = Field(description="Session identifier.")
    harness: Harness = Field(description="Harness that wrote this transcript.")
    project: str | None = Field(
        default=None,
        description="Project this session belongs to. Present when the session was located across projects.",
    )
    worktree: str | None = Field(
        default=None,
        description="Git worktree name this session lived in, if not the main one.",
    )
    position: str = Field(description="'head' or 'tail' — which end was read.")
    showing: int = Field(description="Number of turns returned.")
    total_turns: int = Field(description="Total conversation turns in the session.")
    anchor: PrefixId | None = Field(default=None, description="Turn used as anchor, if one was specified.")
    chats: list[str] = Field(
        description="Pipe-delimited entry lines: turn_id|timestamp|role|full_length|display.",
    )

    @classmethod
    def from_entries(
        cls,
        session_id: str,
        position: str,
        entries: list,
        total: int,
        truncate: int,
        anchor: str | None = None,
        hide: frozenset[str] = frozenset(),
        worktree: str | None = None,
        project: str | None = None,
        harness: Harness = Harness.claude,
    ) -> BrowseSessionResponse:
        chats = [format_entry_line(e, truncate=truncate, hide=hide) for e in entries]
        return cls(
            session=PrefixId(session_id),
            harness=harness,
            project=project,
            worktree=worktree,
            position=position,
            showing=len(entries),
            total_turns=total,
            anchor=PrefixId(anchor) if anchor else None,
            chats=chats,
        )


# =============================================================================
# list_session_agents
# =============================================================================


class AgentSummary(SparseModel):
    """Summary of a single subagent spawned during a session."""

    identity: str | None = Field(default=None, description="Full Claude agent accounting identity; use in usage selectors.")
    agent_id: PrefixId = Field(description="Agent identifier.")
    tool_use_id: PrefixId = Field(description="Tool use ID that spawned this agent.")
    source: str = Field(
        description="Whether this agent's record is complete and how it relates to the conversation. 'dispatched' — the conversation requested it and its full run is available. 'dispatch_only' — the conversation requested it but no run is available (rejected, never started, or no longer kept), so result/stats/trace will be missing. 'orphan' — it ran with a full record but the conversation didn't request it directly, typically because a workflow spawned it."
    )
    workflow_run_id: str | None = Field(
        default=None,
        description="The workflow run this agent belongs to; null if it wasn't spawned by a workflow. Agents sharing a value ran in the same workflow.",
    )
    is_conversion_artifact: bool | None = Field(
        default=None,
        description="True when this agent is a CONVERSION ARTIFACT — a session or subagent copied here via convert_session, not a real dispatched run. Its transcript duplicates a real one and is excluded from search. Remove it with delete_conversions. Absent for normal agents.",
    )
    date: datetime | None = Field(default=None, description="Timestamp when agent was spawned.")
    type: str = Field(description="Subagent type (e.g. 'general-purpose', 'Explore').")
    status: str = Field(description="Agent status: completed, error, async_launched, unknown.")
    description: str = Field(description="Short description passed to the agent.")
    input_tokens: int | None = Field(default=None, description="Lightweight browsing input-plus-cache estimate; use get_usage_report for accounting.")
    output_tokens: int | None = Field(default=None, description="Lightweight browsing output estimate; use get_usage_report for reconciled accounting.")
    tools: int | None = Field(default=None, description="Total tool invocations.")
    duration_ms: int | None = Field(default=None, description="Wall-clock duration in milliseconds.")

    @classmethod
    def from_subagent(cls, sa: SubagentInfo) -> AgentSummary:
        return cls(
            identity=f"claude:{sa.agent_id.full}" if sa.agent_id.full else None,
            agent_id=sa.agent_id,
            tool_use_id=sa.tool_use_id,
            source=sa.source,
            workflow_run_id=sa.workflow_run_id,
            is_conversion_artifact=sa.is_conversion_artifact or None,
            date=sa.timestamp,
            type=sa.subagent_type or "",
            status=sa.status,
            description=sa.description or "",
            input_tokens=sa.total_input_tokens,
            output_tokens=sa.output_tokens,
            tools=sa.total_tool_use_count,
            duration_ms=sa.total_duration_ms,
        )


class SessionAgentsResponse(SparseModel):
    """All agents spawned by a specific session."""

    session: PrefixId = Field(description="Session identifier.")
    project: str | None = Field(
        default=None,
        description="Project this session belongs to. Present when located across projects.",
    )
    worktree: str | None = Field(
        default=None,
        description="Git worktree name this session lived in, if not the main one.",
    )
    date: datetime | None = Field(default=None, description="Timestamp of session start.")
    title: str | None = Field(default=None, description="Session title.")
    total_agents: int = Field(description="Number of agents in this session.")
    agents: list[AgentSummary] = Field(description="Agent summaries in chronological order.")

    @classmethod
    def from_session(
        cls,
        target: SessionInfo,
        agents: list[SubagentInfo],
    ) -> SessionAgentsResponse:
        return cls(
            session=target.session_id,
            project=target.project_path,
            worktree=target.worktree,
            date=target.first_timestamp,
            title=target.title,
            total_agents=len(agents),
            agents=[AgentSummary.from_subagent(sa) for sa in agents],
        )


# =============================================================================
# get_agent_detail
# =============================================================================


class OutputFileInfo(SparseModel):
    """Stats about an agent's saved output file."""

    path: str | None = Field(default=None, description="Resolved file path.")
    size_bytes: int = Field(description="File size in bytes.")
    entries: int = Field(description="Number of transcript entries.")
    compactions: int = Field(description="Number of context compaction events detected.")


class AgentDetailResponse(SparseModel):
    """Full detail for a single agent: prompt, result, stats, optional trace."""

    session: PrefixId = Field(description="Parent session identifier.")
    project: str | None = Field(
        default=None,
        description="Project the parent session belongs to. Present when located across projects.",
    )
    worktree: str | None = Field(
        default=None,
        description="Git worktree name the parent session lived in, if not the main one.",
    )
    date: datetime | None = Field(default=None, description="Timestamp of session start.")
    title: str | None = Field(default=None, description="Session title.")
    identity: str | None = Field(default=None, description="Full Claude agent accounting identity; use in usage selectors.")
    agent_id: PrefixId = Field(description="Agent identifier.")
    tool_use_id: PrefixId = Field(description="Tool use ID that spawned this agent.")
    host: str | None = Field(default=None, description="Machine this came from. Absent for the one answering.")
    source: str = Field(
        description="Whether this agent's record is complete and how it relates to the conversation. 'dispatched' — the conversation requested it and its full run is available. 'dispatch_only' — the conversation requested it but no run is available (rejected, never started, or no longer kept), so result/stats/trace will be missing. 'orphan' — it ran with a full record but the conversation didn't request it directly, typically because a workflow spawned it."
    )
    workflow_run_id: str | None = Field(
        default=None,
        description="The workflow run this agent belongs to; null if it wasn't spawned by a workflow. Agents sharing a value ran in the same workflow.",
    )
    type: str = Field(description="Subagent type.")
    status: str = Field(description="Agent status.")
    date_started: datetime | None = Field(default=None, description="Timestamp when agent was spawned.")
    input_tokens: int | None = Field(default=None, description="Lightweight browsing input estimate; use get_usage_report for accounting.")
    output_tokens: int | None = Field(default=None, description="Lightweight browsing output estimate; use get_usage_report for reconciled accounting.")
    tools: int | None = Field(default=None, description="Total tool invocations.")
    tool_counts: dict[str, int] | None = Field(default=None, description="Tool name -> invocation count.")
    duration_ms: int | None = Field(default=None, description="Wall-clock duration in milliseconds.")
    output_file: OutputFileInfo | None = Field(default=None, description="Output file stats, if the file exists.")
    prompt: str | None = Field(default=None, description="Full prompt passed to the agent.")
    result: str | None = Field(default=None, description="Agent's result text.")
    trace: list[str] | None = Field(
        default=None,
        description="Chronological tool call trace lines: 'HH:MM:SS  ToolName  summary'.",
    )

    @classmethod
    def from_subagent(
        cls,
        found: SubagentInfo,
        found_session: SessionInfo,
        *,
        truncate: int,
        trace: bool = False,
        no_reasoning: bool = False,
        entries_map: Optional[dict] = None,
    ) -> AgentDetailResponse:

        output_file = None
        if found.output_file_exists:
            output_file = OutputFileInfo(
                path=found.output_file_resolved,
                size_bytes=found.output_file_size,
                entries=found.output_entry_count,
                compactions=len(found.compaction_events),
            )

        trace_lines = None
        if trace and entries_map and found.agent_id in entries_map:
            trace_lines = render_trace(
                entries_map[found.agent_id],
                show_reasoning=not no_reasoning,
                truncate=truncate,
            )

        return cls(
            session=found_session.session_id,
            identity=f"claude:{found.agent_id.full}" if found.agent_id.full else None,
            project=found_session.project_path,
            worktree=found_session.worktree,
            date=found_session.first_timestamp,
            title=found_session.title,
            agent_id=found.agent_id,
            tool_use_id=found.tool_use_id,
            source=found.source,
            workflow_run_id=found.workflow_run_id,
            type=found.subagent_type or "",
            status=found.status,
            date_started=found.timestamp,
            input_tokens=found.total_input_tokens,
            output_tokens=found.output_tokens,
            tools=found.total_tool_use_count,
            tool_counts=found.tool_name_counts or None,
            duration_ms=found.total_duration_ms,
            output_file=output_file,
            prompt=smart_truncate(found.prompt, truncate) if found.prompt else None,
            result=smart_truncate(found.result_text, truncate) if found.result_text else None,
            trace=trace_lines,
        )


class AgentRecords(BaseModel):
    """The requested agents one machine has."""

    agents: dict[str, AgentDetailResponse]  # by full agent id
    not_found: list[str]


class AgentListResponse(SparseModel):
    """Detail for each requested agent."""

    agents: list[AgentDetailResponse] = Field(description="Detail for each requested agent.")
    not_found: list[str] | None = Field(
        default=None,
        description="Requested ids that match no agent. When none of them matches, the tool raises an error instead.",
    )

    @classmethod
    def combine(
        cls, found: Sequence[Found[AgentRecords]], arguments: dict[str, Any]
    ) -> AgentListResponse:
        missing = found_nowhere([machine.records.not_found for machine in found])
        agents = _first_copy_each(found, lambda records: records.agents)
        if not agents:
            raise NotHere(f"Agent(s) not found: {', '.join(missing)}")
        return cls(agents=list(agents.values()), not_found=missing or None)


# =============================================================================
# audit_session_tools
# =============================================================================


class AgentToolCall(SparseModel):
    """A single tool invocation inside a subagent's transcript."""

    time: str = Field(description="HH:MM:SS local timestamp.")
    tool: str = Field(description="Short tool name (after the last `__` for MCP tools).")
    input_summary: str = Field(description="Truncated tool input args, single-line.")
    error: bool = Field(default=False, description="True when the tool result was an error or no-match.")
    error_text: str | None = Field(default=None, description="Truncated error message when error=True.")


class AgentToolAudit(SparseModel):
    """Per-agent tool usage audit: counts, error rate, full chronological trace."""

    identity: str | None = Field(default=None, description="Full Claude agent accounting identity; use in usage selectors.")
    agent_id: PrefixId = Field(description="Agent identifier.")
    source: str = Field(
        description="Whether this agent's record is complete and how it relates to the conversation. 'dispatched' — the conversation requested it and its full run is available. 'dispatch_only' — the conversation requested it but no run is available (rejected, never started, or no longer kept), so result/stats/trace will be missing. 'orphan' — it ran with a full record but the conversation didn't request it directly, typically because a workflow spawned it."
    )
    workflow_run_id: str | None = Field(
        default=None,
        description="The workflow run this agent belongs to; null if it wasn't spawned by a workflow. Agents sharing a value ran in the same workflow.",
    )
    type: str = Field(description="Subagent type.")
    description: str = Field(description="Short description passed to the agent.")
    tool_call_count: int = Field(description="Total tool invocations made by this agent.")
    error_count: int = Field(description="Tool calls whose result was an error or no-match.")
    tool_counts: dict[str, int] = Field(description="Short tool name → invocation count.")
    calls: list[AgentToolCall] = Field(
        default_factory=list,
        description="Chronological list of tool calls. Filtered by `tool_name_filter` if provided.",
    )


class SessionToolAuditResponse(SparseModel):
    """Per-subagent tool usage audit for a single session.

    Built to answer "are my agents using my tools right?" without writing a
    one-off script. For each subagent in the session, returns tool counts,
    error rate, and a chronological trace of tool calls (optionally filtered
    by name substring).
    """

    session: PrefixId = Field(description="Session identifier.")
    project: str | None = Field(
        default=None,
        description="Project this session belongs to. Present when located across projects.",
    )
    worktree: str | None = Field(
        default=None,
        description="Git worktree name this session lived in, if not the main one.",
    )
    title: str | None = Field(default=None, description="Session title.")
    total_present: int = Field(
        description="How many subagents the session ran in total, including any spawned by workflows. The real measure of fan-out."
    )
    total_audited: int = Field(
        description="How many of those agents could be inspected. When this is less than total_present, the difference is agents that left no inspectable record (rejected, never ran, or unreadable) — they are absent from `agents`."
    )
    total_tool_calls: int = Field(description="Aggregate tool calls across all audited agents.")
    total_errors: int = Field(description="Aggregate error/no-match results across all audited agents.")
    tool_name_filter: str | None = Field(
        default=None,
        description="Substring filter applied to tool names, if any.",
    )
    agents: list[AgentToolAudit] = Field(description="Per-agent audits in dispatch order.")


# =============================================================================
# Activity timeline (get_activity_timeline)
# =============================================================================
#
# A cross-project attention timeline over a time window. The payload leads with
# rollups (window, summary) because truncation eats the bottom — the sessions
# list and the sparse timeline grid, the two large sections, come last.
#
# Timestamp labels are all rendered in `window.tz`: "Day MM-DD HH:MM" for
# session start/end and the summary/day peaks, "MM-DD HH:MM" for timeline keys,
# "HH:MM" for within-day fields. Session `id`s are 8-char prefixes and `project`
# values are repo names — both can be passed straight back to the other
# cc-explorer tools (read_turn, grep_session, list_session_agents, ...).


class ActivityWindow(SparseModel):
    """The resolved time window and grid grain."""

    after: str = Field(description="Window start (inclusive), ISO-8601 in `tz`.")
    before: str = Field(description="Window end (exclusive), ISO-8601 in `tz`.")
    tz: str = Field(description="IANA tz name all labels and day/hour bucketing use.")
    bucket_minutes: int = Field(description="Grid grain in minutes.")
    days: int = Field(description="Number of whole days the window spans (DST-robust: a 7-local-day window reports 7 even when it straddles a DST transition). The top-level `days` array is keyed by local calendar date and may contain one MORE entry than this when the window's edges land mid-day across calendar boundaries.")


class ActivityProjectRollup(SparseModel):
    """Per-project aggregates. Interactive and headless are both reflected, but
    active_min/human_turns count interactive work only."""

    project: str = Field(description="Repo name — pass to `projects` on other tools.")
    sessions: int = Field(description="Interactive sessions touching this window.")
    headless_sessions: int = Field(description="Headless (sdk-cli) sessions — machine runs.")
    active_min: int = Field(description="Minutes with >=1 interactive human turn in this project (union across its sessions).")
    human_turns: int = Field(description="Interactive human turns in-window.")
    turn_min: int = Field(description="Sum of turn_duration minutes (interactive + headless). FLOOR — interrupted turns emit no duration.")


class ActivityInteractiveSummary(SparseModel):
    """Interactive (human-driven) attention rollup. Headless work is excluded."""

    sessions: int = Field(description="Distinct interactive sessions with in-window activity.")
    active_min: int = Field(description="Minutes with >=1 interactive human turn in any session = (#such buckets) x bucket_minutes.")
    multitask_min: int = Field(description="Minutes with >=2 distinct interactive sessions taking human turns in the same bucket.")
    peak_sessions_driven: int = Field(description="Max distinct interactive sessions with a human turn in one bucket.")
    peak_at: str | None = Field(default=None, description="When peak_sessions_driven occurred (Day MM-DD HH:MM).")
    peak_autonomous_sessions: int = Field(description="Max distinct sessions with agent activity and NO human turn in one bucket.")
    peak_autonomous_at: str | None = Field(default=None, description="When peak_autonomous_sessions occurred.")
    human_turns: int = Field(description="Interactive human turns (interrupts excluded).")
    interrupts: int = Field(description="Times the human stopped the agent mid-turn (esc) across interactive sessions. A fact, no valence.")
    machine_hours: int | float = Field(description="Sum of interactive turn_min, in hours. FLOOR.")
    team_sessions: int = Field(description="Interactive sessions belonging to an agent team (non-null team). Their user-role turns are mostly teammate-injected, not human-typed — counted as agent activity, not attention.")


class ActivityHeadlessSummary(SparseModel):
    """Headless (sdk-cli) rollup — automated/cron/SDK runs, segregated from attention."""

    sessions: int = Field(description="Headless sessions with in-window activity.")
    human_turns: int = Field(description="Internal human turns in headless transcripts (orchestration prompts, not human attention).")
    machine_hours: int | float = Field(description="Sum of headless turn_min, in hours.")


class ActivitySummary(SparseModel):
    """Top-of-payload rollup: interactive attention, headless machine work, by-project."""

    interactive: ActivityInteractiveSummary
    headless: ActivityHeadlessSummary
    by_project: list[ActivityProjectRollup] = Field(description="Per-project rollups, busiest first.")


class ActivityDay(SparseModel):
    """One local calendar day, interactive sessions only."""

    date: str = Field(description="Local date label (Day MM-DD).")
    active_min: int = Field(description="Minutes this day with >=1 interactive human turn.")
    multitask_min: int = Field(description="Minutes this day with >=2 interactive sessions driven at once.")
    peak: int = Field(description="Max distinct interactive sessions driven in one bucket this day.")
    peak_at: str | None = Field(default=None, description="When the day's peak occurred (HH:MM).")
    human_turns_by_hour: list[int] = Field(description="24 ints — interactive human turns per local hour (0-23).")
    sessions_driven_by_hour: list[int] = Field(description="24 ints — distinct interactive sessions with >=1 human turn in that local hour (union of session ids across the hour's buckets; a session active across several buckets of the hour counts once).")
    agent_turns_by_hour: list[int] = Field(description="24 ints — interactive agent turns per local hour.")


class ActivitySession(SparseModel):
    """One session's roll-up. id and project pass straight back to other tools."""

    id: PrefixId = Field(description="8-char session id — pass as `session` to read_turn/grep_session/list_session_agents.")
    project: str = Field(description="Repo name — pass to `projects`.")
    headless: bool = Field(description="True for sdk-cli (claude -p / SDK / cron). Machine work, excluded from interactive rollups.")
    entrypoint: str | None = Field(default=None, description="Raw entrypoint value, e.g. 'cli' (interactive) or 'sdk-cli' (headless); other values are possible. Don't switch on it for the interactive/headless split — the `headless` boolean is authoritative.")
    team: str | None = Field(default=None, description="Agent-team name (teamName) when this session is a team worker, else null. Its user-role turns are mostly teammate-injected (orchestration), not human-typed.")
    team_role: str | None = Field(default=None, description="This worker's role in the team (agentName), e.g. 'reviewer-3'. null outside agent-team sessions.")
    model: str | None = Field(default=None, description="Dominant (most frequent) assistant model id in-window.")
    branches: list[str] = Field(description="Distinct gitBranch values, first-appearance order.")
    start: str | None = Field(default=None, description="First in-window activity bucket (Day MM-DD HH:MM).")
    end: str | None = Field(default=None, description="Last in-window activity bucket (Day MM-DD HH:MM).")
    human_turns: int = Field(description="Non-interrupt human turns in-window.")
    agent_turns: int = Field(description="Agent turns (deduped API requests + tool-result markers); subagent activity folded in.")
    amplification: float | None = Field(default=None, description="agent_turns / human_turns. null when human_turns == 0.")
    n_sub: int = Field(description="Subagents with any in-window activity, folded into this session.")
    turn_min: int = Field(description="Sum of turn_duration minutes (incl. folded subagents). FLOOR.")
    human_active_min: int = Field(description="Buckets with >=1 human turn x bucket_minutes.")
    agent_only_min: int = Field(description="Buckets with agent activity and 0 human turns x bucket_minutes.")
    interrupts: int = Field(description="Mid-turn stops (esc) in this session. A fact, no valence.")
    title: str | None = Field(default=None, description="Auto title from first human message (same logic as list_project_sessions).")
    opening: str | None = Field(default=None, description="First non-interrupt human turn, whitespace-collapsed, ~300 chars.")
    closing: str | None = Field(default=None, description="Last non-interrupt human turn, whitespace-collapsed, ~200 chars.")
    summary: str | None = Field(default=None, description="Latest stored Claude Code summary entry, or null if none.")


class ActivityTimelineResponse(SparseModel):
    """Cross-project activity timeline. Summary first (survives truncation),
    then per-day rollups, the per-session list, and last the sparse grid."""

    window: ActivityWindow
    summary: ActivitySummary
    days: list[ActivityDay] = Field(description="One row per local calendar day, interactive only.")
    sessions: list[ActivitySession] = Field(description="Interactive sessions first (turn_min desc), then headless (turn_min desc).")
    timeline: dict[str, dict[str, list[int]]] = Field(
        description="Time-major sparse grid: {'MM-DD HH:MM': {session_id: [human_turns, agent_turns]}}. Active buckets only; ALL sessions incl. headless; subagents folded into the parent as agent turns."
    )


# =============================================================================
# convert_session
# =============================================================================
#
# Lead with the actionable: `operation`/`direction`/`created_id`/`invocation`
# come first so the agent sees "what was created and how to use it" before the
# diagnostic detail (environment, models, lineage) that survives truncation
# below it.


class ConversionModels(SparseModel):
    """Assistant model history of the converted transcript."""

    first: str | None = Field(default=None, description="First assistant model id in the copy.")
    last: str | None = Field(default=None, description="Last assistant model id in the copy.")
    counts: dict[str, int] = Field(
        default_factory=dict, description="model id -> number of assistant turns."
    )


class ConversionEnvironment(SparseModel):
    """The converted conversation's original runtime context.

    A converted conversation has no live environment of its own — these are read
    off the source transcript so the caller can judge whether the cwd/branch it
    assumed still exist before acting on its answers.
    """

    original_cwd: str | None = Field(default=None, description="cwd the source ran in.")
    cwd_exists: bool = Field(description="Whether original_cwd still exists on disk.")
    original_branch: str | None = Field(default=None, description="gitBranch the source ran on.")
    branch_exists: bool | None = Field(
        default=None,
        description="Whether original_branch is still a valid ref. null when the cwd is gone or isn't a git repo (can't tell).",
    )
    harness_version: str | None = Field(default=None, description="Version of the harness (Claude Code or Codex CLI) the source ran under.")
    last_timestamp: str | None = Field(default=None, description="Timestamp of the source's last turn.")
    age_days: int | None = Field(default=None, description="Whole days from the source's last turn to now.")


class ConvertSessionResponse(SparseModel):
    """Result of a session<->subagent conversion (always a copy).

    Leads with what was created and the exact next step (`invocation`). The
    source transcript is never touched. `suggested_handoff` is the first message
    to send a converted session, since a copied conversation can't tell its
    interlocutor changed.
    """

    operation: str = Field(description="Always 'copy' — the source is never modified, moved, or deleted.")
    direction: str = Field(description="'session_to_subagent' or 'subagent_to_session'.")
    source_harness: str = Field(description="Harness that wrote the source: 'claude' or 'codex'. A Codex source is rendered as text turns — its tool calls appear as [Codex tool: …] blocks with truncated output, and its private reasoning is not carried over.")
    created_id: str = Field(description="The new agent id (session_to_subagent) or session uuid (subagent_to_session).")
    invocation: str = Field(description="The exact next step to use the created artifact.")
    parent_session: str | None = Field(
        default=None,
        description="session_to_subagent: the session the new subagent is parented under.",
    )
    title: str | None = Field(default=None, description="subagent_to_session: the new session's custom title.")
    project: str | None = Field(default=None, description="subagent_to_session: the project the new session was written to.")
    turns: int = Field(description="Conversation turns copied (user+assistant), after trailing trim.")
    trimmed_trailing: int = Field(description="Trailing noise turns dropped (empty/interrupt/command scaffolding).")
    dropped_branches: int | None = Field(
        default=None,
        description="Lines dropped because they were on abandoned edit-branches or embedded sidechain turns not on the active thread. 0 when nothing was dropped; absent when no walk was possible (fallback to file order).",
    )
    tail_state: str = Field(description="'clean' (ends on an assistant turn) or 'pending_user_input' (ends on a real user turn awaiting a reply).")
    nested_agents: int | None = Field(
        default=None,
        description="session_to_subagent only: subagents the SOURCE session ran. They are NOT copied — their results already appear inline in the conversation. Absent/0 for subagent sources. Absent for Codex sources: not tracked there, and Codex subagents are separate rollouts whose content is never folded into the copy.",
    )
    models: ConversionModels = Field(description="Assistant model history of the source. Codex sources report the Codex models the thread ran on; the copy's own turns are stamped '<synthetic>'.")
    source_context_tokens: int = Field(
        description="How full the source's context window already was at its last turn, in tokens. The copy inherits it: this is roughly what resuming the conversion re-reads before it answers anything, and how little headroom is left for your questions. A source near the ceiling can compact mid-interview — ask everything in one batched message rather than a back-and-forth. For a Codex source this is an estimate (~4 characters per token) of the rendered copy, which is truncated text rather than the source's own context.",
    )
    source_compactions: int | None = Field(
        default=None,
        description="Context compactions the source went through (absent when none). The copy inherits them: that much of its early conversation is a summary, not the original turns, so its recollection of how things started is lossy. Verify claims about the early history against the transcript (grep_session on the source) instead of trusting the answer.",
    )
    source_turns_dropped: int | None = Field(
        default=None,
        description="Codex sources only: the oldest turns left out of the copy to keep it under the size budget (absent when none). The copy knows its early history is missing; verify claims about how the session started against the source with grep_session.",
    )
    environment: ConversionEnvironment = Field(description="The source's original cwd/branch/version/age.")
    suggested_handoff: str | None = Field(
        default=None,
        description="session_to_subagent only: the first message to send the converted subagent, telling it its interlocutor changed (senders are not labeled on the wire).",
    )
    lineage: list[dict[str, str]] = Field(
        description="Accumulated conversion chain: each hop is {as: 'session'|'subagent', id: ...}, oldest first.",
    )

    @classmethod
    def from_result(cls, r, source_stats: TranscriptStats) -> "ConvertSessionResponse":
        """Build the response from the conversion result plus the SOURCE's stats.

        Conversion itself works on raw JSONL dicts and never parses the source
        typed, so the headroom signals (`source_context_tokens`,
        `source_compactions`) are read off the typed layer by the caller and
        handed in here rather than carried on ConversionResult.
        """
        if r.direction == "session_to_subagent":
            invocation = f'SendMessage(to: "{r.created_id}")'
        else:
            invocation = (
                f"claude -r {r.created_id}   "
                f'(or: claude --resume "{r.title}" — resolves by title too)'
            )
        return cls(
            operation="copy",
            direction=r.direction,
            source_harness=r.source_harness,
            created_id=r.created_id,
            invocation=invocation,
            parent_session=r.parent_session,
            title=r.title,
            project=r.project,
            turns=r.turns,
            trimmed_trailing=r.trimmed_trailing,
            dropped_branches=r.dropped_branches if r.dropped_branches is not None else None,
            tail_state=r.tail_state,
            nested_agents=(r.nested_agents or None) if r.direction == "session_to_subagent" else None,
            models=ConversionModels(**r.models),
            source_context_tokens=source_stats.context_tokens,
            source_compactions=source_stats.compaction_count or None,
            source_turns_dropped=r.dropped_for_size or None,
            environment=ConversionEnvironment(**r.environment),
            suggested_handoff=r.suggested_handoff,
            lineage=r.lineage,
        )


# =============================================================================
# rewind_transcript
# =============================================================================


class RewindTranscriptResponse(SparseModel):
    """Result of an in-place rewind of a conversion artifact.

    Leads with what the artifact now is and the exact next step (`invocation`) to
    resume it. The cut is IN PLACE and destructive — the discarded tail is gone.
    Only conversion artifacts (carrying an x-converter-provenance line) are ever
    rewound; a real session or subagent is refused untouched.
    """

    operation: str = Field(description="Always 'rewind' — the artifact was truncated in place.")
    kind: str = Field(description="'subagent' or 'session'.")
    artifact_id: str = Field(description="The agent id (subagent) or session uuid (session) that was rewound.")
    invocation: str = Field(description="The exact next step to resume the rewound artifact.")
    cut: str = Field(description="'after' (named turn kept as the new tail) or 'before' (named turn discarded).")
    target_turn: str = Field(description="Full uuid of the turn the cut was made at.")
    turns_before: int = Field(description="Body turns (user+assistant) before the rewind.")
    turns_after: int = Field(description="Body turns remaining after the cut and resumable-tail trim.")
    removed_after_cut: int = Field(description="Turns discarded by the cut itself (before tail trimming).")
    trimmed_trailing: int = Field(description="Trailing-noise turns (empty/interrupt/command scaffolding) trimmed off the new tail.")
    trimmed_dangling_tool_use: int = Field(description="Trailing assistant turns dropped because their tool_use had no following tool_result (would break resume).")
    tail_state: str = Field(description="'clean' (ends on an assistant text turn) or 'pending_user_input' (ends on a user turn awaiting a reply).")
    models: ConversionModels = Field(description="Assistant model history of the rewound transcript.")
    environment: ConversionEnvironment = Field(description="Original cwd/branch/version/age, read off the kept turns.")
    lineage: list[dict[str, str]] = Field(
        description="Conversion chain carried by the artifact: each hop is {as: 'session'|'subagent', id: ...}, oldest first.",
    )

    @classmethod
    def from_result(cls, r) -> "RewindTranscriptResponse":
        if r.kind == "subagent":
            invocation = f'SendMessage(to: "{r.artifact_id}")'
        else:
            invocation = f"claude -r {r.artifact_id}"
        return cls(
            operation="rewind",
            kind=r.kind,
            artifact_id=r.artifact_id,
            invocation=invocation,
            cut=r.cut,
            target_turn=r.target_turn,
            turns_before=r.turns_before,
            turns_after=r.turns_after,
            removed_after_cut=r.removed_after_cut,
            trimmed_trailing=r.trimmed_trailing,
            trimmed_dangling_tool_use=r.trimmed_dangling_tool_use,
            tail_state=r.tail_state,
            models=ConversionModels(**r.models),
            environment=ConversionEnvironment(**r.environment),
            lineage=r.lineage,
        )


# =============================================================================
# delete_conversions
# =============================================================================


class DeletedConversion(SparseModel):
    """One conversion artifact that was deleted."""

    id: str = Field(description="The agent id or session id deleted.")
    kind: str = Field(description="'subagent' or 'session'.")
    path: str = Field(description="Transcript file that was removed.")


class RefusedDeletion(SparseModel):
    """One id that was NOT deleted, with the reason."""

    id: str = Field(description="The id that was refused.")
    reason: str = Field(description="Why it wasn't deleted: not found, not a conversion artifact (no provenance line), grown since creation (resumed/built upon — the one refusal `force` can override, on an explicit id), or a converted session (humans manage those).")


class DeleteConversionsResponse(SparseModel):
    """Result of delete_conversions: what was removed and what was refused.

    Only SUBAGENT artifacts carrying a valid x-converter-provenance line are
    deletable, and by default only while unchanged since creation. Grown
    (resumed) artifacts are refused unless the caller names them explicitly and
    passes force; converted sessions and non-conversion files are refused with a
    per-id reason rather than touched, force or not.
    """

    deleted: list[DeletedConversion] = Field(
        default_factory=list, description="Conversion artifacts removed."
    )
    refused: list[RefusedDeletion] = Field(
        default_factory=list, description="Ids not removed, each with a reason."
    )


# =============================================================================
# survey_failures
# =============================================================================
#
# The failure-hunting landing page. It ORIENTS — counts, kinds, hot tools, hot
# sessions — and deliberately does not reproduce error text beyond a short
# recognizable excerpt; reading a failure is grep_session / read_turn's job.
# Every list section is capped with an explicit overflow line naming what was
# dropped and how to get it, because a silently truncated list reads as "that's
# all of them" and quietly ends the investigation.


def _overflow(shown: int, total: int, noun: str, how: str) -> str | None:
    """Overflow hint, or None when nothing was dropped (costs zero tokens)."""
    if shown >= total:
        return None
    return f"showing {shown} of {total} {noun} — {how}"


class FailureExampleOut(SparseModel):
    """One representative failure — enough to recognize it, not to read it."""

    text: str = Field(description="Leading excerpt of the error, whitespace-collapsed and truncated. To read the whole thing, grep_session the shown session with a distinctive phrase from here, or read_turn.")
    tool: str = Field(description="Tool that produced it (short name).")
    session: PrefixId = Field(description="A session it happened in — pass to grep_session/browse_session.")
    project: str | None = Field(default=None, description="Project that session belongs to.")
    agent: PrefixId | None = Field(default=None, description="Subagent body it came from. Absent when it happened in the main transcript.")


class FailureKindRow(SparseModel):
    """One failure kind and how much of the total it accounts for."""

    kind: str = Field(description="Failure classification. Kinds: cascade (a sibling call in the same parallel batch failed, so this one was cancelled), user_rejected (a human declined the call), permission_denied (the permission system declined it), stale_read (edited/read a file without reading it first, or after it changed), oversized_read (read a file too big to return), edit_no_match (the string to replace wasn't there), bad_call (malformed arguments), bad_path (a file/dir/cwd the call named doesn't exist), auth_failed (credentials rejected — bad key, expired token, publickey denied), network (host unreachable, connection refused, DNS failure), http_status (an HTTP request came back 4xx/5xx), timeout (the call exceeded its time budget), command_not_found (the shell couldn't find the binary), git_rejected (git refused the push/pull — non-fast-forward and friends), parse_error (code the agent wrote didn't parse — broken heredoc, bad jq filter, undecodable JSON), exit_code (a command failed for a reason no rule named), unclassified (no rule matched — see the `unclassified` section).")
    category: str = Field(description="Whose problem it is — the axis that separates noise from breakage. 'agent': the model used the tool wrong, or wrote code that didn't parse (most of the volume, and usually self-corrected). 'policy': a human or the permission system said no. 'environment': the world outside said no — this is what you want when hunting real breakage. 'cascade': collateral damage. 'unknown': unclassified.")
    count: int = Field(description="Failures of this kind in scope.")
    sessions: int = Field(description="Distinct sessions this kind occurred in.")
    example: FailureExampleOut | None = Field(default=None, description="A representative failure. Only present when the call set examples=true.")


class FailureToolRow(SparseModel):
    """One tool's failure load, with the denominator that makes it mean something."""

    tool: str = Field(description="Tool name — short form (`Bash`, `grep_session`) unless two MCP servers in scope expose the same short name, in which case the full `mcp__server__tool` name is shown so their denominators stay separate. One tool is always one row: transcripts spell a tool several ways — bare or fully qualified, and with the server name punctuated differently across harness versions — and every spelling of one tool is counted together.")
    errors: int = Field(description="Failed calls in scope.")
    calls: int = Field(description="Invocations of this tool in the transcripts that were SCANNED — the ones carrying at least one flagged error. NOT a corpus-wide denominator: error-free transcripts are never parsed. Use it to compare failure density BETWEEN tools in the same scan, not as an absolute reliability rate.")
    error_rate: float = Field(description="errors / calls, rounded to 3 places. Same scope caveat as `calls`.")
    top_kind: str = Field(description="This tool's most common failure kind.")


class FailureSessionRow(SparseModel):
    """One session's failure load — a drill-in target, not a summary of it."""

    session: PrefixId = Field(description="Pass to grep_session (with errors_only=true) or audit_session_tools to see the actual failures.")
    project: str | None = Field(default=None, description="Project — pass to the `projects` param when drilling in.")
    errors: int = Field(description="Failures in this session, in scope.")
    top_kind: str = Field(description="Most common failure kind in this session.")
    date: str | None = Field(default=None, description="Date of the first in-scope failure (YYYY-MM-DD).")


class FailureShapeRow(SparseModel):
    """A recurring shape of UNCLASSIFIED failure — the survey's actual yield.

    The taxonomy exists to subtract known noise so novel breakage stands out.
    These rows are what no rule anticipated, grouped by leading text and ranked
    by how often they recurred: a high count here is a failure mode worth naming.
    """

    shape: str = Field(description="Leading text shared by this group of unclassified failures.")
    count: int = Field(description="How many failures share this shape.")
    sessions: int = Field(description="Distinct sessions it occurred in.")
    example: FailureExampleOut | None = Field(default=None, description="A representative failure, with a session to drill into. Only present when the call set examples=true.")


class SurveyFailuresResponse(SparseModel):
    """Every failed tool call in scope, rolled up — the answer to "what broke?"
    without knowing what the errors say.

    Summary first, then the taxonomy, then what the taxonomy MISSED, then the
    drill-in targets. Read `unclassified` before `by_tool`/`by_session`: the
    named kinds are mostly known noise, and the unnamed shapes are the finding.
    """

    total: int = Field(description="Failed tool calls in scope, after cascade suppression and any `kinds` filter.")
    sessions_affected: int = Field(description="Distinct sessions containing at least one in-scope failure.")
    unclassified_total: int = Field(description="How many of `total` no rule could name. A large share here means the taxonomy is behind the corpus — read the `unclassified` section.")
    cascade_suppressed: int = Field(description="Sibling-cancellation artifacts excluded from every count above. One real failure in a parallel batch cancels its siblings, so leaving these in triples that batch's apparent failure count. Pass include_cascade=true to fold them back in.")
    sessions_scanned: int = Field(description="Sessions whose transcripts were actually parsed. Only transcripts containing a flagged error are parsed at all, so this is much smaller than the corpus — and it is the scope of the `calls` denominators.")
    transcripts_scanned: int = Field(description="Transcript files parsed (main sessions plus subagent bodies).")
    after: datetime | None = Field(default=None, description="Window start actually applied. Absent when unbounded.")
    before: datetime | None = Field(default=None, description="Window end actually applied. Absent when unbounded.")
    kinds_filter: list[str] | None = Field(default=None, description="Kinds this call was restricted to. Absent when unfiltered.")
    degraded_prefilter: bool | None = Field(default=None, description="True when the ripgrep prefilter failed and every transcript was scanned instead (slow, but complete). Absent on a normal run.")

    by_kind: list[FailureKindRow] = Field(description="Failure kinds, most frequent first.")
    by_kind_overflow: str | None = Field(default=None, description="Present only when kinds were dropped by `limit`.")

    unclassified: list[FailureShapeRow] = Field(default_factory=list, description="Recurring shapes of failure no rule named, most frequent first. The survey's yield — everything else is subtraction.")
    unclassified_overflow: str | None = Field(default=None, description="Present only when shapes were dropped by `limit`.")

    by_tool: list[FailureToolRow] = Field(default_factory=list, description="Tools ranked by failure count, each with the denominator needed to read it.")
    by_tool_overflow: str | None = Field(default=None, description="Present only when tools were dropped by `limit`.")

    by_session: list[FailureSessionRow] = Field(default_factory=list, description="Hottest sessions — drill-in targets for grep_session(errors_only=true) or audit_session_tools.")
    by_session_overflow: str | None = Field(default=None, description="Present only when sessions were dropped by `limit`.")

    @classmethod
    def from_survey(
        cls,
        survey: "FailureSurvey",
        limit: int,
        examples: bool,
    ) -> SurveyFailuresResponse:
        """Render a survey, capping every list at `limit` with an overflow hint.

        `examples` is the one knob that adds error TEXT to the payload; without
        it the response is pure counts, which is what a first orienting call
        should cost.
        """
        def ex(e) -> FailureExampleOut | None:
            if not examples or e is None:
                return None
            return FailureExampleOut(
                text=e.text,
                tool=e.tool,
                session=e.session,
                project=e.project or None,
                agent=e.agent,
            )

        return cls(
            total=survey.total,
            sessions_affected=survey.sessions_affected,
            unclassified_total=survey.unclassified_total,
            cascade_suppressed=survey.cascade_suppressed,
            sessions_scanned=survey.sessions_scanned,
            transcripts_scanned=survey.transcripts_scanned,
            after=survey.after,
            before=survey.before,
            kinds_filter=[k.value for k in survey.kinds_filter] if survey.kinds_filter else None,
            degraded_prefilter=None if survey.prefiltered else True,
            by_kind=[
                FailureKindRow(
                    kind=k.kind.value,
                    category=k.kind.category.value,
                    count=k.count,
                    sessions=len(k.sessions),
                    example=ex(k.example),
                )
                for k in survey.by_kind[:limit]
            ],
            by_kind_overflow=_overflow(
                min(limit, len(survey.by_kind)), len(survey.by_kind),
                "kinds", "raise `limit`",
            ),
            unclassified=[
                FailureShapeRow(
                    shape=s.shape,
                    count=s.count,
                    sessions=len(s.sessions),
                    example=ex(s.example),
                )
                for s in survey.unclassified[:limit]
            ],
            unclassified_overflow=_overflow(
                min(limit, len(survey.unclassified)), len(survey.unclassified),
                "unclassified shapes", "raise `limit`, or narrow with kinds='unclassified'",
            ),
            by_tool=[
                FailureToolRow(
                    tool=t.display,
                    errors=t.errors,
                    calls=t.calls,
                    error_rate=round(t.errors / t.calls, 3) if t.calls else 0.0,
                    top_kind=t.kinds.most_common(1)[0][0].value if t.kinds else "",
                )
                for t in survey.by_tool[:limit]
            ],
            by_tool_overflow=_overflow(
                min(limit, len(survey.by_tool)), len(survey.by_tool),
                "tools", "raise `limit`",
            ),
            by_session=[
                FailureSessionRow(
                    session=s.session,
                    project=s.project or None,
                    errors=s.errors,
                    top_kind=s.kinds.most_common(1)[0][0].value if s.kinds else "",
                    date=format_session_date(s.first) or None,
                )
                for s in survey.by_session[:limit]
            ],
            by_session_overflow=_overflow(
                min(limit, len(survey.by_session)), len(survey.by_session),
                "sessions", "raise `limit`, or scope with `projects` / a tighter window",
            ),
        )
