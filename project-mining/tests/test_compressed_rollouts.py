"""A rollout Codex has compressed reads exactly like the plain file it replaced."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import struct
import sys
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError

from cc_explorer import corpus as corpus_mod
from cc_explorer.corpus import PyScanner, RgScanner, ScannerError
from cc_explorer.mcp_server import mcp
from cc_explorer.parser import collect_parser_diagnostics, load_transcript
from cc_explorer.providers.codex import CodexProvider
from cc_explorer.rollouts import (
    RolloutDamaged, open_rollout, rollout_id, rollout_names, stat_rollout,
)
from cc_explorer.usage_sources import snapshot

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd

BASE = "01a04576-0000-7000-8000-000000000001"
REVERT = "01a04576-0000-7000-8000-000000000002"
OTHER = "01a04576-0000-7000-8000-000000000003"
PROJECT = "/repo/example"

needs_rg = pytest.mark.skipif(shutil.which("rg") is None, reason="rg not on PATH")


def _line(ordinal: int, kind: str, payload: dict) -> bytes:
    return json.dumps({
        "timestamp": f"2026-08-27T12:00:{ordinal:02d}Z", "ordinal": ordinal,
        "type": kind, "payload": payload,
    }).encode() + b"\n"


def _say(ordinal: int, role: str, text: str) -> bytes:
    kind = "input_text" if role == "user" else "output_text"
    return _line(ordinal, "response_item", {
        "type": "message", "id": f"msg_{ordinal}_{role}", "role": role,
        "content": [{"type": kind, "text": text}],
    })


def _meta(thread: str, **extra: object) -> bytes:
    return _line(0, "session_meta", {"id": thread, "cwd": PROJECT, "source": "cli", **extra})


def _usage(ordinal: int, response: str) -> bytes:
    return _line(ordinal, "token_usage_record", {"response_id": response, "usage": {
        "input_tokens": 100, "cached_input_tokens": 20, "cache_write_input_tokens": 10,
        "output_tokens": 50, "reasoning_output_tokens": 10, "total_tokens": 150,
    }})


def _path(home: Path, rollout: str) -> Path:
    return home / "sessions/2026/08/27" / f"rollout-2026-08-27T12-00-00-{rollout}.jsonl"


def _zst(path: Path) -> Path:
    return path.with_name(path.name + ".zst")


def _compress(path: Path, data: bytes | None = None, *, keep: bool = False) -> Path:
    """Replace a plain rollout the way Codex does: same mtime, then unlink."""
    stat = path.stat()
    target = _zst(path)
    target.write_bytes(zstd.compress(path.read_bytes()) if data is None else data)
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    if not keep:
        path.unlink()
    return target


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """One reverted thread (two rollouts joined by a byte offset) and one other."""
    home = tmp_path / "codex"
    kept = b"".join([
        _meta(BASE),
        _say(1, "user", "harness scaffolding before the first turn"),
        _line(2, "turn_context", {"model": "model-a", "effort": "medium"}),
        _say(3, "user", "find the blue wïdget"),
        # Incompressible-ish bulk puts later offsets past the compressed size.
        _say(4, "assistant", "filler " * 20_000),
        _line(5, "response_item", {
            "type": "function_call", "id": "call_item", "call_id": "call_1",
            "name": "exec_command", "arguments": '{"cmd":"cat blue"}'}),
        _line(6, "response_item", {
            "type": "function_call_output", "id": "out_item", "call_id": "call_1",
            "output": "blue: no such file", "status": "failed"}),
        _usage(7, "response-1"),
    ])
    files = {
        BASE: kept + _say(8, "assistant", "this blue answer was reverted"),
        REVERT: b"".join([
            _meta(BASE, history_base={"thread_id": BASE, "end_byte_offset": len(kept)}),
            _line(8, "turn_context", {"model": "model-a", "effort": "medium"}),
            _say(9, "assistant", "the blue widget is in the shed"),
            _usage(10, "response-2"),
        ]),
        OTHER: b"".join([
            _meta(OTHER),
            _line(1, "turn_context", {"model": "model-a", "effort": "medium"}),
            _say(2, "user", "a green gadget, please"),
            _usage(3, "response-3"),
        ]),
    }
    for age, (rollout, data) in enumerate(files.items()):
        path = _path(home, rollout)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        os.utime(path, (1_788_000_000 + age, 1_788_000_000 + age))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.delenv("CC_EXPLORER_CODEX_HOMES", raising=False)
    monkeypatch.setattr("cc_explorer._claude_paths._get_projects_dir", lambda: tmp_path / "none")
    return home


def _call(tool: str, **arguments) -> dict:
    return asyncio.run(mcp.call_tool(tool, arguments)).structured_content


def _answer_or_error(tool: str) -> dict | str:
    try:
        return _call(tool)
    except ToolError as e:
        return str(e)


def _everything() -> str:
    """Every Codex-reading operation's answer, as comparable text."""
    provider = CodexProvider()
    hits = _call("search_projects", patterns=["blue", "green"])
    grep = _call("grep_session", session=BASE, patterns=["blue"], context=1)
    turn = provider.load_transcript(
        next(s for s in provider.discover_sessions() if s.session_id == BASE).paths
    )[-1].uuid.full
    answers = [
        _call("list_projects"),
        _call("list_project_sessions", projects=[PROJECT]),
        hits,
        _call("search_projects", patterns=["blue.w"]),  # not prefilterable
        _call("search_projects", patterns=["blue"], errors_only=True),
        grep,
        _call("grep_sessions", sessions=[BASE, OTHER], patterns=["green", "blue"]),
        _call("browse_session", session=BASE, position="tail"),
        _call("read_turn", turn=turn, session=BASE),
        _call("read_turn", turn=turn),
        _call("get_usage_report", sessions=[BASE, OTHER]),
        _call("get_usage_observations", session=BASE),
        _answer_or_error("survey_failures"),
        [provider.session_records(s.paths) for s in provider.discover_sessions()],
    ]
    assert hits["total_hits"] and "shed" in json.dumps(answers[7])
    assert "reverted" not in json.dumps(answers)
    return json.dumps(answers, sort_keys=True).replace(".jsonl.zst", ".jsonl")


