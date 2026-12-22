"""Extract subagent spawn/completion data from a session transcript.

Parses agent tool_use blocks (spawn) and their corresponding tool_result
blocks (completion) to build a list of subagents with metadata: agentId,
timestamp, status, tokens, duration, description, prompt, and result text.

Three tool names dispatch agents:
- "Agent" — current foreground subagent tool (has subagent_type, prompt, description)
- "Task" — older name for the same foreground tool (identical shape, used pre-Mar 2026)
- "TaskCreate" — background task API (has subject, description, activeForm)

Async agents report back via task-notification entries later in the
transcript. We parse those to update status from async_launched to
completed (or whatever the notification says).

Optionally joins against saved .output files from --task-output-dir to
report output file stats and compaction detection.
"""

import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Union

from .models import (
    AGENT_TOOL_NAMES,
    AssistantTranscriptEntry,
    CompactionEvent,
    ContentItem,
    HumanEntry,
    QueueOperationTranscriptEntry,
    TextContent,
    ToolResultContent,
    ToolResultEntry,
    ToolUseContent,
    TranscriptEntry,
    TranscriptStats,
    collect_tool_calls,
    extract_text,
    substantive_human_text,
)
from .conversion import read_provenance
from .parser import best_copy_first, load_transcript
from .utils import PrefixId, collapse_ws


@dataclass
class SubagentInfo:
    """Metadata about a single subagent spawned during a session."""

    tool_use_id: PrefixId
    agent_id: PrefixId = PrefixId("")
    subagent_type: str = ""
    description: str = ""
    prompt: str = ""
    result_text: str = ""
    status: str = "unknown"
    timestamp: Optional[datetime] = None

    # Discovery provenance — how this subagent was found. See discover_subagents.
    #   "dispatched"    — seen in the parent transcript AND its on-disk transcript was found
    #   "dispatch_only" — seen in the parent transcript, but no on-disk transcript matched
    #   "orphan"        — on-disk transcript with no correlating parent dispatch
    #                     (workflow-orchestrated agents, or any spawn the parent didn't record)
    source: str = ""
    # Workflow run id for agents under subagents/workflows/<runId>/, else None.
    workflow_run_id: Optional[str] = None
    # Conversion artifact (made by convert_session), not a real dispatched run.
    is_conversion_artifact: bool = False
    # Other files of this agent's transcript, when copies of the session have one.
    other_transcripts: list[Path] = field(default_factory=list)

    # Completion stats (from toolUseResult on completed agents)
    # Optional here is meaningful — distinguishes "no data" from "zero usage"
    total_duration_ms: Optional[int] = None
    total_tokens: Optional[int] = None
    total_tool_use_count: Optional[int] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    cache_creation_input_tokens: Optional[int] = None
    cache_read_input_tokens: Optional[int] = None

    # Tool name frequency from output file
    tool_name_counts: dict[str, int] = field(default_factory=dict)

    # Output file (from async_launched or /tmp path)
    output_file: str = ""
    output_file_resolved: str = ""  # actual path found (may differ if --task-output-dir)
    output_file_exists: bool = False
    output_file_size: int = 0
    output_entry_count: int = 0
    compaction_events: list[CompactionEvent] = field(default_factory=list)

    def __post_init__(self):
        if not isinstance(self.agent_id, PrefixId):
            self.agent_id = PrefixId(self.agent_id)
        if not isinstance(self.tool_use_id, PrefixId):
            self.tool_use_id = PrefixId(self.tool_use_id)

    @property
    def total_input_tokens(self) -> Optional[int]:
        """Total input tokens (input + cache_creation + cache_read)."""
        if self.input_tokens is None:
            return None
        return (
            (self.input_tokens or 0)
            + (self.cache_creation_input_tokens or 0)
            + (self.cache_read_input_tokens or 0)
        )


def _parse_agent_spawn(
    tool_id: str, tool_name: str, inp: dict[str, Any], timestamp: datetime
) -> SubagentInfo:
    """Create SubagentInfo from a tool_use block's input.

    Agent/Task share the same fields (subagent_type, description, prompt).
    TaskCreate uses different fields (subject, description, activeForm).
    """
    if tool_name == "TaskCreate":
        return SubagentInfo(
            tool_use_id=PrefixId(tool_id),
            subagent_type="background",
            description=inp.get("subject", inp.get("description", "")),
            prompt=inp.get("description", ""),
            timestamp=timestamp,
        )
    # Agent or Task — same shape
    return SubagentInfo(
        tool_use_id=PrefixId(tool_id),
        subagent_type=inp.get("subagent_type", ""),
        description=inp.get("description", ""),
        prompt=inp.get("prompt", ""),
        timestamp=timestamp,
    )


