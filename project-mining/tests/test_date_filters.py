"""Dates choose which chats to search; each result says when its message was sent (#117)."""

import json
import os
from datetime import datetime, timezone

import pytest

from cc_explorer.corpus import Corpus, SessionRef
from cc_explorer.mcp_server import list_project_sessions, search_projects
from cc_explorer.utils import PrefixId

LONG = "aaaaaaaa-1111-4222-8333-444444444444"
OLD = "bbbbbbbb-1111-4222-8333-444444444444"
NEW = "cccccccc-1111-4222-8333-444444444444"


def _day(day: int) -> datetime:
    return datetime(2026, 3, day, 12, tzinfo=timezone.utc)


@pytest.fixture
def chats(tmp_path, monkeypatch):
    """One chat running from the 2nd to the 20th, one over by the 3rd, one new on the 18th."""
    refs = []
    for session, days in ((LONG, (2, 10, 20)), (OLD, (2, 3)), (NEW, (18, 19))):
        path = tmp_path / f"{session}.jsonl"
        path.write_text("".join(
            json.dumps({
                "type": "user", "uuid": f"{day:08d}-1111-4222-8333-{session[-12:]}",
                "sessionId": session, "timestamp": _day(day).isoformat(),
                "message": {"role": "user", "content": f"needle on day {day}"},
            }) + "\n"
            for day in days
        ))
        os.utime(path, (_day(days[-1]).timestamp(),) * 2)
        refs.append(SessionRef(PrefixId(session), path, str(tmp_path)))
    monkeypatch.setattr(Corpus, "discover", classmethod(lambda cls, *_a, **_k: Corpus(refs)))
    monkeypatch.setattr("cc_explorer.mcp_server.resolve_projects", lambda _p: [str(tmp_path)])


@pytest.mark.parametrize("pattern", ["needle", "^needle"])  # by line, and by whole file
@pytest.mark.parametrize(
    ("window", "found"),
    [
        ({}, {LONG, OLD, NEW}),
        ({"after": _day(15)}, {LONG, NEW}),
        ({"before": _day(15)}, {LONG, OLD}),
        ({"after": _day(5), "before": _day(15)}, {LONG}),
    ],
)
def test_a_chat_is_searched_whole_if_it_was_going_in_the_window(chats, window, found, pattern):
    [match] = search_projects([pattern], **window).matches
    assert {str(e.session) for e in match.examples} == {s[:8] for s in found}
    assert match.hits == sum({LONG: 3, OLD: 2, NEW: 2}[s] for s in found)
    listed = list_project_sessions(min_messages=1, **window).sessions
    assert {s.session.full for s in listed} == found


def test_a_result_shows_the_newest_match_and_when_it_was_sent(chats):
    [match] = search_projects(["needle"]).matches
    shown = {str(e.session): (e.date, e.excerpt) for e in match.examples}
    assert shown[LONG[:8]] == ("2026-03-20", "needle on day 20")
    assert shown[OLD[:8]] == ("2026-03-03", "needle on day 3")


def test_a_listed_chat_shows_when_it_started_and_was_last_active(chats):
    [chat] = [s for s in list_project_sessions(min_messages=1).sessions if s.session == LONG]
    assert (chat.date, chat.last_active) == (_day(2), _day(20))