def _drop_volatile(text: str) -> str:
    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if k != "generated_at"}
        return [clean(v) for v in value] if isinstance(value, list) else value
    return json.dumps(clean(json.loads(text)), sort_keys=True)


@pytest.mark.parametrize("compressed", [[BASE], [REVERT], [BASE, REVERT, OTHER]])
@pytest.mark.parametrize("use_rg", [pytest.param(True, marks=needs_rg), False])
def test_every_operation_answers_the_same(home, monkeypatch, use_rg, compressed) -> None:
    if not use_rg:
        monkeypatch.setattr(corpus_mod, "_rg_path", lambda: None)
    plain = _drop_volatile(_everything())
    for rollout in compressed:
        _compress(_path(home, rollout))
    assert _drop_volatile(_everything()) == plain


@needs_rg
@pytest.mark.parametrize("broken", [None, "#!/bin/sh\nexit 127\n", "\0not a program"])
def test_search_fails_without_a_working_zstd_program(home, monkeypatch, tmp_path, broken) -> None:
    """rg --search-zip would report 'no match' for text it never read."""
    scanner = RgScanner(shutil.which("rg"))
    if broken:
        (tmp_path / "zstd").write_text(broken)
        (tmp_path / "zstd").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(corpus_mod, "_rg_path", lambda: scanner._rg)
    assert scanner.files_with_match(["green"], [_path(home, OTHER)])
    _compress(_path(home, OTHER))
    with pytest.raises(ToolError, match="zstd"):
        scanner.files_with_match(["green"], [_zst(_path(home, OTHER))])
    for tool, arguments in [
        ("search_projects", {"patterns": ["absent"]}),
        ("search_projects", {"patterns": ["absent"], "errors_only": True}),
        ("survey_failures", {}),
    ]:
        with pytest.raises(ToolError, match="Install zstd"):
            _call(tool, **arguments)


@needs_rg
def test_a_damaged_rollout_does_not_hide_the_others(home, tmp_path, monkeypatch) -> None:
    files = []
    for n in range(9):
        path = tmp_path / f"rollout-2026-08-27T12-00-00-{n:032d}.jsonl"
        path.write_bytes(_say(n, "assistant", "green"))
        files.append(_damaged(path, "truncated") if n in (2, 7) else _compress(path))
    gone = tmp_path / "rollout-gone.jsonl.zst"
    scanner = RgScanner(shutil.which("rg"))
    assert scanner.files_with_match(["green"], [*files, gone]) == set(files)

    calls = []
    real_call = scanner._call
    monkeypatch.setattr(scanner, "_call", lambda command: calls.append(1) or real_call(command))
    with collect_parser_diagnostics() as diagnostics:
        found = scanner.lines_with_match(["green"], [*files, gone])
    assert found == {f: [0] for f in files}
    assert diagnostics.damaged == {files[2].resolve(), files[7].resolve()}
    assert len(calls) == 2  # the pattern check and one pass, however many are damaged


