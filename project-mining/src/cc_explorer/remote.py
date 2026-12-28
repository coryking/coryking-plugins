"""Reach cc-explorer on other machines, to read history that lives there.

Each remote machine reads its own transcripts: this server starts that machine's
installed cc-explorer over SSH and speaks ordinary MCP to it. No transcript is
copied, because a harness's live state directory is not safe to replicate.

This module holds one connection per machine. `everywhere.py` decides what to ask
and combines the answers.

Configuration (environment):

* CC_EXPLORER_HOSTS: comma-separated `name` or `name=ssh-target` entries. An
  entry matching this machine's own hostname is skipped, so one value can be
  shared by every machine. SSH's own configuration supplies users and keys.
* CC_EXPLORER_HOST_HARNESSES: harnesses to ask other machines for when searching,
  for setups where the other harness's history is already synced. Default: all.
* CC_EXPLORER_HOST_TIMEOUT: seconds a search of every machine may wait for the
  others before returning without them. Default: 600. The harness's own tool timeout must be longer.
* CC_EXPLORER_REMOTE_COMMAND: shell command that starts cc-explorer remotely.
"""

from __future__ import annotations

import asyncio
import contextvars
import os
import re
import shlex
import socket
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError

from . import logs
from .providers import Harness
from .rollouts import ZSTD_NEEDED

LOCAL = "local"
# The tool one cc-explorer calls on another. The number is the version of what it
# returns: raise it when the records in `records.py` change shape, and machines on
# different versions report each other as not searched instead of merging wrongly.
ANSWER_TOOL = "answer_1"
STOP_TOOL = "stop_answer"
CALL_ID = "cc_explorer_call"  # request metadata: the id STOP_TOOL takes
ANSWERING = "CC_EXPLORER_ANSWERING"  # set for a server started by another machine, to the name that one uses for this

CONNECT_TIMEOUT = 45.0  # a first start may have to build the remote environment
FAN_OUT_TIMEOUT = 600.0  # common words across all history take minutes
CALL_TIMEOUT = 630.0  # past the fan-out limit, so that one reports first
# Newest installed plugin copy, from either harness's cache. The copy is run from
# where it is installed but never written to: a harness's home is its own, so the
# environment is built in the user's cache directory, one per version.
_DEFAULT_COMMAND = r"""
PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; export PATH
newest=$(for d in "$HOME"/.codex/plugins/cache/*/project-mining/*/ "$HOME"/.claude/plugins/cache/*/project-mining/*/; do
  [ -f "$d/pyproject.toml" ] && printf '%s %s\n' "$(basename "$d")" "$d"; done | sort -s -V -k1,1 | tail -n 1)
[ -n "$newest" ] || { echo "cc-explorer is not installed on this machine" >&2; exit 127; }
UV_PROJECT_ENVIRONMENT="${XDG_CACHE_HOME:-$HOME/.cache}/cc-explorer/remote-venv-${newest%% *}"
PYTHONDONTWRITEBYTECODE=1
export UV_PROJECT_ENVIRONMENT PYTHONDONTWRITEBYTECODE
exec uv run --frozen --project "${newest#* }" cc-explorer
"""

@dataclass(frozen=True)
class HostSpec:
    name: str
    target: str


def _hostname() -> str:
    return socket.gethostname().split(".")[0].lower()


def configured_hosts(env: Mapping[str, str] = os.environ) -> list[HostSpec]:
    """Other machines named in CC_EXPLORER_HOSTS, without this one."""
    hosts: dict[str, HostSpec] = {}
    for entry in env.get("CC_EXPLORER_HOSTS", "").split(","):
        name, _, target = (part.strip() for part in entry.partition("="))
        target = target or name
        if not name or name == LOCAL or target.startswith("-"):
            continue
        if name.split(".")[0].lower() != _hostname():
            hosts[name] = HostSpec(name, target)
    return list(hosts.values())


def configured_harnesses(env: Mapping[str, str] = os.environ) -> list[str] | None:
    """Harnesses CC_EXPLORER_HOST_HARNESSES allows in an every-machine search."""
    raw = env.get("CC_EXPLORER_HOST_HARNESSES", "")
    return [Harness(part.strip()).value for part in raw.split(",") if part.strip()] or None


def configured_timeout(env: Mapping[str, str] = os.environ) -> float:
    return float(env.get("CC_EXPLORER_HOST_TIMEOUT") or FAN_OUT_TIMEOUT)


