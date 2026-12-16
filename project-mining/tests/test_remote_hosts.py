"""Reading other machines' history through their own cc-explorer."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError

from cc_explorer import remote
from cc_explorer.remote import (
    SERVER_VERSION,
    HostSpec,
    RemoteHost,
    RemoteHostsMiddleware,
    configured_harnesses,
    configured_hosts,
    outdated,
    ssh_arguments,
)

READ = {"readOnlyHint": True}


def _server(label: str, calls: list | None = None, version: str = SERVER_VERSION) -> FastMCP:
    """A stand-in cc-explorer whose answers say which machine gave them."""
    server = FastMCP(label, version=version)
    calls = [] if calls is None else calls

    @server.tool(annotations=READ)
    def search_projects(patterns: list[str], harnesses: list[str] | None = None) -> dict:
        calls.append(("search_projects", harnesses))
        return {"total_hits": len(label), "from": label}

    @server.tool(annotations=READ)
    def grep_sessions(sessions: list[str]) -> dict:
        if label not in sessions:
            raise ToolError(f"No sessions matched: {sessions[0]}")
        return {"sessions": [label]}

    @server.tool(annotations=READ)
    def list_project_sessions(projects: list[str] | None = None) -> dict:
        calls.append(("list_project_sessions", projects))
        return {"total": 0}

    @server.tool(annotations=READ)
    def read_turn(turn: str) -> dict:
        return {"turn": turn, "from": label}

    @server.tool(annotations={"readOnlyHint": False})
    def delete_conversions(ids: list[str]) -> dict:
        calls.append(("delete_conversions", ids))
        return {}

    return server


def _host(name: str, server: FastMCP) -> RemoteHost:
    return RemoteHost(HostSpec(name, name), connect=lambda _stderr: Client(server))


def _dead_host(name: str, attempts: list) -> RemoteHost:
    class Dead:
        async def __aenter__(self):
            attempts.append(name)
            raise ConnectionError("connection refused")

        async def close(self):
            pass

    return RemoteHost(HostSpec(name, name), connect=lambda _stderr: Dead())


def _run(hosts, *calls, harnesses=None, timeout=30.0):
    """Make calls through a local server covering `hosts`; return its results."""

    async def go():
        server = _server("here")
        middleware = RemoteHostsMiddleware(hosts, harnesses, timeout)
        server.add_middleware(middleware)
        async with Client(server) as client:
            tools = {t.name: t for t in await client.list_tools()}
            results = [await client.call_tool(n, a, raise_on_error=False) for n, a in calls]
        await middleware.close()
        return tools, results

    return asyncio.run(go())


def test_search_covers_every_machine_and_keeps_local_shape():
    _, [result] = _run([_host("there", _server("there"))], ("search_projects", {"patterns": ["x"]}))
    assert result.structured_content == {
        "total_hits": 4,
        "from": "here",
        "other_hosts": [{"host": "there", "total_hits": 5, "from": "there"}],
    }


def test_host_routes_a_read_to_that_machine():
    _, [away, home] = _run(
        [_host("there", _server("there"))],
        ("read_turn", {"turn": "t1", "host": "there"}),
        ("read_turn", {"turn": "t1"}),
    )
    assert away.structured_content == {"host": "there", "turn": "t1", "from": "there"}
    assert home.structured_content == {"turn": "t1", "from": "here"}


def test_host_local_does_not_contact_other_machines():
    attempts = []
    _, [result] = _run(
        [_dead_host("asleep", attempts)], ("search_projects", {"patterns": ["x"], "host": "local"})
    )
    assert result.structured_content == {"total_hits": 4, "from": "here"}
    assert attempts == []


def test_unreachable_machine_is_reported_first_and_not_retried_every_search():
    attempts = []
    search = ("search_projects", {"patterns": ["x"]})
    _, [first, second, direct] = _run(
        [_dead_host("asleep", attempts), _host("there", _server("there"))],
        search, search, ("read_turn", {"turn": "t", "host": "asleep"}),
    )
    for result in (first, second):
        assert next(iter(result.structured_content)) == "incomplete_hosts"
        assert result.structured_content["incomplete_hosts"] == {"asleep": "connection refused"}
        assert [h["host"] for h in result.structured_content["other_hosts"]] == ["there"]
    # The second search reused the failure; asking for the host by name retried.
    assert len(attempts) == 2
    assert direct.is_error and "asleep is unavailable" in direct.content[0].text


def test_sessions_found_only_elsewhere_name_the_machine():
    attempts = []
    _, [result] = _run(
        [_host("there", _server("there")), _dead_host("asleep", attempts)],
        ("grep_sessions", {"sessions": ["there"]}),
    )
    assert result.is_error
    text = result.content[0].text
    assert "Answered on: there" in text
    assert "Incomplete coverage of asleep: connection refused" in text


def test_a_remote_tool_error_does_not_hide_local_results():
    _, [result] = _run([_host("there", _server("there"))], ("grep_sessions", {"sessions": ["here"]}))
    assert result.structured_content["sessions"] == ["here"]
    assert result.structured_content["other_hosts"] == [
        {"host": "there", "error": "No sessions matched: here"}
    ]


def test_parallel_calls_share_one_reconnect_after_a_drop():
    clients = []

    def connect(_stderr):
        clients.append(Client(_server("there")))
        return clients[-1]

    async def go():
        host = RemoteHost(HostSpec("there", "there"), connect=connect)
        await host.call("read_turn", {"turn": "a"})

        async def broken(*_args, **_kwargs):
            raise ConnectionError("connection lost")

        clients[0].call_tool = broken
        answers = await asyncio.gather(
            *(host.call("read_turn", {"turn": str(n)}) for n in range(4))
        )
        failure = host.recent_failure()
        await host.close()
        return [answer["turn"] for answer, _ in answers], failure

    assert asyncio.run(go()) == (["0", "1", "2", "3"], None)
    assert len(clients) == 2


def test_a_slow_machine_does_not_cost_the_local_results():
    class Slow:
        async def __aenter__(self):
            await asyncio.sleep(30)

        async def close(self):
            pass

    host = RemoteHost(HostSpec("slow", "slow"), connect=lambda _stderr: Slow())
    began = time.monotonic()
    _, [result] = _run([host], ("search_projects", {"patterns": ["x"]}), timeout=0.2)
    assert time.monotonic() - began < 10
    assert result.structured_content["total_hits"] == 4
    reason = result.structured_content["incomplete_hosts"]["slow"]
    assert "no answer within" in reason
    assert "host='slow'" in reason and "full paths" in reason


def test_waiters_share_one_failed_connection_attempt():
    attempts = []

    async def go():
        host = _dead_host("asleep", attempts)
        return await asyncio.gather(
            *(host.call("read_turn", {"turn": "t"}) for _ in range(4)), return_exceptions=True
        )

    assert [str(e) for e in asyncio.run(go())] == ["connection refused"] * 4
    assert len(attempts) == 1


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_cancelled_calls_and_shutdown_leave_no_process_behind(tmp_path):
    """Calls abandoned during a slow start share its one process; close() ends it."""
    started = tmp_path / "started"
    script = f"import os,time; open({str(started)!r},'a').write(f'{{os.getpid()}}\\n'); time.sleep(60)"

    def connect(stderr):
        return Client(StdioTransport(sys.executable, ["-c", script], log_file=stderr))

    async def go():
        host = RemoteHost(HostSpec("slow", "slow"), connect=connect)
        for _ in range(3):
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(host.call("read_turn", {"turn": "t"}), 0.7)
        await host.close()

    asyncio.run(go())
    pids = [int(line) for line in started.read_text().split()]
    assert len(pids) == 1
    deadline = time.monotonic() + 5
    while _alive(pids[0]) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(pids[0])


def test_a_machine_on_an_older_release_is_not_reported_as_fully_covered():
    old = _host("old", _server("old", version="3.4.2"))
    _, [search, read] = _run(
        [old],
        ("search_projects", {"patterns": ["x"]}),
        ("read_turn", {"turn": "t", "host": "old"}),
    )
    for result in (search, read):
        assert "older cc-explorer" in result.structured_content["incomplete_hosts"]["old"]
    assert search.structured_content["other_hosts"][0]["total_hits"] == 3


def test_release_comparison():
    assert outdated("cc-explorer/3.10.0", "cc-explorer/3.9.1") is None
    assert outdated("cc-explorer/3.9.1", "cc-explorer/3.9.1") is None
    assert outdated("cc-explorer/3.9.1", "cc-explorer/3.10.0")
    assert outdated("9.9.9", "cc-explorer/3.10.0")  # a release that sent FastMCP's version


def test_fan_out_harnesses_limit_only_the_every_machine_search():
    calls = []
    there = _host("there", _server("there", calls))
    _, [_, claude_only, _] = _run(
        [there],
        ("search_projects", {"patterns": ["x"]}),
        ("search_projects", {"patterns": ["x"], "harnesses": ["claude"]}),
        ("search_projects", {"patterns": ["x"], "harnesses": ["claude"], "host": "there"}),
        harnesses=["codex"],
    )
    assert "other_hosts" not in claude_only.structured_content
    assert calls == [("search_projects", ["codex"]), ("search_projects", ["claude"])]


def test_current_project_means_the_callers():
    calls = []
    _run([_host("there", _server("there", calls))], ("list_project_sessions", {}))
    assert calls == [("list_project_sessions", [str(Path.cwd())])]


def test_tools_that_change_files_stay_local():
    calls = []
    tools, [result] = _run(
        [_host("there", _server("there", calls))],
        ("delete_conversions", {"ids": ["a"], "host": "there"}),
    )
    assert result.is_error and "only runs on this machine" in result.content[0].text
    assert calls == []
    assert "host" not in tools["delete_conversions"].inputSchema["properties"]
    assert tools["read_turn"].inputSchema["properties"]["host"]["enum"] == ["local", "there"]


def test_nothing_changes_without_configured_hosts():
    tools, [search, named] = _run(
        [], ("search_projects", {"patterns": ["x"]}), ("read_turn", {"turn": "t", "host": "there"})
    )
    assert all("host" not in t.inputSchema["properties"] for t in tools.values())
    assert search.structured_content == {"total_hits": 4, "from": "here"}
    assert named.is_error and "No other machines are configured" in named.content[0].text


def test_unknown_host_lists_the_real_ones():
    _, [result] = _run([_host("there", _server("there"))], ("read_turn", {"turn": "t", "host": "nope"}))
    assert result.is_error and "local, there" in result.content[0].text


def test_shared_configuration_skips_this_machine(monkeypatch):
    monkeypatch.setattr(remote.socket, "gethostname", lambda: "Laptop.example")
    env = {"CC_EXPLORER_HOSTS": "laptop=my-alias, server, box=box-alias, bad=-oProxyCommand=x,"}
    assert configured_hosts(env) == [HostSpec("server", "server"), HostSpec("box", "box-alias")]
    assert configured_hosts({}) == []


def test_harness_configuration():
    assert configured_harnesses({}) is None
    assert configured_harnesses({"CC_EXPLORER_HOST_HARNESSES": "codex"}) == ["codex"]
    with pytest.raises(ValueError):
        configured_harnesses({"CC_EXPLORER_HOST_HARNESSES": "codx"})


def test_ssh_command_runs_newest_install_without_writing_to_it(tmp_path):
    """Run the remote command in a shell, with a stub in place of uv."""
    for harness, version in ((".codex", "3.9.0"), (".claude", "3.10.0"), (".codex", "3.10.0")):
        plugin = tmp_path / f"{harness}/plugins/cache/market/project-mining/{version}"
        plugin.mkdir(parents=True)
        (plugin / "pyproject.toml").touch()
    uv = tmp_path / ".local/bin/uv"
    uv.parent.mkdir(parents=True)
    uv.write_text(
        '#!/bin/sh\necho "$@"\necho "hosts=$CC_EXPLORER_HOSTS homes=$CC_EXPLORER_CODEX_HOMES"\n'
        'echo "reap=$CC_EXPLORER_REAP env=$UV_PROJECT_ENVIRONMENT bytecode=$PYTHONDONTWRITEBYTECODE"\n'
    )
    uv.chmod(0o755)

    args = ssh_arguments("box", {"CC_EXPLORER_CODEX_HOMES": "~/it's here"})
    assert args[-2] == "box" and args[-3] == "--"
    done = subprocess.run(
        ["sh", "-c", args[-1]], capture_output=True, text=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "CC_EXPLORER_HOSTS": "loop"},
    )
    assert "/.claude/plugins/cache/market/project-mining/3.10.0/ cc-explorer" in done.stdout
    assert "hosts= homes=~/it's here" in done.stdout
    venv = tmp_path / ".cache/cc-explorer/remote-venv-3.10.0"
    assert f"reap=0 env={venv} bytecode=1" in done.stdout