@needs_rg
def test_an_unexplained_rg_failure_is_not_an_answer(home, monkeypatch) -> None:
    compressed = _compress(_path(home, OTHER))
    scanner = RgScanner(shutil.which("rg"))
    real_call = scanner._call
    for code, errors in [(-9, ""), (2, ""), (2, f"rg: {compressed}: bad\nrg: out of memory\n")]:
        monkeypatch.setattr(scanner, "_call", lambda command: (
            (code, "", errors) if "--search-zip" in command else real_call(command)))
        with pytest.raises(ScannerError):
            scanner.files_with_match(["green"], [compressed])


@needs_rg
@pytest.mark.parametrize("compressed", [True, False])
def test_paths_that_lead_to_one_file_each_get_its_matches_once(home, compressed) -> None:
    plain = _path(home, OTHER)
    if compressed:
        _compress(plain)
    listed = [plain, _zst(plain), plain]
    scanner = RgScanner(shutil.which("rg"))
    assert scanner.files_with_match(["green"], listed) == set(listed)
    found = scanner.lines_with_match(["green"], listed)
    assert found.keys() == set(listed)
    assert all(len(offsets) == 1 for offsets in found.values())


@needs_rg
@pytest.mark.parametrize("compressed", [True, False])
def test_unusual_filenames_and_nul_bytes_do_not_lose_matches(home, tmp_path, compressed) -> None:
    lines = [b"nul \0 here\n", b"green\n", b"\0green\n", b"none\n", b"green\n"]
    offsets = [sum(map(len, lines[:n])) for n in (1, 2, 4)]
    files = []
    for name in (b"line\nbreak", "next\x85line \u2028".encode(), b"not utf-8 \xff", b"rg: x: y"):
        path = tmp_path / os.fsdecode(name + b".jsonl")
        try:
            path.write_bytes(b"".join(lines))
        except OSError:  # macOS refuses names that are not UTF-8
            continue
        files.append(_compress(path) if compressed else path)
    scanner = RgScanner(shutil.which("rg"))
    assert scanner.files_with_match(["green"], files) == set(files)
    assert scanner.lines_with_match(["green"], files) == {f: offsets for f in files}


@needs_rg
def test_a_rejected_pattern_is_not_mistaken_for_damage(home) -> None:
    compressed = _compress(_path(home, OTHER))
    with pytest.raises(ScannerError):
        RgScanner(shutil.which("rg")).files_with_match(["green(?=x)"], [compressed])


@needs_rg
def test_scan_offsets_address_the_uncompressed_bytes(home) -> None:
    path = _path(home, BASE)
    data = path.read_bytes()
    compressed = _compress(path)
    [offsets] = RgScanner(shutil.which("rg")).lines_with_match(["blue"], [compressed]).values()
    assert offsets[-1] > compressed.stat().st_size
    for offset in offsets:
        assert data[offset - 1:offset] == b"\n"
        assert b"blue" in data[offset:data.index(b"\n", offset)]


def test_filenames_resolve_to_one_rollout_each() -> None:
    name = f"rollout-2026-08-27T12-00-00-{BASE}.jsonl"
    assert rollout_id(Path(name)) == rollout_id(Path(name + ".zst")) == BASE
    assert rollout_names([name + ".zst", name]) == [name]
    assert rollout_names([name + ".zst"]) == [name + ".zst"]
    # Codex's in-progress files share the directory.
    assert rollout_names(["rollout-compress-locked-x.tmp", ".rollout-materialize-x"]) == []


def test_coexisting_copies_count_once(home) -> None:
    before = _drop_volatile(_everything())
    for rollout in (BASE, REVERT, OTHER):
        _compress(_path(home, rollout), keep=True)
    assert _drop_volatile(_everything()) == before


@pytest.mark.parametrize("scanner", [
    pytest.param(lambda: RgScanner(shutil.which("rg")), marks=needs_rg), PyScanner])
def test_a_rollout_is_followed_across_a_switch_in_either_direction(home, scanner) -> None:
    provider = CodexProvider()
    plain = _path(home, OTHER)
    data = plain.read_bytes()

    def check(listed: Path) -> None:
        assert stat_rollout(listed).st_mtime
        with open_rollout(listed) as stream:
            assert stream.read() == data
        assert len(provider.load_transcript([listed])) == 1
        assert scanner().files_with_match(["green"], [listed]) == {listed}
        records, coverage = snapshot(listed, home)
        assert len(records) == 4 and coverage.status == "observed"

    compressed = _compress(plain)
    check(plain)
    plain.write_bytes(data)
    compressed.unlink()
    check(compressed)


