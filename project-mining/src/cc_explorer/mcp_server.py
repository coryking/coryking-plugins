"""MCP server wrapping the cc_explorer library.

Exposes Claude Code and Codex transcript exploration as MCP tools via FastMCP.
Most tools are read-only and return typed Pydantic response models; the
conversion tools (convert_session, rewind_transcript, delete_conversions)
write/mutate/delete transcript copies. FastMCP auto-generates output schemas from
return type annotations.
"""

import asyncio
import io
import json
import os
import re
import socket
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Annotated, Iterable, Literal, Optional, TypeVar

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult
from mcp.types import CallToolRequestParams
from pydantic import Field
from pydantic import ValidationError as PydanticValidationError

from . import coverage, logs, work
from ._claude_paths import _get_projects_dir
from .activity import build_activity_timeline
from .usage import get_report as build_usage_report, get_observations as build_usage_observations
from .usage_models import Attribution, UsageReport, UsageObservations
from .conversion import (
    conversion_age_seconds,
    convert_codex_session_to_subagent,
    convert_session_to_subagent,
    convert_subagent_to_session,
    delete_agent_conversion,
    existing_custom_titles,
    growth_exceeded,
    is_conversion_artifact,
    read_provenance,
    rewind_transcript as rewind_transcript_file,
)
from .corpus import (
    MIN_ID_LEN,
    Corpus,
    SessionRef,
    discover_projects,
    projects_by_selector,
    resolve_project,
    resolve_projects,
    settle_project,
)
from .everywhere import Everywhere, HostMiddleware, rendered
from .failures import narrow_to_error_sessions, survey_failures as run_failure_survey
from .formatting import matches_id
from .live_session import live_owner
from .models import FailureKind, TranscriptStats, parse_hide, parse_kinds
from .param_repair import argument_error_message, repair_arguments
from .parser import (
    ParserDiagnostics,
    collect_parser_diagnostics,
    load_conversations,
    load_transcript,
)
from .providers import Harness
from .providers.codex import CodexProvider
from .records import ProjectRecords, SearchRecords, without_chats
from .remote import (
    ANSWERING,
    RemoteHost,
    configured_harnesses,
    configured_hosts,
    configured_timeout,
)
from .resolve import (
    NotHere,
    resolve_artifacts,
    resolve_unique_ref,
    resolve_unique_ref_or_none,
)
from .utils import PrefixId
from .responses import (
    ActivityTimelineResponse,
    AgentDetailResponse,
    AgentListResponse,
    AgentRecords,
    AgentToolAudit,
    AgentToolCall,
    BrowseSessionResponse,
    ConvertSessionResponse,
    DeleteConversionsResponse,
    DeletedConversion,
    GrepRecords,
    GrepSessionResponse,
    GrepSessionsResponse,
    ProjectListResponse,
    ReadTurnResponse,
    RefusedDeletion,
    RewindTranscriptResponse,
    SearchProjectsResponse,
    SessionAgentsResponse,
    SessionListResponse,
    SessionRecords,
    SessionToolAuditResponse,
    SurveyFailuresResponse,
)
from .search import (
    ENTRY_TYPE_MAP,
    ConversationRole,
    SessionHead,
    SessionInfo,
    browse_session_turns,
    conversation_types_for,
    entries_only_in,
    get_turn_context,
    promote_refs,
    search_multi,
    sort_sessions_newest_first,
    triage_lines,
    triage_multi,
)
from .subagents import (
    AgentFile,
    agent_file_copies,
    collect_agent_files,
    discover_subagents,
    extract_agent_tool_audit,
    resolve_output_files,
    resolve_subagents_dir,
    scan_output_file_stats,
)

_INSTRUCTIONS = """Read Claude Code and Codex conversation history through search, grep and turn reads.
Search spans both harnesses and all projects unless narrowed; list_project_sessions
instead defaults to the server's current project. Search/grep role defaults to all.
Use absolute project paths and returned identifiers for follow-ups; prefer full
identities when supplied. Short prefixes can be ambiguous.
Entry lines are turn_id|timestamp|role|full_length|display (U user/orchestration,
A assistant, T tool result); full_length is characters, not token consumption.
Excerpt limits preserve hit counts and expose omitted matches; widen specific reads
when context matters. Empty discovery results are successful results. Agent-forensic
tools inspect Claude children; Codex children are separate sessions. Usage reports
measure observed tokens, not money. Conversion tools create or mutate marked copies
only; they never modify original sessions. Resume support depends on the harness.
Searches and lookups cover every configured machine; `host` labels what came from
another one. `missing_history` comes first when a result could not cover everything
you asked for, so account for it.
"""

# =============================================================================
# Conversion-artifact reaper (lifespan-driven garbage collection)
# =============================================================================
#
# convert_session writes resumable transcript COPIES (see conversion.py). The LLM
# can't be trusted to clean them up — a session never knows it's ending, so it
# never reaches "now I'll delete that fork." The reliable lifecycle signal lives
# one layer down: Claude Code spawns a dedicated stdio MCP server PER SESSION
# (see _current_session_id), so this server's process lifetime ≈ the session's.
# We hook FastMCP's lifespan and sweep stale artifacts on both ends:
#
#   startup  — GUARANTEED to run (the server can't serve a tool without starting).
#              This is the backstop: it reaps whatever a previous session's
#              crash/SIGKILL left behind.
#   shutdown — best-effort (a try/finally runs on cooperative cancel — SIGTERM/
#              SIGINT — but a hard SIGKILL skips it). This is just timeliness.
#
# Two guards make the sweep safe, both already in conversion.py:
#   - growth guard: a fork that was RESUMED has more lines than at creation
#     (growth_exceeded) and carries unique conversation that exists nowhere else
#     — NEVER reaped here. Reaping grown-but-cold forks is a separate, weightier
#     retention decision (it destroys history, not a copy) tracked as its own
#     issue.
#   - age gate: a PRISTINE fork younger than the threshold may still be resumed
#     (you can convert now and `--resume` next session), so only pristine forks
#     older than the threshold are reaped. Pristine forks are pure duplicates of
#     an untouched source, so reaping one loses nothing — it's regenerable.
#
# Converted SESSIONS (subagent_to_session output) are never touched, matching
# delete_conversions: a session is for a human to open and manage.

_REAP_DEFAULT_AGE_HOURS = 24.0


def _reap_enabled() -> bool:
    """Reaper runs unless CC_EXPLORER_REAP is an explicit off value."""
    return os.environ.get("CC_EXPLORER_REAP", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _reap_age_seconds() -> float:
    """Reap-eligibility age in seconds (CC_EXPLORER_REAP_AGE_HOURS, default 24h).

    Only a strictly positive override is honored. Zero or negative would make
    *every* pristine fork eligible the instant it's written — a fork you convert
    now and mean to resume next session would be reaped before you got back to
    it — so a non-positive (or unparseable) value falls back to the default
    rather than silently arming an immediate sweep. To disable reaping entirely,
    set CC_EXPLORER_REAP=0; to sweep aggressively, use a small positive value.
    """
    raw = os.environ.get("CC_EXPLORER_REAP_AGE_HOURS")
    if raw:
        try:
            hours = float(raw)
            if hours > 0:
                return hours * 3600.0
        except ValueError:
            pass
    return _REAP_DEFAULT_AGE_HOURS * 3600.0


def _reap_stale_conversions(age_seconds: float) -> list[Path]:
    """Delete pristine, cold subagent conversion artifacts. Returns reaped paths.

    Walks the projects root directly (8-line head-reads per candidate — no full
    session parse, so it's cheap enough for a startup hook). Only ever deletes
    files under `<project>/<session>/subagents/agent-*.jsonl` that (a) carry a
    valid x-converter-provenance line, (b) have NOT grown past lines_at_creation,
    and (c) are older than `age_seconds`. Session-shaped conversions are never
    matched by this glob, so converted sessions are structurally safe.

    Defensive throughout: any per-file error is skipped, never raised — cleanup
    must never take down the server.
    """
    reaped: list[Path] = []
    try:
        projects_root = _get_projects_dir()
    except OSError:
        return reaped
    if not projects_root.is_dir():
        return reaped

    for path in projects_root.glob("*/*/subagents/agent-*.jsonl"):
        try:
            sentinel = read_provenance(path)
            if sentinel is None:
                continue  # not a conversion artifact — a real dispatched subagent
            if growth_exceeded(path, sentinel):
                continue  # resumed/built-upon — unique history, hands off
            age = conversion_age_seconds(path, sentinel)
            if age is None or age <= age_seconds:
                continue  # too young — may still be resumed
            delete_agent_conversion(path)
            reaped.append(path)
        except OSError:
            continue
    return reaped


def _run_reaper(phase: str) -> None:
    """Run one reaper sweep, fully guarded. `phase` is 'startup' or 'shutdown'."""
    if not _reap_enabled():
        return
    try:
        reaped = _reap_stale_conversions(_reap_age_seconds())
    except Exception as exc:  # never let cleanup break the server lifecycle
        logs.error("conversion cleanup failed", exc, phase=phase)
        return
    if reaped:
        logs.info("removed stale conversion copies", phase=phase, copies=len(reaped))


@asynccontextmanager
async def _conversion_reaper_lifespan(server: "FastMCP"):
    """FastMCP lifespan: reap stale conversion artifacts on startup and shutdown.

    Startup runs the guaranteed backstop sweep; shutdown (in `finally`, so it
    survives cooperative cancellation) adds timeliness for the just-ended session.
    The sweep is blocking filesystem I/O, so it runs in a worker thread to keep
    the event loop free while the server comes up / winds down.
    """
    await asyncio.to_thread(_run_reaper, "startup")
    try:
        yield {}
    finally:
        await _everywhere.close()
        await asyncio.to_thread(_run_reaper, "shutdown")


mcp = FastMCP(
    "cc-explorer",
    version=package_version("cc-explorer"),
    instructions=_INSTRUCTIONS,
    lifespan=_conversion_reaper_lifespan,
)


# =============================================================================
# Parameter repair (forgive the wrong guess, teach the right name)
# =============================================================================


class ParameterRepairMiddleware(Middleware):
    """Rewrite unambiguous wrong parameter names, and teach the rest.

    Sits at the tools/call boundary — one mechanism for every tool, present and
    future — and reads each tool's own JSON schema, so it needs no per-tool
    table. The pure logic lives in param_repair.py (schema in, arguments out);
    this class is just the FastMCP wiring.

    Both halves run before/after `call_next`:

    * BEFORE: aliases (`query` -> `patterns`, `project` -> `projects`, ...) are
      resolved and bare strings are wrapped for list parameters, so the call
      validates instead of erroring. The advertised schema is untouched — the
      client never sees an alias, and the repair leaves no trace in the result.
    * AFTER: a pydantic argument-validation error is re-raised as a ToolError
      whose message names the likely intended parameter and lists the tool's
      real ones. Errors raised INSIDE the tool body (transcript models, etc.)
      are not argument errors and pass through untouched — the pydantic title
      of a function-call validation is `call[...]`, which is the gate.
    """

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        schema = await self._tool_schema(context)
        arguments = context.message.arguments
        if schema and arguments:
            repaired = repair_arguments(arguments, schema)
            if repaired != arguments:
                # Mutate in place: call_next reads `context.message.arguments`.
                arguments.clear()
                arguments.update(repaired)
        try:
            return await call_next(context)
        except PydanticValidationError as exc:
            if schema is None or not exc.title.startswith("call["):
                raise
            raise ToolError(
                argument_error_message(
                    context.message.name,
                    schema,
                    context.message.arguments or {},
                    exc.errors(include_url=False),
                )
            ) from exc

    @staticmethod
    async def _tool_schema(
        context: MiddlewareContext[CallToolRequestParams],
    ) -> dict | None:
        """The called tool's input schema, or None if it can't be resolved.

        An unknown/disabled tool name resolves to nothing; that failure mode
        (stale tool names) belongs to call_tool, not here, so we get out of the
        way and let it raise its own error.
        """
        server = getattr(context.fastmcp_context, "fastmcp", None)
        if server is None:
            return None
        try:
            tool = await server.get_tool(context.message.name)
        except Exception:
            return None
        return getattr(tool, "parameters", None)


class StopMiddleware(Middleware):
    """Ends a call's work when the call is cancelled. Outermost, to cover all of it."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        return await work.stoppable(lambda: call_next(context))


class CallLogMiddleware(Middleware):
    """Log one timing line per tool call, and where an unexpected failure came from."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool = context.message.name
        with logs.timed_call(tool) as fields:
            try:
                result = await call_next(context)
            except ToolError as exc:
                # A ToolError is an answer to the caller, unless it is FastMCP's
                # wrapper around an exception the tool did not expect.
                cause: BaseException = exc
                while isinstance(cause, ToolError) and cause.__cause__:
                    cause = cause.__cause__
                if cause is not exc and str(exc).startswith("Error calling tool"):
                    logs.error("tool call failed unexpectedly", cause, tool=tool)
                raise
            fields["hits"] = (result.structured_content or {}).get("total_hits")
            return result


class MissingHistoryMiddleware(Middleware):
    """Puts what a result leaves out ahead of the result.

    Everything that finds history missing reports to `coverage` or to the parser's
    diagnostics; this is the one place that tells the caller, on results and on
    errors alike. Text that was never read must not pass for text that did not
    match. Also bounds parser diagnostics to one logged summary per call.
    """

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        with coverage.collect() as missing, collect_parser_diagnostics() as diagnostics:
            if missing is None:  # a call made by another one, which reports for both
                return await call_next(context)
            try:
                result = await call_next(context)
            except ToolError as exc:
                _note_transcripts(diagnostics)
                if not missing.notes:
                    raise
                raise type(exc)("\n".join([str(exc), *missing.notes])) from exc
            _note_transcripts(diagnostics, only_read=missing.settled)
            if not missing.notes:
                return result
            return rendered(
                {"missing_history": list(missing.notes), **(result.structured_content or {})}
            )


def _note_transcripts(diagnostics: ParserDiagnostics, only_read: bool = False) -> None:
    here = socket.gethostname().split(".")[0]
    if damaged := len(diagnostics.damaged):
        coverage.note(
            f"Warning: {damaged} Codex chat(s) on {here} are damaged, so anything in them "
            "after the damage is missing from these results."
        )
    if (unreadable := len(diagnostics.unreadable)) and not only_read:
        coverage.note(
            f"Warning: {unreadable} chat(s) on {here} could not be read, so these "
            "results do not include them."
        )


mcp.add_middleware(StopMiddleware())
mcp.add_middleware(CallLogMiddleware())
mcp.add_middleware(MissingHistoryMiddleware())
mcp.add_middleware(ParameterRepairMiddleware())
_everywhere = Everywhere(
    mcp,
    [RemoteHost(spec) for spec in configured_hosts()],
    configured_harnesses(),
    configured_timeout(),
    settle_project,
)
# Innermost, so arguments are already repaired when another machine gets them.
mcp.add_middleware(
    HostMiddleware(
        _everywhere,
        one_machine={
            "get_usage_report": ("this usage report", None),
            "get_usage_observations": ("this usage report", None),
            "get_activity_timeline": ("this timeline", ["claude"]),
            "survey_failures": ("this survey", ["claude"]),
        },
    )
)

_TOOL_ANNOTATIONS = {"readOnlyHint": True, "openWorldHint": False}

# convert_session writes new transcript copies (never modifying the source) — not
# read-only, but not destructive either: it only adds files.
_CONVERT_ANNOTATIONS = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "openWorldHint": False,
}