def ssh_arguments(spec: HostSpec, env: Mapping[str, str] = os.environ) -> list[str]:
    command = env.get("CC_EXPLORER_REMOTE_COMMAND") or _DEFAULT_COMMAND
    # The remote answers for itself only, never for its own configured hosts.
    # It also leaves that machine's expired conversion copies to its own sessions.
    # Its library logging is off because its stderr is logged here, and an
    # exception's message can quote a conversation. It keeps its own log.
    settings = (
        "unset CC_EXPLORER_HOSTS; "
        f"export {ANSWERING}={shlex.quote(spec.name)} CC_EXPLORER_REAP=0 FASTMCP_LOG_LEVEL=CRITICAL; "
    )
    if homes := env.get("CC_EXPLORER_CODEX_HOMES"):
        settings += f"export CC_EXPLORER_CODEX_HOMES={shlex.quote(homes)}; "
    return [
        "-T",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=3",
        "--", spec.target,
        # The login shell may not be POSIX, so hand the script to sh explicitly.
        f"exec sh -c {shlex.quote(settings + command)}",
    ]


# The MCP client does not expose the exit status of the process it runs, so a
# shell around ssh reports it as the last line of stderr.
_EXIT_MARK = "cc-explorer: ssh exited "
_SSH = f'ssh "$@"; code=$?; echo "{_EXIT_MARK}$code" >&2; exit "$code"'
_MAX_STDERR = 1 << 18


class HostUnavailable(Exception):
    """A machine was not searched. Reads as the end of "<machine> ..."."""


class _Connection:
    """One MCP session with a machine, and the stderr of the process behind it."""

    def __init__(self, connect: Callable[[Any], Client]) -> None:
        self._stderr = tempfile.TemporaryFile()
        self._started_at = 0  # where stderr stops being startup output
        self._client = connect(self._stderr)
        self._stopping: set[asyncio.Task[None]] = set()
        self._sent: set[str] = set()  # argument text its stderr might quote

    @property
    def closed(self) -> bool:
        return self._stderr.closed

    async def open(self) -> None:
        await asyncio.wait_for(self._client.__aenter__(), CONNECT_TIMEOUT)
        self._started_at = os.fstat(self._stderr.fileno()).st_size

    async def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        self._sent.update(_strings(arguments))
        call_id = uuid.uuid4().hex
        try:
            return await asyncio.wait_for(
                self._client.call_tool(
                    tool, arguments, raise_on_error=False, meta={CALL_ID: call_id}
                ),
                CALL_TIMEOUT,
            )
        except (asyncio.CancelledError, TimeoutError):
            # The client only stops listening, and the other machine would work on.
            stopping = asyncio.create_task(self._stop(call_id), context=contextvars.Context())
            self._stopping.add(stopping)
            stopping.add_done_callback(self._stopping.discard)
            raise

    async def _stop(self, call_id: str) -> None:
        try:
            await asyncio.wait_for(
                self._client.call_tool(STOP_TOOL, {"call_id": call_id}, raise_on_error=False), 10
            )
        except Exception:
            pass  # the connection is gone, which ends the work there too

    def stderr(self) -> tuple[str, int | None]:
        """What the process has said since it started, and ssh's exit status."""
        if self.closed:  # by a sibling call that hit the same failure first
            return "", None
        # pread: the running process shares this file's write position.
        fd = self._stderr.fileno()
        size = os.fstat(fd).st_size
        start = max(self._started_at, size - _MAX_STDERR)
        text = os.pread(fd, size - start, start).decode(errors="replace").strip()
        code = None
        if match := re.search(rf"(?:^|\n){_EXIT_MARK}(\d+)$", text):
            text, code = text[: match.start()].rstrip(), int(match[1])
        return logs.without(text, self._sent), code

    async def close(self) -> None:
        if self._stopping:
            await asyncio.wait(self._stopping, timeout=2)
        try:
            await asyncio.wait_for(self._client.close(), 10)
        except Exception:
            pass  # already dead; nothing left to release
        finally:
            self._stderr.close()