def extract_subagents(transcript_path: Path) -> list[SubagentInfo]:
    """Load a session transcript and extract its agent tool spawns.

    Thin wrapper over extract_subagents_from_entries — call that directly when
    the transcript is already parsed (e.g. the orientation hot path) to avoid
    re-reading the file.
    """
    return extract_subagents_from_entries(load_transcript(transcript_path))


def extract_subagents_from_entries(
    entries: list[TranscriptEntry],
) -> list[SubagentInfo]:
    """Extract all agent tool spawns with results from parsed transcript entries.

    Detects three tool names: Agent (current), Task (older, same shape), and
    TaskCreate (background task API, different fields).

    Handles three result patterns:
    1. Sync completed — toolUseResult dict with status=completed, full stats
    2. Async launched — toolUseResult dict with status=async_launched, outputFile
       Completion arrives later via task-notification XML in a user entry
    3. Rejected — toolUseResult is string containing "rejected"

    Returns SubagentInfo list ordered by appearance in the transcript.
    """
    spawns: dict[str, SubagentInfo] = {}  # keyed by tool_use_id
    spawn_order: list[str] = []
    # Reverse lookup: agentId -> tool_use_id (for task-notification matching)
    agent_id_map: dict[str, str] = {}

    for entry in entries:
        if isinstance(entry, AssistantTranscriptEntry):
            for item in entry.message.content:
                if isinstance(item, ToolUseContent) and item.name in AGENT_TOOL_NAMES:
                    info = _parse_agent_spawn(
                        item.id, item.name, item.input, entry.timestamp
                    )
                    spawns[item.id] = info
                    spawn_order.append(item.id)

        elif isinstance(entry, ToolResultEntry):
            tur = entry.toolUseResult
            content_items = _content_as_list(entry.message.content)

            # Case 1a: dict toolUseResult with agentId (Agent/Task sync or async_launched)
            if isinstance(tur, dict) and "agentId" in tur:
                matched_id = _find_tool_use_id(content_items, spawns)
                if matched_id:
                    info = spawns[matched_id]
                    info.agent_id = PrefixId(tur.get("agentId", ""))
                    info.status = tur.get("status", "unknown")
                    info.output_file = tur.get("outputFile", "")

                    # Build reverse lookup for task-notification matching
                    if info.agent_id:
                        agent_id_map[info.agent_id] = matched_id

                    _apply_completion_stats(info, tur)

                    # Extract result text from sync completions
                    if info.status not in ("async_launched", "rejected"):
                        info.result_text = _extract_tool_result_text(
                            content_items, matched_id
                        )

            # Case 1b: dict toolUseResult with task (TaskCreate result)
            elif isinstance(tur, dict) and "task" in tur:
                matched_id = _find_tool_use_id(content_items, spawns)
                if matched_id:
                    task_info = tur["task"]
                    info = spawns[matched_id]
                    info.agent_id = PrefixId(str(task_info.get("id", "")))
                    info.status = "background"
                    # Build reverse lookup using task ID
                    if info.agent_id:
                        agent_id_map[info.agent_id] = matched_id

            # Case 2: rejected tool call (string toolUseResult)
            elif isinstance(tur, str) and "rejected" in tur.lower():
                matched_id = _find_tool_use_id(content_items, spawns)
                if matched_id:
                    spawns[matched_id].status = "rejected"

            # Case 3: task-notification in content
            notification_text = _extract_notification_text(content_items)
            if notification_text:
                _update_from_notification(notification_text, spawns, agent_id_map)

        # Case 4: task-notification in queue-operation entry
        elif isinstance(entry, QueueOperationTranscriptEntry):
            notification_text = _extract_notification_text(entry.content)
            if notification_text:
                _update_from_notification(notification_text, spawns, agent_id_map)

    return [spawns[tid] for tid in spawn_order if tid in spawns]