# delete_conversions removes conversion artifacts from disk — destructive.
_DELETE_ANNOTATIONS = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "openWorldHint": False,
}

# rewind_transcript truncates a conversion artifact IN PLACE — the discarded tail
# is gone, so it is destructive (and idempotent: re-running the same rewind on an
# already-rewound file is a no-op once the tail is shorter than the cut point).
_REWIND_ANNOTATIONS = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": True,
    "openWorldHint": False,
}


# Shared param: which projects to look in. Omit ⇒ ALL projects (cross-project) for
# the search/locate tools; list_project_sessions overrides this to default to CWD
# so it doesn't dump every session on disk.
ProjectsParam = Annotated[
    list[str] | None,
    Field(
        description=(
            "Projects to look in — each a path, or a name covering every project so named; "
            "worktrees are flattened into their repo automatically. Omit to look across ALL "
            "projects (cross-project recall). Pass the `project` value from a search/list "
            "result to scope to one."
        )
    ),
]

HarnessesParam = Annotated[
    list[str] | None,
    Field(
        description=(
            "Transcript harnesses to include: 'claude' and/or 'codex'. "
            "Omit to search every supported harness."
        )
    ),
]


def _resolve_session(
    session: str,
    projects: list[str] | None,
    harnesses: list[str] | None = None,
) -> SessionInfo:
    """Resolve a session id/prefix and promote exactly that one session.

    The common path for session-keyed tools: `Corpus.find` goes by filename (no
    transcript parse), ambiguity raises with the candidate projects listed, and
    only the resolved ref is parsed.
    """
    corpus = Corpus.find([session], projects, harnesses)
    ref = resolve_unique_ref(corpus.refs, session)
    info = SessionInfo.load(ref)
    if info is None:
        raise NotHere(f"No session matching: {session}")
    return info


def _note_other_copies(shown: Path, others: Iterable[Path], what: str = "chat") -> None:
    """Say what the copies of a transcript hold that the one shown does not.

    Copies part ways when a session is carried on from an imported transcript.
    Joining them would tell of a conversation nobody had, so one is shown and the
    others are named here. A copy that adds nothing is not worth a sentence.
    """
    here = socket.gethostname().split(".")[0]
    asked_as = os.environ.get(ANSWERING)  # "1" from a version that didn't say
    host = f", host={asked_as!r}" if asked_as and asked_as != "1" else ""
    for other in others:
        if extra := entries_only_in(other, shown):
            coverage.note(
                f"Warning: this {what} has another copy on {here} that went its own way, with "
                f"{extra} entries not shown here. Read it with "
                f"browse_session(session={str(other)!r}{host}).",
                logged=False,
            )


def _holding(refs: Iterable[SessionRef], agent_path: Path) -> SessionRef | None:
    """The copy of a session in whose directory this agent's transcript is."""
    copies = (copy for ref in refs for copy in (ref, *ref.copies))
    return next((c for c in copies if c.path.with_suffix("") in agent_path.parents), None)


def _files_elsewhere(refs: Iterable[SessionRef | SessionInfo], agent_id: str) -> list[Path]:
    """An agent's files in the copies of its session outside the projects asked for."""
    return [
        file.path
        for ref in refs
        for files in agent_file_copies(copy.path for copy in ref.elsewhere)
        for file in files
        if file.agent_id == agent_id
    ]


def _files_of_agent(refs: Iterable[SessionRef], path: Path) -> list[Path]:
    """Every file of the agent one of whose files is `path`, that one first."""
    files = next(
        (
            files
            for ref in refs
            for files in agent_file_copies(ref.held_at)
            if any(file.path == path for file in files)
        ),
        [],  # deleted since it was found
    )
    return [path, *(file.path for file in files if file.path != path)]


def _find_copy(
    path: Path, projects: list[str] | None, harnesses: list[str] | None
) -> tuple[SessionRef, AgentFile | None] | None:
    """The session or agent whose transcript is exactly this file.

    Found by the id in its name like any other, so a path opens nothing that an
    id would not.
    """
    agent_id = path.stem.removeprefix("agent-") if path.name.startswith("agent-") else None
    corpus = Corpus.find([agent_id or path.stem], projects, harnesses, agents=bool(agent_id))
    for ref in corpus.refs:
        if agent_id:
            for files in agent_file_copies(ref.held_at):
                if file := next((f for f in files if f.path == path), None):
                    return _holding([ref], path) or ref, file
        for copy in (ref, *ref.copies):
            if copy.path == path:
                others = tuple(c for c in (replace(ref, copies=()), *ref.copies) if c.path != path)
                return replace(copy, copies=others), None
    return None


def _resolve_browsable_artifact(
    session: str, corpus: Corpus
) -> tuple[PrefixId, Path, list[Path], str | None, str | None] | None:
    """Resolve an agent id to (id, transcript path, other copies, project, worktree).

    `browse_session` resolves real SESSIONS by ref, but a convert_session
    artifact is often a SUBAGENT whose id names no session file — and
    rewind_transcript points users at browse_session to read the cut turn off
    the artifact. So when the id isn't a session we fall through to here: the
    same filename-only resolver rewind/delete use (`Corpus.find(agents=True)`
    + `resolve_artifacts`, NO transcript parse), which resolves the id to a
    subagent transcript path — the identity fields browse_session needs, so the
    agent transcript browses exactly like a session. Returns None when the id
    resolves to no subagent (the caller keeps the original "no session
    matching" error).
    """
    _, kind, full_id, path = resolve_artifacts([session], corpus.refs)[0]
    if kind != "subagent" or path is None:
        return None
    # The PARENT session holding this agent: its transcript dir (`<id>.jsonl`
    # without the suffix → `<encoded>/<id>`) is an ancestor of the agent file
    # (`<encoded>/<id>/subagents/agent-*.jsonl`). Match on that session dir, not
    # `r.path.parent` (the encoded PROJECT dir), which every session in the project
    # shares — so we surface the holding session's own project AND worktree.
    holding = _holding(corpus.refs, path)
    return (
        PrefixId(full_id),
        path,
        _files_of_agent(corpus.refs, path)[1:],
        holding.project_path if holding else None,
        holding.worktree if holding else None,
    )


