"""One answer from every machine's history.

A caller never has to know where a chat lives. Reading tools register here in one
of two ways:

* `gathered` tools search or list. Every machine runs the same gathering step and
  this one combines the records once, so totals, ranking and limits cover all of
  them and a chat held twice counts once.
* `lookup` tools read a chat somebody named. This machine looks first, and the
  others are asked when the chat is not here, or is taking long to find.

Either way, a machine that could not be searched is reported as missing history
(`coverage.py`). With no other machines configured, nothing here reaches out.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import inspect
import json
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from typing import Any, get_type_hints

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import CallToolRequestParams, ListToolsRequest
from pydantic import BaseModel, validate_call

from . import coverage, logs
from .records import Found, plain
from .remote import ANSWER_TOOL, FAN_OUT_TIMEOUT, LOCAL, HostUnavailable, RemoteHost, _hostname
from .resolve import NotHere

# How long a lookup stays on this machine before the others are asked as well.
# Finding a session takes a few seconds; finding a Codex turn without its session
# can mean reading every chat here, which is too long to wait before asking.
HEAD_START = 10.0

_READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}
_requested: ContextVar[str | None] = ContextVar("requested_host", default=None)

Arguments = dict[str, Any]


def rendered(structured: dict[str, Any]) -> ToolResult:
    return ToolResult(
        content=json.dumps(structured, ensure_ascii=False, separators=(",", ":")),
        structured_content=structured,
    )


def _is_read_only(tool: Tool | None) -> bool:
    return bool(tool and tool.annotations and tool.annotations.readOnlyHint)


class Everywhere:
    """The other machines, and the tools that cover them."""

    def __init__(
        self,
        mcp: FastMCP,
        hosts: Sequence[RemoteHost] = (),
        harnesses: Sequence[str] | None = None,
        timeout: float = FAN_OUT_TIMEOUT,
    ) -> None:
        self._mcp = mcp
        self.hosts = {host.name: host for host in hosts}
        self.harnesses = harnesses  # the ones another machine can add chats from
        self._timeout = timeout
        self._gather: dict[str, Callable[..., BaseModel]] = {}

    async def close(self) -> None:
        await asyncio.gather(*(host.close() for host in self.hosts.values()))

    # -- asking other machines --------------------------------------------------

    def other_harnesses(self, asked: Sequence[str] | None) -> list[str] | None:
        """The harnesses to ask other machines for: None for all, [] for nothing."""
        if not self.harnesses:
            return list(asked) if asked else None
        return [h for h in self.harnesses if not asked or h in asked]

    def missing_from(self, host: str, asked: Sequence[str] | None) -> str:
        harnesses = self.other_harnesses(asked)
        kind = f"{harnesses[0].title()} chats" if harnesses and len(harnesses) == 1 else "chats"
        return f"{kind} from {host}"

    async def ask(
        self, tool: str, arguments: Arguments, consequence: Callable[[str], str]
    ) -> dict[str, Arguments]:
        """Every other machine's answer. One that has none is reported as missing."""
        calls = {
            name: asyncio.create_task(host.answer(tool, arguments))
            for name, host in self.hosts.items()
        }
        if not calls:
            return {}
        try:
            # A slow machine must not cost the results of the others.
            await asyncio.wait(calls.values(), timeout=self._timeout)
        finally:
            finished = {name for name, call in calls.items() if call.done()}
            for call in calls.values():
                call.cancel()  # no effect on finished calls

        answers: dict[str, Arguments] = {}
        for name, call in calls.items():
            problem = None
            if name not in finished:
                logs.warning(
                    "another machine was still searching at the time limit",
                    host=name, tool=tool, seconds=self._timeout,
                )
                problem = f"did not finish within {self._timeout:.0f} seconds"
            elif isinstance(error := call.exception(), HostUnavailable):
                problem = str(error)
            elif error is not None:
                if not isinstance(error, ToolError):  # that one is logged where it arrived
                    logs.error("asking another machine failed unexpectedly", error, host=name)
                problem = "could not complete the request"
            if problem:
                coverage.note(f"Warning: {name} {problem}, so {consequence(name)}.")
            else:
                answers[name] = call.result()
                coverage.carry(answers[name].get("missing_history", []))
        return answers

    async def ask_one(self, host: str, tool: str, arguments: Arguments) -> Arguments:
        """The answer of a machine the caller named, whose failure is the result."""
        try:
            answer = await self.hosts[host].answer(tool, arguments)
        except HostUnavailable as exc:
            raise ToolError(f"{host} {exc}. Log: {logs.log_location()}") from exc
        coverage.carry(answer.get("missing_history", []))
        if "not_here" in answer:
            raise NotHere(answer["not_here"])
        return answer

    # -- registering tools ------------------------------------------------------

    def gathered(
        self,
        combine: Callable[[Sequence[Found[Any]], Arguments], BaseModel],
        prepare: Callable[[Arguments], Arguments] = lambda arguments: arguments,
        still_wanted: Callable[[Any, Arguments], Arguments | None] | None = None,
    ) -> Callable[[Callable[..., BaseModel]], Callable[..., Any]]:
        """Register a tool whose function gathers one machine's records.

        `prepare` settles arguments that mean something only on this machine.
        `still_wanted` turns asking everyone at once into asking afterwards, for
        what this machine did not have: it returns the arguments for that, or None.

        The decorated name stays callable, as the whole tool on this machine alone.
        """

        def register(gather: Callable[..., BaseModel]) -> Callable[..., Any]:
            signature = inspect.signature(gather)
            records_type = signature.return_annotation
            response_type = get_type_hints(combine)["return"]
            name = gather.__name__
            self._gather[name] = validate_call(gather)

            async def tool(**arguments: Any) -> ToolResult:
                arguments = prepare(arguments)
                asked = arguments.get("harnesses")

                async def others(wanted: Arguments) -> list[Found[Any]]:
                    harnesses = self.other_harnesses(asked)
                    if harnesses == [] and still_wanted is None:
                        return []  # they hold nothing this search asked for
                    if still_wanted is None:
                        wanted = {**wanted, "harnesses": harnesses}
                    answers = await self.ask(
                        name,
                        plain(wanted),
                        lambda host: f"these results do not include {self.missing_from(host, asked)}"
                        if still_wanted is None
                        else f"chats on {host} were not checked",
                    )
                    return [
                        Found(records_type.model_validate(answer["records"]), host)
                        for host, answer in answers.items()
                    ]

                host = _requested.get()
                if host not in (None, LOCAL):
                    answer = await self.ask_one(host, name, plain(arguments))
                    found = [Found(records_type.model_validate(answer["records"]), host)]
                elif host == LOCAL or not self.hosts:
                    found = [Found(await asyncio.to_thread(gather, **arguments))]
                elif still_wanted is None:
                    asking = asyncio.create_task(others(arguments))
                    try:
                        here = Found(await asyncio.to_thread(gather, **arguments))
                        found = [here, *await asking]
                    finally:
                        asking.cancel()  # no effect once finished
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await asking
                else:
                    here = Found(await asyncio.to_thread(gather, **arguments))
                    wanted = still_wanted(here.records, arguments)
                    found = [here, *(await others(wanted) if wanted else [])]
                return rendered(combine(found, arguments).model_dump(mode="json"))

            self._register(tool, gather, response_type)

            @functools.wraps(gather)
            def here_only(*args: Any, **kwargs: Any) -> BaseModel:
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = prepare(dict(bound.arguments))
                return combine([Found(gather(**arguments))], arguments)

            return here_only

        return register

    def lookup(self, read: Callable[..., BaseModel]) -> Callable[..., BaseModel]:
        """Register a tool that reads a named chat and raises NotHere without it."""
        name = read.__name__

        async def tool(**arguments: Any) -> ToolResult:
            host = _requested.get()
            elsewhere = plain({k: v for k, v in arguments.items() if k != "task_output_dir"})
            if host not in (None, LOCAL):
                answer = await self.ask_one(host, name, elsewhere)
                return rendered({"host": host, **answer["result"]})
            here = asyncio.create_task(asyncio.to_thread(read, **arguments))
            here.add_done_callback(lambda t: t.cancelled() or t.exception())  # may go unused
            if host is None and self.hosts:
                await asyncio.wait({here}, timeout=HEAD_START)
                if not here.done() or isinstance(here.exception(), NotHere):
                    if answer := await self._found_elsewhere(name, elsewhere, here):
                        return rendered(answer)
            return rendered((await here).model_dump(mode="json"))

        self._register(tool, read, inspect.signature(read).return_annotation)
        return read

    async def _found_elsewhere(
        self, tool: str, arguments: Arguments, here: asyncio.Task[BaseModel]
    ) -> Arguments | None:
        """Another machine's result, unless this one finds the chat first."""

        async def ask() -> Arguments | None:
            answers = await self.ask(
                tool, arguments, lambda host: f"chats on {host} were not checked"
            )
            return next(
                ({"host": host, **a["result"]} for host, a in answers.items() if "result" in a),
                None,
            )

        asking = asyncio.create_task(ask())
        try:
            if not here.done():
                await asyncio.wait({here, asking}, return_when=asyncio.FIRST_COMPLETED)
            if here.done() and not isinstance(here.exception(), NotHere):
                return None
            return await asking
        finally:
            asking.cancel()  # no effect once finished

    def _register(
        self, tool: Callable[..., Any], described: Callable[..., Any], returns: Any
    ) -> None:
        """Register `tool` under the name, parameters and docs of `described`."""
        signature = inspect.signature(described).replace(return_annotation=returns)
        tool.__name__ = tool.__qualname__ = described.__name__
        tool.__doc__ = described.__doc__
        tool.__module__ = described.__module__
        tool.__signature__ = signature  # type: ignore[attr-defined]
        tool.__annotations__ = {
            **{p.name: p.annotation for p in signature.parameters.values()},
            "return": returns,
        }
        self._mcp.tool(tool, annotations=_READ_ONLY)

    # -- answering another machine ----------------------------------------------

    def answer_others(self) -> None:
        """Register the tool other machines call. Only for a server one started."""

        async def answer(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            """Answer a tool call for cc-explorer on another machine."""
            if gather := self._gather.get(tool):
                records = await asyncio.to_thread(gather, **arguments)
                return {"records": records.model_dump(mode="json")}
            if not _is_read_only(await self._mcp.get_tool(tool)):
                raise ToolError(f"{tool} only runs on the machine it is called on")
            try:
                result = await self._mcp.call_tool(tool, arguments)
            except NotHere as exc:
                return {"not_here": str(exc)}
            return {"result": result.structured_content or {}}

        self._mcp.tool(answer, name=ANSWER_TOOL, annotations=_READ_ONLY)


class HostMiddleware(Middleware):
    """Adds the optional `host` argument, and covers tools that read one machine."""

    def __init__(
        self, everywhere: Everywhere, one_machine: Mapping[str, tuple[str, list[str] | None]]
    ) -> None:
        self._everywhere = everywhere
        # tool -> what its result is called, and the harnesses it can read if not all
        self._one_machine = one_machine

    async def on_list_tools(
        self,
        context: MiddlewareContext[ListToolsRequest],
        call_next: CallNext[ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        return [
            self._advertise(tool) if _is_read_only(tool) else tool
            for tool in await call_next(context)
        ]

    def _advertise(self, tool: Tool) -> Tool:
        update: dict[str, Any] = {}
        if self._everywhere.hosts:
            parameters = copy.deepcopy(tool.parameters)
            parameters.setdefault("properties", {})["host"] = {
                "type": "string",
                "enum": [LOCAL, *self._everywhere.hosts],
                "description": (
                    "Machine to report on. Omit for this one."
                    if tool.name in self._one_machine
                    else "Read only this machine's history. Omit to cover every machine."
                ),
            }
            update["parameters"] = parameters
        if tool.output_schema:
            output = copy.deepcopy(tool.output_schema)
            if self._everywhere.hosts:
                output.setdefault("properties", {}).setdefault("host", {
                    "type": "string",
                    "description": "Machine that answered. Absent when it was this one.",
                })
            output["properties"] = {
                "missing_history": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "What this result should cover but does not. Absent when it covers everything asked for.",
                },
                **output.get("properties", {}),
            }
            update["output_schema"] = output
        return tool.model_copy(update=update) if update else tool

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        name = context.message.name
        arguments = context.message.arguments or {}
        if name == ANSWER_TOOL:
            return await call_next(context)
        host = self._resolve(arguments.pop("host", None))
        if host not in (None, LOCAL):
            server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
            if not server or not _is_read_only(await server.get_tool(name)):
                raise ToolError(f"{name} changes files, so it only runs on this machine; drop `host`.")
        what, readable = self._one_machine.get(name, (None, None))
        if what and host not in (None, LOCAL):
            answer = await self._everywhere.ask_one(host, name, plain(arguments))
            return rendered({"host": host, **answer["result"]})
        token = _requested.set(host)
        try:
            result = await call_next(context)
        finally:
            _requested.reset(token)
        asked = arguments.get("harnesses") or readable
        if what and host is None and self._everywhere.other_harnesses(asked) != []:
            for other in self._everywhere.hosts:
                coverage.note(
                    f"Warning: {what} covers only {_hostname()} and does not include "
                    f"{self._everywhere.missing_from(other, asked)}. "
                    f"Pass host={other!r} for that machine's own.",
                    logged=False,
                )
        return result

    def _resolve(self, requested: Any) -> str | None:
        hosts = self._everywhere.hosts
        if requested is None:
            return None
        if requested == LOCAL or str(requested).split(".")[0].lower() == _hostname():
            return LOCAL
        if requested in hosts:
            return requested
        if not hosts:
            raise ToolError("No other machines are configured (CC_EXPLORER_HOSTS); drop `host`.")
        raise ToolError(f"Unknown host {requested!r}. Use one of: {', '.join([LOCAL, *hosts])}")
