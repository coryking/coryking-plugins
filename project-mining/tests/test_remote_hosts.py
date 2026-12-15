"""Reading other machines' history through their own cc-explorer."""

import asyncio
import subprocess
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from cc_explorer import remote
from cc_explorer.remote import (
    HostSpec,
    RemoteHost,
    RemoteHostsMiddleware,
    configured_harnesses,
    configured_hosts,
    ssh_arguments,
)

READ = {"readOnlyHint": True}


def _server(label: str, calls: list | None = None) -> FastMCP:
    """A stand-in cc-explorer whose answers say which machine gave them."""
    server = FastMCP(label)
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
    return RemoteHost(HostSpec(name, name), connect=lambda: Client(server))


def _dead_host(name: str, attempts: list) -> RemoteHost:
    def connect():
        attempts.append(name)
        raise ConnectionError("connection refused")

    class Dead:
        async def __aenter__(self):
            connect()

        async def close(self):
            pass

    return RemoteHost(HostSpec(name, name), connect=Dead)


def _run(hosts, *calls, harnesses=None, local=None):
    """Make calls through a local server covering `hosts`; return its results."""

    async def go():
        server = local or _server("here")
        middleware = RemoteHostsMiddleware(hosts, harnesses)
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
        assert next(iter(result.structured_content)) == "unavailable_hosts"
        assert result.structured_content["unavailable_hosts"] == {"asleep": "connection refused"}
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
    assert "asleep is unavailable" in text


def test_a_remote_tool_error_does_not_hide_local_results():
    _, [result] = _run([_host("there", _server("there"))], ("grep_sessions", {"sessions": ["here"]}))
    assert result.structured_content["sessions"] == ["here"]
    assert result.structured_content["other_hosts"] == [
        {"host": "there", "error": "No sessions matched: here"}
    ]


def test_dropped_connection_is_reopened_once():
    servers = []

    def connect():
        client = Client(_server("there"))
        servers.append(client)
        return client

    async def go():
        host = RemoteHost(HostSpec("there", "there"), connect=connect)
        await host.call("read_turn", {"turn": "a"})

        async def broken(*_args, **_kwargs):
            raise ConnectionError("connection lost")

        servers[0].call_tool = broken
        answer = await host.call("read_turn", {"turn": "b"})
        await host.close()
        return answer

    assert asyncio.run(go())["turn"] == "b"
    assert len(servers) == 2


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


def test_ssh_command_starts_newest_install_and_does_not_fan_out_again(tmp_path):
    """Run the remote command in a shell, with a stub in place of uv."""
    for version in ("3.9.0", "3.10.0"):
        plugin = tmp_path / f".claude/plugins/cache/market/project-mining/{version}"
        plugin.mkdir(parents=True)
        (plugin / "pyproject.toml").touch()
    uv = tmp_path / ".local/bin/uv"
    uv.parent.mkdir(parents=True)
    uv.write_text('#!/bin/sh\necho "$@"\necho "hosts=$CC_EXPLORER_HOSTS homes=$CC_EXPLORER_CODEX_HOMES"\n')
    uv.chmod(0o755)

    args = ssh_arguments("box", {"CC_EXPLORER_CODEX_HOMES": "~/it's here"})
    assert args[-2] == "box" and args[-3] == "--"
    done = subprocess.run(
        ["sh", "-c", args[-1]], capture_output=True, text=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "CC_EXPLORER_HOSTS": "loop"},
    )
    assert "/3.10.0/ cc-explorer" in done.stdout
    assert "hosts= homes=~/it's here" in done.stdout