def _as_utc(dt: datetime) -> datetime:
    """Tool datetimes arrive naive or aware; naive is read as UTC."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


_Session = TypeVar("_Session", SessionInfo, SessionHead)


def _started_by(sessions: list[_Session], before: datetime | None) -> list[_Session]:
    """Sessions that can hold something from before `before`: they had started.

    The counterpart of `Corpus.written_since`. Modification time cannot answer
    this one, because an old session may have been written to since.
    """
    if before is None:
        return sessions
    before = _as_utc(before)
    return [s for s in sessions if s.first_timestamp and s.first_timestamp <= before]


def _current_session_id() -> str | None:
    """The Claude Code or Codex session that launched this MCP server, if known.

    Claude Code spawns a dedicated stdio MCP server per session and injects
    CLAUDE_CODE_SESSION_ID into that process's environment — undocumented but
    observed directly: each live session's server carries its own distinct id
    (confirmed via /proc/<pid>/environ across concurrent sessions). We read it
    so broad discovery tools can drop the *calling* conversation from results:
    the session doing the searching is the one thing it never wants back.

    The env var is frozen at process spawn, and a Claude session can change id
    after its servers start (remote/bridge sessions always do), so the owning
    Claude process's live registry entry wins over it — see live_session.

    Returns None when nothing identifies the caller (orphaned server, or one
    launched outside a session), in which case nothing is excluded.
    """
    owner = live_owner()
    codex_id = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID") or None
    if owner is not None and owner[0] == "codex":
        return codex_id
    return _current_claude_session_id() or codex_id


def _current_claude_session_id() -> str | None:
    """Claude caller identity: the live registry id, else the spawn-time env var.

    None when a Codex process is the nearest harness: any Claude env var then
    belongs to an outer Claude session, not the caller.
    """
    owner = live_owner()
    env_id = os.environ.get("CLAUDE_CODE_SESSION_ID") or None
    if owner is None:
        return env_id
    harness, live_id = owner
    if harness == "codex":
        return None
    return live_id or env_id


def _exclude_current_session(
    sessions: list[_Session], include_current: bool
) -> tuple[list[_Session], PrefixId | None]:
    """Drop the calling session from a list unless the caller opted to keep it.

    Returns (kept_sessions, excluded_id). excluded_id is set only when a
    session was actually removed, so callers can surface *why* an expected
    result is missing instead of omitting it silently.
    """
    if include_current:
        return sessions, None
    current = _current_session_id()
    if not current:
        return sessions, None
    kept = [s for s in sessions if s.session_id != current]
    if len(kept) == len(sessions):
        return sessions, None  # calling session wasn't in this list anyway
    return kept, PrefixId(current)


# Shared description for the errors_only filter. One wording, three tools.
_ERRORS_ONLY_DESC = (
    "Restrict hits to tool calls that FAILED (the transcript's own `is_error` "
    "flag), so you never have to guess what an error said. The pattern then "
    "narrows the TOPIC rather than the error vocabulary: patterns=['ssh'] with "
    "errors_only=true finds every failed ssh-related call, no matter how it "
    "phrased the failure. Only tool results can fail, so `role` no longer "
    "affects what matches (it still governs the surrounding context turns), and "
    "hide='outputs' is incompatible. For the no-pattern view — every failure in "
    "a window, classified and counted — use survey_failures."
)


def _parse_hide_or_raise(value: str | None) -> frozenset[str]:
    """parse_hide that converts ValueError to ToolError for MCP entry points.

    Lives here (not in models.py) to keep FastMCP exception types out of the
    pure-data layer. Every display tool that accepts `hide` needs this.
    """
    try:
        return parse_hide(value)
    except ValueError as e:
        raise ToolError(str(e))


def _check_errors_only(errors_only: bool, hide: frozenset[str]) -> None:
    """Refuse errors_only together with hide='outputs' — they cancel out.

    A failure only ever lives in a tool result, so hiding tool results while
    asking for failures can only return nothing. Say so rather than returning a
    confident empty answer the caller will read as "no failures here."
    """
    if errors_only and "outputs" in hide:
        raise ToolError(
            "errors_only=true is incompatible with hide='outputs': failures only "
            "appear in tool results, so hiding them leaves nothing to match. Drop "
            "'outputs' from `hide`."
        )


# UUIDs use hex digits and hyphens. The first 8 chars (the prefix form returned
# by grep_session) are pure hex. Anything else is a hallucination — usually a
# unix timestamp or a random word the model grabbed from a pipe-delimited line.
_TURN_ID_PATTERN = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4,12})*$")


def _validate_turn_id(turn: str) -> None:
    """Reject empty or obviously-not-a-UUID turn values at the MCP boundary.

    Catches two real bugs from production: agents passing turn="" and agents
    passing the unix-timestamp field (e.g. "1775406360") instead of the
    actual turn UUID. The first 8 chars of a UUID are hex; a 10-digit
    decimal timestamp fails this regex on the very first character.
    """
    if not turn:
        raise ToolError("turn must be a non-empty UUID or 8+ char prefix")
    if not _TURN_ID_PATTERN.match(turn):
        raise ToolError(
            f"turn {turn!r} is not a valid UUID or prefix — expected hex digits "
            f"(e.g. 'a1b2c3d4'), not a timestamp or arbitrary string. "
            f"Grab the turn_id from the start of a pipe-delimited entry line."
        )


# =============================================================================
# Conversation tools
# =============================================================================


@mcp.tool(annotations=_TOOL_ANNOTATIONS)
def get_usage_report(
    sessions: Annotated[list[str] | None, Field(description="Explicit session/agent IDs. Full harness-qualified identities are preferred; prefixes resolve uniquely within projects and harnesses. Omit for project/corpus scope.")] = None,
    projects: Annotated[list[str] | None, Field(description="Paths or bare project names; worktrees pooled. Omit for all local projects. Included roots expand to evidenced descendants across project boundaries.")] = None,
    harnesses: HarnessesParam = None,
    include_descendants: bool = True,
    after: Annotated[datetime | None, Field(description="Inclusive timezone-aware timestamp. Cumulative deltas read predecessors before this bound.")] = None,
    before: Annotated[datetime | None, Field(description="Exclusive timezone-aware timestamp; selects [after,before).")] = None,
    attribution: Annotated[list[Attribution] | None, Field(description="Caller labels and unit-labeled artifact measurements targeting full included session or observation IDs. Overlapping assignments fail; no size-to-token conversion.")] = None,
    offset: Annotated[int, Field(ge=0, description="Session detail offset; totals and coverage cover the entire selection.")] = 0,
    limit: Annotated[int, Field(ge=1, le=500, description="Session detail page size.")] = 20,
    rollup_offsets: Annotated[dict[str, int] | None, Field(description="Independent offsets for model_effort/configuration/project/role/caller_labels rollups. Each defaults to zero.")] = None,
    rollup_limit: Annotated[int, Field(ge=1, le=500, description="Maximum rows in each rollup; counts and next offsets precede detail.")] = 20,
) -> UsageReport:
    """Account for an agent workload's observed tokens, with coverage before detail.

    Discover full IDs with session tools, select roots, then read category semantics,
    configuration/project/role/caller-label rollups and coverage. Retained execution
    branches are included where evidenced; deleted or unrecorded work cannot be
    recovered. Ambiguous copied-request ownership remains separate from measured
    workload consumption. No prices or subscription allowance estimates.
    Use get_usage_observations to audit native counters and source locators.
    """
    try:
        return build_usage_report(sessions=sessions, projects=projects, harnesses=harnesses,
            include_descendants=include_descendants, start=after.isoformat() if after else None,
            end=before.isoformat() if before else None, attribution=attribution,
            offset=offset, limit=limit, rollup_offsets=rollup_offsets, rollup_limit=rollup_limit)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(annotations=_TOOL_ANNOTATIONS)
def get_usage_observations(
    session: Annotated[str, Field(description="One session/agent identity; full harness-qualified ID preferred. Unique prefixes resolve within projects and harnesses.")],
    projects: Annotated[list[str] | None, Field(description="Paths or bare project names used to resolve the selected identity; worktrees pooled.")] = None,
    harnesses: HarnessesParam = None,
    after: Annotated[datetime | None, Field(description="Inclusive timezone-aware timestamp; predecessors are read for cumulative deltas.")] = None,
    before: Annotated[datetime | None, Field(description="Exclusive timezone-aware timestamp.")] = None,
    offset: Annotated[int, Field(ge=0, description="Observation detail offset; totals cover the full selection.")] = 0,
    limit: Annotated[int, Field(ge=1, le=500, description="Observation page size.")] = 100,
    source_offset: Annotated[int, Field(ge=0, description="Independent source detail offset.")] = 0,
    source_limit: Annotated[int, Field(ge=1, le=500, description="Source page size.")] = 50,
    lifecycle_offset: Annotated[int, Field(ge=0, description="Independent lifecycle detail offset.")] = 0,
    lifecycle_limit: Annotated[int, Field(ge=1, le=500, description="Lifecycle page size.")] = 100,
    branch_offset: Annotated[int, Field(ge=0, description="Independent branch metadata offset.")] = 0,
    branch_limit: Annotated[int, Field(ge=1, le=500, description="Branch metadata page size.")] = 20,
) -> UsageObservations:
    """Audit native usage evidence for one session/agent without descendants.

    Counts and totals cover the full scope. Observations, lifecycle, sources
    and branch facts have independent bounded pages. Native counters, inclusion semantics,
    increments, uncertainty and file/line/byte locators remain visible. Null means
    unknown. Growing sources can change between calls; compare their bounds.
    """
    try:
        return build_usage_observations(session=session, projects=projects, harnesses=harnesses,
            start=after.isoformat() if after else None, end=before.isoformat() if before else None,
            offset=offset, limit=limit, source_offset=source_offset, source_limit=source_limit,
            lifecycle_offset=lifecycle_offset, lifecycle_limit=lifecycle_limit, branch_offset=branch_offset, branch_limit=branch_limit)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@_everywhere.gathered(ProjectListResponse.combine)
def list_projects(harnesses: HarnessesParam = None) -> ProjectRecords:
    """List every project cc-explorer can see, one row per repo (worktrees flattened).

    The cross-project orientation step — like `ls` over `~/.claude/projects`, but
    de-duplicated so a repo with many git worktrees shows up once, keyed by its
    real path. Each row has the project path (pass it to the `projects` param of
    any other tool), a session count, and last-active time, sorted most-recent
    first. Use this when you're not sure which project holds a conversation, then
    search_projects to find the phrase or list_project_sessions to drill in.
    """
    return ProjectRecords.of(discover_projects(harnesses))


def _current_project(arguments: dict) -> dict:
    """Settle the default here: another machine's current directory is its own."""
    return {**arguments, "projects": arguments.get("projects") or [str(Path.cwd())]}


@_everywhere.gathered(SessionListResponse.combine, prepare=_current_project)
def list_project_sessions(
    projects: Annotated[
        list[str] | None,
        Field(
            description="Projects to list sessions for — paths or bare names (worktrees flattened). Omit for the CURRENT project (CWD); pass projects to list those instead. (To enumerate projects themselves, use list_projects.)"
        ),
    ] = None,
    harnesses: HarnessesParam = None,
    min_messages: Annotated[
        int,
        Field(description="Only sessions with at least N messages."),
    ] = 4,
    min_tools: Annotated[
        int,
        Field(description="Only sessions with at least N tool calls."),
    ] = 0,
    min_agents: Annotated[
        int,
        Field(
            description="Only sessions with at least N subagents in their full discovered population (`agents_present` — direct dispatches plus workflow-orchestrated orphans, NOT the top-down `agents` count). Set min_agents=1 to find every session that ran subagents, including workflow-only ones — the entry point to the agent-forensics tools (list_session_agents, get_agent_detail, audit_session_tools)."
        ),
    ] = 0,
    after: Annotated[
        datetime | None,
        Field(description="Only sessions still active at or after this datetime, whenever they started."),
    ] = None,
    before: Annotated[
        datetime | None,
        Field(description="Only sessions that had started by this datetime."),
    ] = None,
) -> SessionRecords:
    """List sessions and statistics. Defaults to the current project; empty filters return an empty list. agents counts direct dispatches; agents_present includes discovered workflow children. Browsing token estimates are not usage accounting."""
    corpus = Corpus.discover(resolve_projects(projects), harnesses=harnesses)
    unknown = without_chats(
        projects_by_selector(projects or []), (ref.project_path for ref in corpus.refs)
    )
    if after:
        corpus = corpus.written_since(_as_utc(after))
    sessions = promote_refs(corpus.refs)
    sessions = [s for s in sessions if s.message_count >= min_messages]
    sessions = [s for s in sessions if s.stats.tool_use_count >= min_tools]
    sessions = [s for s in sessions if s.agents_present >= min_agents]
    sessions = _started_by(sessions, before)
    for s in sessions:
        _note_other_copies(
            s.path, (copy.path for copy in (*s.copies, *s.elsewhere)), f"listed chat {s.session_id.full}"
        )

    return SessionRecords.of(sessions, _current_session_id(), unknown)


