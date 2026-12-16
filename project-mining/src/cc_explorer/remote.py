"""Read history that lives on other machines, by running cc-explorer there.

Each remote machine reads its own transcripts: this server starts that machine's
installed cc-explorer over SSH and speaks ordinary MCP to it. No transcript is
copied, because a harness's live state directory is not safe to replicate.

Everything happens in one middleware, so read tools need no per-tool code:

* `host="<name>"` runs that call on the named machine and returns its answer.
* Discovery and search tools (`FAN_OUT_TOOLS`) cover every configured machine
  when `host` is omitted. Local results keep their usual shape; other machines'
  results follow under `other_hosts`, and `incomplete_hosts` comes first so
  partial coverage cannot pass for complete.

With no hosts configured, nothing is added to schemas or results.

Configuration (environment):

* CC_EXPLORER_HOSTS: comma-separated `name` or `name=ssh-target` entries. An
  entry matching this machine's own hostname is skipped, so one value can be
  shared by every machine. SSH's own configuration supplies users and keys.
* CC_EXPLORER_HOST_HARNESSES: harnesses to include when searching every machine,
  for setups where one harness's history is already synced. Default: all.
* CC_EXPLORER_HOST_TIMEOUT: seconds a search of every machine may wait for the
  others before returning without them. Default: 600. The harness's own tool timeout must be longer.
* CC_EXPLORER_REMOTE_COMMAND: shell command that starts cc-explorer remotely.
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import json
import os
import re
import shlex
import socket
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib.metadata import version as package_version
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import CallToolRequestParams, ListToolsRequest

from . import logs
from .providers import Harness

LOCAL = "local"
FAN_OUT_TOOLS = frozenset(
    {"list_projects", "list_project_sessions", "search_projects", "grep_sessions"}
)

CONNECT_TIMEOUT = 45.0  # a first start may have to build the remote environment
FAN_OUT_TIMEOUT = 600.0  # common words across all history take minutes
CALL_TIMEOUT = 630.0  # past the fan-out limit, so that one reports first
NARROW_ADVICE = (
    "Narrow it first: pass `projects` as full paths, use rarer words and fewer patterns, "
    "and run one search at a time. `after` and `before` also help, but `after` skips "
    "sessions that started earlier, even if they are still active. If it still fails, "
    "say which machine was not covered."
)
RETRY_AFTER = 60.0  # don't make every search wait on a machine that is asleep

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

# Sent as the server version, so each end can tell what the other one can read.
# Servers without the prefix predate it and cannot read compressed sessions.
_VERSION_PREFIX = "cc-explorer/"
SERVER_VERSION = _VERSION_PREFIX + package_version("cc-explorer")


def outdated(theirs: str, ours: str = SERVER_VERSION) -> str | None:
    """Why a machine's answers may be incomplete, if it runs an older release."""

    def release(version: str) -> tuple[int, ...]:
        parts = version.removeprefix(_VERSION_PREFIX).split(".")
        return tuple(int(part) for part in parts if part.isdigit())

    if theirs.startswith(_VERSION_PREFIX) and release(theirs) >= release(ours):
        return None
    return "runs an older cc-explorer that may miss sessions; update the plugin there"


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


def ssh_arguments(target: str, env: Mapping[str, str] = os.environ) -> list[str]:
    command = env.get("CC_EXPLORER_REMOTE_COMMAND") or _DEFAULT_COMMAND
    # The remote answers for itself only, never for its own configured hosts.
    # It also leaves that machine's expired conversion copies to its own sessions.
    # Its library logging is off because its stderr is logged here, and an
    # exception's message can quote a conversation. It keeps its own log.
    settings = (
        "unset CC_EXPLORER_HOSTS; "
        "export CC_EXPLORER_REAP=0 FASTMCP_LOG_LEVEL=CRITICAL; "
    )
    if homes := env.get("CC_EXPLORER_CODEX_HOMES"):
        settings += f"export CC_EXPLORER_CODEX_HOMES={shlex.quote(homes)}; "
    return [
        "-T",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=3",
        "--", target,
        # The login shell may not be POSIX, so hand the script to sh explicitly.
        f"exec sh -c {shlex.quote(settings + command)}",
    ]