# =============================================================================
# Bottom-up discovery: walk the on-disk subagent transcripts
# =============================================================================
#
# extract_subagents (above) is the TOP-DOWN view: it parses the parent
# transcript's Task/Agent/TaskCreate blocks, so it only ever sees agents whose
# spawn the parent recorded. A child agent whose dispatch isn't in the parent —
# notably workflow-orchestrated agents under subagents/workflows/<runId>/ — is
# invisible to it.
#
# collect_agent_files is the BOTTOM-UP counterpart: it walks the filesystem
# tree where Claude Code stores child transcripts and finds every agent-*.jsonl,
# orphan or not. discover_subagents reconciles the two. (The walk mirrors the
# claude-agent-sdk's _collect_agent_files / _resolve_subagents_dir, which we
# reimplement here rather than vendoring — see _claude_paths.py for why the
# path-resolution slice was the only part worth carrying.)


@dataclass
class AgentFile:
    """An on-disk subagent transcript located by the filesystem walk.

    `tool_use_id`/`agent_type`/`description` come from the `.meta.json` sidecar
    Claude Code writes next to each transcript; older sessions may lack it, in
    which case those stay empty and correlation falls back to `agent_id`.
    """

    agent_id: str  # full id, from the agent-<id>.jsonl filename
    path: Path  # the transcript file
    workflow_run_id: Optional[str] = None  # runId if under subagents/workflows/<runId>/
    agent_type: str = ""  # meta.json agentType
    description: str = ""  # meta.json description
    tool_use_id: str = ""  # meta.json toolUseId (links back to a parent dispatch)
    # Conversion artifact — keyed on the provenance line; conversion.py owns the why.
    is_conversion_artifact: bool = False


def resolve_subagents_dir(session_path: Path) -> Path:
    """Map a session transcript path to its subagents directory.

    The session file lives at `<projectDir>/<sessionId>.jsonl` and its child
    agent transcripts at `<projectDir>/<sessionId>/subagents/`. Resolution is
    purely relative to where the session file already is, so worktree-pooled
    sessions resolve correctly without re-deriving the project dir.
    """
    return session_path.with_suffix("") / "subagents"


def _workflow_run_id(path: Path, base_dir: Path) -> Optional[str]:
    """Extract the workflow runId from a transcript path, if it's under workflows/."""
    try:
        parts = path.relative_to(base_dir).parts
    except ValueError:
        parts = path.parts
    if "workflows" in parts:
        idx = parts.index("workflows")
        if idx + 1 < len(parts):
            return parts[idx + 1]
    return None


def _read_agent_meta(transcript_path: Path) -> dict[str, Any]:
    """Read the `.meta.json` sidecar next to an agent transcript. Empty dict if absent."""
    meta_path = transcript_path.with_suffix(".meta.json")
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def collect_agent_files(subagents_dir: Path) -> list[AgentFile]:
    """Recursively collect every `agent-*.jsonl` transcript under a subagents dir.

    Walks nested directories (notably `workflows/<runId>/`) and reads each
    transcript's `.meta.json` sidecar. Returns AgentFile records sorted by
    filename for stable ordering. Empty list if the directory doesn't exist.
    """
    if not subagents_dir.is_dir():
        return []

    found: list[AgentFile] = []

    def _walk(current: Path) -> None:
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if entry.is_dir():
                _walk(entry)
            elif (
                entry.is_file()
                and name.startswith("agent-")
                and name.endswith(".jsonl")
            ):
                agent_id = name[len("agent-") : -len(".jsonl")]
                meta = _read_agent_meta(entry)
                found.append(
                    AgentFile(
                        agent_id=agent_id,
                        path=entry,
                        workflow_run_id=_workflow_run_id(entry, subagents_dir),
                        agent_type=meta.get("agentType", ""),
                        description=meta.get("description", ""),
                        tool_use_id=meta.get("toolUseId", ""),
                        is_conversion_artifact=read_provenance(entry) is not None,
                    )
                )

    _walk(subagents_dir)
    return found


def agent_file_copies(session_paths: Iterable[Path]) -> list[list[AgentFile]]:
    """Each agent any copy of a session holds, as its files with the best first."""
    held: dict[str, list[AgentFile]] = {}
    for session_path in session_paths:
        for file in collect_agent_files(resolve_subagents_dir(session_path)):
            held.setdefault(file.agent_id, []).append(file)
    return [best_copy_first(files) for files in held.values()]


