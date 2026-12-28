"""Tests for the corpus identity layer and the raw-byte prefilter.

The load-bearing invariant: `Corpus.candidate_refs` returns a SUPERSET of the
sessions the typed matcher would find hits in — the prefilter may over-select
(raw bytes contain system XML the matcher strips) but must NEVER drop a true
hit. Patterns that could false-negative against JSON string escaping are
replaced by text they require (`raw_patterns`); this file pins that and the
end-to-end superset property, including the stripped-XML/newline boundary case.
"""

import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

import cc_explorer.corpus as corpus_mod
from cc_explorer.corpus import (
    Corpus,
    PyScanner,
    RgScanner,
    ScannerError,
    SessionRef,
    raw_patterns,
    rg_safe,
)
from cc_explorer.models import AssistantTranscriptEntry
from cc_explorer.search import SessionInfo, promote_refs, triage
from cc_explorer.utils import PrefixId

SID_A = "aaaaaaaa-1111-2222-3333-444444444444"
SID_B = "bbbbbbbb-1111-2222-3333-444444444444"
AGENT_ID = "a" + "f" * 16


def _entry(text, uuid="11111111-aaaa-bbbb-cccc-dddddddddddd", session=SID_A, blocks=None):
    """A human JSONL entry; `blocks` overrides content with multiple text blocks."""
    content = blocks if blocks is not None else [{"type": "text", "text": text}]
    return {
        "type": "user",
        "uuid": uuid,
        "timestamp": "2026-06-15T10:30:00Z",
        "sessionId": session,
        "cwd": "/work/example",
        "message": {"role": "user", "content": content},
    }