class RemoteHost:
    """One machine's cc-explorer, connected on first use and then kept open.

    Connecting runs in a task this object owns, not in the request that needed
    it: concurrent calls share one attempt and its outcome, and a cancelled call
    leaves neither a half-open SSH process nor a wasted start behind.
    """

    def __init__(
        self, spec: HostSpec, connect: Callable[[Any], Client] | None = None
    ) -> None:
        self.name = spec.name
        self._spec = spec
        self._connect = connect or self._ssh_client
        self._opening: asyncio.Task[_Connection] | None = None
        self._closing: set[asyncio.Task[None]] = set()

    def _ssh_client(self, stderr: Any) -> Client:
        # The full environment, so SSH can find the caller's agent.
        return Client(
            StdioTransport(
                "sh",
                ["-c", _SSH, "ssh", *ssh_arguments(self._spec)],
                env=dict(os.environ),
                log_file=stderr,
            )
        )

    async def _open(self) -> _Connection:
        connection = _Connection(self._connect)
        began = time.monotonic()
        try:
            await connection.open()
        except TimeoutError as exc:
            self._log_failure(connection, "starting", began, exc)
            await connection.close()
            raise HostUnavailable(f"did not respond within {CONNECT_TIMEOUT:.0f} seconds") from exc
        except Exception as exc:
            # ssh itself exits 255; anything else came from the remote command.
            reached = connection.stderr()[1] != 255
            self._log_failure(connection, "starting" if reached else "connecting", began, exc)
            await connection.close()
            raise HostUnavailable(
                "could not start cc-explorer" if reached else "was not reachable"
            ) from exc
        except asyncio.CancelledError:
            await connection.close()
            raise
        return connection

    def _log_failure(
        self,
        connection: _Connection,
        stage: str,
        began: float,
        exc: BaseException,
        msg: str = "another machine could not be searched",
    ) -> None:
        stderr, exit_code = connection.stderr()
        logs.warning(
            msg,
            host=self.name,
            target=self._spec.target,
            stage=stage,
            seconds=round(time.monotonic() - began, 3),
            error=type(exc).__name__,
            exit_code=exit_code,
            stderr=stderr,
        )

    async def _connection(self) -> _Connection:
        opening = self._opening
        if opening is None or (opening.done() and (opening.cancelled() or opening.exception())):
            # An empty context: the connection outlives the request opening it.
            opening = asyncio.create_task(self._open(), context=contextvars.Context())
            opening.add_done_callback(lambda t: t.cancelled() or t.exception())
            self._opening = opening
        return await asyncio.shield(opening)

    def _drop(self, connection: _Connection) -> None:
        """Forget a broken connection, unless another call already replaced it."""
        opening = self._opening
        if opening and opening.done() and not opening.cancelled() and not opening.exception():
            if opening.result() is connection:
                self._opening = None
                closing = asyncio.create_task(connection.close(), context=contextvars.Context())
                self._closing.add(closing)
                closing.add_done_callback(self._closing.discard)

    async def close(self) -> None:
        opening, self._opening = self._opening, None
        if opening is not None:
            opening.cancel()  # no effect once open
            try:
                await (await opening).close()
            except (asyncio.CancelledError, HostUnavailable):
                pass
        if self._closing:
            await asyncio.wait(self._closing)

    async def answer(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """That machine's answer to a tool call, as `everywhere.py` gives it.

        ToolError is the tool's own error there.
        """
        stats = logs.current_call()
        while True:
            # A connection held from earlier may have died while the machine
            # slept, which only shows on use. These calls are reads, so repeat.
            reused = self._opening is not None and self._opening.done()
            began = time.monotonic()
            try:
                connection = await self._connection()
            finally:
                if stats:
                    stats.host(self.name, connect_seconds=round(time.monotonic() - began, 3))
            began = time.monotonic()
            try:
                result = await connection.call(
                    ANSWER_TOOL, {"tool": tool, "arguments": arguments}
                )
                break
            except TimeoutError as exc:
                self._log_failure(connection, "searching", began, exc)
                self._drop(connection)
                raise HostUnavailable(
                    f"did not finish within {CALL_TIMEOUT:.0f} seconds"
                ) from exc
            except Exception as exc:
                self._log_failure(
                    connection, "searching", began, exc,
                    *(["connection to another machine died; reconnecting"] if reused else []),
                )
                self._drop(connection)
                if not reused:
                    raise HostUnavailable("stopped answering") from exc
            finally:
                if stats:
                    stats.host(self.name, search_seconds=round(time.monotonic() - began, 3))
        if result.is_error:
            message = "\n".join(getattr(b, "text", "") for b in result.content)
            if message.startswith("Unknown tool"):
                logs.warning("another machine runs an incompatible cc-explorer", host=self.name)
                raise HostUnavailable("runs a different version of cc-explorer")
            # An unexpected exception's text can quote a conversation. That machine's
            # own log has where it came from.
            expected = not message.startswith("Error calling tool")
            logs.info(
                "another machine answered with an error",
                host=self.name,
                tool=tool,
                **({"answer": logs.without(message, _strings(arguments))} if expected else {}),
            )
            if ZSTD_NEEDED in message:
                raise HostUnavailable(
                    "could not run the `zstd` program, which searching its compressed "
                    "Codex chats needs"
                )
            raise ToolError(message)
        return result.structured_content or {}


def _strings(value: Any) -> set[str]:
    """Every string inside a tool call's arguments."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, Mapping):
        value = value.values()
    elif not isinstance(value, (list, tuple)):
        return set()
    return {text for item in value for text in _strings(item)}
