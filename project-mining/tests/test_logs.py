"""The log file: whole records from many processes, and nothing private in it."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError

from cc_explorer import logs
from cc_explorer.corpus import RgScanner, ScannerError
from cc_explorer.mcp_server import CallLogMiddleware, mcp
from cc_explorer.remote import _SSH, HostSpec, HostUnavailable, RemoteHost

TERM = 'zebra"quill(\\d'


@pytest.fixture
def log_file(tmp_path):
    path = tmp_path / "logs" / "cc-explorer.log"
    logs.configure(path)
    yield path
    logger = logs._logger
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    logger.propagate = True


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_records_carry_the_shop_fields_and_stay_private(log_file):
    logs.warning("something broke", host="there")
    [record] = _records(log_file)
    assert record["level"] == "warning" and record["msg"] == "something broke"
    assert record["pid"] == os.getpid() and record["version"] and record["host"] == "there"
    assert record["ts"][-6] in "+-"
    assert log_file.stat().st_mode & 0o777 == 0o600
    assert log_file.parent.stat().st_mode & 0o777 == 0o700


def test_an_exception_contributes_its_type_and_stack_but_not_its_message(log_file):
    try:
        raise ValueError(TERM)
    except ValueError as exc:
        logs.error("failed", exc)
    [record] = _records(log_file)
    assert record["error"] == "ValueError" and "test_logs.py" in record["stack"][0]
    assert "zebra" not in json.dumps({k: v for k, v in record.items() if k != "stack"})


def test_processes_share_one_file_through_rotations(tmp_path):
    path = tmp_path / "cc-explorer.log"
    script = (
        "import sys; from pathlib import Path; from cc_explorer import logs\n"
        "logs.configure(Path(sys.argv[1]))\n"
        "for n in range(300): logs.info('x', who=sys.argv[2], n=n, pad='p' * 20000)\n"
    )
    writers = [
        subprocess.Popen([sys.executable, "-c", script, str(path), str(who)]) for who in range(4)
    ]
    rotated = 0
    while any(w.poll() is None for w in writers):
        if path.exists() and path.stat().st_size > 2_000_000:
            path.rename(tmp_path / f"cc-explorer.log.{rotated}")
            rotated += 1
    assert [w.returncode for w in writers] == [0] * 4
    assert rotated
    seen = [(r["who"], r["n"]) for f in tmp_path.glob("cc-explorer.log*") for r in _records(f)]
    assert len(seen) == len(set(seen)) == 1200


def test_a_log_that_cannot_be_written_does_not_fail_the_caller(tmp_path, log_file):
    logs.info("before")
    log_file.unlink()
    log_file.parent.rmdir()
    log_file.parent.write_text("a file where the folder was")
    logs.info("after")

    logs.configure(log_file)  # nor one that cannot be set up
    logs.info("later")


def test_one_timing_line_per_call(logged):
    server = FastMCP("timing")
    server.add_middleware(CallLogMiddleware())

    @server.tool
    def search(patterns: list[str]) -> dict:
        logs.count_chats(7)
        return {"total_hits": 3}

    @server.tool
    def broken(patterns: list[str]) -> dict:
        raise RuntimeError(patterns[0])

    async def go():
        async with Client(server) as client:
            for tool in ("search", "broken"):
                await client.call_tool(tool, {"patterns": [TERM]}, raise_on_error=False)

    asyncio.run(go())
    [good, fault, bad] = logged.take()
    assert (good["tool"], good["outcome"], good["chats"], good["hits"]) == ("search", "ok", 7, 3)
    assert good["seconds"] >= 0
    assert fault["level"] == "error" and fault["tool"] == "broken" and fault["stack"]
    assert bad["tool"] == "broken" and bad["outcome"] != "ok"
    assert "zebra" not in json.dumps([good, fault, bad])


def test_scanner_failures_do_not_quote_the_pattern(tmp_path, monkeypatch):
    chat = tmp_path / "a.jsonl"
    chat.write_text("content\n")
    with pytest.raises(ScannerError) as rejected:
        RgScanner("rg").files_with_match([TERM], [chat])
    assert "zebra" not in str(rejected.value)

    def slow(command, **_kwargs):
        raise subprocess.TimeoutExpired(command, 300)

    monkeypatch.setattr(subprocess, "run", slow)
    with pytest.raises(ScannerError) as timed_out:
        RgScanner("rg").files_with_match([TERM], [chat])
    assert "zebra" not in str(timed_out.value)


def test_private_text_is_removed_however_it_is_quoted():
    text = f"raw {TERM} json {json.dumps(TERM)} repr {TERM!r}"
    assert "zebra" not in logs.without(text, {TERM, "a"})
    assert logs.without("a plain word", {"a"}) == "a plain word"


# -- failures of another machine ------------------------------------------------


def _host_running(command: str) -> RemoteHost:
    """A machine whose 'ssh' is this shell command, run the way ssh is."""

    def connect(stderr):
        script = _SSH.replace('ssh "$@"', f"({command})")
        return Client(StdioTransport("sh", ["-c", script], log_file=stderr))

    return RemoteHost(HostSpec("there", "alias"), connect=connect)


@pytest.mark.parametrize(("code", "stage", "problem"), [
    (255, "connecting", "was not reachable"),
    (127, "starting", "could not start cc-explorer"),
])
def test_a_failed_connection_logs_everything_ssh_said(logged, code, stage, problem):
    host = _host_running(f"echo first line >&2; echo last line >&2; exit {code}")

    async def go():
        with pytest.raises(HostUnavailable) as failed:
            await host.answer("read_turn", {"turn": "t"})
        await host.close()
        return str(failed.value)

    assert asyncio.run(go()) == problem
    [event] = [e for e in logged.take() if "host" in e]
    assert (event["host"], event["target"], event["stage"]) == ("there", "alias", stage)
    assert event["exit_code"] == code
    assert event["stderr"] == "first line\nlast line"
    assert event["seconds"] >= 0


def test_a_failure_during_a_search_is_logged_without_the_search(logged, tmp_path):
    server = tmp_path / "server.py"
    server.write_text(
        "import os, sys\nfrom fastmcp import FastMCP\nserver = FastMCP('x')\n"
        "@server.tool\ndef answer_1(tool: str, arguments: dict) -> dict:\n"
        "    patterns = arguments['patterns']\n"
        "    print('died on', patterns, patterns[0], file=sys.stderr, flush=True)\n"
        "    os._exit(3)\n"
        "server.run()\n"
    )
    host = _host_running(f"FASTMCP_LOG_LEVEL=CRITICAL {sys.executable} {server}")

    async def go():
        with pytest.raises(HostUnavailable):
            await host.answer("search_projects", {"patterns": [TERM]})
        await host.close()

    asyncio.run(go())
    [event] = [e for e in logged.take() if "host" in e]
    assert (event["stage"], event["exit_code"]) == ("searching", 3)
    assert "died on" in event["stderr"] and "zebra" not in json.dumps(event)


def test_an_error_answered_by_another_machine_is_logged_without_the_search(logged):
    server = FastMCP("there")

    @server.tool
    def answer_1(tool: str, arguments: dict) -> dict:
        raise ToolError(f"Ambiguous project name; was looking for {arguments['patterns'][0]}")

    host = RemoteHost(HostSpec("there", "there"), connect=lambda _stderr: Client(server))

    async def go():
        with pytest.raises(ToolError, match="Ambiguous"):
            await host.answer("search_projects", {"patterns": [TERM]})
        await host.close()

    asyncio.run(go())
    [event] = [e for e in logged.take() if "host" in e]
    assert event["answer"] == "Ambiguous project name; was looking for <private>"


def test_the_server_logs_calls():
    assert any(isinstance(m, CallLogMiddleware) for m in mcp.middleware)