def _attach_transcript_file(info: SubagentInfo, path: Path) -> None:
    """Point a SubagentInfo at its on-disk transcript (resolved output file)."""
    info.output_file_resolved = str(path)
    try:
        info.output_file_size = path.stat().st_size
        info.output_file_exists = True
    except OSError:
        info.output_file_exists = False


def _dispatches(session_paths: Sequence[Path]) -> list[SubagentInfo]:
    """Every spawn any copy of a session recorded, once, the first copy's first.

    Copies share the spawns from before they parted. One that parted before an
    agent finished never got its result, so a copy that has the result wins.
    """
    by_tool_use: dict[str, SubagentInfo] = {}
    for path in session_paths:
        try:
            spawns = extract_subagents(path)
        except FileNotFoundError:
            continue  # this copy is only the session's agents
        for spawn in spawns:
            held = by_tool_use.get(spawn.tool_use_id.full)
            if held is None or (spawn.result_text and not held.result_text):
                by_tool_use[spawn.tool_use_id.full] = spawn
    return list(by_tool_use.values())


def discover_subagents(
    session_path: Path,
    *copies: Path,
    entries: Optional[list[TranscriptEntry]] = None,
) -> list[SubagentInfo]:
    """Full subagent population for a session: parent dispatches + orphan files.

    Reconciles the top-down dispatch graph (extract_subagents) with the
    bottom-up filesystem walk (collect_agent_files):

      - A dispatch that matches an on-disk transcript (by the sidecar's
        toolUseId, falling back to agentId) is enriched in place — its agent_id
        is backfilled if missing, its transcript path resolved, source set to
        "dispatched".
      - A transcript with no correlating dispatch becomes a fresh orphan
        SubagentInfo (source="orphan"); its prompt/result/stats are recovered
        later from the transcript by scan_output_file_stats.
      - A dispatch with no on-disk transcript (rejected, never ran, or cleaned
        up) is kept with source="dispatch_only".

    Dispatched/dispatch_only entries preserve parent transcript order; orphans
    follow, ordered by filename.

    `copies` are the session's transcripts in other project directories. Agents
    are the union of what all of them ran, each listed once: from its best file,
    with the rest in `other_transcripts`.

    Pass `entries` when the parent transcript is already parsed (the orientation
    hot path) to skip re-reading it; otherwise the session file is loaded.
    """
    dispatched = (
        extract_subagents_from_entries(entries)
        if entries is not None
        else (_dispatches([session_path, *copies]) if copies else extract_subagents(session_path))
    )
    files = agent_file_copies([session_path, *copies])

    by_tool_use: dict[str, SubagentInfo] = {}
    by_agent_id: dict[str, SubagentInfo] = {}
    for sa in dispatched:
        if sa.tool_use_id:
            by_tool_use[sa.tool_use_id.full] = sa
        if sa.agent_id:
            by_agent_id[sa.agent_id.full] = sa

    matched: set[int] = set()
    orphans: list[SubagentInfo] = []

    for af, *others in files:
        target: Optional[SubagentInfo] = None
        if af.tool_use_id and af.tool_use_id in by_tool_use:
            target = by_tool_use[af.tool_use_id]
        elif af.agent_id in by_agent_id:
            target = by_agent_id[af.agent_id]
        if target is not None and id(target) in matched:
            target = None  # a second agent for one dispatch is an agent of its own

        if target is not None:
            if not target.agent_id:
                target.agent_id = PrefixId(af.agent_id)
            target.workflow_run_id = af.workflow_run_id
            target.source = "dispatched"
            target.is_conversion_artifact = af.is_conversion_artifact
            target.other_transcripts = [other.path for other in others]
            _attach_transcript_file(target, af.path)
            matched.add(id(target))
        else:
            info = SubagentInfo(
                tool_use_id=PrefixId(af.tool_use_id),
                agent_id=PrefixId(af.agent_id),
                subagent_type=af.agent_type,
                description=af.description,
                workflow_run_id=af.workflow_run_id,
                source="orphan",
                is_conversion_artifact=af.is_conversion_artifact,
                other_transcripts=[other.path for other in others],
            )
            _attach_transcript_file(info, af.path)
            orphans.append(info)

    for sa in dispatched:
        if id(sa) not in matched:
            sa.source = "dispatch_only"

    return dispatched + orphans


