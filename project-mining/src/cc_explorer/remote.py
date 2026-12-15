"""Read history that lives on other machines, by running cc-explorer there.

Each remote machine reads its own transcripts: this server starts that machine's
installed cc-explorer over SSH and speaks ordinary MCP to it. No transcript is
copied, because a harness's live state directory is not safe to replicate.

Everything happens in one middleware, so read tools need no per-tool code:

* `host="<name>"` runs that call on the named machine and returns its answer.
* Discovery and search tools (`FAN_OUT_TOOLS`) cover every configured machine
  when `host` is omitted. Local results keep their usual shape; other machines'
  results follow under `other_hosts`, and `unavailable_hosts` comes first so
  partial coverage cannot pass for complete.

With no hosts configured, nothing is added to schemas or results.

Configuration (environment):

* CC_EXPLORER_HOSTS: comma-separated `name` or `name=ssh-target` entries. An
  entry matching this machine's own hostname is skipped, so one value can be
  shared by every machine. SSH's own configuration supplies users and keys.
* CC_EXPLORER_HOST_HARNESSES: harnesses to include when searching every machine,
  for setups where one harness's history is already synced. Default: all.
* CC_EXPLORER_REMOTE_COMMAND: shell command that starts cc-explorer remotely.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import shlex
import socket
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import CallToolRequestParams, ListToolsRequest

from .providers import Harness

LOCAL = "local"
FAN_OUT_TOOLS = frozenset(
    {"list_projects", "list_project_sessions", "search_projects", "grep_sessions"}
)

CONNECT_TIMEOUT = 45.0  # a first start may have to build the remote environment
CALL_TIMEOUT = 180.0
RETRY_AFTER = 60.0  # don't make every search wait on a machine that is asleep

# Newest installed plugin copy, from either harness's cache.
_DEFAULT_COMMAND = r"""
PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; export PATH
dir=$(for d in "$HOME"/.claude/plugins/cache/*/project-mining/*/ "$HOME"/.codex/plugins/cache/*/project-mining/*/; do
  [ -f "$d/pyproject.toml" ] && printf '%s %s\n' "$(basename "$d")" "$d"; done | sort -V | tail -n 1 | cut -d' ' -f2-)
[ -n "$dir" ] || { echo "cc-explorer is not installed on this machine" >&2; exit 127; }
exec uv run --project "$dir" cc-explorer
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


def ssh_arguments(target: str, env: Mapping[str, str] = os.environ) -> list[str]:
    command = env.get("CC_EXPLORER_REMOTE_COMMAND") or _DEFAULT_COMMAND
    # The remote answers for itself only, never for its own configured hosts.
    settings = "unset CC_EXPLORER_HOSTS; "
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


class HostUnavailable(Exception):
    """The machine could not be reached, or stopped answering."""