@_everywhere.gathered(SearchProjectsResponse.combine)
def search_projects(
    patterns: Annotated[
        list[str],
        Field(
            description="Regex patterns to scan for (case-insensitive). Results grouped by pattern, sorted by hit count."
        ),
    ],
    projects: ProjectsParam = None,
    harnesses: HarnessesParam = None,
    role: Annotated[
        ConversationRole,
        Field(
            description="Role filter, default 'all': 'user' includes human and orchestration messages; 'assistant' includes agent actions and results; 'all' includes both."
        ),
    ] = ConversationRole.all,
    after: Annotated[
        datetime | None,
        Field(description="Narrow to sessions still active at or after this datetime, whenever they started. Each is searched whole, so check an example's date before calling it new."),
    ] = None,
    before: Annotated[
        datetime | None,
        Field(description="Narrow to sessions that had started by this datetime. Each is searched whole."),
    ] = None,
    excerpt_width: Annotated[
        int,
        Field(description="Character width of centered excerpt examples."),
    ] = 150,
    include_current_session: Annotated[
        bool,
        Field(
            description="Include the calling conversation itself. Default False — the live session that invoked this search is excluded so it can't return itself as a (useless) hit. Set True to search across it too."
        ),
    ] = False,
    errors_only: Annotated[
        bool,
        Field(description=_ERRORS_ONLY_DESC),
    ] = False,
) -> SearchRecords:
    """Search case-insensitive regex patterns across projects and both harnesses. Defaults to role='all' and excludes the calling session. Returns per-pattern counts and bounded example locators; zero matches is a normal empty result. Follow examples with grep or read_turn."""
    if not patterns:
        raise ToolError("patterns must contain at least one pattern")
    corpus = Corpus.discover(projects, harnesses=harnesses)
    searched = {ref.project_path for ref in corpus.refs}
    unknown = without_chats(projects_by_selector(projects or []), searched)
    if after:
        corpus = corpus.written_since(_as_utc(after))

    def found(excluded: PrefixId | None = None, results=()) -> SearchRecords:
        return SearchRecords(
            projects=sorted(searched),
            without_chats=unknown,
            caller=None if include_current_session else _current_session_id(),
            excluded_caller=excluded is not None,
            patterns=SearchRecords.matches(results),
        )

    # errors_only narrows the corpus BEFORE the pattern prefilter: `is_error` is
    # a literal in the raw JSONL, so it names the ~40% of files that can hold a
    # failure at all without parsing anything.
    if errors_only:
        corpus, _ = narrow_to_error_sessions(corpus)
        if not corpus.refs:
            return found()

    base_types = ENTRY_TYPE_MAP[role]

    # Line-level prefilter: rg names the matching LINES, and since one JSONL
    # line is one entry only those get parsed — cost scales with the hits, not
    # with the size of the files they live in. Session dates come from the head
    # of each transcript. The typed matcher (_entry_matches) stays the matcher
    # of record over the (superset) candidate lines.
    line_hits = corpus.matching_lines(patterns)
    if line_hits is not None:
        if not line_hits:
            return found()
        heads = [SessionHead.load(ref) for ref, _ in line_hits]
        sort_sessions_newest_first(heads)
        heads = _started_by(heads, before)
        heads, excluded = _exclude_current_session(heads, include_current_session)
        if not heads and excluded:
            return found(excluded)
        offsets = {f: o for _, files in line_hits for f, o in files.items()}
        all_results = triage_lines(
            heads,
            offsets,
            patterns,
            base_types=base_types,
            example_width=excerpt_width,
            errors_only=errors_only,
        )
    else:
        # File-level fallback (no text to scan for, no rg, or scan failure):
        # promote candidate sessions and parse them whole.
        candidates = corpus.candidate_refs(patterns)
        if not candidates:
            return found()
        sessions = promote_refs(candidates)
        sort_sessions_newest_first(sessions)
        sessions = _started_by(sessions, before)
        sessions, excluded = _exclude_current_session(sessions, include_current_session)
        if not sessions and excluded:
            return found(excluded)
        all_results = triage_multi(
            sessions,
            patterns,
            base_types=base_types,
            example_width=excerpt_width,
            errors_only=errors_only,
        )

    return found(excluded, all_results)


@_everywhere.lookup
def grep_session(
    session: Annotated[
        str,
        Field(
            description="Session ID or prefix. Required — use search_projects to find session IDs first."
        ),
    ],
    patterns: Annotated[
        list[str],
        Field(
            description="Regex patterns to search for (case-insensitive). Each gets its own hit count and match list. Use separate patterns rather than `|`-OR (e.g. ['fb_capture', 'facebook.*scrape'] not 'fb_capture|facebook.*scrape') so you can see which terms land and which are dead weight."
        ),
    ],
    projects: ProjectsParam = None,
    harnesses: HarnessesParam = None,
    context: Annotated[
        int,
        Field(
            description="Number of surrounding turns to include with each match (like grep -C). Use `context=N` to widen the radius around each hit.",
            ge=0,
            le=5,
        ),
    ] = 2,
    role: Annotated[
        ConversationRole,
        Field(
            description="Role filter, default 'all': 'user' includes human and orchestration messages; 'assistant' includes agent actions and results; 'all' includes both."
        ),
    ] = ConversationRole.all,
    limit: Annotated[
        int,
        Field(
            description="Max match blocks to return per pattern (like head -N). Each pattern is capped independently so a noisy term can't drown out productive ones."
        ),
    ] = 15,
    truncate: Annotated[
        int,
        Field(
            description="Truncate each content piece (text, tool inputs/outputs) to N chars. 0 = full content. The `match` line in each block is centered on the pattern hit so mid-entry matches stay visible.",
        ),
    ] = 500,
    hide: Annotated[
        str | None,
        Field(
            description="Comma-separated assistant-turn content to suppress from both search and display. Atoms: 'inputs' (tool calls), 'outputs' (tool results), 'thinking' (reasoning blocks). Default empty = search and show everything. Text is always visible and is not an atom.",
        ),
    ] = None,
    errors_only: Annotated[
        bool,
        Field(description=_ERRORS_ONLY_DESC),
    ] = False,
    max_chars: Annotated[
        int,
        Field(description="Total rendered excerpt-character budget across all patterns/sessions, excluding JSON and metadata. Default 12000; omitted blocks retain hit counts and overflow markers.", ge=1000, le=100000),
    ] = 12000,
) -> GrepSessionResponse:
    """Search one session (including Claude children) for patterns and return bounded context blocks. Defaults to role='all'. Zero hits retain per-pattern counts. limit caps matches per pattern; max_chars caps all rendered excerpts together. Use read_turn for a specific original."""
    if not patterns:
        raise ToolError("patterns must contain at least one pattern")

    hide_set = _parse_hide_or_raise(hide)
    _check_errors_only(errors_only, hide_set)
    target = _resolve_session(session, projects, harnesses)

    base_types = ENTRY_TYPE_MAP[role]

    # Single-pass over the session's entries — search_multi checks every
    # pattern per entry instead of re-walking the transcript per pattern.
    multi_results = search_multi(
        [target],
        patterns,
        base_types=base_types,
        context=context,
        max_results_per_pattern=limit,
        hide=hide_set,
        errors_only=errors_only,
    )
    pattern_results = multi_results[target.session_id]

    return GrepSessionResponse.from_pattern_results(
        session_id=target.session_id,
        results=pattern_results,
        truncate=truncate,
        hide=hide_set,
        worktree=target.worktree,
        project=target.project_path,
        harness=target.harness,
    ).bound_excerpts(max_chars)


def _sessions_not_here(records: GrepRecords, arguments: dict) -> dict | None:
    return {**arguments, "sessions": records.not_found} if records.not_found else None


@_everywhere.gathered(GrepSessionsResponse.combine, still_wanted=_sessions_not_here)
def grep_sessions(
    sessions: Annotated[
        list[str],
        Field(
            description="Session IDs or prefixes to search. Required — use search_projects to find which sessions are hot, then fan out across them in one call instead of looping grep_session."
        ),
    ],
    patterns: Annotated[
        list[str],
        Field(
            description="Regex patterns to search for (case-insensitive). Each gets its own hit count and match list per session. Use separate patterns rather than `|`-OR so you can see which terms land."
        ),
    ],
    projects: ProjectsParam = None,
    harnesses: HarnessesParam = None,
    context: Annotated[
        int,
        Field(
            description="Number of surrounding turns to include with each match (like grep -C).",
            ge=0,
            le=5,
        ),
    ] = 2,
    role: Annotated[
        ConversationRole,
        Field(
            description="Role filter, default 'all': 'user' includes human and orchestration messages; 'assistant' includes agent actions and results; 'all' includes both."
        ),
    ] = ConversationRole.all,
    limit: Annotated[
        int,
        Field(
            description="Max match blocks to return per pattern per session. Each (session, pattern) cell is capped independently."
        ),
    ] = 10,
    truncate: Annotated[
        int,
        Field(
            description="Truncate each content piece to N chars. 0 = full content. The `match` line in each block is centered on the pattern hit so mid-entry matches stay visible.",
        ),
    ] = 500,
    hide: Annotated[
        str | None,
        Field(
            description="Comma-separated assistant-turn content to suppress. Atoms: 'inputs', 'outputs', 'thinking'. Default empty.",
        ),
    ] = None,
    errors_only: Annotated[
        bool,
        Field(description=_ERRORS_ONLY_DESC),
    ] = False,
    max_chars: Annotated[
        int,
        Field(description="Total rendered excerpt-character budget across all patterns/sessions, excluding JSON and metadata. Default 12000; omitted blocks retain hit counts and overflow markers.", ge=1000, le=100000),
    ] = 12000,
) -> GrepRecords:
    """Search several sessions for the same patterns in one call. Defaults to role='all'. Zero-hit sessions are omitted; unresolved ids appear in not_found, with an error only when no requested id resolves. Hit counts survive excerpt limits; max_chars bounds all sessions together."""
    if not sessions:
        raise ToolError("sessions must contain at least one session id")
    if not patterns:
        raise ToolError("patterns must contain at least one pattern")

    hide_set = _parse_hide_or_raise(hide)
    _check_errors_only(errors_only, hide_set)
    corpus = Corpus.find(sessions, projects, harnesses)

    # Resolve each session prefix to a ref, preserving input order, and promote
    # only the resolved refs. Ambiguous prefixes (matching >1 distinct session
    # across the corpus) raise rather than silently picking one; clean misses
    # (and empty sessions) go to not_found.
    resolved: list[SessionInfo] = []
    not_found: list[str] = []
    for sid in sessions:
        ref = resolve_unique_ref_or_none(corpus.refs, sid)
        info = SessionInfo.load(ref) if ref is not None else None
        if info is None:
            not_found.append(sid)
        else:
            resolved.append(info)

    base_types = ENTRY_TYPE_MAP[role]

    # One single-pass walk per session, all patterns at once.
    multi_results = search_multi(
        resolved,
        patterns,
        base_types=base_types,
        context=context,
        max_results_per_pattern=limit,
        hide=hide_set,
        errors_only=errors_only,
    )

    session_responses: dict[str, GrepSessionResponse] = {}
    for sess in resolved:  # preserve caller-provided order
        pattern_results = multi_results.get(sess.session_id, [])
        if not any(matches for _, matches, _ in pattern_results):
            continue
        session_responses[sess.session_id.full] = GrepSessionResponse.from_pattern_results(
            session_id=sess.session_id,
            results=pattern_results,
            truncate=truncate,
            hide=hide_set,
            worktree=sess.worktree,
            project=sess.project_path,
            harness=sess.harness,
        )

    return GrepRecords(sessions=session_responses, not_found=not_found)


