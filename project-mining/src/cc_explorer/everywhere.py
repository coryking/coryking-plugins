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
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from typing import Any, get_type_hints

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool, ToolResult
from mcp.types import CallToolRequestParams, ListToolsRequest
from pydantic import BaseModel, ValidationError, validate_call

from . import coverage, logs, work
from .records import Found, found_nowhere, plain
from .remote import (
    ANSWER_TOOL,
    CALL_ID,
    FAN_OUT_TIMEOUT,
    LOCAL,
    STOP_TOOL,
    HostUnavailable,
    RemoteHost,
    _hostname,
)
from .resolve import NotHere

# How long a lookup stays on this machine before the others are asked as well.
# A session is found or missed well within this; finding a Codex turn without its session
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
        settle: Callable[[str], str] = lambda project: project,
    ) -> None:
        self._mcp = mcp
        self.hosts = {host.name: host for host in hosts}
        self.harnesses = harnesses  # the ones another machine can add chats from
        self._timeout = timeout
        self._settle = settle  # makes a project selector mean the same everywhere
        self._gather: dict[str, Callable[[Arguments], Awaitable[BaseModel]]] = {}
        self._answering: dict[str, work.Call] = {}  # by the id the asking machine gave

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

    def settled(self, arguments: Arguments) -> Arguments:
        """Arguments whose projects do not depend on where they are read."""
        projects = arguments.get("projects")
        if not projects:
            return arguments
        return {**arguments, "projects": list(dict.fromkeys(map(self._settle, projects)))}

    async def ask(
        self,
        tool: str,
        arguments: Arguments,
        enough: Callable[[Arguments], bool] = lambda answer: False,
    ) -> tuple[dict[str, Arguments], dict[str, str]]:
        """Every other machine's answer, and why each of the rest has none.

        Stops waiting at the first answer that is `enough`.
        """
        calls = {
            asyncio.create_task(host.answer(tool, arguments)): name
            for name, host in self.hosts.items()
        }
        answers: dict[str, Arguments] = {}
        problems: dict[str, str] = {}
        waiting = set(calls)
        deadline = time.monotonic() + self._timeout
        try:
            while waiting and not any(map(enough, answers.values())):
                done, waiting = await asyncio.wait(
                    waiting,
                    timeout=max(0.0, deadline - time.monotonic()),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    break  # a slow machine must not cost the results of the others
                for call in done:
                    name, error = calls[call], call.exception()
                    if error is None:
                        answers[name] = call.result()
                    elif isinstance(error, HostUnavailable):
                        problems[name] = str(error)
                    else:
                        if not isinstance(error, ToolError):  # logged where it arrived
                            logs.error("asking another machine failed unexpectedly", error, host=name)
                        problems[name] = "could not complete the request"
            else:
                return answers, problems
        finally:
            for call in waiting:
                call.cancel()
        for call in waiting:
            logs.warning(
                "another machine was still searching at the time limit",
                host=calls[call], tool=tool, seconds=self._timeout,
            )
            problems[calls[call]] = f"did not finish within {self._timeout:.0f} seconds"
        return answers, problems

    @staticmethod
    def _note_unchecked(problems: Mapping[str, str]) -> None:
        for host, problem in problems.items():
            coverage.note(f"Warning: {host} {problem}, so chats on {host} were not checked.")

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

        `prepare` fills in defaults that mean something only on this machine.
        `still_wanted` is for tools given ids. Instead of asking everyone at once,
        they ask for what this machine did not have: it returns the arguments for
        that, or None. Their records list what is `not_found`.

        The decorated name stays callable, as the whole tool on this machine alone.
        """

        def register(gather: Callable[..., BaseModel]) -> Callable[..., Any]:
            signature = inspect.signature(gather)
            records_type = signature.return_annotation
            response_type = get_type_hints(combine)["return"]
            name = gather.__name__
            checked = validate_call(gather)

            async def records_here(arguments: Arguments) -> Any:
                # Given ids, a tool reads those chats. Otherwise it goes through them all.
                async with contextlib.nullcontext() if still_wanted else work.big_search():
                    return await asyncio.to_thread(checked, **arguments)

            self._gather[name] = records_here

            async def others(wanted: Arguments) -> tuple[list[Found[Any]], dict[str, str]]:
                answers, problems = await self.ask(name, plain(wanted))
                found = []
                for host, answer in answers.items():
                    try:
                        records = records_type.model_validate(answer["records"])
                    except (KeyError, ValidationError) as exc:
                        logs.error("another machine's records did not parse", exc, host=host)
                        problems[host] = "runs a different version of cc-explorer"
                        continue
                    coverage.carry(answer.get("missing_history", []))
                    found.append(Found(records, host))
                return found, problems

            async def search(arguments: Arguments) -> list[Found[Any]]:
                asked = arguments.get("harnesses")
                harnesses = self.other_harnesses(asked)
                if harnesses == []:  # the others hold nothing this search asked for
                    return [Found(await records_here(arguments))]
                asking = asyncio.create_task(others({**arguments, "harnesses": harnesses}))
                try:
                    here = Found(await records_here(arguments))
                    found, problems = await asking
                finally:
                    asking.cancel()  # no effect once finished
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await asking
                for host, problem in problems.items():
                    coverage.note(
                        f"Warning: {host} {problem}, so these results do not include "
                        f"{self.missing_from(host, asked)}."
                    )
                return [here, *found]

            async def fetch(arguments: Arguments) -> list[Found[Any]]:
                assert still_wanted
                found = [Found(await records_here(arguments))]
                if wanted := still_wanted(found[0].records, arguments):
                    elsewhere, problems = await others(wanted)
                    found += elsewhere
                    if still_missing(found):
                        self._note_unchecked(problems)
                return found

            def still_missing(found: Sequence[Found[Any]]) -> list[str]:
                return found_nowhere([machine.records.not_found for machine in found])

            async def tool(**arguments: Any) -> ToolResult:
                arguments = self.settled(prepare(arguments))
                host = _requested.get()
                if host not in (None, LOCAL):
                    answer = await self.ask_one(host, name, plain(arguments))
                    found = [Found(records_type.model_validate(answer["records"]), host)]
                elif host == LOCAL or not self.hosts:
                    found = [Found(await records_here(arguments))]
                else:
                    found = await (fetch if still_wanted else search)(arguments)
                if still_wanted and not still_missing(found):
                    coverage.settled()
                return rendered(combine(found, arguments).model_dump(mode="json"))

            self._register(tool, gather, response_type)

            @functools.wraps(gather)
            def here_only(*args: Any, **kwargs: Any) -> BaseModel:
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = self.settled(prepare(dict(bound.arguments)))
                return combine([Found(gather(**arguments))], arguments)

            return here_only

        return register

    def lookup(self, read: Callable[..., BaseModel]) -> Callable[..., BaseModel]:
        """Register a tool that reads a named chat and raises NotHere without it."""
        name = read.__name__

        async def tool(**arguments: Any) -> ToolResult:
            arguments = self.settled(arguments)
            host = _requested.get()
            elsewhere = plain({k: v for k, v in arguments.items() if k != "task_output_dir"})
            if host not in (None, LOCAL):
                answer = await self.ask_one(host, name, elsewhere)
                coverage.settled()
                return rendered({"host": host, **answer["result"]})
            here = asyncio.create_task(asyncio.to_thread(read, **arguments))
            here.add_done_callback(lambda t: t.cancelled() or t.exception())  # may go unused
            if host is None and self.hosts:
                await asyncio.wait({here}, timeout=HEAD_START)
                if not here.done() or isinstance(here.exception(), NotHere):
                    if answer := await self._found_elsewhere(name, elsewhere, here):
                        coverage.settled()
                        return rendered(answer)
            response = await here
            coverage.settled()
            return rendered(response.model_dump(mode="json"))

        self._register(tool, read, inspect.signature(read).return_annotation)
        return read

    async def _found_elsewhere(
        self, tool: str, arguments: Arguments, here: asyncio.Task[BaseModel]
    ) -> Arguments | None:
        """Another machine's result, unless this one finds the chat first."""

        asking = asyncio.create_task(
            self.ask(tool, arguments, enough=lambda answer: "result" in answer)
        )
        try:
            if not here.done():
                await asyncio.wait({here, asking}, return_when=asyncio.FIRST_COMPLETED)
            if here.done() and not isinstance(here.exception(), NotHere):
                return None
            answers, problems = await asking
        finally:
            asking.cancel()  # no effect once finished
        for host, answer in answers.items():
            if "result" in answer:
                coverage.carry(answer.get("missing_history", []))
                return {"host": host, **answer["result"]}
        for answer in answers.values():
            coverage.carry(answer.get("missing_history", []))
        self._note_unchecked(problems)
        return None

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
            request = get_context().request_context
            call_id = getattr(request and request.meta, CALL_ID, None)
            if call_id and (call := work.current()):
                self._answering[call_id] = call
            try:
                return await respond(tool, arguments)
            finally:
                self._answering.pop(call_id, None)

        async def respond(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if gather := self._gather.get(tool):
                records = await gather(arguments)
                return {"records": records.model_dump(mode="json")}
            if not _is_read_only(await self._mcp.get_tool(tool)):
                raise ToolError(f"{tool} only runs on the machine it is called on")
            try:
                result = await self._mcp.call_tool(tool, arguments)
            except NotHere as exc:
                return {"not_here": str(exc)}
            return {"result": result.structured_content or {}}

        async def stop(call_id: str) -> None:
            """Stop answering a call that the other machine gave up on."""
            if call := self._answering.get(call_id):
                call.stop()

        self._mcp.tool(answer, name=ANSWER_TOOL, annotations=_READ_ONLY)
        self._mcp.tool(stop, name=STOP_TOOL, annotations=_READ_ONLY)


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
        if name in (ANSWER_TOOL, STOP_TOOL):
            return await call_next(context)
        host = self._resolve(arguments.pop("host", None))
        if host not in (None, LOCAL):
            server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
            if not server or not _is_read_only(await server.get_tool(name)):
                raise ToolError(f"{name} changes files, so it only runs on this machine; drop `host`.")
        what, readable = self._one_machine.get(name, (None, None))
        if what and host not in (None, LOCAL):
            arguments = plain(self._everywhere.settled(arguments))
            answer = await self._everywhere.ask_one(host, name, arguments)
            return rendered({"host": host, **answer["result"]})
        def note_one_machine() -> None:
            asked = arguments.get("harnesses") or readable
            if not what or host is not None or self._everywhere.other_harnesses(asked) == []:
                return
            for other in self._everywhere.hosts:
                coverage.note(
                    f"Warning: {what} covers only {_hostname()} and does not include "
                    f"{self._everywhere.missing_from(other, asked)}. "
                    f"Pass host={other!r} for that machine's own.",
                    logged=False,
                )

        token = _requested.set(host)
        try:
            # Without named chats, these read a whole machine's history, as a search does.
            everything = what and not arguments.get("sessions")
            async with work.big_search() if everything else contextlib.nullcontext():
                result = await call_next(context)
        except ToolError:
            note_one_machine()  # "nothing was found" can be an error
            raise
        finally:
            _requested.reset(token)
        if not arguments.get("sessions"):  # named ones were found, so nothing is missing
            note_one_machine()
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
