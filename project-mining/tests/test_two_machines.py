"""Two complete servers with separate histories, joined by a stand-in for ssh.

`here` is the machine being asked; it knows `there`, and sometimes a machine that
cannot be reached. Each has its own home directory, so nothing is mocked between
the tool call and the transcripts on either side.
"""

import asyncio
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport
from pydantic import BaseModel

from cc_explorer import everywhere as everywhere_module

PROJECT = "/work/example"
CLONE = "/elsewhere/example"
BOTH = "aaaaaaaa-1111-4222-8333-444444444444"  # Claude, synced to both machines
HERE = "01a04576-0000-7000-8000-000000000001"  # Codex, on one machine each
THERE = "01a04576-0000-7000-8000-000000000002"
THERE_CLONE = "01a04576-0000-7000-8000-000000000003"
GONE = "01a04576-0000-7000-8000-00000000dead"

SERVE = f"exec {sys.executable} -c 'from cc_explorer.mcp_server import main; main()'"


def _at(day: int) -> str:
    return datetime(2026, 3, day, 12, tzinfo=timezone.utc).isoformat()


def _write(path: Path, records: list[dict], day: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    stamp = datetime.fromisoformat(_at(day)).timestamp()
    os.utime(path, (stamp, stamp))


def _claude(home: Path, session: str, texts: dict[int, str], cwd: str = PROJECT) -> None:
    _write(home / ".claude/projects" / cwd.replace("/", "-") / f"{session}.jsonl", [
        {
            "type": "user", "uuid": f"{day:08d}-1111-4222-8333-444444444444",
            "sessionId": session, "cwd": cwd, "timestamp": _at(day),
            "message": {"role": "user", "content": text},
        }
        for day, text in texts.items()
    ], max(texts))


def _codex(home: Path, session: str, texts: dict[int, str], cwd: str = PROJECT) -> Path:
    path = home / ".codex/sessions/2026/03/01" / f"rollout-2026-03-01T12-00-00-{session}.jsonl"
    _write(path, [
        {"timestamp": _at(min(texts)), "type": "session_meta",
         "payload": {"id": session, "cwd": cwd, "source": "cli"}},
        *(
            {"timestamp": _at(day), "type": "response_item", "payload": {
                "type": "message", "id": f"msg_{session[-4:]}_{day}", "role": "user",
                "content": [{"type": "input_text", "text": text}],
            }}
            for day, text in texts.items()
        ),
    ], max(texts))
    return path


class Machines:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.here, self.there = root / "here", root / "there"
        synced = {1: "a needle from the start", 5: "a needle from later"}
        _claude(self.here, BOTH, synced)
        _claude(self.there, BOTH, synced)
        _codex(self.here, HERE, {2: "here is a needle"})
        _codex(self.there, THERE, {3: "there is a needle", 4: "and a needle again", 6: "needle"})
        _codex(self.there, THERE_CLONE, {7: "a cloned needle"}, cwd=CLONE)
        ssh = root / "bin/ssh"
        ssh.parent.mkdir()
        # The last argument is the remote command; the one before it is the machine.
        ssh.write_text(
            '#!/bin/sh\nwhile [ $# -gt 2 ]; do shift; done\n'
            'case "$1" in\n'
            f'  there) unset XDG_STATE_HOME; export HOME={self.there} CC_EXPLORER_REMOTE=1;;\n'
            '  old) exec ' + sys.executable + f' {root}/old.py;;\n'
            '  *) echo "ssh: connect to host $1: No route to host" >&2; exit 255;;\nesac\n'
            'exec sh -c "$2"\n'
        )
        ssh.chmod(0o755)
        (root / "old.py").write_text(
            "from fastmcp import FastMCP\nserver = FastMCP('old')\n"
            "@server.tool\ndef search_projects() -> dict:\n    return {}\nserver.run()\n"
        )

    def call(self, *calls, hosts="there", harnesses="codex", **settings):
        """Make calls on `here` in one server; return each result's (error, content)."""
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("CC_EXPLORER_", "CLAUDE", "CODEX", "XDG_"))
        } | {
            "HOME": str(self.here), "PATH": f"{self.root}/bin:{os.environ['PATH']}",
            "CC_EXPLORER_HOSTS": hosts, "CC_EXPLORER_HOST_HARNESSES": harnesses,
            "CC_EXPLORER_REMOTE_COMMAND": SERVE, "CC_EXPLORER_REAP": "0", **settings,
        }

        async def go():
            transport = StdioTransport("sh", ["-c", SERVE], env=env, keep_alive=False)
            async with Client(transport) as client:
                found = []
                for name, arguments in calls:
                    result = await client.call_tool(name, arguments, raise_on_error=False)
                    text = result.content[0].text
                    if not result.is_error:
                        assert json.loads(text) == result.structured_content
                    found.append(text if result.is_error else result.structured_content)
                return found

        return asyncio.run(go())

    def log(self, home: Path) -> str:
        return "".join(p.read_text() for p in home.rglob("cc-explorer.log"))


