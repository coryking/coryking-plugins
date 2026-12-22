"""Finding a chat by id, and one session kept in several project directories.

Everything is read from real directories, because what matters here is what a
call sees of files that appear, move, change and vanish between calls.
"""

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError

import cc_explorer._claude_paths as claude_paths
import cc_explorer.corpus as corpus_module
import cc_explorer.mcp_server as srv
import cc_explorer.providers.claude as claude_module
from cc_explorer._claude_paths import _sanitize_path
from cc_explorer.activity import build_activity_timeline
from cc_explorer.corpus import Corpus
from cc_explorer.providers.codex import CodexProvider
from cc_explorer.rollouts import zstd
from cc_explorer.utils import SharedScan
from tests.test_codex_provider import _line, _meta, _write_rollout
from tests.test_retrieval_contract import _call

PROJECT = "/work/example"
WORKTREE = f"{PROJECT}/.claude/worktrees/bridge"
ONE = "aaaaaaaa-1111-4222-8333-444444444444"
TWO = "aaaaaaaa-1111-4222-8333-555555555555"
THREAD = "01a04576-0000-7000-8000-000000000001"
REVERTED = "01a04576-0000-7000-8000-000000000002"


@pytest.fixture(autouse=True)
def homes(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CC_EXPLORER_REAP", "0")
    monkeypatch.setattr(srv, "_current_session_id", lambda: None)

    def worktrees(cwd):  # what git says: nothing about a checkout that is gone
        return [PROJECT, WORKTREE] if cwd in (PROJECT, WORKTREE) else []

    monkeypatch.setattr(claude_paths, "_get_worktree_paths", worktrees)
    monkeypatch.setattr(claude_module, "_get_worktree_paths", worktrees)
    return tmp_path


def _directory(cwd: str) -> Path:
    return Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / _sanitize_path(cwd)


def _at(minute: int) -> str:
    return datetime(2026, 6, 3, 18, minute, tzinfo=timezone.utc).isoformat()


def _turn(minute: int, text: str, cwd: str = PROJECT) -> dict:
    """A human turn whose uuid is its minute, so copies of it share it."""
    return {
        "type": "user", "uuid": f"{minute:08d}-1111-4222-8333-444444444444", "sessionId": ONE,
        "cwd": cwd, "timestamp": _at(minute), "message": {"role": "user", "content": text},
    }


def _failed_call(minute: int, text: str) -> list[dict]:
    call = {"type": "tool_use", "id": f"toolu_{minute}", "name": "Bash", "input": {"command": "x"}}
    result = {"type": "tool_result", "tool_use_id": f"toolu_{minute}", "content": text, "is_error": True}
    return [
        {
            **_turn(minute, ""), "type": "assistant", "requestId": f"req_{minute}",
            "message": {
                "type": "message", "role": "assistant", "id": f"msg_{minute}", "model": "claude-test", "content": [call],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        },
        {
            **_turn(minute, ""), "uuid": f"{minute:08d}-2222-4222-8333-444444444444",
            "toolUseResult": {}, "message": {"role": "user", "content": [result]},
        },
    ]


def _write(path: Path, records: list[dict], written: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    stamp = datetime.fromisoformat(_at(written)).timestamp()
    os.utime(path, (stamp, stamp))
    return path


def _session(session: str, *turns: dict, cwd: str = PROJECT, written: int = 1) -> Path:
    return _write(_directory(cwd) / f"{session}.jsonl", list(turns), written)


def _agent(session: str, agent: str, *turns: dict, cwd: str = PROJECT, written: int = 1) -> Path:
    path = _directory(cwd) / session / "subagents" / f"agent-{agent}.jsonl"
    return _write(path, [{**turn, "agentId": agent, "isSidechain": True} for turn in turns], written)


def _rollout(rollout: str, thread: str | None = None, cwd: str = PROJECT, **meta) -> Path:
    path = Path(os.environ["CODEX_HOME"]) / "sessions/2026/06/03" / f"rollout-date-{rollout}.jsonl"
    _write_rollout(path, _meta(thread or rollout, cwd, **meta), _line(_at(1), 1, "response_item", {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": "needle"}],
    }))
    return path


def _found(*ids: str, **scope) -> list[str]:
    return [ref.session_id.full for ref in Corpus.find(ids, **scope).refs]


# =============================================================================
# SharedScan
# =============================================================================


def test_a_burst_shares_scans_and_nobody_gets_one_that_began_before_they_asked():
    scan = SharedScan()
    running, finish = threading.Event(), threading.Event()
    began = []

    def slow():
        began.append(len(began))
        running.set()
        assert finish.wait(10)
        return began[-1]

    with ThreadPoolExecutor(20) as pool:
        first = pool.submit(scan.get, "disk", slow)
        assert running.wait(10)
        # These ask while the first scan is under way: it may already have passed
        # by whatever they are looking for.
        asked = threading.Barrier(20)

        def late():
            asked.wait(10)
            return scan.get("disk", slow)

        rest = [pool.submit(late) for _ in range(19)]
        asked.wait(10)
        threading.Event().wait(0.2)  # until all are waiting for the lock
        finish.set()
        assert first.result(10) == 0
        assert {call.result(10) for call in rest} == {1}
    assert len(began) == 2


def test_a_failed_scan_fails_only_its_own_caller():
    scan = SharedScan()
    running, fail = threading.Event(), threading.Event()

    def broken():
        running.set()
        assert fail.wait(10)
        raise OSError("disk went away")

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(scan.get, "disk", broken)
        assert running.wait(10)
        second = pool.submit(scan.get, "disk", lambda: "found")
        fail.set()
        with pytest.raises(OSError):
            first.result(10)
        assert second.result(10) == "found"


# =============================================================================
# Lookup cost
# =============================================================================


@pytest.mark.parametrize("session", [ONE, THREAD])
def test_reading_a_named_chat_does_not_list_every_chat(monkeypatch, session):
    _session(ONE, _turn(1, "needle"))
    _rollout(THREAD)

    def everything(*args, **kwargs):
        raise AssertionError("listed every chat to find one")

    monkeypatch.setattr(corpus_module, "discover_projects", everything)
    monkeypatch.setattr(claude_module, "load_conversations", everything)
    for name, arguments in (
        ("browse_session", {}),
        ("grep_session", {"patterns": ["needle"]}),
        ("grep_sessions", {"patterns": ["needle"], "projects": ["example"]}),
    ):
        named = {"sessions": [session]} if name == "grep_sessions" else {"session": session}
        assert not _call(name, {**named, **arguments}).is_error


def test_a_burst_of_lookups_reads_each_codex_header_once(monkeypatch):
    threads = [f"01a04576-0000-7000-8000-{i:012d}" for i in range(35)]
    for thread in threads:
        _rollout(thread)
    read = []
    parse = CodexProvider._parse_header
    monkeypatch.setattr(
        CodexProvider, "_parse_header", staticmethod(lambda path: read.append(path) or parse(path))
    )
    with ThreadPoolExecutor(35) as pool:
        assert list(pool.map(_found, threads)) == [[thread] for thread in threads]
    assert len(read) == len(threads)
    changed = _rollout(threads[3], cwd="/work/elsewhere")
    assert Corpus.find([threads[3]]).refs[0].project_path == "/work/elsewhere"
    assert read[len(threads):] == [changed]


# =============================================================================
# Lookups follow the disk
# =============================================================================


def test_a_chat_created_after_a_lookup_is_found():
    _session(ONE, _turn(1, "needle"))
    assert _call("browse_session", {"session": TWO}).is_error
    assert _call("browse_session", {"session": THREAD}).is_error
    assert _call("browse_session", {"session": "a1111111111"}).is_error

    _session(TWO, _turn(1, "needle"))
    _rollout(THREAD)
    _agent(ONE, "a1111111111", _turn(1, "agent needle"))
    for session in (TWO, THREAD, "a1111111111"):
        assert not _call("browse_session", {"session": session}).is_error


def test_moved_and_deleted_chats_are_followed():
    path = _session(ONE, _turn(1, "needle"))
    rollout = _rollout(THREAD)
    assert _found(ONE, THREAD) == [ONE, THREAD]

    moved = _directory(WORKTREE) / path.name
    moved.parent.mkdir()
    path.rename(moved)
    archived = Path(os.environ["CODEX_HOME"]) / "archived_sessions" / rollout.name
    archived.parent.mkdir()
    rollout.rename(archived)
    assert [ref.path for ref in Corpus.find([ONE, THREAD]).refs] == [moved, archived]

    moved.unlink()
    archived.unlink()
    assert _found(ONE, THREAD) == []


def test_a_rollout_is_found_however_it_is_stored_and_once_its_header_is_complete():
    rollout = _rollout(THREAD)
    whole = rollout.read_bytes()
    rollout.write_bytes(whole[:40])
    assert _found(THREAD) == []
    rollout.write_bytes(whole)
    assert _found(THREAD) == [THREAD]

    compressed = rollout.with_name(rollout.name + ".zst")
    compressed.write_bytes(zstd.compress(whole))
    rollout.unlink()
    assert [ref.path for ref in Corpus.find([THREAD]).refs] == [compressed]


def test_every_caller_hears_of_an_unreadable_rollout():
    _rollout(THREAD).write_text("not a header\n")
    for _ in range(2):
        [warning] = _call("browse_session", {"session": THREAD}).content
        assert "1 chat(s)" in warning.text and "could not be read" in warning.text


# =============================================================================
# Lookups say what discovery says
# =============================================================================


def test_lookup_agrees_with_discovery():
    _session(ONE, _turn(1, "needle"))
    _session(TWO, _turn(1, "needle", cwd=WORKTREE), cwd=WORKTREE)
    # A thread whose id is not in its newest rollout's name, and one that forked it.
    base = _rollout(THREAD)
    os.utime(base, (1, 1))
    head = _rollout(REVERTED, THREAD, history_base={"thread_id": THREAD, "end_byte_offset": 9})
    fork = "01a04576-0000-7000-8000-000000000003"
    _rollout(fork, forked_from_id=THREAD, cwd="/work/fork")

    listed = {ref.session_id.full: ref for ref in Corpus.discover().refs}
    assert set(listed) == {ONE, TWO, THREAD, fork}
    assert listed[TWO].worktree == "bridge" and listed[TWO].project_path == PROJECT
    assert listed[THREAD].paths == (base, head)
    for session, ref in listed.items():
        assert Corpus.find([session]).refs == [ref]


def test_scope_and_prefixes():
    _session(ONE, _turn(1, "needle"))
    _session(TWO, _turn(1, "needle", cwd="/work/other"), cwd="/work/other")
    _rollout(THREAD)

    assert _found(ONE[:8], projects=["other"]) == [TWO]
    assert _found(ONE[:8], projects=[WORKTREE]) == [ONE]
    assert _found(ONE, projects=["/work/other"]) == []
    assert _found(THREAD, harnesses=["claude"]) == [] == _found(ONE, harnesses=["codex"])
    with pytest.raises(ToolError, match="ambiguous"):
        srv.browse_session(ONE[:8])


def test_a_hidden_project_is_not_revealed_by_an_imported_transcript(tmp_path):
    """The directory is named for a hidden path; its transcript names a public one."""
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / ".cc-explorer-ignore").touch()
    _session(ONE, _turn(1, "needle"), cwd=str(hidden))
    assert _found(ONE) == []
    _session(TWO, _turn(1, "needle", cwd=str(hidden)), cwd=str(hidden))
    assert _found(ONE, TWO) == []


# =============================================================================
# One session, two directories
# =============================================================================

SHARED_AGENT = "a1111111111111111"
WORKER = "a2222222222222222"
OLD_AGENT = "a3333333333333333"


@pytest.fixture
def parted():
    """A transcript imported into a worktree's directory at minute 2, after which
    each copy went on without the other. The worktree's is the newer."""
    shared = [_turn(1, "shared needle"), _turn(2, "shared needle"), *_failed_call(3, "shared failure")]
    old = _session(ONE, *shared, _turn(10, "old needle"), *_failed_call(11, "old failure"), written=11)
    new = _session(ONE, *shared, _turn(20, "new needle"), cwd=WORKTREE, written=20)
    _agent(ONE, SHARED_AGENT, _turn(4, "agent needle"), _turn(12, "agent needle old"), written=12)
    _agent(ONE, OLD_AGENT, _turn(5, "agent needle"), written=5)
    _agent(ONE, SHARED_AGENT, _turn(4, "agent needle"), _turn(21, "agent needle new"), cwd=WORKTREE, written=21)
    _agent(ONE, WORKER, _turn(22, "agent needle"), cwd=WORKTREE, written=22)
    return old, new


@pytest.mark.parametrize("scope", [{}, {"projects": [PROJECT]}, {"projects": [WORKTREE]}])
def test_agents_of_every_copy_are_listed_once_and_can_be_inspected(parted, scope):
    listed = _call("list_session_agents", {"session": ONE, **scope}).structured_content
    assert {agent["agent_id"] for agent in listed["agents"]} == {
        agent[:8] for agent in (SHARED_AGENT, WORKER, OLD_AGENT)
    }
    assert listed["total_agents"] == 3
    audit = _call("audit_session_tools", {"session": ONE, **scope}).structured_content
    assert audit["total_present"] == audit["total_audited"] == 3
    for named in ({}, {"session": ONE}):
        detail = _call("get_agent_detail", {"agent_ids": [WORKER, OLD_AGENT], **named, **scope})
        assert len(detail.structured_content["agents"]) == 2
        assert "missing_history" not in detail.structured_content


def test_a_conversation_shows_one_copy_and_names_the_other(parted):
    old, new = parted
    shown = _call("browse_session", {"session": ONE, "position": "tail"}).structured_content
    assert "new needle" in str(shown["chats"]) and "old needle" not in str(shown["chats"])
    assert shown["worktree"] == "bridge"
    [note] = shown["missing_history"]
    assert str(old) in note and "3 entries" in note

    other = _call("browse_session", {"session": str(old), "position": "tail"}).structured_content
    assert "old needle" in str(other["chats"]) and "new needle" not in str(other["chats"])
    assert "worktree" not in other and "missing_history" not in other

    turn = _call("read_turn", {"session": ONE, "turn": "00000010"}).structured_content
    assert "old needle" in str(turn["chats"]) and "new needle" not in str(turn["chats"])
    assert str(new) in turn["missing_history"][0]


def test_an_agent_shows_one_copy_and_names_the_other(parted):
    detail = _call("get_agent_detail", {"agent_ids": [SHARED_AGENT]}).structured_content
    other = _directory(PROJECT) / ONE / "subagents" / f"agent-{SHARED_AGENT}.jsonl"
    assert detail["agents"][0]["output_file"]["path"].startswith(str(_directory(WORKTREE)))
    assert str(other) in detail["missing_history"][0] and "1 entries" in detail["missing_history"][0]
    for session, text in ((SHARED_AGENT, "agent needle new"), (str(other), "agent needle old")):
        assert text in str(_call("browse_session", {"session": session}).structured_content["chats"])


def test_a_path_opens_only_what_an_id_would(parted, tmp_path):
    stray = _write(tmp_path / f"{ONE}.jsonl", [_turn(1, "stray")], 1)
    assert _call("browse_session", {"session": str(stray)}).is_error


def test_hits_and_failures_are_counted_once(parted):
    old, _ = parted
    # Main: 2 shared, 1 old, 1 new. Agents: 1 shared, 1 each side, 2 of their own.
    found = _call("search_projects", {"patterns": ["needle"]}).structured_content
    whole = _call("search_projects", {"patterns": ["need[l]e(?=)"]}).structured_content
    assert found["total_hits"] == whole["total_hits"] == 9
    assert found["matches"][0]["sessions"] == 1

    grepped = _call("grep_session", {"session": ONE, "patterns": ["needle"], "context": 1})
    [pattern] = grepped.structured_content["patterns"]
    assert pattern["hits"] == 9
    [only_old] = [m for m in pattern["matches"] if "old needle" in m["match"]]
    assert only_old["copy_path"] == str(old)
    assert "new needle" not in str(only_old)
    assert sum("copy_path" in m for m in pattern["matches"]) == 2

    failures = _call("survey_failures", {}).structured_content
    assert failures["total"] == 2 and failures["sessions_affected"] == 1


def test_sessions_usage_and_activity_are_counted_once(parted):
    listed = _call("list_project_sessions", {"projects": [PROJECT], "min_messages": 0})
    [session] = listed.structured_content["sessions"]
    assert session["agents_present"] == 3
    assert ONE in listed.structured_content["missing_history"][0]
    [project] = _call("list_projects", {}).structured_content["projects"]
    assert project["sessions"] == 1

    totals = _call("get_usage_report", {"sessions": [ONE]}).structured_content["totals"]
    assert totals["model_requests"] == 2
    assert totals["categories"]["uncached_input"]["observed_subtotal"] == 20

    timeline = build_activity_timeline(
        after=datetime.fromisoformat(_at(0)), before=datetime.fromisoformat(_at(30)), tz="UTC"
    )
    [active] = timeline["sessions"]
    assert active["human_turns"] == 4 and active["n_sub"] == 3
    assert active["closing"] == "new needle"


def test_copies_that_hold_nothing_more_are_not_mentioned():
    """An identical copy, a stub, and a directory with only the session's agents."""
    turns = [_turn(1, "needle"), _turn(2, "needle")]
    real = _session(ONE, *turns, written=2)
    _session(ONE, *turns[:1], cwd=f"{PROJECT}/.claude/worktrees/older", written=1)
    stub = {"type": "bridge-session", "sessionId": ONE, "cwd": WORKTREE}
    _session(ONE, stub, cwd=WORKTREE, written=9)
    _agent(ONE, WORKER, _turn(3, "needle", cwd=f"{PROJECT}/.claude/worktrees/agents"),
           cwd=f"{PROJECT}/.claude/worktrees/agents")

    for corpus in (Corpus.discover(), Corpus.find([ONE])):
        [ref] = corpus.refs
        assert ref.path == real and len(ref.copies) == 3
    shown = _call("browse_session", {"session": ONE}).structured_content
    assert "missing_history" not in shown and "worktree" not in shown
    assert _call("list_session_agents", {"session": ONE}).structured_content["total_agents"] == 1
    assert _call("search_projects", {"patterns": ["needle"]}).structured_content["total_hits"] == 3


def test_converting_a_parted_session_says_what_was_left_behind(parted):
    _session(TWO, _turn(1, "parent"))
    converted = _call("convert_session", {
        "direction": "session_to_subagent", "src_id": ONE, "dest_parent_session": TWO,
    })
    assert not converted.is_error
    assert str(parted[0]) in converted.structured_content["missing_history"][0]


def test_a_newer_stub_with_a_timestamp_does_not_hide_the_conversation():
    real = _session(ONE, _turn(1, "needle"), _turn(2, "needle"), written=2)
    stub = {**_turn(9, ""), "type": "system", "subtype": "local_command", "content": "x"}
    _session(ONE, stub, cwd=WORKTREE, written=9)
    for corpus in (Corpus.discover(), Corpus.find([ONE])):
        assert corpus.refs[0].path == real
    assert not _call("grep_session", {"session": ONE, "patterns": ["needle"]}).is_error


def test_a_failure_counts_when_only_its_call_is_shared():
    call, _ = _failed_call(3, "")
    _, failed = _failed_call(3, "failed in the old copy")
    _, worked = _failed_call(3, "worked in the new copy")
    worked["message"]["content"][0]["is_error"] = False
    _session(ONE, _turn(1, "go"), call, failed, written=3)
    _session(ONE, _turn(1, "go"), call, worked, *_failed_call(5, "another"), cwd=WORKTREE, written=5)
    assert _call("survey_failures", {}).structured_content["total"] == 2


def test_two_agents_for_one_dispatch_keep_their_own_transcripts():
    for agent, cwd in ((SHARED_AGENT, PROJECT), (WORKER, WORKTREE)):
        _session(ONE, _turn(1, "go"), _failed_call(3, "x")[0], cwd=cwd)
        path = _agent(ONE, agent, _turn(4, agent), cwd=cwd)
        path.with_suffix(".meta.json").write_text(json.dumps({"agentType": "x", "toolUseId": "toolu_3"}))
    detail = _call("get_agent_detail", {"agent_ids": [SHARED_AGENT, WORKER]}).structured_content
    assert [agent["prompt"] for agent in detail["agents"]] == [SHARED_AGENT, WORKER]


def test_an_agent_read_by_path_is_labelled_with_the_directory_it_is_in(parted):
    path = _directory(PROJECT) / ONE / "subagents" / f"agent-{SHARED_AGENT}.jsonl"
    assert "worktree" not in _call("browse_session", {"session": str(path)}).structured_content


OTHER = "/work/other"


def test_a_session_in_two_projects_is_one_session_everywhere():
    _session(ONE, _turn(1, "shared needle"), _turn(2, "needle here"), written=2)
    newer = _session(ONE, _turn(1, "shared needle"), _turn(3, "needle there", cwd=OTHER), cwd=OTHER, written=3)
    _agent(ONE, WORKER, _turn(4, "agent"), cwd=OTHER)

    assert Corpus.discover().refs == Corpus.find([ONE]).refs
    for project, text in ((PROJECT, "needle here"), (OTHER, "needle there")):
        [listed], [found] = Corpus.discover([project]).refs, Corpus.find([ONE], [project]).refs
        assert listed.path == found.path
        assert [copy.path for copy in listed.elsewhere] == [copy.path for copy in found.copies]
        shown = _call("browse_session", {"session": ONE, "projects": [project]}).structured_content
        assert shown["project"] == project and text in str(shown["chats"])
    listed = _call("list_project_sessions", {"projects": [PROJECT], "min_messages": 0}).structured_content
    assert str(newer) in listed["missing_history"][0]
    turn = _call("read_turn", {"turn": "00000002", "projects": [PROJECT]}).structured_content
    assert str(newer) in turn["missing_history"][0]
    # What the other project's copy adds is that project's, when only one is asked for.
    assert listed["sessions"][0]["agents_present"] == 0
    for scope, hits in (({}, 3), ({"projects": [PROJECT]}, 2), ({"projects": [OTHER]}, 2)):
        found = _call("search_projects", {"patterns": ["needle"], **scope}).structured_content
        assert found["total_hits"] == hits

    [active] = build_activity_timeline(
        after=datetime.fromisoformat(_at(0)), before=datetime.fromisoformat(_at(30)), tz="UTC"
    )["sessions"]
    assert active["human_turns"] == 3 and active["n_sub"] == 1


def test_a_project_holding_only_a_sessions_agents_leads_to_the_session():
    _session(ONE, _turn(1, "needle"))
    _session(TWO, _turn(1, "x", cwd=OTHER), cwd=OTHER)
    _agent(ONE, WORKER, _turn(4, "agent"), cwd=OTHER)
    for tool in ("browse_session", "list_session_agents"):
        assert not _call(tool, {"session": ONE, "projects": [OTHER]}).is_error


@pytest.mark.parametrize("cwd", [PROJECT, None])
def test_a_selected_project_finds_chats_that_do_not_name_it(cwd):
    turn = _turn(1, "needle", cwd=cwd)
    if cwd is None:
        del turn["cwd"]
    _session(ONE, turn, cwd=OTHER)
    scope = {"projects": [OTHER]}
    assert _call("search_projects", {"patterns": ["needle"], **scope}).structured_content["total_hits"] == 1
    assert _call("browse_session", {"session": ONE, **scope}).structured_content["project"] == OTHER


def test_a_name_also_means_the_directory_in_projects(monkeypatch):
    checkout = str(Path.home() / "projects" / "feature")
    monkeypatch.setattr(claude_paths, "_get_worktree_paths", lambda cwd: [PROJECT, checkout])
    monkeypatch.setattr(claude_module, "_get_worktree_paths", lambda cwd: [PROJECT, checkout])
    _session(ONE, _turn(1, "needle", cwd=checkout), cwd=checkout)
    assert _found(ONE, projects=["feature"]) == [ONE]


def _converted_twice(cwd: str) -> tuple[str, Path, Path]:
    """(id, file here, file in cwd's directory) of a converted agent of session ONE."""
    _session(TWO, _turn(1, "source"), _turn(2, "more"), _turn(3, "last"))
    _session(ONE, _turn(1, "parent"))
    made = _call("convert_session", {
        "direction": "session_to_subagent", "src_id": TWO, "dest_parent_session": ONE,
    }).structured_content["created_id"]
    [here] = _directory(PROJECT).rglob(f"agent-{made}.jsonl")
    _session(ONE, _turn(1, "parent", cwd=cwd), cwd=cwd)
    there = _directory(cwd) / ONE / "subagents" / here.name
    there.parent.mkdir(parents=True)
    there.write_bytes(here.read_bytes())
    return made, here, there


def test_deleting_a_converted_agent_deletes_its_copies_once():
    made, here, there = _converted_twice(WORKTREE)
    ids = [made, made[:8], "a9999999999"]
    result = _call("delete_conversions", {"ids": ids}).structured_content
    assert sorted(item["path"] for item in result["deleted"]) == sorted([str(here), str(there)])
    assert [item["id"] for item in result["refused"]] == ["a9999999999"]
    assert not here.exists() and not there.exists()


def test_rewinding_in_a_project_leaves_other_projects_alone():
    made, here, there = _converted_twice(OTHER)
    os.utime(here, (1, 1))  # the other project's copy is the newer
    whole = there.read_bytes()
    assert here.read_bytes() == whole
    turn = next(
        row["uuid"] for row in map(json.loads, whole.splitlines()) if "more" in str(row.get("message"))
    )
    result = _call("rewind_transcript", {"src_id": made, "turn": turn, "src_project": PROJECT})
    assert not result.is_error, result.content
    assert there.read_bytes() == whole and here.read_bytes() != whole
    assert str(there) in result.structured_content["missing_history"][0]


def test_an_agent_is_matched_to_its_own_dispatch_before_anothers():
    """Only the older copy has the dispatch's result, which names the agent."""
    call, result = _failed_call(3, "done")
    result["toolUseResult"] = {"agentId": SHARED_AGENT, "status": "completed"}
    call["message"]["content"][0]["name"] = "Agent"
    call["message"]["content"][0]["input"] = {"prompt": "go", "description": "x"}
    for agent, cwd, turns in ((SHARED_AGENT, PROJECT, [call, result]), (WORKER, WORKTREE, [call])):
        _session(ONE, _turn(1, "go"), *turns, cwd=cwd, written=2 if cwd == PROJECT else 9)
        path = _agent(ONE, agent, _turn(4, agent), cwd=cwd, written=2 if cwd == PROJECT else 9)
        path.with_suffix(".meta.json").write_text(json.dumps({"agentType": "x", "toolUseId": "toolu_3"}))
    detail = _call("get_agent_detail", {"agent_ids": [SHARED_AGENT, WORKER]}).structured_content
    assert "not_found" not in detail
    for agent, wanted in zip(detail["agents"], (SHARED_AGENT, WORKER)):
        assert wanted in agent["output_file"]["path"]