@_everywhere.lookup
def read_turn(
    turn: Annotated[
        str,
        Field(
            description="Turn UUID or prefix to center on (from grep_session output)."
        ),
    ],
    session: Annotated[
        str | None,
        Field(
            description="Session ID or prefix the turn is in. Pass it whenever you have it: finding a Codex turn without it can mean reading every chat, which takes minutes.",
        ),
    ] = None,
    projects: ProjectsParam = None,
    harnesses: HarnessesParam = None,
    context: Annotated[
        int,
        Field(
            description="Number of turns before and after the anchor to include (radius). Use `context=N` to widen the window on each side.",
        ),
    ] = 3,
    truncate: Annotated[
        int,
        Field(
            description="Truncate each content piece (text, tool inputs/outputs) to N chars. 0 = full content. Bump this up when tool outputs are huge — volume lives here, not in `hide`.",
        ),
    ] = 0,
    hide: Annotated[
        str | None,
        Field(
            description="Comma-separated assistant-turn content to suppress from display. Atoms: 'inputs' (tool calls), 'outputs' (tool results), 'thinking' (reasoning blocks). Default empty = show everything. Text is always visible.",
        ),
    ] = None,
) -> ReadTurnResponse:
    """Read a specific moment in a conversation at full fidelity.

    Like `sed -n '450,470p'` — reads a specific section without pattern matching. Takes a turn UUID (from grep_session output) and returns the surrounding conversation.

    The turn alone is enough to identify it, but pass `session` as well when you have it, which is much faster.

    Use the full_length values from grep_session to gauge entry sizes before reading. Use `context=N` to control the radius (turns on each side of the anchor).
    """
    _validate_turn_id(turn)
    hide_set = _parse_hide_or_raise(hide)

    target_session_id: str | None = None
    if session:
        # Session known → resolve and promote just that session.
        target = _resolve_session(session, projects, harnesses)
        sessions = [target]
        target_session_id = target.session_id
    else:
        # Only a turn id → it appears as a literal in exactly the raw JSONL
        # file(s) that contain the turn, so the prefilter finds the holding
        # session(s) without parsing the corpus. Turn ids are hex+hyphens; the
        # escaped literal is always prefilter-safe.
        corpus = Corpus.discover(projects, harnesses=harnesses)
        if not corpus.refs:
            raise NotHere("No conversations found")
        candidates = corpus.candidate_refs([re.escape(turn)])
        sessions = promote_refs(candidates)

    session_info, entries, source = get_turn_context(
        sessions, turn, context, hide=hide_set, session_id=target_session_id
    )
    if not entries and not session:
        # Codex response items do not carry UUID turn ids. The provider derives
        # them from item identity, so the raw-byte prefilter cannot find one and
        # each Codex session has to be read: newest first, and only when the
        # prefiltered sessions did not hold the turn.
        provider = CodexProvider()
        holding = (
            ref
            for ref in corpus.newest_first().refs
            if ref.harness is Harness.codex and provider.has_turn(ref.paths, turn)
        )
        for ref in holding:
            session_info, entries, source = get_turn_context(
                promote_refs([ref]), turn, context, hide=hide_set
            )
            if entries:
                break

    if not entries:
        # In a chat that is here, a missing turn is missing everywhere.
        raise (ToolError if session else NotHere)(f"Turn {turn} not found")
    assert session_info is not None and source is not None  # where the entries came from
    elsewhere = (
        _files_elsewhere([session_info], source.agent_id.full)
        if source.agent_id
        else [copy.path for copy in session_info.elsewhere]
    )
    _note_other_copies(
        source.path, [*source.other_copies, *elsewhere], "agent" if source.agent_id else "chat"
    )

    return ReadTurnResponse.from_entries(
        session_info, turn, entries, truncate=truncate, hide=hide_set, agent_id=source.agent_id
    )


@_everywhere.lookup
def browse_session(
    session: Annotated[
        str,
        Field(
            description="Session ID or prefix — also accepts a convert_session artifact's agent id, so you can browse a converted subagent's transcript (e.g. to read a turn UUID off it before rewind_transcript), or the transcript path a result names for another copy. Use list_project_sessions / list_session_agents to find IDs."
        ),
    ],
    projects: ProjectsParam = None,
    harnesses: HarnessesParam = None,
    position: Annotated[
        str,
        Field(
            description="Which end to read: 'head' for the start, 'tail' for the end.",
        ),
    ] = "head",
    turns: Annotated[
        int,
        Field(
            description="Number of conversation turns to return (linear window from the position). Use `turns=N` to control window size.",
            ge=1,
            le=50,
        ),
    ] = 10,
    turn: Annotated[
        str | None,
        Field(
            description="Turn UUID to anchor on. With 'tail': read forward from this turn. With 'head': read up to this turn. Omit to read from actual start/end.",
        ),
    ] = None,
    role: Annotated[
        ConversationRole,
        Field(
            description="Which side to show: 'user' for human messages only, 'assistant' for agent responses only, 'all' for both.",
        ),
    ] = ConversationRole.all,
    truncate: Annotated[
        int,
        Field(
            description="Truncate each content piece (text, tool inputs/outputs) to N chars. 0 = full content. Bump this up when tool outputs are huge.",
        ),
    ] = 0,
    hide: Annotated[
        str | None,
        Field(
            description="Comma-separated assistant-turn content to suppress from display. Atoms: 'inputs' (tool calls), 'outputs' (tool results), 'thinking' (reasoning blocks). Default empty = show everything. Text is always visible.",
        ),
    ] = None,
) -> BrowseSessionResponse:
    """Read the first or last N turns of a conversation — like head/tail on a session.

    Quick orientation tool: see how a conversation started or where it ended up without needing a search pattern. Use 'head' to understand what the session was about, 'tail' to see the conclusion. Pass a turn UUID to anchor and paginate through a session.

    `turns=N` controls how many turns to return from the position (a linear window). This differs from `read_turn` and `grep_session` where `context=N` means a radius around an anchor.
    """
    hide_set = _parse_hide_or_raise(hide)
    if position not in ("head", "tail"):
        raise ToolError(f"position must be 'head' or 'tail', got: {position!r}")

    # Session-first resolution: a real session id resolves by filename. Only
    # when the id names NO session do we fall through to the artifact resolver,
    # so a converted SUBAGENT's agent id browses like a session
    # (rewind_transcript points users here to read its cut turn). Both paths
    # are filename-only — browsing needs the transcript path and identity
    # fields, never a promoted SessionInfo.
    ref: SessionRef | None
    browse_source: SessionRef | Path
    if session.endswith(".jsonl"):
        # One particular copy, named by its file. The caller chose it, so there
        # is nothing to say about the others.
        if (found := _find_copy(Path(session), projects, harnesses)) is None:
            raise NotHere(f"No session or agent transcript at: {session}")
        ref, agent_file = found
        browse_source = agent_file.path if agent_file else ref
        browse_id = PrefixId(agent_file.agent_id) if agent_file else ref.session_id
        project_path, worktree, browse_harness = ref.project_path, ref.worktree, ref.harness
    elif ref := resolve_unique_ref_or_none(
        Corpus.find([session], projects, harnesses).refs, session
    ):
        browse_source = ref
        browse_id, project_path, worktree = ref.session_id, ref.project_path, ref.worktree
        browse_harness = ref.harness
        _note_other_copies(ref.path, (copy.path for copy in ref.copies))
    else:
        artifact = _resolve_browsable_artifact(
            session, Corpus.find([session], projects, harnesses, agents=True)
        )
        if artifact is None:
            raise NotHere(f"No session matching: {session}")
        browse_id, browse_source, others, project_path, worktree = artifact
        browse_harness = Harness.claude
        _note_other_copies(browse_source, others, "agent")

    base_types = ENTRY_TYPE_MAP[role]
    entry_types = conversation_types_for(hide_set, base_types)

    entries, total = browse_session_turns(
        browse_source, position, turns, anchor_turn=turn, entry_types=entry_types
    )

    if not entries:
        if turn:
            raise ToolError(f"Turn {turn} not found in session {session}")
        raise ToolError(f"Session {session} has no conversation turns")

    return BrowseSessionResponse.from_entries(
        session_id=browse_id,
        position=position,
        entries=entries,
        total=total,
        truncate=truncate,
        anchor=turn,
        hide=hide_set,
        worktree=worktree,
        project=project_path,
        harness=browse_harness,
    )


# =============================================================================
# Agent inspection tools
# =============================================================================


@_everywhere.lookup
def list_session_agents(
    session: Annotated[str, Field(description="Session ID or prefix to inspect.")],
    projects: ProjectsParam = None,
    task_output_dir: Annotated[
        str | None,
        Field(description="Directory containing saved .output files."),
    ] = None,
) -> SessionAgentsResponse:
    """List Claude children, including workflow-orchestrated agents, with dispatch/result availability and tool counts. A dispatch-only record does not establish execution; inspect get_agent_detail for prompt, result and trace. Use usage reports for token accounting."""
    target = _resolve_session(session, projects)

    agents = discover_subagents(*target.held_at)

    output_dir = Path(task_output_dir).expanduser() if task_output_dir else None
    resolve_output_files(agents, output_dir)
    scan_output_file_stats(agents)

    return SessionAgentsResponse.from_session(target, agents)


def _agents_not_here(records: AgentRecords, arguments: dict) -> dict | None:
    wanted = {k: v for k, v in arguments.items() if k != "task_output_dir"}
    return {**wanted, "agent_ids": records.not_found} if records.not_found else None


@_everywhere.gathered(AgentListResponse.combine, still_wanted=_agents_not_here)
def get_agent_detail(
    agent_ids: Annotated[
        list[str],
        Field(description="Agent ID(s) or prefixes to inspect."),
    ],
    projects: ProjectsParam = None,
    session: Annotated[
        str | None,
        Field(description="Session ID prefix to narrow the search."),
    ] = None,
    task_output_dir: Annotated[
        str | None,
        Field(description="Directory containing saved .output files."),
    ] = None,
    trace: Annotated[
        bool,
        Field(description="Show chronological tool call trace from output file."),
    ] = False,
    no_reasoning: Annotated[
        bool,
        Field(description="Omit reasoning text from trace output."),
    ] = False,
    truncate: Annotated[
        int,
        Field(
            description="Maximum characters per prompt, result and trace piece. Default 1500; 0 returns full content.",
        ),
    ] = 1500,
) -> AgentRecords:
    """Read Claude child prompts, results and optional chronological tool traces. Use ids from list_session_agents. Availability/source fields distinguish dispatched records from missing or orphaned runs; a recorded launch status alone does not establish completion."""
    if session:
        # Session known → resolve and promote just that session.
        try:
            sessions = [_resolve_session(session, projects)]
        except NotHere:
            sessions = []
    else:
        # Agent ids only → find the holding session(s) by filename (an agent id
        # matches its transcript's filename under some session's subagents dir)
        # and promote only those, instead of parsing every selected project.
        short = [a for a in agent_ids if len(a) < MIN_ID_LEN]
        if short:
            raise ToolError(
                f"Agent id(s) too short (<{MIN_ID_LEN} chars): {', '.join(short)} — "
                f"pass at least {MIN_ID_LEN} chars, or scope with `session` to "
                f"search within one session."
            )
        corpus = Corpus.find(agent_ids, projects, [Harness.claude.value], agents=True)
        sessions = promote_refs(corpus.refs)

    output_dir = Path(task_output_dir).expanduser() if task_output_dir else None

    details: dict[str, AgentDetailResponse] = {}
    not_found: list[str] = []
    for aid in agent_ids:
        found, found_session = _find_agent(sessions, aid)
        if not found or not found_session:
            not_found.append(aid)
            continue

        _note_other_copies(
            Path(found.output_file_resolved), found.other_transcripts,
            f"agent {found.agent_id.full}",
        )
        resolve_output_files([found], output_dir)
        entries_map = scan_output_file_stats([found], keep_entries=trace)

        details[found.agent_id.full or found.tool_use_id.full] = AgentDetailResponse.from_subagent(
            found,
            found_session,
            trace=trace,
            no_reasoning=no_reasoning,
            entries_map=entries_map,
            truncate=truncate,
        )

    return AgentRecords(agents=details, not_found=not_found)