@pytest.fixture
def machines(tmp_path) -> Machines:
    return Machines(tmp_path)


def test_a_search_is_one_answer_from_every_machine(machines):
    [found] = machines.call(("search_projects", {"patterns": ["needle"], "projects": ["example"]}))
    assert "missing_history" not in found and "other_hosts" not in found
    assert found["total_hits"] == 7  # 2 synced, 1 here, 3 there, 1 there in a clone
    assert found["projects_searched"] == 2
    [match] = found["matches"]
    assert (match["hits"], match["sessions"], match["projects"]) == (7, 4, 2)
    assert [(e["session"], e.get("host"), e["date"]) for e in match["examples"]] == [
        (THERE, "there", "2026-03-06"),
        (BOTH[:8], None, "2026-03-05"),
        (HERE, None, "2026-03-02"),
        (THERE_CLONE, "there", "2026-03-07"),
    ]


def test_a_chat_on_both_machines_counts_once(machines):
    _claude(machines.there, BOTH, {1: "a needle", 5: "a needle", 8: "a newer needle"})
    claude = {"patterns": ["needle"], "harnesses": ["claude"]}
    [both] = machines.call(("search_projects", claude), harnesses="")
    [match] = both["matches"]
    assert (both["total_hits"], match["sessions"]) == (3, 1)
    assert match["examples"][0]["host"] == "there"  # its copy is the newer one

    # When Claude history is synced, the other machine has nothing to add to this.
    [here] = machines.call(("search_projects", claude), hosts="unreachable")
    assert here["total_hits"] == 2 and "missing_history" not in here


def test_listings_are_one_list(machines):
    [projects, sessions, named] = machines.call(
        ("list_projects", {}),
        ("list_project_sessions", {"projects": ["example"], "min_messages": 1}),
        ("list_project_sessions", {"projects": ["example"], "min_messages": 1, "host": "there"}),
    )
    assert [(p["path"], p["sessions"], p.get("host")) for p in projects["projects"]] == [
        (CLONE, 1, "there"), (PROJECT, 3, None),
    ]
    assert projects["total"] == 2
    assert [(s["identity"], s.get("host")) for s in sessions["sessions"]] == [
        (f"codex:{THERE_CLONE}", "there"), (f"codex:{THERE}", "there"),
        (f"codex:{HERE}", None), (f"claude:{BOTH}", None),
    ]
    assert sessions["total"] == 4
    assert {s["identity"] for s in named["sessions"]} == {
        f"codex:{THERE_CLONE}", f"codex:{THERE}", f"claude:{BOTH}",
    }


def test_the_best_examples_come_from_both_machines_and_the_limit_applies_once(machines):
    for n in range(12):
        for home, hits in ((machines.here, 2 * n + 2), (machines.there, 2 * n + 3)):
            session = f"01a04576-0000-7000-8000-{hits:012d}"
            _codex(home, session, {day: "thimble" for day in range(1, hits + 1)})
    [found] = machines.call(("search_projects", {"patterns": ["thimble"]}))
    [match] = found["matches"]
    assert (match["sessions"], match["hits"]) == (24, sum(range(2, 26)))
    assert [int(e["session"][-12:]) for e in match["examples"]] == list(range(25, 15, -1))


