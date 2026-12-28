"""Work ends when nobody waits for it, and big searches take turns."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time

import pytest
from fastmcp import Client, FastMCP

from cc_explorer import work
from cc_explorer.everywhere import Everywhere
from cc_explorer.records import SearchRecords
from cc_explorer.remote import HostSpec, RemoteHost
from cc_explorer.responses import SearchProjectsResponse


def _until(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


class _Reader:
    """Stands in for a long read: it goes on until its call ends."""

    def __init__(self) -> None:
        self.started, self.stopped = threading.Event(), threading.Event()

    def __call__(self) -> None:
        self.started.set()
        try:
            for _ in range(1000):
                work.check()
                time.sleep(0.01)
        except work.Stopped:
            self.stopped.set()
            raise


def test_cancelling_a_call_ends_its_thread():
    read = _Reader()

    async def go():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(work.stoppable(lambda: asyncio.to_thread(read)), 0.2)

    asyncio.run(go())
    assert read.stopped.is_set()


def test_a_call_leaves_others_running():
    async def go():
        async def quick():
            return "done"

        stopped, kept = _Reader(), _Reader()
        first = asyncio.create_task(work.stoppable(lambda: asyncio.to_thread(stopped)))
        second = asyncio.create_task(work.stoppable(lambda: asyncio.to_thread(kept)))
        await asyncio.to_thread(lambda: (stopped.started.wait(5), kept.started.wait(5)))
        first.cancel()
        assert await asyncio.to_thread(stopped.stopped.wait, 5)
        assert not kept.stopped.is_set()
        assert await work.stoppable(quick) == "done"
        second.cancel()

    asyncio.run(go())


def test_giving_up_on_another_machine_stops_its_search():
    read = _Reader()

    async def go():
        there = FastMCP("there")
        there.add_middleware(_stop_middleware())
        everywhere = Everywhere(there)

        @everywhere.gathered(SearchProjectsResponse.combine)
        def search_projects(patterns: list[str]) -> SearchRecords:
            """Search."""
            read()
            raise AssertionError("nobody stopped it")

        everywhere.answer_others()
        host = RemoteHost(HostSpec("there", "there"), connect=lambda _stderr: Client(there))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(host.answer("search_projects", {"patterns": ["x"]}), 1)
        assert await asyncio.to_thread(read.stopped.wait, 5)
        await host.close()

    asyncio.run(go())


def _stop_middleware():
    from cc_explorer.mcp_server import StopMiddleware

    return StopMiddleware()


def test_big_searches_take_turns(tmp_path, monkeypatch):
    monkeypatch.setattr(work, "SEARCHES_AT_ONCE", 2)
    running, most = 0, 0

    async def one():
        nonlocal running, most
        async with work.big_search(tmp_path / "searches"):
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.05)
            running -= 1

    async def go():
        await asyncio.gather(*(one() for _ in range(5)))

    asyncio.run(go())
    assert most == 2


def test_no_cache_directory_means_no_limit(tmp_path):
    (tmp_path / "file").touch()

    async def go():
        async with work.big_search(tmp_path / "file" / "searches"):
            return True

    assert asyncio.run(go())


@pytest.mark.parametrize("ending", ["cancel", "hang up"])
def test_a_server_leaves_no_search_behind(tmp_path, ending):
    """A real server and a scan that would take a minute."""
    chat = tmp_path / ".claude/projects/-work-example/aaaaaaaa-1111-4222-8333-444444444444.jsonl"
    chat.parent.mkdir(parents=True)
    chat.write_text(json.dumps({
        "type": "user", "uuid": "11111111-1111-4222-8333-444444444444",
        "sessionId": chat.stem, "cwd": "/work/example", "timestamp": "2026-03-01T12:00:00Z",
        "message": {"role": "user", "content": "needle"},
    }) + "\n")
    scanning = tmp_path / "scanning"
    rg = tmp_path / "bin/rg"
    rg.parent.mkdir()
    rg.write_text(f"#!/bin/sh\necho $$ > {scanning}.new; mv {scanning}.new {scanning}; exec sleep 60\n")
    rg.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CC_EXPLORER", "XDG", "CLAUDE", "CODEX"))}
    env |= {"HOME": str(tmp_path), "PATH": f"{rg.parent}:{os.environ['PATH']}"}
    server = subprocess.Popen(
        [sys.executable, "-c", "from cc_explorer.mcp_server import main; main()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True,
    )

    def send(**message):
        server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        server.stdin.flush()

    def scan_ended():
        try:
            os.kill(int(scanning.read_text()), 0)
        except ProcessLookupError:
            return True
        return False

    try:
        send(id=1, method="initialize", params={
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        })
        server.stdout.readline()
        send(method="notifications/initialized")
        send(id=2, method="tools/call", params={
            "name": "search_projects", "arguments": {"patterns": ["needle"]},
        })
        assert _until(scanning.exists, 20)
        if ending == "cancel":
            send(method="notifications/cancelled", params={"requestId": 2})
            assert _until(scan_ended)
            assert server.poll() is None
        else:
            server.stdin.close()
            assert _until(scan_ended)
            server.wait(10)
    finally:
        server.kill()
        server.wait()