def _find_agent(sessions, agent_id: str):
    """Search for an agent across sessions by ID prefix."""
    for s in sessions:
        agents = discover_subagents(*s.held_at)
        for sa in agents:
            if matches_id(sa, agent_id):
                return sa, s
    return None, None


@_everywhere.lookup
def audit_session_tools(
    session: Annotated[
        str,
        Field(description="Session ID or prefix to audit."),
    ],
    projects: ProjectsParam = None,
    tool_name_filter: Annotated[
        str | None,
        Field(
            description="Substring filter applied to tool names — e.g. 'cc-explorer' to show only cc-explorer calls. Omit to include every tool. Per-tool counts in `tool_counts` are NOT filtered (so you still see what each agent used overall)."
        ),
    ] = None,
    task_output_dir: Annotated[
        str | None,
        Field(description="Directory containing saved .output files."),
    ] = None,
    truncate: Annotated[
        int,
        Field(
            description="Truncate each tool input summary and error message to N chars.",
            ge=20,
        ),
    ] = 80,
) -> SessionToolAuditResponse:
    """Audit how every subagent in a session used its tools — the whole-session view, vs get_agent_detail's single-agent deep dive.

    Covers agents spawned by a workflow, not just ones the conversation dispatched directly, so a workflow's fan-out is audited rather than silently missing from the picture. `total_present` is how many agents the session ran; `total_audited` is how many could be inspected — a gap means some agents left no inspectable record. For each agent, returns tool counts, error rate, and a chronological list of tool calls (optionally filtered by name substring via tool_name_filter); each call includes timestamp, tool name, truncated input args, and an error flag set when the tool result was an error or zero-match response.

    Use this to answer 'are my agents using my tools right?' — which tools land vs fail, where retries happened, which agents over-call, and (with tool_name_filter='your-server') whether agents even reached for a specific MCP tool you shipped or ignored it. Get the session id from list_project_sessions(min_agents=1).
    """
    target = _resolve_session(session, projects)

    agents = discover_subagents(*target.held_at)
    if not agents:
        raise ToolError(f"Session {session} dispatched no subagents")

    total_present = len(agents)

    output_dir = Path(task_output_dir).expanduser() if task_output_dir else None
    resolve_output_files(agents, output_dir)
    entries_map = scan_output_file_stats(agents, keep_entries=True)

    audits: list[AgentToolAudit] = []
    total_calls = 0
    total_errors = 0
    for sa in agents:
        # Conversion artifacts are copies of real transcripts — skip them so
        # their tool calls (which are the source's) are not counted twice.
        if sa.is_conversion_artifact:
            continue
        if not sa.agent_id or sa.agent_id not in entries_map:
            continue

        _note_other_copies(
            Path(sa.output_file_resolved), sa.other_transcripts, f"agent {sa.agent_id.full}"
        )
        entries = entries_map[sa.agent_id]
        calls, tool_counts, error_count = extract_agent_tool_audit(
            entries, tool_name_filter=tool_name_filter, truncate=truncate
        )

        agent_total = sum(tool_counts.values())
        total_calls += agent_total
        total_errors += error_count

        audits.append(
            AgentToolAudit(
                agent_id=sa.agent_id,
                source=sa.source,
                workflow_run_id=sa.workflow_run_id,
                type=sa.subagent_type or "",
                description=sa.description or "",
                tool_call_count=agent_total,
                error_count=error_count,
                tool_counts=tool_counts,
                calls=[AgentToolCall(**c) for c in calls],
            )
        )

    # When total_present > 0 but total_audited == 0, return the response anyway
    # with empty agents — that asymmetry IS the signal the
    # total_present/total_audited fields exist to surface. Only the
    # zero-present case (handled above) raises ToolError, since there genuinely
    # isn't anything to report on.

    return SessionToolAuditResponse(
        session=PrefixId(target.session_id),
        project=target.project_path,
        worktree=target.worktree,
        title=target.title,
        total_present=total_present,
        total_audited=len(audits),
        total_tool_calls=total_calls,
        total_errors=total_errors,
        tool_name_filter=tool_name_filter,
        agents=audits,
    )


@mcp.tool(annotations=_TOOL_ANNOTATIONS)
def get_activity_timeline(
    projects: ProjectsParam = None,
    after: Annotated[
        datetime | None,
        Field(description="Window start, inclusive. Naive datetimes are read in `tz`. Default: 7 days before `before`."),
    ] = None,
    before: Annotated[
        datetime | None,
        Field(description="Window end, exclusive (half-open [after, before)). Naive datetimes are read in `tz`. Default: now."),
    ] = None,
    bucket_minutes: Annotated[
        int,
        Field(description="Grid grain in minutes. The unit for every *_min field and the timeline bucket size."),
    ] = 5,
    tz: Annotated[
        str | None,
        Field(description="IANA tz name (e.g. 'America/Los_Angeles'). ALL day/hour bucketing and displayed timestamps use it. Omit for system local time."),
    ] = None,
) -> ActivityTimelineResponse:
    """Reconstruct cross-project attention over a time window: a bucket_minutes-grain grid (default 5 min) of turn counts plus pre-computed attention rollups, for analyzing how the fleet was driven.

    Answers 'what did my week of agent-driving actually look like' — how many sessions ran at once, when attention peaked, how much was hands-on vs autonomous machine-time, per project and per day. Omit `projects` to span EVERY project (cross-project attention is the point); pass `projects` to scope. Every session `id` and `project` returned can be passed straight back to read_turn / grep_session / list_session_agents to drill into a specific moment.

    The payload leads with rollups (summary, by-project, per-day) and ends with the per-session list and the sparse time-major grid, so the actionable aggregates survive truncation. Read the output schema for exact field definitions — key ones: a *human turn* is a non-interrupt user message; `interrupts` count mid-turn esc stops (a neutral fact); `turn_min` sums the harness's turn_duration records and is a FLOOR (interrupted turns emit none); subagent activity folds into its parent as agent turns. Agent-team worker sessions (non-null `team`/`team_role`) have user-role turns that are mostly INJECTED BY TEAMMATES (orchestration), not human-typed — those are counted as agent activity, not human turns; `summary.interactive.team_sessions` flags how many such sessions are in the window. Headless (sdk-cli) sessions are machine work — present in the sessions list and timeline grid, but excluded from every interactive attention rollup (active_min, multitask, peaks, the day arrays).
    """
    coverage.note(_CLAUDE_ONLY.format("timeline"), logged=False)
    result = build_activity_timeline(
        projects=projects,
        after=after,
        before=before,
        bucket_minutes=bucket_minutes,
        tz=tz,
    )
    return ActivityTimelineResponse.model_validate(result)


_CLAUDE_ONLY = "Warning: this {} reads Claude chats only; Codex chats are not included."


def _parse_kinds_or_raise(value: str | None) -> list[FailureKind] | None:
    """parse_kinds that converts ValueError to ToolError for MCP entry points.

    Same split as `_parse_hide_or_raise`: the parser lives in models.py beside
    FailureKind and is unit-testable off the boundary; this is only the
    exception translation.
    """
    try:
        return parse_kinds(value)
    except ValueError as e:
        raise ToolError(str(e))


@mcp.tool(annotations=_TOOL_ANNOTATIONS)
def survey_failures(
    projects: ProjectsParam = None,
    after: Annotated[
        datetime | None,
        Field(description="Only failures at or after this datetime (naive read as UTC). Strongly recommended — it also lets the scan skip transcripts untouched since then, so a windowed survey is far cheaper than an all-time one."),
    ] = None,
    before: Annotated[
        datetime | None,
        Field(description="Only failures strictly before this datetime (naive read as UTC)."),
    ] = None,
    # Declared `str` with a None default ON PURPOSE, not `str | None`: a union
    # makes Pydantic emit an `anyOf` that Claude clients render as type
    # "unknown" instead of "string". MCP clients omit absent optionals rather
    # than sending null, so None never reaches Pydantic validation.
    kinds: Annotated[
        str,
        Field(description="Comma-separated failure kinds to keep, e.g. 'network,auth_failed,timeout' to hunt real breakage, or 'unclassified' to see only what the taxonomy could not name. Omit for all kinds. Naming 'cascade' here implies include_cascade=true — otherwise the default suppression would make that filter unanswerable. The full kind list (and what each means) is in the by_kind output schema."),
    ] = None,  # pyright: ignore[reportArgumentType]
    include_cascade: Annotated[
        bool,
        Field(description="Fold sibling-cancellation artifacts back into the counts. Default False: when one call in a parallel batch fails, the harness cancels its siblings and records each cancellation as its own error, so leaving them in multiplies that batch's apparent failure count. The suppressed total is always reported as `cascade_suppressed`."),
    ] = False,
    examples: Annotated[
        bool,
        Field(description="Attach a representative error excerpt to each kind and each unclassified shape. Default False, because error text is the expensive part of this payload and a first orienting call rarely needs it — turn it on once the counts tell you which kind or shape to look at."),
    ] = False,
    limit: Annotated[
        int,
        Field(description="Max rows per section (by_kind, unclassified, by_tool, by_session). Anything dropped is reported in that section's `*_overflow` field, never silently.", ge=1, le=200),
    ] = 10,
) -> SurveyFailuresResponse:
    """Find every failed tool call in a window, classified and counted — without knowing what the errors say.

    The entry point for "what broke?". Failure is otherwise not a queryable axis: you can slice transcripts by project, session, agent, role, pattern and date, but to reach a failure you have to guess its prose and regex for it. This reads the transcript's own `is_error` flag instead, so nothing depends on guessing vocabulary.

    Read the payload in this order. `total` / `sessions_affected` size the problem. `by_kind` splits it by what went wrong AND by `category` — most failure volume is category 'agent' (the model called a tool wrong and recovered), so filter to category 'environment' in your head when you are hunting real breakage. `unclassified` is the yield: recurring failure shapes no rule anticipated, ranked by how often they recurred. `by_tool` and `by_session` are drill-in targets.

    Then drill in with the tools you already have: grep_session / grep_sessions with errors_only=true on a hot session, audit_session_tools for one session's per-agent tool usage, read_turn for a specific moment. This tool orients; those read.

    Cost scales with the answer: only transcripts whose raw bytes contain a flagged error are parsed, and with `after` set, only those written since. Note the denominator scope — `by_tool.calls` counts calls in the SCANNED transcripts (the ones with at least one error), not corpus-wide, so read it as relative failure density between tools rather than an absolute reliability rate.
    """
    coverage.note(_CLAUDE_ONLY.format("survey"), logged=False)
    survey = run_failure_survey(
        projects=projects,
        after=after,
        before=before,
        kinds=_parse_kinds_or_raise(kinds),
        include_cascade=include_cascade,
    )
    if survey.total == 0:
        window = ""
        if after or before:
            window = f" in [{after or '...'}, {before or '...'})"
        # Name the remedy that is actually true. Suggesting "widen the window"
        # when N cascades were found and suppressed sends the caller chasing a
        # window that was never the problem.
        if survey.cascade_suppressed:
            remedy = (
                f"{survey.cascade_suppressed} sibling-cancellation artifact(s) WERE "
                f"found and suppressed — pass include_cascade=true to see them."
            )
        else:
            remedy = (
                "Widen the window, drop the `kinds` filter, or omit `projects` to "
                "survey every project."
            )
        raise ToolError(
            f"No failed tool calls found{window} across "
            f"{survey.sessions_scanned} scanned session(s)"
            + (f" for kinds={kinds}" if kinds else "")
            + ". "
            + remedy
        )
    return SurveyFailuresResponse.from_survey(survey, limit=limit, examples=examples)


