"""Project opt-outs apply equally to broad discovery and exact lookups."""

import json
import subprocess
from pathlib import Path

import pytest

from cc_explorer._claude_paths import _get_project_dir
from cc_explorer.providers.codex import CodexProvider
from tests.test_codex_provider import _line, _meta, _write_rollout
from tests.test_line_search import _claude_line
from tests.test_retrieval_contract import _call


@pytest.mark.parametrize("harness", ["codex", "claude"])
def test_marker_filters_mcp_discovery_search_and_direct_reads(tmp_path, monkeypatch, harness):
    codex_home = tmp_path / "codex-home"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    monkeypatch.setenv("CC_EXPLORER_REAP", "0")
    timestamp = "2026-08-27T12:00:01Z"
    projects = [tmp_path / "marked", tmp_path / "marked-neighbor"]
    sessions = ["11111111-0000-7000-8000-000000000001", "22222222-0000-7000-8000-000000000002"]
    for project, sid in zip(projects, sessions):
        project.mkdir()
        if harness == "codex":
            path = codex_home / "sessions" / f"rollout-date-{sid}.jsonl"
            _write_rollout(path, _meta(sid, str(project)), _line(timestamp, 1, "response_item", {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "synthetic sample"}],
            }))
        else:
            directory = _get_project_dir(str(project))
            directory.mkdir(parents=True)
            row = _claude_line("user", "synthetic sample", sid, timestamp)
            row.update(cwd=str(project), sessionId=sid)
            (directory / f"{sid}.jsonl").write_text(json.dumps(row) + "\n")
    (projects[0] / ".cc-explorer-ignore").touch()

    visible = _call("list_projects", {})
    assert not visible.is_error
    assert [p["path"] for p in visible.structured_content["projects"]] == [str(projects[1])]
    explicit = _call("list_project_sessions", {"projects": [str(projects[0])], "min_messages": 0})
    assert not explicit.is_error
    assert explicit.structured_content["sessions"] == []
    hits = _call("search_projects", {"patterns": ["synthetic sample"]})
    assert not hits.is_error
    assert hits.structured_content["total_hits"] == 1
    for sid, expected_error in zip(sessions, (True, False)):
        assert _call("browse_session", {"session": sid}).is_error is expected_error
        usage = _call("get_usage_observations", {"session": f"{harness}:{sid}"})
        assert usage.is_error is expected_error


def test_codex_marker_hides_linked_worktree_and_inherited_sessions(tmp_path: Path):
    repo = tmp_path / "repo"
    worktree = tmp_path / "checkout"
    public = tmp_path / "public"
    public.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
         "commit", "-qm", "initial", "--allow-empty"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(worktree)], cwd=repo, check=True)
    nested = repo / "subdirectory"
    nested.mkdir()
    codex_home = tmp_path / "codex-home"
    provider = CodexProvider(codex_home)
    private, alternate, linked, fork, inherited, visible = [
        f"11111111-0000-7000-8000-{i:012d}" for i in range(1, 7)
    ]

    def write(rollout, sid, cwd, archive=False, **links):
        root = "archived_sessions" if archive else "sessions"
        _write_rollout(codex_home / root / f"rollout-date-{rollout}.jsonl", _meta(sid, str(cwd), **links))

    write(private, private, nested, archive=True)
    write(alternate, private, public)
    write(linked, linked, worktree)
    write(fork, fork, public, forked_from_id=private)
    write(inherited, inherited, public, history_base={"thread_id": fork})
    write(visible, visible, public)
    def looked_up():
        return [sid for sid in (private, linked, fork, inherited, visible) if provider.find_sessions([sid])]

    assert len(provider.discover_sessions()) == len(looked_up()) == 5

    (repo / ".cc-explorer-ignore").touch()
    assert [ref.session_id.full for ref in provider.discover_sessions()] == [visible]
    assert looked_up() == [visible]
    usage = provider.discover_usage()
    assert [ref.session_id.full for ref in usage.sessions] == [visible]
    assert sum(coverage.discovered_sources for coverage in usage.roots) == 1