def test_snapshot_reread_after_compression_is_the_same_source(home) -> None:
    path = _path(home, BASE)
    records, first = snapshot(path, home)
    _compress(path)
    again, second = snapshot(path, home, first)
    assert [loc for _, loc in again] == [loc for _, loc in records]
    assert second.status == "observed" and second.observed_size == first.observed_size


def test_multiple_and_skippable_frames_read_as_one_stream(home) -> None:
    path = _path(home, BASE)
    data = path.read_bytes()
    cut = len(data) // 2
    skippable = struct.pack("<II", 0x184D2A50, 4) + b"skip"
    compressed = _compress(
        path, zstd.compress(data[:cut]) + skippable + zstd.compress(data[cut:]))
    with open_rollout(compressed) as stream:
        assert stream.read() == data
        stream.seek(cut + 5)
        assert stream.read(10) == data[cut + 5:cut + 15]


def _says_damaged(result: dict) -> bool:
    [sentence] = result["missing_history"]
    return next(iter(result)) == "missing_history" and "1 Codex chat(s)" in sentence and "damaged" in sentence


def _damaged(path: Path, how: str) -> Path:
    """The whole rollout is decodable; what follows it is not."""
    good = zstd.compress(path.read_bytes())
    more = zstd.compress(_say(50, "assistant", os.urandom(4000).hex()))
    return _compress(path, good + {"truncated": more[:-20], "garbage": b"not zstd at all"}[how])


@pytest.mark.parametrize("how", ["truncated", "garbage"])
@pytest.mark.parametrize("use_rg", [pytest.param(True, marks=needs_rg), False])
def test_damage_keeps_the_readable_part_and_is_reported(home, monkeypatch, use_rg, how) -> None:
    if not use_rg:
        monkeypatch.setattr(corpus_mod, "_rg_path", lambda: None)
    path = _damaged(_path(home, OTHER), how)

    found = _call("search_projects", patterns=["green"])
    assert found["total_hits"] == 1
    missed = _call("search_projects", patterns=["absent"])
    assert missed["total_hits"] == 0 and _says_damaged(missed)
    assert _says_damaged(_call("browse_session", session=OTHER))
    assert "missing_history" not in _call("grep_session", session=BASE, patterns=["blue"])

    records, coverage = snapshot(path, home)
    assert len(records) == 4
    assert coverage.status == "partial" and "compressed_source_damaged" in coverage.reasons


@needs_rg
def test_a_chat_damaged_after_it_was_listed_is_reported_once(home) -> None:
    listed = _path(home, OTHER)
    _damaged(listed, "truncated")
    with collect_parser_diagnostics() as diagnostics:
        assert RgScanner(shutil.which("rg")).lines_with_match(["green"], [listed]).keys() == {listed}
        load_transcript(listed)
    assert len(diagnostics.damaged) == 1


@pytest.mark.parametrize("data", [b"", b"junk", zstd.compress(b"x" * 99)[:9]])
def test_an_undecodable_rollout_is_reported_not_silently_absent(home, data) -> None:
    path = _compress(_path(home, OTHER), data)
    with pytest.raises(RolloutDamaged), open_rollout(path) as stream:
        stream.read()
    [sentence] = _call("search_projects", patterns=["green"])["missing_history"]
    assert "1 chat(s) on" in sentence and "could not be read" in sentence
    with pytest.raises(ToolError, match="could not be read"):
        _call("grep_session", session=OTHER, patterns=["green"])
    _, coverage = snapshot(path, home)
    assert "compressed_source_damaged" in coverage.reasons


def test_discovery_reads_only_the_head(home, monkeypatch) -> None:
    path = _path(home, OTHER)
    path.write_bytes(path.read_bytes() + _say(9, "assistant", os.urandom(4_000_000).hex()))
    compressed = _compress(path)
    read = 0
    real_open = Path.open

    class Counting:
        def __init__(self, stream):
            self._stream = stream

        def read(self, size=-1):
            nonlocal read
            data = self._stream.read(size)
            read += len(data)
            return data

        def __getattr__(self, name):
            return getattr(self._stream, name)

    monkeypatch.setattr(Path, "open", lambda self, *a, **k: Counting(real_open(self, *a, **k)))
    assert CodexProvider._read_meta(compressed).thread_id == OTHER
    assert 0 < read < compressed.stat().st_size / 10


def test_cache_charges_for_decoded_size(tmp_path) -> None:
    from cc_explorer import parser

    path = tmp_path / "big.jsonl"
    path.write_bytes(_say(1, "user", "filler " * 50_000))
    size = path.stat().st_size
    compressed = _compress(path)
    with collect_parser_diagnostics():
        load_transcript(compressed)
    assert parser._cache.get(compressed.resolve()).nbytes >= size
