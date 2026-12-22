"""Shared test fixtures."""

import logging
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

# The developer's own settings would point tests at real transcripts and real
# machines. Cleared before the server module is imported, which reads them.
for _name in [name for name in os.environ if name.startswith("CC_EXPLORER_")]:
    del os.environ[_name]

from cc_explorer.models import HumanEntry, TextContent, TranscriptStats, UserMessageModel
from cc_explorer.search import SessionInfo

FULL_UUID = "a9529cc1-b576-5fd3-9f1a-1234567890ab"
TS = datetime(2026, 3, 15, 10, 30, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_live_session_registry(monkeypatch):
    """Keep tests hermetic: never read the real ~/.claude/sessions registry.

    Test runs under Claude Code have a live Claude ancestor, whose registry id
    would otherwise override the env vars tests set.
    """
    monkeypatch.setattr("cc_explorer.mcp_server.live_owner", lambda: None)


@pytest.fixture
def logged():
    """Every event cc-explorer logs during the test, as dicts of its fields."""

    class Events(logging.Handler):
        def __init__(self):
            super().__init__()
            self.seen = []

        def emit(self, record):
            self.seen.append(
                {"level": record.levelname.lower(), "msg": record.getMessage(), **record.fields}
            )

        def take(self):
            seen, self.seen = self.seen, []
            return seen

    logger = logging.getLogger("cc_explorer")
    events, level = Events(), logger.level
    logger.addHandler(events)
    logger.setLevel(logging.INFO)
    yield events
    logger.removeHandler(events)
    logger.setLevel(level)


@pytest.fixture
def full_uuid():
    return FULL_UUID


@pytest.fixture
def human_entry():
    return HumanEntry(
        uuid=FULL_UUID,
        timestamp=TS,
        sessionId="bbbbbbbb-1111-2222-3333-444444444444",
        type="user",
        message=UserMessageModel(
            role="user",
            content=[TextContent(type="text", text="hello world")],
        ),
    )


@pytest.fixture
def session_info():
    return SessionInfo(
        session_id=FULL_UUID,
        path=Path("fake.jsonl"),
        title="test session",
        first_timestamp=TS,
        message_count=10,
        stats=TranscriptStats(),
    )


@pytest.fixture(autouse=True)
def no_real_history(tmp_path_factory, monkeypatch):
    """Keep tests off the transcripts of whoever runs them."""
    home = tmp_path_factory.mktemp("no-history")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))


def serve_refs(monkeypatch, refs):
    """Make discovery and lookup both answer from these refs."""
    from cc_explorer.corpus import Corpus
    from cc_explorer.utils import same_id

    def find(cls, ids, projects=None, harnesses=None, agents=False):
        return Corpus([r for r in refs if any(same_id(r.session_id.full, i) for i in ids)])

    monkeypatch.setattr(
        Corpus, "discover", classmethod(lambda cls, projects=None, harnesses=None: Corpus(list(refs)))
    )
    monkeypatch.setattr(Corpus, "find", classmethod(find))


@contextmanager
def patch_session_corpus(sessions):
    """Stub the corpus discovery + promotion seam with pre-built SessionInfos.

    Tool-layer tests hand this the SessionInfos they want the corpus to
    contain; Corpus.discover and Corpus.find serve matching filename refs and
    SessionInfo.load promotes a ref back to its pre-built SessionInfo — no
    filesystem, no parse. Patched on the shared classes, so it covers every
    import site (mcp_server, search).
    """
    from cc_explorer.corpus import SessionRef
    from cc_explorer.utils import PrefixId

    refs = [
        SessionRef(
            session_id=PrefixId(str(s.session_id.full if isinstance(s.session_id, PrefixId) else s.session_id)),
            path=s.path,
            project_path=s.project_path or "/fake",
            worktree=s.worktree,
        )
        for s in sessions
    ]
    by_path = {s.path: s for s in sessions}

    with pytest.MonkeyPatch.context() as monkeypatch:
        serve_refs(monkeypatch, refs)
        monkeypatch.setattr(
            SessionInfo, "load", classmethod(lambda cls, ref: by_path.get(ref.path))
        )
        yield