def _content_as_list(
    content: Union[str, list[ContentItem]],
) -> list[ContentItem]:
    """Normalize message content to a list (parser usually does this, but be safe)."""
    if isinstance(content, list):
        return content
    return []


def _apply_completion_stats(info: SubagentInfo, tur: dict[str, Any]) -> None:
    """Apply token/duration stats from a toolUseResult dict."""
    if "totalDurationMs" in tur:
        info.total_duration_ms = tur["totalDurationMs"]
    if "totalTokens" in tur:
        info.total_tokens = tur["totalTokens"]
    if "totalToolUseCount" in tur:
        info.total_tool_use_count = tur["totalToolUseCount"]

    usage = tur.get("usage", {})
    if usage:
        info.input_tokens = usage.get("input_tokens")
        info.output_tokens = usage.get("output_tokens")
        info.cache_creation_input_tokens = usage.get("cache_creation_input_tokens")
        info.cache_read_input_tokens = usage.get("cache_read_input_tokens")


def _extract_notification_text(
    content: Union[str, list[ContentItem], None],
) -> Optional[str]:
    """Extract task-notification XML from entry content."""
    if content is None:
        return None
    if isinstance(content, str) and "<task-notification>" in content:
        return content
    if isinstance(content, list):
        for item in content:
            if isinstance(item, TextContent) and "<task-notification>" in item.text:
                return item.text
    return None


def _update_from_notification(
    text: str,
    spawns: dict[str, SubagentInfo],
    agent_id_map: dict[str, str],
) -> None:
    """Parse a task-notification XML string and update the matching subagent."""
    task_id_match = re.search(r"<task-id>([^<]+)</task-id>", text)
    status_match = re.search(r"<status>([^<]+)</status>", text)
    if not task_id_match:
        return

    agent_id = task_id_match.group(1).strip()
    status = status_match.group(1).strip() if status_match else "completed"

    # Look up which spawn this agent corresponds to
    tool_use_id = agent_id_map.get(agent_id)
    if not tool_use_id or tool_use_id not in spawns:
        return

    info = spawns[tool_use_id]
    info.status = status

    # Extract result text from notification
    result_match = re.search(r"<result>([\s\S]*?)</result>", text)
    if result_match and not info.result_text:
        info.result_text = result_match.group(1).strip()

    # Extract usage stats if present in the notification
    usage_match = re.search(r"<usage>([\s\S]*?)</usage>", text)
    if usage_match:
        usage_text = usage_match.group(1)
        tokens_match = re.search(r"total_tokens:\s*(\d+)", usage_text)
        tools_match = re.search(r"tool_uses:\s*(\d+)", usage_text)
        duration_match = re.search(r"duration_ms:\s*(\d+)", usage_text)

        if tokens_match and info.total_tokens is None:
            info.total_tokens = int(tokens_match.group(1))
        if tools_match and info.total_tool_use_count is None:
            info.total_tool_use_count = int(tools_match.group(1))
        if duration_match and info.total_duration_ms is None:
            info.total_duration_ms = int(duration_match.group(1))


def _find_tool_use_id(
    content: list[ContentItem],
    spawns: dict[str, SubagentInfo],
) -> Optional[str]:
    """Find the tool_use_id in content that matches a known spawn."""
    for item in content:
        if isinstance(item, ToolResultContent) and item.tool_use_id in spawns:
            return item.tool_use_id
    return None


def _extract_tool_result_text(
    content: list[ContentItem],
    tool_use_id: str,
) -> str:
    """Extract result text from a sync agent's tool_result content."""
    for item in content:
        if isinstance(item, ToolResultContent) and item.tool_use_id == tool_use_id:
            if isinstance(item.content, str):
                return item.content
            elif isinstance(item.content, list):
                parts = []
                for block in item.content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        parts.append(block.get("text", ""))
                return "\n".join(parts)
    return ""