def _write_session(enc_dir: Path, sid: str, entries: list[dict]) -> SessionRef:
    enc_dir.mkdir(parents=True, exist_ok=True)
    path = enc_dir / f"{sid}.jsonl"
    with open(path, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    return SessionRef(session_id=PrefixId(sid), path=path, project_path="/fake")


def _write_agent(ref: SessionRef, agent_id: str, entries: list[dict]) -> Path:
    subdir = ref.path.with_suffix("") / "subagents"
    subdir.mkdir(parents=True, exist_ok=True)
    path = subdir / f"agent-{agent_id}.jsonl"
    with open(path, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    return path


# =============================================================================
# rg_safe — the false-negative gate
# =============================================================================


@pytest.mark.parametrize(
    "pattern",
    [
        "hello",
        "foo.*bar",
        "colou?r",
        r"wiggle\d+",
        r"foo\.bar",
        "alpha|beta",
        r"\bword\b",
        "case INSENSITIVE",
        "a.*b",             # `.*` absorbs a multi-char escape
        "a.+b",             # `.+` absorbs a multi-char escape
        r"a\.b",            # escaped literal dot — never rewritten by JSON escaping
    ],
)
def test_rg_safe_accepts_plain_patterns(pattern):
    assert rg_safe(pattern)


@pytest.mark.parametrize(
    "pattern",
    [
        'say "hello"',      # literal quote — \" in raw JSONL
        r"foo\s+bar",       # \s may need to match a real newline
        r"a\nb",            # escaped newline literal
        r"a\tb",            # escaped tab literal
        r"[^x]y",           # negated class matches newline
        "^start",           # line anchors mean raw JSONL lines, not turns
        "end$",
        "(?i)flags",        # groups with flags / lookaround
        r"back\1ref",       # backreference (rust-regex rejects anyway)
        r"foo\\bar",        # literal backslash — doubled in raw
        r"\Sx",             # \S over-approximates around escapes
        r"\Wfoo",           # \W can be required to match a newline
        r"\Dbar",
        r"\Astart",
        "a.b",              # bare `.` matches one char, raw may hold a 2-char escape
        "a.?b",             # `.?` still hits the single-char hazard
    ],
)
def test_rg_safe_rejects_escaping_hazards(pattern):
    assert not rg_safe(pattern)


# =============================================================================
# Scanners — same contract for rg and the Python fallback
# =============================================================================


def _scanners():
    out = [PyScanner()]
    rg = shutil.which("rg")
    if rg:
        out.append(RgScanner(rg))
    return out


@pytest.mark.parametrize("scanner", _scanners(), ids=lambda s: type(s).__name__)
def test_scanner_finds_matching_files_only(tmp_path, scanner):
    a = tmp_path / "a.jsonl"
    b = tmp_path / "b.jsonl"
    a.write_text(json.dumps(_entry("the sandwich filter is ready")) + "\n")
    b.write_text(json.dumps(_entry("pruning strategy looks good")) + "\n")

    hits = scanner.files_with_match(["sandwich"], [a, b])
    assert hits == {a}


@pytest.mark.parametrize("scanner", _scanners(), ids=lambda s: type(s).__name__)
def test_scanner_multiple_patterns_union(tmp_path, scanner):
    a = tmp_path / "a.jsonl"
    b = tmp_path / "b.jsonl"
    c = tmp_path / "c.jsonl"
    a.write_text(json.dumps(_entry("alpha content")) + "\n")
    b.write_text(json.dumps(_entry("beta content")) + "\n")
    c.write_text(json.dumps(_entry("gamma content")) + "\n")

    hits = scanner.files_with_match(["alpha", "beta"], [a, b, c])
    assert hits == {a, b}


@pytest.mark.parametrize("scanner", _scanners(), ids=lambda s: type(s).__name__)
def test_scanner_case_insensitive(tmp_path, scanner):
    a = tmp_path / "a.jsonl"
    a.write_text(json.dumps(_entry("The SANDWICH Filter")) + "\n")
    assert scanner.files_with_match(["sandwich"], [a]) == {a}


def test_rg_scanner_batches_argv(tmp_path, monkeypatch):
    """Many files still all get scanned when the argv budget forces batching."""
    rg = shutil.which("rg")
    if not rg:
        pytest.skip("rg not on PATH")
    files = []
    for i in range(20):
        p = tmp_path / f"s{i}.jsonl"
        p.write_text(json.dumps(_entry(f"needle-{i} here")) + "\n")
        files.append(p)
    # Force a batch flush every file or two.
    monkeypatch.setattr(corpus_mod, "_ARGV_BUDGET", 10)

    hits = RgScanner(rg).files_with_match(["needle-"], files)
    assert hits == set(files)


def test_py_scanner_skips_vanished_file(tmp_path):
    """A file that disappears between listing and opening is skipped, not
    fatal — it can't be parsed later either, so treating it as no-match is
    consistent (unlike an unreadable-but-present file, which must raise)."""
    a = tmp_path / "a.jsonl"
    a.write_text(json.dumps(_entry("alpha content")) + "\n")
    missing = tmp_path / "gone.jsonl"

    hits = PyScanner().files_with_match(["alpha"], [a, missing])
    assert hits == {a}


def test_py_scanner_raises_scanner_error_on_permission_denied(tmp_path, monkeypatch):
    """An unreadable-but-present file must NOT silently read as no-match — that
    would under-select against the candidate-superset contract. It raises
    ScannerError so candidate_refs falls back to scan-all instead."""
    a = tmp_path / "a.jsonl"
    a.write_text(json.dumps(_entry("alpha content")) + "\n")

    real_open = Path.open

    def boom_open(path, *a_, **kw):
        if str(path) == str(a):
            raise PermissionError("simulated permission denied")
        return real_open(path, *a_, **kw)

    monkeypatch.setattr(Path, "open", boom_open)

    with pytest.raises(ScannerError):
        PyScanner().files_with_match(["alpha"], [a])


def test_rg_scanner_raises_on_bad_pattern(tmp_path):
    """A pattern the rust engine rejects surfaces as ScannerError (callers
    fall back to scan-all), never a silent empty candidate set."""
    rg = shutil.which("rg")
    if not rg:
        pytest.skip("rg not on PATH")
    a = tmp_path / "a.jsonl"
    a.write_text("content\n")
    with pytest.raises(ScannerError):
        RgScanner(rg).files_with_match(["foo(?=bar)"], [a])


# =============================================================================
# Corpus.candidate_refs — the superset invariant
# =============================================================================


def test_candidate_refs_selects_matching_session(tmp_path):
    enc = tmp_path / "enc"
    ref_a = _write_session(enc, SID_A, [_entry("we discussed the sandwich filter")])
    ref_b = _write_session(enc, SID_B, [_entry("pruning strategy", session=SID_B)])
    corpus = Corpus([ref_a, ref_b])

    candidates = corpus.candidate_refs(["sandwich"])
    assert candidates == [ref_a]


def test_candidate_refs_finds_hit_inside_subagent_body(tmp_path):
    """A pattern that lives only in a subagent transcript still selects the
    parent session ref — the search corpus spans subagent bodies (#22)."""
    enc = tmp_path / "enc"
    ref_a = _write_session(enc, SID_A, [_entry("parent says nothing special")])
    _write_agent(ref_a, AGENT_ID, [_entry("the xylophone secret lives here")])
    ref_b = _write_session(enc, SID_B, [_entry("unrelated", session=SID_B)])
    corpus = Corpus([ref_a, ref_b])

    assert corpus.candidate_refs(["xylophone"]) == [ref_a]


def test_unsafe_pattern_forces_scan_all(tmp_path):
    enc = tmp_path / "enc"
    ref_a = _write_session(enc, SID_A, [_entry("alpha")])
    ref_b = _write_session(enc, SID_B, [_entry("beta", session=SID_B)])
    corpus = Corpus([ref_a, ref_b])

    # Nothing in this pattern can be looked for in the raw bytes.
    assert corpus.candidate_refs([r"^\s+$"]) == [ref_a, ref_b]


def test_scanner_failure_forces_scan_all(tmp_path, monkeypatch, logged):
    """A scanner that raises at runtime (not just an unsafe pattern) must also
    fall back to scan-all — under-selecting here would silently drop a true
    hit, not just miss an optimization. The failure is also logged, so a real
    prefilter breakage is visible rather than indistinguishable from an empty-corpus no-op."""
    enc = tmp_path / "enc"
    ref_a = _write_session(enc, SID_A, [_entry("alpha")])
    ref_b = _write_session(enc, SID_B, [_entry("beta", session=SID_B)])
    corpus = Corpus([ref_a, ref_b])

    class BoomScanner:
        def files_with_match(self, patterns, files):
            raise ScannerError("simulated scanner crash")

    monkeypatch.setattr(corpus_mod, "make_scanner", lambda: BoomScanner())

    assert corpus.candidate_refs(["alpha"]) == [ref_a, ref_b]
    [event] = logged.take()
    assert "prefilter failed" in event["msg"]
    assert event["reason"] == "simulated scanner crash"


def test_mixed_safe_and_unsafe_patterns_scan_all(tmp_path):
    """One unsafe pattern in the set disables the prefilter for the call —
    candidates must be a superset for EVERY pattern simultaneously."""
    enc = tmp_path / "enc"
    ref_a = _write_session(enc, SID_A, [_entry("alpha")])
    ref_b = _write_session(enc, SID_B, [_entry("beta", session=SID_B)])
    corpus = Corpus([ref_a, ref_b])

    assert corpus.candidate_refs(["alpha", r"x\s+y"]) == [ref_a, ref_b]


def test_superset_at_stripped_xml_newline_boundary(tmp_path):
    """The case the rg_safe gate exists for: extracted text joins content
    blocks with a REAL newline, so `alpha\\s+beta` matches in the typed
    matcher — but raw JSONL has the blocks as separate JSON strings where \\s
    can never match. The scan must not use the pattern as written, or it
    would drop the true hit."""
    enc = tmp_path / "enc"
    ref = _write_session(
        enc,
        SID_A,
        [
            _entry(
                "",
                blocks=[
                    {"type": "text", "text": "this ends with alpha"},
                    {"type": "text", "text": "beta starts this one"},
                ],
            )
        ],
    )
    corpus = Corpus([ref])
    pattern = r"alpha\s+beta"

    # The typed matcher finds the hit (extract_text joins blocks with \n)...
    info = SessionInfo.load(ref)
    assert info is not None
    results = triage([info], pattern)
    assert results and results[0].count == 1

    # ...and the prefilter keeps the session as a candidate.
    assert not rg_safe(pattern)
    assert corpus.candidate_refs([pattern]) == [ref]


def test_superset_at_bare_dot_escape_boundary(tmp_path):
    """A second case the rg_safe gate exists for: a bare `.` matches exactly
    one char, so `a.b` matches extracted `a"b` but NOT raw JSONL bytes, where
    the quote is escaped to the two-char `a\\"b`. The scan must not use the
    pattern as written, or it would drop the true hit."""
    enc = tmp_path / "enc"
    ref = _write_session(enc, SID_A, [_entry('a"b in the middle')])
    corpus = Corpus([ref])

    assert not rg_safe("a.b")
    assert corpus.candidate_refs(["a.b"]) == [ref]


def test_prefilter_equivalent_to_full_scan_for_safe_patterns(tmp_path):
    """End-to-end superset check: triage over candidate refs produces exactly
    the same results as triage over every ref, for prefilter-safe patterns."""
    enc = tmp_path / "enc"
    ref_a = _write_session(
        enc, SID_A, [_entry("we need to capture everything in the database")]
    )
    ref_b = _write_session(
        enc,
        SID_B,
        [
            _entry("the double pruning strategy looks good", session=SID_B),
            _entry(
                "let's check the rendering pipeline",
                uuid="44444444-aaaa-bbbb-cccc-dddddddddddd",
                session=SID_B,
            ),
        ],
    )
    corpus = Corpus([ref_a, ref_b])
    patterns = ["database", "prun", "rendering", "zzznotfound"]

    all_sessions = [SessionInfo.load(r) for r in corpus.refs]
    all_sessions = [s for s in all_sessions if s]

    for pat in patterns:
        oracle = triage(all_sessions, pat)
        cand_sessions = [
            s
            for r in corpus.candidate_refs([pat])
            if (s := SessionInfo.load(r)) is not None
        ]
        got = triage(cand_sessions, pat)
        assert [(r.session.session_id, r.count) for r in got] == [
            (r.session.session_id, r.count) for r in oracle
        ], f"prefilter changed results for {pat!r}"


# =============================================================================
# Corpus.find by subagent id
# =============================================================================


@pytest.fixture
def stored(tmp_path, monkeypatch):
    """A `~/.claude/projects` directory that Corpus.find reads for real."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    return tmp_path / "projects" / "-work-example"


def _found(*ids: str) -> list[str]:
    return [ref.session_id.full for ref in Corpus.find(ids, agents=True).refs]


def test_find_takes_a_session_id_and_an_agent_id(stored):
    ref_a = _write_session(stored, SID_A, [_entry("x")])
    _write_agent(ref_a, AGENT_ID, [_entry("agent body")])
    _write_session(stored, SID_B, [_entry("y", session=SID_B)])

    assert _found(SID_B[:8]) == [SID_B]
    assert _found(AGENT_ID[:8]) == [SID_A]
    assert Corpus.find([AGENT_ID[:8]]).refs == []


def test_find_reaches_a_workflow_nested_agent(stored):
    ref = _write_session(stored, SID_A, [_entry("x")])
    wf = ref.path.with_suffix("") / "subagents" / "workflows" / "wf_run1"
    wf.mkdir(parents=True)
    (wf / f"agent-{AGENT_ID}.jsonl").write_text(json.dumps(_entry("wf body")) + "\n")

    assert _found(AGENT_ID[:10]) == [SID_A]


def test_find_skips_too_short_agent_ids(stored):
    ref = _write_session(stored, SID_A, [_entry("x")])
    _write_agent(ref, AGENT_ID, [_entry("agent body")])

    # <6 chars: not matched (the resolver raises its own too-short error).
    assert _found(AGENT_ID[:4]) == []


# =============================================================================
# SessionInfo.load / promote_refs — a ref whose file vanished
# =============================================================================


def test_session_info_load_returns_none_for_missing_file(tmp_path):
    """A ref pointing at a path that no longer exists (deleted between
    discovery and promotion) is treated like any other unreadable session —
    load returns None rather than raising, per its documented contract."""
    ref = SessionRef(
        session_id=PrefixId(SID_A),
        path=tmp_path / "does-not-exist.jsonl",
        project_path="/fake",
    )
    assert SessionInfo.load(ref) is None


def test_promote_refs_drops_missing_file_ref(tmp_path):
    """One good ref plus one whose file vanished promotes to just the good
    session — promote_refs' whole job is silently dropping load's None."""
    enc = tmp_path / "enc"
    good = _write_session(enc, SID_A, [_entry("real content")])
    missing = SessionRef(
        session_id=PrefixId(SID_B),
        path=tmp_path / "gone.jsonl",
        project_path="/fake",
    )

    sessions = promote_refs([good, missing])
    assert [s.session_id for s in sessions] == [good.session_id]


# =============================================================================
# written_since — mtime pruning ahead of the raw-byte scan
# =============================================================================


def test_written_since_drops_files_untouched_since_cutoff(tmp_path):
    cutoff = datetime(2026, 6, 1, tzinfo=timezone.utc)
    stale = tmp_path / f"{SID_A}.jsonl"
    fresh = tmp_path / f"{SID_B}.jsonl"
    missing = tmp_path / "33333333-3333-3333-3333-333333333333.jsonl"
    for p in (stale, fresh):
        p.write_text("{}\n")
    os.utime(stale, (cutoff.timestamp() - 60, cutoff.timestamp() - 60))
    os.utime(fresh, (cutoff.timestamp() + 60, cutoff.timestamp() + 60))

    refs = [
        SessionRef(session_id=PrefixId(p.stem), path=p, project_path=str(tmp_path))
        for p in (stale, fresh, missing)
    ]
    assert [r.path for r in Corpus(refs).written_since(cutoff).refs] == [fresh]


def test_written_since_keeps_a_session_whose_subagent_is_still_writing(tmp_path):
    cutoff = datetime(2026, 6, 1, tzinfo=timezone.utc)
    ref = _write_session(tmp_path / "enc", SID_A, [_entry("parent")])
    agent = _write_agent(ref, AGENT_ID, [_entry("child")])
    old, new = cutoff.timestamp() - 60, cutoff.timestamp() + 60
    os.utime(ref.path, (old, old))
    os.utime(agent, (old, old))
    assert Corpus([ref]).written_since(cutoff).refs == []
    os.utime(agent, (new, new))
    assert Corpus([ref]).written_since(cutoff).refs == [ref]


# =============================================================================
# raw_patterns — text an unsafe pattern requires
# =============================================================================


@pytest.mark.parametrize("pattern, raw", [
    ("plain.*text", ["plain.*text"]),  # safe patterns are used as written
    (r"foo\s+barbaz", ["barbaz"]),
    ("federated.search", ["federated"]),
    (r"^import os$", [r"import\ os"]),
    (r"(alpha|beta)\s", ["alpha", "beta"]),
    (r"(?:retry\s)+", ["retry"]),
    (r'say "hello"', ["hello"]),
    (r"a\\bcd", ["bcd"]),
])
def test_unsafe_patterns_are_scanned_for_text_they_require(pattern, raw):
    assert raw_patterns([pattern]) == raw


@pytest.mark.parametrize("pattern", [
    r"^\s+$",
    r"(alpha|.)\s",  # one alternative requires nothing
    r"(?:alpha)?\s",
    r"\s(?!alpha)",
    "[^a]",
    "(unclosed\\s",
])
def test_patterns_that_require_no_text_have_no_raw_form(pattern):
    assert raw_patterns([pattern]) is None
    assert raw_patterns(["alpha", pattern]) is None


def test_required_text_finds_fields_in_any_order(tmp_path):
    """Extracted tool input follows the tool's own field order, not the file's."""
    entry = {
        "type": "assistant", "uuid": "22222222-aaaa-bbbb-cccc-dddddddddddd",
        "timestamp": "2026-06-15T10:30:00Z", "sessionId": SID_A, "cwd": "/work/example",
        "message": {"id": "m1", "type": "message", "model": "synthetic", "role": "assistant", "content": [{
            "type": "tool_use", "id": "t1", "name": "Bash",
            "input": {"description": "omega", "command": "alpha"},
        }]},
    }
    ref = _write_session(tmp_path / "enc", SID_A, [_entry("hi"), entry])
    pattern = r"alpha\s+omega"
    [found] = triage(promote_refs([ref]), pattern, base_types=(AssistantTranscriptEntry,))
    assert found.count == 1
    assert Corpus([ref]).candidate_refs([pattern]) == [ref]