# The MCP client does not expose the exit status of the process it runs, so a
# shell around ssh reports it as the last line of stderr.
_EXIT_MARK = "cc-explorer: ssh exited "
_SSH = f'ssh "$@"; code=$?; echo "{_EXIT_MARK}$code" >&2; exit "$code"'
_MAX_STDERR = 1 << 18


class HostUnavailable(Exception):
    """The machine could not be reached, or stopped answering."""


class _Connection:
    """One MCP session with a machine, and the stderr of the process behind it."""

    def __init__(self, connect: Callable[[Any], Client]) -> None:
        self._stderr = tempfile.TemporaryFile()
        self._started_at = 0  # where stderr stops being startup output
        self._client = connect(self._stderr)
        self._sent: set[str] = set()  # argument text its stderr might quote
        self.version = ""

    @property
    def closed(self) -> bool:
        return self._stderr.closed

    async def open(self) -> None:
        await asyncio.wait_for(self._client.__aenter__(), CONNECT_TIMEOUT)
        self._started_at = os.fstat(self._stderr.fileno()).st_size
        if (hello := self._client.initialize_result) is not None:
            self.version = hello.serverInfo.version

    async def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        self._sent.update(_strings(arguments))
        return await asyncio.wait_for(
            self._client.call_tool(tool, arguments, raise_on_error=False), CALL_TIMEOUT
        )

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

    def reason(self, exc: BaseException) -> str:
        """SSH's or the remote command's last words, else the exception."""
        lines = [line.strip() for line in self.stderr()[0].splitlines() if line.strip()]
        return (lines[-1] if lines else str(exc) or type(exc).__name__)[:300]

    async def close(self) -> None:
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
        self._failed: tuple[float, str] | None = None

    def _ssh_client(self, stderr: Any) -> Client:
        # The full environment, so SSH can find the caller's agent.
        return Client(
            StdioTransport(
                "sh",
                ["-c", _SSH, "ssh", *ssh_arguments(self._spec.target)],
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
            raise self._failure(f"did not start within {CONNECT_TIMEOUT:.0f}s") from exc
        except Exception as exc:
            # ssh itself exits 255; anything else came from the remote command.
            stage = "connecting" if connection.stderr()[1] == 255 else "starting"
            self._log_failure(connection, stage, began, exc)
            reason = connection.reason(exc)
            await connection.close()
            raise self._failure(reason) from exc
        except asyncio.CancelledError:
            await connection.close()
            raise
        self._failed = None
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

    def _failure(self, reason: str) -> HostUnavailable:
        self._failed = (time.monotonic(), reason)
        return HostUnavailable(reason)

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

    def recent_failure(self) -> str | None:
        """Why this machine was unreachable moments ago, if it was."""
        if self._failed and time.monotonic() - self._failed[0] < RETRY_AFTER:
            return self._failed[1]
        return None

    async def call(self, tool: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """The tool's structured answer, and why it may be incomplete if it may be.

        ToolError is the remote tool's own error.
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
                result = await connection.call(tool, arguments)
                break
            except TimeoutError as exc:
                self._log_failure(connection, "searching", began, exc)
                self._drop(connection)
                raise HostUnavailable(
                    f"no answer within {CALL_TIMEOUT:.0f}s. {NARROW_ADVICE}"
                ) from exc
            except Exception as exc:
                self._log_failure(
                    connection, "searching", began, exc,
                    *(["connection to another machine died; reconnecting"] if reused else []),
                )
                reason = connection.reason(exc)
                self._drop(connection)
                if not reused:
                    raise HostUnavailable(f"connection lost: {reason}") from exc
            finally:
                if stats:
                    stats.host(self.name, search_seconds=round(time.monotonic() - began, 3))
        if result.is_error:
            message = "\n".join(getattr(b, "text", "") for b in result.content)
            # An unexpected exception's text can quote a conversation. That machine's
            # own log has where it came from.
            expected = not message.startswith("Error calling tool")
            logs.info(
                "another machine answered with an error",
                host=self.name,
                tool=tool,
                **({"answer": logs.without(message, _strings(arguments))} if expected else {}),
            )
            raise ToolError(message)
        return result.structured_content or {}, outdated(connection.version)


def _strings(value: Any) -> set[str]:
    """Every string inside a tool call's arguments."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, Mapping):
        value = value.values()
    elif not isinstance(value, (list, tuple)):
        return set()
    return {text for item in value for text in _strings(item)}


def _result(structured: dict[str, Any]) -> ToolResult:
    return ToolResult(
        content=json.dumps(structured, ensure_ascii=False, separators=(",", ":")),
        structured_content=structured,
    )


class RemoteHostsMiddleware(Middleware):
    """Adds `host` to read tools and covers every machine from search tools."""

    def __init__(
        self,
        hosts: Sequence[RemoteHost],
        fan_out_harnesses: Sequence[str] | None = None,
        fan_out_timeout: float = FAN_OUT_TIMEOUT,
    ) -> None:
        self.hosts = {host.name: host for host in hosts}
        self.fan_out_harnesses = fan_out_harnesses
        self.fan_out_timeout = fan_out_timeout

    async def close(self) -> None:
        await asyncio.gather(*(host.close() for host in self.hosts.values()))

    # -- advertised schema ----------------------------------------------------

    async def on_list_tools(
        self,
        context: MiddlewareContext[ListToolsRequest],
        call_next: CallNext[ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        return [self._advertise(tool) for tool in tools] if self.hosts else tools

    def _advertise(self, tool: Tool) -> Tool:
        if not _is_read_only(tool):
            return tool
        fans_out = tool.name in FAN_OUT_TOOLS
        parameters = copy.deepcopy(tool.parameters)
        parameters.setdefault("properties", {})["host"] = {
            "type": "string",
            "enum": [LOCAL, *self.hosts],
            "description": (
                "Machine whose history to read. Omit to cover every machine."
                if fans_out
                else "Machine whose history to read: the `host` a result came from. Omit for this one."
            ),
        }
        update: dict[str, Any] = {"parameters": parameters}
        if tool.output_schema:
            output = copy.deepcopy(tool.output_schema)
            properties = output.setdefault("properties", {})
            properties["host"] = {
                "type": "string",
                "description": "Machine that answered, when `host` was given.",
            }
            properties["incomplete_hosts"] = {
                "type": "object",
                "additionalProperties": {"type": "string"},
                "description": "Machines this result does not cover, or may not fully cover, with the reason.",
            }
            if fans_out:
                properties["other_hosts"] = {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "The same result from each other machine, tagged with the `host` to pass to follow-up reads. Top-level fields and totals are this machine's only.",
                }
            update["output_schema"] = output
        return tool.model_copy(update=update)

    # -- calls ----------------------------------------------------------------

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        arguments = context.message.arguments or {}
        requested = arguments.pop("host", None)
        if requested is not None:
            requested = self._resolve(requested)
        if requested not in (None, LOCAL):
            if not await self._reads_only(context):
                raise ToolError(f"{name} changes files, so it only runs on this machine; drop `host`.")
            try:
                answer, gap = await self.hosts[requested].call(name, _for_remote(name, arguments))
            except HostUnavailable as exc:
                raise ToolError(f"{requested} is unavailable: {exc}") from exc
            incomplete = {"incomplete_hosts": {requested: gap}} if gap else {}
            return _result({**incomplete, "host": requested, **answer})
        if requested == LOCAL or not self.hosts or name not in FAN_OUT_TOOLS:
            return await call_next(context)
        return await self._everywhere(context, call_next, name, arguments)

    def _resolve(self, requested: Any) -> str:
        if requested == LOCAL or str(requested).split(".")[0].lower() == _hostname():
            return LOCAL
        if requested in self.hosts:
            return requested
        if not self.hosts:
            raise ToolError("No other machines are configured (CC_EXPLORER_HOSTS); drop `host`.")
        raise ToolError(f"Unknown host {requested!r}. Use one of: {', '.join([LOCAL, *self.hosts])}")

    @staticmethod
    async def _reads_only(context: MiddlewareContext[CallToolRequestParams]) -> bool:
        server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
        tool = await server.get_tool(context.message.name) if server else None
        return tool is not None and _is_read_only(tool)

    async def _everywhere(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
        name: str,
        arguments: dict[str, Any],
    ) -> ToolResult:
        remote_arguments = self._fan_out_arguments(name, arguments)
        if remote_arguments is None:
            return await call_next(context)

        incomplete: dict[str, str] = {}
        calls: dict[str, asyncio.Task[tuple[dict[str, Any], str | None]]] = {}
        for host in self.hosts.values():
            if reason := host.recent_failure():
                incomplete[host.name] = reason
            else:
                calls[host.name] = asyncio.create_task(host.call(name, remote_arguments))
        deadline = time.monotonic() + self.fan_out_timeout

        local_error: ToolError | None = None
        local: ToolResult | None = None
        try:
            try:
                local = await call_next(context)
            except ToolError as exc:
                local_error = exc
            if calls:
                # Another machine may be slow; it must not cost these results.
                await asyncio.wait(
                    calls.values(), timeout=max(0.0, deadline - time.monotonic())
                )
        finally:
            finished = {host_name for host_name, call in calls.items() if call.done()}
            for call in calls.values():
                call.cancel()  # no effect on finished calls

        answers: list[dict[str, Any]] = []
        for host_name, call in calls.items():
            if host_name not in finished:
                logs.warning(
                    "another machine was still searching at the time limit",
                    host=host_name,
                    tool=name,
                    seconds=self.fan_out_timeout,
                )
                incomplete[host_name] = (
                    f"no answer within {self.fan_out_timeout:.0f}s, so its history is missing "
                    f"here. Repeat with host={host_name!r}. {NARROW_ADVICE}"
                )
                continue
            error = call.exception()
            if isinstance(error, ToolError):
                answers.append({"host": host_name, "error": str(error)})
            elif error is not None:
                incomplete[host_name] = str(error) or type(error).__name__
            else:
                answer, gap = call.result()
                answers.append({"host": host_name, **answer})
                if gap:
                    incomplete[host_name] = gap

        if local_error is not None:
            notes = [str(local_error)]
            if found := [a["host"] for a in answers if "error" not in a]:
                notes.append(f"Answered on: {', '.join(found)}. Repeat the call with that `host`.")
            notes += [f"Incomplete coverage of {host}: {why}" for host, why in incomplete.items()]
            raise ToolError("\n".join(notes)) from local_error

        assert local is not None
        structured: dict[str, Any] = {"incomplete_hosts": incomplete} if incomplete else {}
        structured |= local.structured_content or {}
        if answers:
            structured["other_hosts"] = answers
        return _result(structured)

    def _fan_out_arguments(self, name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        """Arguments for the other machines, or None when they have nothing to add."""
        remote = _for_remote(name, arguments)
        if self.fan_out_harnesses:
            asked = arguments.get("harnesses")
            allowed = [h for h in self.fan_out_harnesses if not asked or h in asked]
            if not allowed:
                return None
            remote["harnesses"] = allowed
        return remote


def _for_remote(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Arguments that mean the same thing from another machine's server."""
    remote = dict(arguments)
    if name == "list_project_sessions" and not remote.get("projects"):
        remote["projects"] = [str(Path.cwd())]  # "current project" is the caller's
    return remote


def _is_read_only(tool: Tool) -> bool:
    return bool(tool.annotations and tool.annotations.readOnlyHint)