def test_a_chat_is_read_wherever_it_is(machines):
    [grep, browse, local, several] = machines.call(
        ("grep_session", {"session": THERE, "patterns": ["again"]}),
        ("browse_session", {"session": THERE}),
        ("grep_session", {"session": HERE, "patterns": ["needle"]}),
        ("grep_sessions", {"sessions": [THERE, GONE, HERE], "patterns": ["needle"]}),
    )
    assert grep["host"] == browse["host"] == "there"
    assert grep["patterns"][0]["hits"] == 1
    assert "host" not in local and "missing_history" not in local
    assert [(s["session"], s.get("host")) for s in several["sessions"]] == [
        (THERE, "there"), (HERE, None),
    ]
    assert several["not_found"] == [GONE]

    turn = browse["chats"][0].split("|")[0]
    [read, named] = machines.call(
        ("read_turn", {"turn": turn}), ("read_turn", {"turn": turn, "host": "there"}),
    )
    assert read["host"] == named["host"] == "there" and "there is a needle" in str(read["chats"])


@pytest.mark.parametrize(("seconds_here", "found_here"), [(0.3, True), (5, False)])
def test_a_slow_lookup_asks_the_others_before_it_is_done(monkeypatch, seconds_here, found_here):
    """Whichever machine finds the chat first answers; a miss here does not end it."""
    monkeypatch.setattr(everywhere_module, "HEAD_START", 0.05)

    class There:
        name = "there"

        async def answer(self, tool, arguments):
            await asyncio.sleep(1)
            return {"result": {"from": "there"}}

    class Read(BaseModel):
        source: str = "here"

    server = FastMCP("here")
    everywhere = everywhere_module.Everywhere(server, [There()])

    @everywhere.lookup
    def read_turn(turn: str) -> Read:
        stop.wait(seconds_here)
        return Read()

    stop = threading.Event()

    async def go():
        async with Client(server) as client:
            result = await client.call_tool("read_turn", {"turn": "t"})
            stop.set()
            return result.structured_content

    began = time.monotonic()
    expected = {"source": "here"} if found_here else {"host": "there", "from": "there"}
    assert asyncio.run(go()) == expected
    assert time.monotonic() - began < 4


def test_a_chat_nobody_has_is_an_error_without_a_warning(machines):
    [session, many, turn] = machines.call(
        ("browse_session", {"session": GONE}),
        ("grep_sessions", {"sessions": [GONE], "patterns": ["x"]}),
        ("browse_session", {"session": HERE, "turn": "deadbeef-0000-0000-0000-000000000000"}),
    )
    assert session == f"No session matching: {GONE}"
    assert many == f"No sessions matched: {GONE}"
    assert "not found in session" in turn


def test_an_unreachable_machine_is_named_first_with_what_is_missing(machines):
    [found, missing, read, local] = machines.call(
        ("search_projects", {"patterns": ["needle"]}),
        ("browse_session", {"session": THERE}),
        ("browse_session", {"session": HERE}),
        ("search_projects", {"patterns": ["needle"], "host": "local"}),
        hosts="away",
    )
    assert next(iter(found)) == "missing_history"
    [warning] = found["missing_history"]
    assert warning.startswith(
        "Warning: away was not reachable, so these results do not include Codex chats from away. Log: "
    )
    assert warning.endswith("cc-explorer.log") and "No route" not in warning
    assert found["total_hits"] == 3

    error, warning = missing.split("\n")
    assert error == f"No session matching: {THERE}"
    assert warning.startswith("Warning: away was not reachable, so chats on away were not checked.")
    assert "missing_history" not in read and "missing_history" not in local
    assert "No route to host" in machines.log(machines.here)


def test_one_machine_away_does_not_cost_the_other(machines):
    [found] = machines.call(("search_projects", {"patterns": ["needle"]}), hosts="there,away")
    assert found["total_hits"] == 7
    assert len(found["missing_history"]) == 1


def test_an_incompatible_release_is_not_merged(machines):
    [found] = machines.call(("search_projects", {"patterns": ["needle"]}), hosts="old")
    [warning] = found["missing_history"]
    assert "old runs a different version of cc-explorer, so these results do not include" in warning
    assert found["total_hits"] == 3