# =============================================================================
# Conversion tools — copy a session into a subagent, or a subagent into a session
# =============================================================================


def _resolve_session_ref_for_convert(
    src_id: str, src_project: str | None
) -> SessionRef:
    """Resolve a session id/prefix to one SessionRef for conversion, or raise.

    Conversion reads the raw file itself, so resolution needs only filename
    identity (id, path, project) — no transcript parse at all. Scopes to
    `src_project` when given; otherwise searches all projects. Ambiguous
    prefixes raise with the candidate projects listed.
    """
    corpus = Corpus.find([src_id], [src_project] if src_project else None)
    return resolve_unique_ref(corpus.refs, src_id)


def _source_stats(path: Path) -> TranscriptStats:
    """Token/compaction stats for a conversion SOURCE transcript.

    Conversion operates on raw JSONL and never parses the source typed, but the
    caller of a conversion needs the source's headroom facts (context fill,
    compactions) to plan how it interrogates the copy. Reads through the shared
    transcript cache, so a source already listed or searched this session costs
    nothing extra. Works for either direction — sessions and subagent files share
    the transcript format.
    """
    return TranscriptStats.from_entries(load_transcript(path))


def _transcript_version(path: Path) -> str:
    """The Claude Code version a transcript was written under ("" if none found).

    A Codex conversion has no Claude version of its own; it borrows the parent
    session's, so the copy looks like it was written by the harness resuming it.
    """
    with open(path, "rb") as f:
        for line in f:
            if b'"version"' not in line:
                continue
            try:
                version = json.loads(line).get("version")
            except (json.JSONDecodeError, AttributeError):
                continue
            if isinstance(version, str) and version:
                return version
    return ""


def _resolve_agent_for_convert(src_id: str, src_project: str | None):
    """Resolve an agent id/prefix to (AgentFile, holding SessionRef, the paths of
    the agent's other copies), or raise.

    Finds the holding session(s) by filename FIRST (`Corpus.find(agents=True)`
    — a pure glob), then walks only those sessions' subagents dirs. A prefix
    matching agent files in more than one distinct full id raises with the
    holding projects listed, mirroring session-prefix ambiguity handling. No
    transcript is ever parsed.
    """
    proj_sel = [src_project] if src_project else None
    corpus = Corpus.find(
        [src_id], proj_sel, [Harness.claude.value], agents=True, only_there=True
    )

    matches: list[tuple[AgentFile, SessionRef, list[Path]]] = []
    for r in corpus.refs:
        for af, *others in agent_file_copies(r.held_at):
            if af.agent_id and PrefixId(af.agent_id) == src_id:
                elsewhere = _files_elsewhere([r], af.agent_id)
                matches.append((af, r, [*(other.path for other in others), *elsewhere]))

    if not matches:
        raise ToolError(f"No subagent matching: {src_id}")
    distinct = {af.agent_id for af, _, _ in matches}
    if len(distinct) > 1:
        where = ", ".join(sorted({r.project_path or "?" for _, r, _ in matches}))
        raise ToolError(
            f"Agent prefix {src_id!r} is ambiguous — it matches {len(distinct)} "
            f"distinct agents (in: {where}). Pass a longer id or scope with src_project."
        )
    return matches[0]


def _project_dirs_for(project_path: str) -> list[Path]:
    """Every encoded ~/.claude/projects dir that pools into a project.

    Title-collision detection must span the whole project (all worktrees), so we
    reuse load_conversations' worktree pooling and collect the parent dirs of the
    discovered transcript files.
    """
    refs = load_conversations(project_path)
    dirs: set[Path] = set()
    for ref in refs.values():
        dirs.add(ref.path.parent)
    return sorted(dirs)


@mcp.tool(annotations=_CONVERT_ANNOTATIONS)
def convert_session(
    direction: Annotated[
        Literal["session_to_subagent", "subagent_to_session"],
        Field(description="Which way to convert: 'session_to_subagent' copies a session into a resumable subagent; 'subagent_to_session' copies a subagent out to a top-level session."),
    ],
    src_id: Annotated[
        str,
        Field(description="Source id or prefix — a session id (session_to_subagent) or an agent id (subagent_to_session). Must resolve uniquely; an ambiguous prefix errors with the candidates listed."),
    ],
    src_project: Annotated[
        str | None,
        Field(description="Optional single project (path or bare name) to scope source resolution. Default: search all projects."),
    ] = None,
    dest_parent_session: Annotated[
        str | None,
        Field(description="session_to_subagent only: the session to parent the new subagent under. Default: the calling session. Errors if omitted and the calling session is unknown."),
    ] = None,
    dest_title: Annotated[
        str | None,
        Field(description="subagent_to_session only: custom title for the new session. Default: 'converted-<first 8 of src_id>'. Must be unique among custom titles in the dest project; a collision errors."),
    ] = None,
    dest_project: Annotated[
        str | None,
        Field(description="subagent_to_session only: project (path, or a name only one project has) to write the new session into. Default: the source's own project."),
    ] = None,
) -> ConvertSessionResponse:
    """Copy a session to a Claude subagent, or a Claude subagent to a top-level session. Originals are untouched. Codex session sources convert as text, omitting private reasoning and shortening tool output. The response supplies created identity, provenance, environment and handoff instructions. Resuming requires a compatible harness operation; creating a copy does not guarantee that capability. Interview replies are generated testimony, not original records."""
    if direction == "session_to_subagent":
        src = _resolve_session_ref_for_convert(src_id, src_project)

        parent_id = dest_parent_session or _current_claude_session_id()
        if not parent_id:
            raise ToolError(
                "dest_parent_session is required: the calling session is unknown (no "
                "Claude Code session registry entry and CLAUDE_CODE_SESSION_ID is not "
                "set), so there is no default parent. "
                "Pass the session id to parent the new subagent under."
            )

        # The parent session's on-disk directory is <projectDir>/<parentSessionId>.
        # Resolve it from the parent session itself so worktree-pooled parents land
        # in the right encoded dir (not assumed to be the source's project).
        parent = _resolve_session_ref_for_convert(parent_id, None)
        parent_session_dir = parent.path.with_suffix("")

        if src.harness is Harness.codex:
            try:
                result = convert_codex_session_to_subagent(
                    src_session_id=src.session_id.full,
                    src_records=CodexProvider().session_records(src.transcript_files()),
                    src_project_path=src.project_path or "",
                    dest_parent_session_id=parent.session_id.full,
                    dest_parent_session_dir=parent_session_dir,
                    claude_version=_transcript_version(parent.path),
                )
            except ValueError as e:
                raise ToolError(str(e))
            return ConvertSessionResponse.from_result(
                result, TranscriptStats(context_tokens=result.copy_context_tokens or 0)
            )

        _note_other_copies(src.path, (copy.path for copy in src.copies))

        # Subagents the SOURCE session ran are NOT copied — their results already
        # appear inline. Report the count so the caller knows context was folded in.
        # Conversion artifacts are excluded — they are copies, not dispatched runs.
        nested = sum(
            1 for sa in discover_subagents(*src.held_at)
            if not sa.is_conversion_artifact
        )

        # Read the source's headroom facts BEFORE writing anything: a stats
        # failure after the write would strand an artifact whose created_id the
        # caller never receives, and so can never delete.
        src_stats = _source_stats(src.path)

        result = convert_session_to_subagent(
            src_session_id=src.session_id.full,
            src_path=src.path,
            src_project_path=src.project_path or "",
            dest_parent_session_id=parent.session_id.full,
            dest_parent_session_dir=parent_session_dir,
            nested_agents=nested,
        )
        return ConvertSessionResponse.from_result(result, src_stats)

    # subagent_to_session
    af, holding, others = _resolve_agent_for_convert(src_id, src_project)
    _note_other_copies(af.path, others, "agent")
    agent_full = af.agent_id

    dest_proj_path = (
        resolve_project(dest_project) if dest_project else (holding.project_path or "")
    )
    if not dest_proj_path:
        raise ToolError(
            "Cannot determine destination project — the source has no project path "
            "and dest_project was not given."
        )

    title = dest_title or f"converted-{agent_full[:8]}"

    # `claude --resume "<title>"` resolves by scanning custom-title lines; a
    # duplicate breaks resolution, so refuse a colliding title up front.
    taken = existing_custom_titles(_project_dirs_for(dest_proj_path))
    if title in taken:
        raise ToolError(
            f"Title {title!r} already exists in project {Path(dest_proj_path).name!r} — "
            f"`claude --resume` resolves by title, so it must be unique. Pass a distinct dest_title."
        )

    # Write into the same encoded dir the source's session lives in (the project's
    # main transcript dir), so the new session is discoverable under that project.
    dest_proj_dir = holding.path.parent if not dest_project else _dest_project_dir(dest_proj_path)

    # src_project_path is the HOLDING project (where the source subagent lives),
    # not the destination. This is what gets stamped into provenance/from.project
    # and _converted_from.project. The response.project continues to carry the
    # destination project (set on ConversionResult.project via the caller below).
    src_proj_path = holding.project_path or ""

    # Same ordering rule as the other direction: stats before the write, so a
    # stats failure can't leave a written session the caller was never told about.
    src_stats = _source_stats(af.path)

    try:
        result = convert_subagent_to_session(
            src_agent_id=agent_full,
            src_path=af.path,
            src_project_path=src_proj_path,
            dest_project_dir=dest_proj_dir,
            dest_title=title,
        )
    except FileExistsError as e:
        raise ToolError(str(e))
    # Override result.project to the destination (conversion.py sets it to
    # src_project_path; callers expect response.project == destination project).
    result.project = dest_proj_path
    return ConvertSessionResponse.from_result(result, src_stats)


def _dest_project_dir(project_path: str) -> Path:
    """The main-worktree encoded dir for a project, for writing a new session into.

    Reuses load_conversations' pooling to find where the project's main-worktree
    transcripts live (the first transcript with worktree=None). Falls back to the
    canonical encoded dir derived from the path when the project has no sessions
    yet.
    """
    refs = load_conversations(project_path)
    for ref in refs.values():
        if ref.worktree is None:
            return ref.path.parent
    # No main-worktree session on disk yet — derive the encoded dir from the path.
    from ._claude_paths import _canonicalize_path, _get_project_dir

    return _get_project_dir(_canonicalize_path(project_path))


