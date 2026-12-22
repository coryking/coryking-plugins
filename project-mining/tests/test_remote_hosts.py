"""Connections to other machines, and their configuration.

What is asked of them and how answers combine is in test_two_machines.py.
"""

import asyncio
import os
import subprocess
import sys
import time

import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport

from cc_explorer import remote
from cc_explorer.remote import (
    HostSpec,
    RemoteHost,
    configured_harnesses,
    configured_hosts,
    ssh_arguments,
)


def _server() -> FastMCP:
    server = FastMCP("there")

    @server.tool
    def answer_1(tool: str, arguments: dict) -> dict:
        return {"result": arguments}

    return server


def _dead_host(attempts: list) -> RemoteHost:
    class Dead:
        async def __aenter__(self):
            attempts.append(1)
            raise ConnectionError("connection refused")

        async def close(self):
            pass

    return RemoteHost(HostSpec("asleep", "asleep"), connect=lambda _stderr: Dead())


def test_parallel_calls_share_one_reconnect_after_a_drop():
    clients = []

    def connect(_stderr):
        clients.append(Client(_server()))
        return clients[-1]

    async def go():
        host = RemoteHost(HostSpec("there", "there"), connect=connect)
        await host.answer("read_turn", {"turn": "a"})

        async def broken(*_args, **_kwargs):
            raise ConnectionError("connection lost")

        clients[0].call_tool = broken
        answers = await asyncio.gather(
            *(host.answer("read_turn", {"turn": str(n)}) for n in range(4))
        )
        await host.close()
        return [answer["result"]["turn"] for answer in answers]

    assert asyncio.run(go()) == ["0", "1", "2", "3"]
    assert len(clients) == 2


def test_waiters_share_one_failed_connection_attempt():
    attempts = []

    async def go():
        host = _dead_host(attempts)
        return await asyncio.gather(
            *(host.answer("read_turn", {"turn": "t"}) for _ in range(4)), return_exceptions=True
        )

    assert len(set(map(str, asyncio.run(go())))) == 1
    assert len(attempts) == 1


def test_a_machine_that_was_away_is_asked_again():
    attempts = []

    async def go():
        host = _dead_host(attempts)
        for _ in range(2):
            with pytest.raises(remote.HostUnavailable):
                await host.answer("read_turn", {"turn": "t"})

    asyncio.run(go())
    assert len(attempts) == 2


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
                await asyncio.wait_for(host.answer("read_turn", {"turn": "t"}), 0.7)
        await host.close()

    asyncio.run(go())
    pids = [int(line) for line in started.read_text().split()]
    assert len(pids) == 1
    deadline = time.monotonic() + 5
    while _alive(pids[0]) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(pids[0])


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
        'echo "answering=$CC_EXPLORER_ANSWERING reap=$CC_EXPLORER_REAP env=$UV_PROJECT_ENVIRONMENT bytecode=$PYTHONDONTWRITEBYTECODE"\n'
    )
    uv.chmod(0o755)

    args = ssh_arguments(HostSpec("box", "box"), {"CC_EXPLORER_CODEX_HOMES": "~/it's here"})
    assert args[-2] == "box" and args[-3] == "--"
    done = subprocess.run(
        ["sh", "-c", args[-1]], capture_output=True, text=True,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "CC_EXPLORER_HOSTS": "loop"},
    )
    assert "/.claude/plugins/cache/market/project-mining/3.10.0/ cc-explorer" in done.stdout
    assert "hosts= homes=~/it's here" in done.stdout
    venv = tmp_path / ".cache/cc-explorer/remote-venv-3.10.0"
    assert f"answering=box reap=0 env={venv} bytecode=1" in done.stdout