def test_a_slow_machine_is_reported_at_the_time_limit(machines):
    [found] = machines.call(
        ("search_projects", {"patterns": ["needle"]}), CC_EXPLORER_HOST_TIMEOUT="0.01"
    )
    assert "did not finish within 0 seconds" in found["missing_history"][0]
    assert found["total_hits"] == 3


def test_unreadable_history_on_another_machine_is_reported(machines):
    _codex(machines.there, GONE, {9: "lost needle"}).write_text('{"type": "something else"}\n')
    being_written = _codex(machines.there, GONE[:-1] + "e", {9: "x"})
    being_written.write_text('{"type": "session_me')
    [found, good] = machines.call(
        ("search_projects", {"patterns": ["needle"]}),
        ("search_projects", {"patterns": ["needle"], "harnesses": ["claude"]}),
    )
    [warning] = found["missing_history"]
    assert "1 Codex chat(s) on" in warning and "could not be read" in warning
    assert found["total_hits"] == 7
    assert good["total_hits"] == 2 and "missing_history" not in good


def test_a_project_without_chats_is_not_a_search_without_matches(machines):
    [typo, remote_only] = machines.call(
        ("search_projects", {"patterns": ["needle"], "projects": ["exmaple", "example"]}),
        ("search_projects", {"patterns": ["needle"], "projects": [CLONE]}),
    )
    assert typo["missing_history"] == [
        "No chats were found for project 'exmaple', so nothing was searched for it."
    ]
    assert typo["total_hits"] == 7
    assert remote_only["total_hits"] == 1 and "missing_history" not in remote_only


def test_reports_that_read_one_machine_say_so(machines):
    usage = ("get_usage_report", {})
    [all_, claude, named, timeline, survey] = machines.call(
        usage,
        ("get_usage_report", {"harnesses": ["claude"]}),
        ("get_usage_report", {"host": "there"}),
        ("get_activity_timeline", {}),
        ("survey_failures", {}),
    )
    [warning] = all_["missing_history"]
    assert "this usage report covers only" in warning
    assert "does not include Codex chats from there" in warning and "host='there'" in warning
    assert "missing_history" not in claude and "missing_history" not in named
    assert named["host"] == "there"
    claude_only = "Warning: this {} reads Claude chats only; Codex chats are not included."
    assert timeline["missing_history"] == [claude_only.format("timeline")]
    # Nothing failed in this history, which is an error; it carries the warning too.
    assert survey.split("\n")[-1] == claude_only.format("survey")


def test_arguments_are_settled_where_the_call_was_made(machines):
    """Dates survive the trip, and the current project is the caller's."""
    [dated, current] = machines.call(
        ("search_projects", {"patterns": ["needle"], "after": _at(6)}),
        ("list_project_sessions", {}),
    )
    assert {e["session"] for e in dated["matches"][0]["examples"]} == {THERE, THERE_CLONE}
    assert current["total"] == 0 and str(Path.cwd()) in current["missing_history"][0]


def test_a_bad_call_is_one_plain_error(machines):
    [search, unknown, writes] = machines.call(
        ("search_projects", {"patterns": []}),
        ("read_turn", {"turn": "deadbeef", "host": "nope"}),
        ("delete_conversions", {"ids": ["abcdefgh"], "host": "there"}),
    )
    assert search == "patterns must contain at least one pattern"
    assert "Use one of: local, there" in unknown
    assert "only runs on this machine" in writes


def test_each_machine_logs_its_own_part_and_no_search_terms(machines):
    machines.call(("search_projects", {"patterns": ["needle", "unclosed("]}),
                  ("search_projects", {"patterns": ["needle"]}))
    here, there = machines.log(machines.here), machines.log(machines.there)
    timing = [json.loads(line) for line in here.splitlines()][-1]
    assert timing["tool"] == "search_projects" and timing["hits"] == 7
    assert timing["hosts"]["there"]["search_seconds"] >= 0
    assert '"tool": "answer_1"' in there
    for log in (here, there):
        assert log and "needle" not in log and "unclosed" not in log