class RemoteHost:
    """One machine's cc-explorer, connected on first use and then kept open."""

    def __init__(self, spec: HostSpec, connect: Callable[[], Client] | None = None) -> None:
        self.name = spec.name
        self._spec = spec
        self._connect = connect or self._ssh_client
        self._client: Client | None = None
        self._stderr: Any = None
        self._failed: tuple[float, str] | None = None
        self._lock = asyncio.Lock()

    def _ssh_client(self) -> Client:
        self._stderr = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")
        # The full environment, so SSH can find the caller's agent.
        transport = StdioTransport(
            "ssh", ssh_arguments(self._spec.target), env=dict(os.environ), log_file=self._stderr
        )
        return Client(transport)

    def _reason(self, exc: BaseException) -> str:
        """SSH's or the remote command's last words, else the exception."""
        if self._stderr is not None:
            self._stderr.seek(0)
            lines = [line.strip() for line in self._stderr if line.strip()]
            if lines and not isinstance(exc, TimeoutError):
                return lines[-1][:300]
        return str(exc)[:300] or type(exc).__name__

    async def _open(self) -> Client:
        async with self._lock:
            if self._client is None:
                client = self._connect()
                try:
                    await asyncio.wait_for(client.__aenter__(), CONNECT_TIMEOUT)
                except Exception as exc:
                    reason = self._reason(exc)
                    await self._discard(client)
                    raise HostUnavailable(reason) from exc
                self._client = client
            return self._client

    async def _discard(self, client: Client) -> None:
        if self._client is client:
            self._client = None
        try:
            await asyncio.wait_for(client.close(), 5)
        except Exception:
            pass  # already dead; nothing left to release
        if self._client is None and self._stderr is not None:
            self._stderr.close()
            self._stderr = None

    async def close(self) -> None:
        if self._client is not None:
            await self._discard(self._client)

    async def call(
        self, tool: str, arguments: dict[str, Any], *, skip_if_recently_failed: bool = False
    ) -> dict[str, Any]:
        """The tool's structured answer. ToolError is the remote tool's own error."""
        if skip_if_recently_failed and self._failed:
            when, reason = self._failed
            if time.monotonic() - when < RETRY_AFTER:
                raise HostUnavailable(reason)
        try:
            result = await self._call(tool, arguments)
        except HostUnavailable as exc:
            self._failed = (time.monotonic(), str(exc))
            raise
        self._failed = None
        return result

    async def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        # A connection held from earlier may have died while the machine slept,
        # which only shows on use. These calls are reads, so repeat once.
        attempts = 2 if self._client is not None else 1
        while True:
            client = await self._open()
            attempts -= 1
            try:
                result = await asyncio.wait_for(
                    client.call_tool(tool, arguments, raise_on_error=False), CALL_TIMEOUT
                )
                break
            except TimeoutError as exc:
                await self._discard(client)
                raise HostUnavailable(f"no answer within {CALL_TIMEOUT:.0f}s") from exc
            except Exception as exc:
                reason = self._reason(exc)
                await self._discard(client)
                if not attempts:
                    raise HostUnavailable(reason) from exc
        if result.is_error:
            raise ToolError("\n".join(getattr(b, "text", "") for b in result.content))
        return result.structured_content or {}


def _result(structured: dict[str, Any]) -> ToolResult:
    return ToolResult(
        content=json.dumps(structured, ensure_ascii=False, separators=(",", ":")),
        structured_content=structured,
    )


class RemoteHostsMiddleware(Middleware):
    """Adds `host` to read tools and covers every machine from search tools."""

    def __init__(
        self, hosts: Sequence[RemoteHost], fan_out_harnesses: Sequence[str] | None = None
    ) -> None:
        self.hosts = {host.name: host for host in hosts}
        self.fan_out_harnesses = fan_out_harnesses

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
            if fans_out:
                properties["unavailable_hosts"] = {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Machines NOT covered by this result, with the reason. Coverage is incomplete when present.",
                }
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
                answer = await self.hosts[requested].call(name, _for_remote(name, arguments))
            except HostUnavailable as exc:
                raise ToolError(f"{requested} is unavailable: {exc}") from exc
            return _result({"host": requested, **answer})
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

        hosts = list(self.hosts.values())
        remote = asyncio.gather(
            *(h.call(name, remote_arguments, skip_if_recently_failed=True) for h in hosts),
            return_exceptions=True,
        )
        local_error: ToolError | None = None
        local: ToolResult | None = None
        try:
            local = await call_next(context)
        except ToolError as exc:
            local_error = exc
        except BaseException:
            remote.cancel()
            raise

        answers: list[dict[str, Any]] = []
        unavailable: dict[str, str] = {}
        for host, outcome in zip(hosts, await remote):
            if isinstance(outcome, ToolError):
                answers.append({"host": host.name, "error": str(outcome)})
            elif isinstance(outcome, BaseException):
                unavailable[host.name] = str(outcome) or type(outcome).__name__
            else:
                answers.append({"host": host.name, **outcome})

        if local_error is not None:
            notes = [str(local_error)]
            if found := [a["host"] for a in answers if "error" not in a]:
                notes.append(f"Answered on: {', '.join(found)}. Repeat the call with that `host`.")
            notes += [f"Not checked, {host} is unavailable: {why}" for host, why in unavailable.items()]
            raise ToolError("\n".join(notes)) from local_error

        assert local is not None
        structured: dict[str, Any] = {"unavailable_hosts": unavailable} if unavailable else {}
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