def _first_user_text(entries: list[TranscriptEntry]) -> str:
    """First human turn's text — a subagent's spawn prompt, recovered from its transcript.

    Routes through `substantive_human_text` (the single source of truth for "what
    did the human actually say"): it recovers command-args prompts and skips
    command scaffolding, interrupt sentinels, and teammate DMs — so a leading
    `<teammate-message>` orchestration DM is never mistaken for the spawn prompt.

    A team-worker orphan agent may have NO substantive human turn at all — its
    real driving instruction is a teammate DM. Rather than show an empty prompt,
    fall back to the first teammate message rendered from its parsed structure as
    `[teammate: <sender>] <body>` (never the raw XML).
    """
    first_teammate: Optional[str] = None
    for entry in entries:
        if not isinstance(entry, HumanEntry):
            continue
        text = substantive_human_text(entry)
        if text:
            return text
        if first_teammate is None:
            tm = entry.teammate_message
            if tm is not None:
                body = tm.body.strip()
                first_teammate = f"[teammate: {tm.teammate_id}] {body}".strip()
    return first_teammate or ""


def _last_assistant_text(entries: list[TranscriptEntry]) -> str:
    """Last assistant turn's text — a subagent's result, recovered from its transcript."""
    for entry in reversed(entries):
        if isinstance(entry, AssistantTranscriptEntry):
            text = extract_text(entry).strip()
            if text:
                return text
    return ""


def resolve_output_files(
    subagents: list[SubagentInfo],
    task_output_dir: Optional[Path] = None,
) -> None:
    """Check output file availability and optionally join with saved copies.

    Mutates SubagentInfo in place: sets output_file_resolved, output_file_exists,
    output_file_size.
    """
    # Build agentId -> saved file map from task_output_dir
    saved_files: dict[str, Path] = {}
    if task_output_dir and task_output_dir.is_dir():
        for output_path in task_output_dir.glob("*.output"):
            agent_id = _read_agent_id(output_path)
            if agent_id:
                saved_files[agent_id] = output_path

    for info in subagents:
        # Try saved files first (by agentId)
        if info.agent_id and info.agent_id in saved_files:
            resolved = saved_files[info.agent_id]
            info.output_file_resolved = str(resolved)
            info.output_file_exists = True
            info.output_file_size = resolved.stat().st_size
            continue

        # If discover_subagents already resolved the on-disk transcript, leave
        # it — the filesystem walk is the canonical location. task_output_dir
        # above is the only thing allowed to override it.
        if info.output_file_resolved:
            continue

        # Fall back to original outputFile path
        if info.output_file:
            p = Path(info.output_file)
            info.output_file_resolved = str(p)
            if p.exists():
                info.output_file_exists = True
                info.output_file_size = p.stat().st_size


def scan_output_file_stats(
    subagents: list[SubagentInfo],
    keep_entries: bool = False,
) -> dict[str, list[TranscriptEntry]]:
    """For subagents with available output files, compute stats and detect compaction.

    Uses load_transcript + TranscriptStats.from_entries() to parse the output
    file, then backfills any missing stats on SubagentInfo (tokens, tools,
    duration) and populates compaction events.

    Also counts tool name frequency into info.tool_name_counts.

    Returns {agent_id: entries} when keep_entries=True, empty dict otherwise.
    """
    entries_map: dict[str, list[TranscriptEntry]] = {}

    for info in subagents:
        if not info.output_file_exists or not info.output_file_resolved:
            continue

        path = Path(info.output_file_resolved)
        try:
            entries = load_transcript(path)
        except OSError:
            continue

        info.output_entry_count = len(entries)

        # Recover prompt/result from the transcript when the parent didn't
        # supply them — orphan agents have no parent-side record at all, and
        # async dispatches often lack result text until their transcript is read.
        if not info.prompt:
            info.prompt = _first_user_text(entries)
        if not info.result_text:
            info.result_text = _last_assistant_text(entries)

        stats = TranscriptStats.from_entries(entries)
        info.compaction_events = list(stats.compaction_events)

        # Count tool names
        tool_counter: Counter[str] = Counter()
        for entry in entries:
            if isinstance(entry, AssistantTranscriptEntry):
                for item in entry.message.content:
                    if isinstance(item, ToolUseContent):
                        tool_counter[item.name] += 1
        info.tool_name_counts = dict(tool_counter.most_common())

        # Backfill stats that weren't available from the session transcript
        if info.input_tokens is None and stats.input_tokens > 0:
            info.input_tokens = stats.input_tokens
        if info.output_tokens is None and stats.output_tokens > 0:
            info.output_tokens = stats.output_tokens
        if info.total_tool_use_count is None and stats.tool_use_count > 0:
            info.total_tool_use_count = stats.tool_use_count
        if info.total_duration_ms is None and stats.duration_ms is not None:
            info.total_duration_ms = stats.duration_ms

        if keep_entries and info.agent_id:
            entries_map[info.agent_id] = entries

    return entries_map