def _resolve_artifact_for_rewind(
    src_id: str, src_project: str | None
) -> tuple[str, str, Path]:
    """Resolve a session-or-agent id to (kind, full_id, path) for rewind, or raise.

    Accepts EITHER a session id or an agent id (you rewind whatever a convert
    produced), scoped to `src_project` when given. Delegates to the shared
    artifact resolver (the same one delete_conversions uses), which enforces the
    minimum-id-length floor — an in-place mutation must not fire on a sloppy
    prefix — and raises on an ambiguous prefix with the candidates listed.

    Resolution is filename-only end to end (`Corpus.find(agents=True)` +
    `resolve_artifacts`): parsing every transcript just to resolve one id is a
    full-corpus read that times out the MCP call mid-mutation (and even one
    busy project's parse is multi-second). An id that matches no filename still
    flows through the resolver with an empty corpus, so it remains the single
    authority for both the too-short guard and the no-match message.
    """
    proj_sel = [src_project] if src_project else None
    corpus = Corpus.find([src_id], proj_sel, agents=True, only_there=True)
    _, kind, full_id, path = resolve_artifacts([src_id], corpus.refs)[0]
    # A Claude session can have only its agents in the project asked for.
    ref = next((r for r in corpus.refs if r.path == path), None)
    absent = ref is not None and ref.harness is Harness.claude and not ref.path.exists()
    if not kind or path is None or absent:
        raise ToolError(f"No session or subagent matching: {src_id}")
    if ref is None:
        others = [*_files_of_agent(corpus.refs, path)[1:], *_files_elsewhere(corpus.refs, full_id)]
    else:
        others = [copy.path for copy in (*ref.copies, *ref.elsewhere)]
    for other in others:
        if other.exists():
            coverage.note(
                f"Warning: this rewinds {path} only. Its copy at {other} is unchanged.",
                logged=False,
            )
    return (kind, full_id, path)


@mcp.tool(annotations=_REWIND_ANNOTATIONS)
def rewind_transcript(
    src_id: Annotated[
        str,
        Field(description="The conversion artifact to rewind — a session id or an agent id (prefixes accepted, but must resolve uniquely and be at least 6 chars). Only artifacts created by convert_session can be rewound."),
    ],
    turn: Annotated[
        str,
        Field(description="Turn UUID (or prefix) to cut at — a user/assistant line in this transcript. Discover it by running browse_session / read_turn / grep_session against the artifact id itself (browse_session accepts a converted subagent's agent id). convert_session PRESERVES source turn UUIDs, so a turn id from the ORIGINAL session is also a valid cut point on the artifact."),
    ],
    cut: Annotated[
        Literal["after", "before"],
        Field(description="'after' (default): keep through the named turn — it becomes the new tail. 'before': discard the named turn and everything after it — use this to rewind to just before a user prompt so you can re-drive from there."),
    ] = "after",
    src_project: Annotated[
        str | None,
        Field(description="Optional single project (path or bare name) to scope source resolution. Default: search all projects."),
    ] = None,
) -> RewindTranscriptResponse:
    """Truncate a converted transcript IN PLACE at a chosen turn, discarding everything after — so the artifact resumes from that earlier point.

    For rewinding a converted session or subagent back to a known turn to replay it: re-run a skill from a fixed starting state, regenerate a different user prompt, or retry from before a branch you didn't like. The cut is in place and destructive — the discarded tail is gone (this is not a copy; use convert_session if you want to preserve the original).

    ONLY conversion artifacts are eligible: the file must carry an x-converter-provenance line (the same "this is ours to mutate" trust surface delete_conversions keys off). A real session or normally-dispatched subagent is refused untouched — we never truncate a transcript we didn't write. Unlike delete_conversions, a converted SESSION is eligible (it is yours to replay), and there is no growth guard: rewinding a resumed/grown artifact is the whole point.

    cut='after' keeps through the named turn; cut='before' drops the named turn onward (rewind to just before a user prompt to regenerate it). After the cut the tail is trimmed to a resumable boundary — trailing noise and any dangling assistant tool_use (which would otherwise break resume) are dropped and reported. The response leads with the artifact id and the exact `invocation` to resume it (SendMessage for a subagent, `claude -r` for a session); `lines_at_creation` is re-stamped so the artifact stays deletable by delete_conversions."""
    _validate_turn_id(turn)
    kind, full_id, path = _resolve_artifact_for_rewind(src_id, src_project)

    if not is_conversion_artifact(path):
        raise ToolError(
            f"{kind} {full_id[:12]} is not a conversion artifact (no "
            f"x-converter-provenance line) — refusing to rewind a transcript we "
            f"didn't write. Convert it first with convert_session if you want a "
            f"mutable copy."
        )

    try:
        result = rewind_transcript_file(
            transcript_path=path,
            artifact_id=full_id,
            kind=kind,
            turn=turn,
            cut=cut,
        )
    except ValueError as e:
        raise ToolError(str(e))
    return RewindTranscriptResponse.from_result(result)


# Refusal reasons (kept as constants so the sweep and explicit-id paths share
# identical wording, and tests can assert on stable substrings).
_REFUSE_NOT_CONVERSION = (
    "not a conversion artifact (no x-converter-provenance line) — refusing to "
    "delete a real session or subagent"
)
_REFUSE_GROWTH = (
    "conversion has been resumed or built upon since creation; someone may depend "
    "on it — confirm with the user before removing. Pass force=true with this id if "
    "you created this conversion and have captured what you need from it."
)
_REFUSE_SESSION = (
    "converted sessions are for humans to manage; delete_conversions only removes "
    "subagent conversions. Remove the file manually."
)


@mcp.tool(annotations=_DELETE_ANNOTATIONS)
def delete_conversions(
    ids: Annotated[
        Optional[list[str]],
        Field(description="Conversion artifact ids (agent ids, prefixes accepted) to delete. Omit to delete ALL conversion-tagged SUBAGENTS under the calling session. Converted SESSIONS are never deletable by this tool (even by explicit id) — remove those files manually."),
    ] = None,
    force: Annotated[
        bool,
        Field(description="Delete a listed conversion even though it has been resumed since creation. Honored ONLY for ids you name in `ids` — force with `ids` omitted is an error, so the sweep stays conservative and keeps reporting resumed artifacts in `refused`. This is the escape hatch for the interview pattern: converting a session, asking it one batched question (which IS a resume), then removing the copy you just made. It does not weaken any other guard — a real session, a normally-dispatched subagent, and a converted session are still refused."),
    ] = False,
) -> DeleteConversionsResponse:
    """Delete SUBAGENT conversion artifacts created by convert_session — and ONLY those.

    Each subagent id is verified to carry a valid x-converter-provenance line (the sole trust surface — meta.json is rewritten on resume and isn't trusted) before anything is removed. Two guards protect a tagged artifact from deletion: if its line count has grown past `lines_at_creation`, it was resumed or built upon and is refused (someone may now depend on it); ids that resolve to a real but NON-conversion artifact (or don't resolve at all) are refused with a per-id reason. Only the growth guard is escapable, and only for explicitly listed ids, with `force` — use it on a conversion you created and are done interrogating. This tool can never delete a genuine session or a normally-dispatched subagent.

    Converted SESSIONS are refused unconditionally — even when tagged, passed by explicit id, and forced — because a session is for a human to open and manage; remove its file manually if you mean to.

    Omit `ids` to sweep every conversion-tagged subagent under the calling session that passes the growth guard (a cleanup-after-yourself default); grown ones are reported in `refused`, not silently skipped."""
    deleted: list[DeletedConversion] = []
    refused: list[RefusedDeletion] = []

    if force and ids is None:
        # force is a per-artifact judgment ("I made this one and I'm done with
        # it"), not a mode. Blanket-forcing a sweep would delete conversions the
        # caller never created, so the sweep never honors it.
        raise ToolError(
            "force=true requires explicit ids: it is only honored for conversions you "
            "name. A sweep (ids omitted) stays conservative — resumed conversions under "
            "the calling session are reported in `refused`. Re-call with the ids you "
            "want removed."
        )

    if ids is None:
        # Sweep mode: every conversion subagent under the calling session only.
        current = _current_claude_session_id()
        if not current:
            raise ToolError(
                "Cannot sweep: the calling session is unknown (no Claude Code session "
                "registry entry and CLAUDE_CODE_SESSION_ID is not set). Pass explicit "
                "ids instead."
            )
        try:
            holding = _resolve_session_ref_for_convert(current, None)
        except ToolError as e:
            raise ToolError(
                f"delete_conversions sweep failed: could not resolve the calling "
                f"session ({current!r}): {e}. "
                f"Pass explicit ids instead of relying on the sweep."
            ) from e
        for files in agent_file_copies(holding.held_at):
            if not all(file.is_conversion_artifact for file in files):
                continue
            agent_id = files[0].agent_id
            if any(growth_exceeded(file.path) for file in files):
                refused.append(RefusedDeletion(id=agent_id, reason=_REFUSE_GROWTH))
                continue
            for file in files:
                delete_agent_conversion(file.path)
                deleted.append(
                    DeletedConversion(id=agent_id, kind="subagent", path=str(file.path))
                )
        return DeleteConversionsResponse(deleted=deleted, refused=refused)

    # Resolve all ids over a filename-only corpus, narrowed to the holding
    # session(s) by filename first, so an unscoped delete never parses a
    # transcript (the full-corpus-parse hazard rewind hit). Ids that match
    # nothing by name fall through to resolve_artifacts as no-match
    # placeholders and are refused per-id below.
    corpus = Corpus.find(ids, agents=True)
    resolved = resolve_artifacts(ids, corpus.refs)
    # Listed before anything is deleted: two ids can name one agent.
    files_of = {
        full_id: _files_of_agent(corpus.refs, path)
        for _, kind, full_id, path in resolved
        if kind == "subagent" and path is not None
    }

    for raw_id, kind, full_id, path in resolved:
        if not kind or path is None:
            refused.append(
                RefusedDeletion(id=raw_id, reason="no session or subagent matches this id")
            )
            continue
        if kind == "session":
            # Sessions are never deletable here — even tagged ones.
            refused.append(RefusedDeletion(id=raw_id, reason=_REFUSE_SESSION))
            continue
        # subagent, with its files in any copies of the session
        files = files_of.pop(full_id, None)
        if files is None:
            continue  # another of these ids was the same agent
        if not all(map(is_conversion_artifact, files)):
            refused.append(RefusedDeletion(id=raw_id, reason=_REFUSE_NOT_CONVERSION))
            continue
        # force overrides the growth guard, and only here — the caller named this
        # exact artifact, so "someone may depend on it" is their call to make.
        if not force and any(map(growth_exceeded, files)):
            refused.append(RefusedDeletion(id=raw_id, reason=_REFUSE_GROWTH))
            continue
        for file in files:
            delete_agent_conversion(file)
            deleted.append(DeletedConversion(id=full_id, kind="subagent", path=str(file)))

    return DeleteConversionsResponse(deleted=deleted, refused=refused)


if os.environ.get(ANSWERING):
    _everywhere.answer_others()


def main():
    logs.configure()
    # Searching history is never more urgent than what the machine is in use for.
    os.nice(10)
    sys.stdin = io.TextIOWrapper(work.HangUpNotice(sys.stdin.buffer.raw, work.stop_all))
    mcp.run()