def _read_agent_id(path: Path) -> Optional[str]:
    """Read agentId from line 1 of an .output file."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            first_line = f.readline().strip()
            if first_line:
                data = json.loads(first_line)
                return data.get("agentId")
    except (json.JSONDecodeError, OSError):
        pass
    return None


# A DIFFERENT question from failure: "did this call come back empty / malformed
# enough that the agent learned nothing?" Only audit_session_tools asks it — a
# zero-hit search is a tool-usage problem worth seeing even though the harness
# considers the call a success. Deliberately NOT part of the model's failure
# gate (see the taxonomy note in models.py), so it lives with its one caller.
NO_MATCH_MARKERS = (
    "no matches",
    "not found",
    "validation error",
    "input should be",
    "missing required",
    "unexpected keyword",
    "exceeds maximum",
)


def looks_like_no_match(text: str) -> bool:
    """True when a SUCCESSFUL tool result reads as a zero-hit / rejected call.

    A prose heuristic, and a noisy one at corpus scale (it fires on any command
    output containing "not found"). Scoped to single-session tool auditing,
    where the false-positive cost is a human glancing at one extra row.
    """
    if not text:
        return False
    head = text[:300].lower()
    return any(marker in head for marker in NO_MATCH_MARKERS)


def _format_tool_input_summary(input_obj: Any, truncate: int) -> str:
    """One-line summary of a tool_use input dict, truncated for display."""
    if not input_obj:
        return ""
    try:
        rendered = json.dumps(input_obj, default=str, separators=(",", ":"))
    except (TypeError, ValueError):
        rendered = str(input_obj)
    rendered = rendered.replace("\n", " ")
    if truncate and len(rendered) > truncate:
        rendered = rendered[: truncate - 1] + "…"
    return rendered


def extract_agent_tool_audit(
    entries: list[TranscriptEntry],
    tool_name_filter: Optional[str] = None,
    truncate: int = 80,
) -> tuple[list[dict[str, Any]], dict[str, int], int]:
    """Walk a subagent transcript and extract tool calls with error pairing.

    "Error" here is broader than `FailureKind`: it also covers a SUCCESSFUL
    call that came back empty or malformed (`looks_like_no_match`), because a
    zero-hit search is a tool-usage problem worth seeing even though the
    harness considers it a success. The corpus-wide survey deliberately uses
    the narrower, flag-gated definition — see the taxonomy note in models.py.

    Returns (calls, tool_counts, error_count) where:
      - calls: list of dicts with time/tool/input_summary/error/error_text,
        in chronological order, filtered by `tool_name_filter` substring
      - tool_counts: full per-tool invocation counts (NOT filtered, so the
        caller can show what was used overall even when filtering display)
      - error_count: total errors across all tool calls (filtered by filter
        when filter is set, otherwise across everything)
    """
    calls: list[dict[str, Any]] = []
    tool_counts: Counter[str] = Counter()
    error_count = 0

    for call in collect_tool_calls(entries):
        tool_counts[call.short_name] += 1
        if tool_name_filter and tool_name_filter not in call.name:
            continue

        row = {
            "time": call.timestamp.strftime("%H:%M:%S") if call.timestamp else "        ",
            "tool": call.short_name,
            "input_summary": _format_tool_input_summary(call.input, truncate),
            "error": False,
            "error_text": None,
        }
        calls.append(row)

        if call.result is None:
            continue
        text = call.result.text
        # `has_failure` is the flag check; the prose heuristic only has to run
        # when the harness did NOT flag the call. Never classify — the audit
        # reports the error text, not its kind.
        if not call.has_failure and not looks_like_no_match(text):
            continue

        row["error"] = True
        if truncate:
            # Bounded before normalizing — error text is where the 500 KB
            # results live, and only `truncate` chars of it survive.
            snippet = collapse_ws(text, truncate + 1)
            if len(snippet) > truncate:
                snippet = snippet[: truncate - 1] + "…"
        else:
            snippet = " ".join(text.split())
        row["error_text"] = snippet
        error_count += 1

    return calls, dict(tool_counts.most_common()), error_count
