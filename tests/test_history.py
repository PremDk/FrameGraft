"""Metadata-only history tests, including pagination and repository isolation."""
import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from framegraft.cli import app
from framegraft.config import Settings
from framegraft.db import make_commit
from framegraft.history import _Cursor
from framegraft.models import FrameGraftError, FrameRef, HistoryError
from framegraft.vcs import FrameGraft


async def _advance(graph, repo, branch, msg, frames=(), parents=None):
    head = await graph.db.branch_head(repo, branch)
    c = make_commit(repo, parents or (head,), "editor", msg, frames)
    await graph.db.advance(repo, branch, head, c)
    return c.commit_id


async def _dag(tmp):
    graph = FrameGraft(Settings(tmp / "store"))
    repo = await graph.init_repo("video")
    root = await graph.db.branch_head(repo, "main")
    shared = await _advance(graph, repo, "main", "shared")
    await graph.create_branch(repo, "alternate")
    target = await _advance(graph, repo, "main", "target")
    source = await _advance(graph, repo, "alternate", "source")
    # Two immutable parents, with duplicated common ancestry.
    anchor = await _advance(graph, repo, "main", "merge", parents=(target, source))
    await graph.create_branch(repo, "unrelated", root)
    unreachable = await _advance(graph, repo, "unrelated", "not reachable")
    # Force timestamp ties: IDs, not insertion row IDs or a moving branch,
    # define a stable secondary order. timestamps are not commit identity.
    with sqlite3.connect(graph.settings.database) as conn:
        conn.execute("UPDATE commits SET created_at='2026-12-23 00:00:00' WHERE repo_id=?", (repo,))
    return graph, repo, root, shared, target, source, anchor, unreachable


def _dump(graph):
    with sqlite3.connect(graph.settings.database) as conn:
        return list(conn.iterdump())


@pytest.mark.asyncio
async def test_history_reachable_merge_pagination_and_moving_branch(tmp_path: Path) -> None:
    graph, repo, root, shared, target, source, anchor, unreachable = await _dag(tmp_path)
    before = _dump(graph)
    first = await graph.log_commits(repo, limit=2)
    expected = [anchor, *sorted((root, shared, target, source), reverse=True)]
    assert first.schema_version == 1 and first.anchor_commit_id == anchor
    assert [c.commit_id for c in first.commits] == expected[:2]
    assert first.commits[0].parents == [target, source]
    assert first.commits[0].author == "editor" and first.commits[0].message == "merge"
    assert first.commits[0].frame_count == 0
    assert first.next_cursor and _dump(graph) == before
    # Move main after the first page; the cursor resolves only its original anchor.
    newest = await _advance(graph, repo, "main", "later")
    before = _dump(graph)
    second = await graph.log_commits(repo, cursor=first.next_cursor, limit=1)
    assert second.anchor_commit_id == anchor and second.next_cursor
    final = await graph.log_commits(repo, cursor=second.next_cursor, limit=100)
    all_ids = [c.commit_id for p in (first, second, final) for c in p.commits]
    assert all_ids == expected
    assert len(set(all_ids)) == len(all_ids) and unreachable not in all_ids and newest not in all_ids
    assert final.next_cursor is None
    assert (await graph.log_commits(repo)).anchor_commit_id == newest
    assert (await graph.log_commits(repo, ref=source)).anchor_commit_id == source
    assert [c.commit_id for c in (await graph.log_commits(repo, ref=root)).commits] == [root]
    assert _dump(graph) == before


async def test_history_order_dates_and_metadata_only(tmp_path: Path) -> None:
    graph, repo, root, shared, target, source, anchor, _ = await _dag(tmp_path)
    with sqlite3.connect(graph.settings.database) as conn:
        conn.execute("UPDATE commits SET created_at='2026-12-24 10:00:00' WHERE commit_id=?", (source,))
        conn.execute("UPDATE commits SET created_at='2026-12-24 11:00:00' WHERE commit_id=?", (target,))
        # A bad manifest would make resolve() fail; history summaries must not
        # deserialize any manifest. fsck is the integrity verifier.
        conn.execute("UPDATE commits SET manifest_json='not JSON' WHERE commit_id=?", (target,))
    before = _dump(graph)
    page = await graph.log_commits(repo, limit=100)
    assert [c.commit_id for c in page.commits] == [anchor, target, source, *sorted((root, shared), reverse=True)]
    assert page.next_cursor is None and _dump(graph) == before
    with pytest.raises(ValueError):
        await graph.db.resolve(repo, target)


async def test_history_cursor_validation_and_scope(tmp_path: Path) -> None:
    graph, repo, root, _, _, _, anchor, unreachable = await _dag(tmp_path)
    other = await graph.init_repo("other")
    foreign = await graph.db.branch_head(other, "main")
    before = _dump(graph)
    first = await graph.log_commits(repo, limit=1)
    assert first.next_cursor
    for invalid in (0, 101, -1, True, 2.5):
        with pytest.raises(FrameGraftError, match="History limit"):
            await graph.log_commits(repo, limit=invalid)
    for invalid in ("", "???", "a"*1025, "e30"):
        with pytest.raises(FrameGraftError, match="history cursor"):
            await graph.log_commits(repo, cursor=invalid)
    with pytest.raises(HistoryError, match="different repository") as failure:
        await graph.log_commits(other, cursor=first.next_cursor)
    assert failure.value.code == "history_cursor_scope"
    with pytest.raises(FrameGraftError, match="not both"):
        await graph.log_commits(repo, ref="main", cursor=first.next_cursor)
    with pytest.raises(FrameGraftError, match="Unknown commit or branch"):
        await graph.log_commits(repo, ref=foreign)
    with pytest.raises(FrameGraftError, match="Unknown commit or branch"):
        await graph.log_commits(repo, ref="missing")
    with pytest.raises(FrameGraftError, match="anchor is not in this repository"):
        await graph.log_commits(repo, cursor=_Cursor(repo, foreign, foreign).encode())
    for boundary in (foreign, unreachable, "f"*64):
        with pytest.raises(FrameGraftError, match="boundary is not reachable"):
            await graph.log_commits(repo, cursor=_Cursor(repo, anchor, boundary).encode())
    assert _dump(graph) == before
    with sqlite3.connect(graph.settings.database) as conn:
        conn.execute("UPDATE commits SET parent_commit_id=? WHERE commit_id=?", (foreign, anchor))
    before = _dump(graph)
    with pytest.raises(FrameGraftError, match="cross-repository parent"):
        await graph.log_commits(repo, limit=1)
    assert (await graph.log_commits(other)).anchor_commit_id == foreign
    assert _dump(graph) == before


async def test_history_cli_and_missing_database(tmp_path: Path, monkeypatch) -> None:
    missing = FrameGraft(Settings(tmp_path / "absent"))
    with pytest.raises(FrameGraftError, match="database does not exist"):
        await missing.log_commits("unknown")
    assert not missing.settings.root.exists()
    graph, repo, _, _, _, _, anchor, _ = await _dag(tmp_path)
    monkeypatch.setenv("FRAMEGRAFT_HOME", str(graph.settings.root))
    result = await asyncio.to_thread(CliRunner().invoke, app, ["log", repo, "--limit", "1"])
    assert result.exit_code == 0, result.output
    page = json.loads(result.stdout)
    assert page["anchor_commit_id"] == anchor and page["next_cursor"]
    result = await asyncio.to_thread(CliRunner().invoke, app,
                                      ["log", repo, "--cursor", page["next_cursor"], "--limit", "2"])
    assert result.exit_code == 0, result.output
    next_page = json.loads(result.stdout)
    assert next_page["anchor_commit_id"] == anchor
    assert len(next_page["commits"]) == 2
    failure = await asyncio.to_thread(CliRunner().invoke, app, ["log", repo, "--limit", "101"])
    assert failure.exit_code == 1 and "history_invalid_limit" in failure.stderr


async def test_long_linear_history_page_bounds(tmp_path: Path) -> None:
    graph = FrameGraft(Settings(tmp_path))
    repo = await graph.init_repo("many")
    root = await graph.db.branch_head(repo, "main")
    frames = [FrameRef(frame_hash="1"*64)]
    parents = [root]
    rows = []
    for i in range(1000):
        commit = make_commit(repo, (parents[-1],), "test", str(i), frames)
        rows.append((commit.commit_id, repo, parents[-1], commit.author, commit.message, "not loaded", 1))
        parents.append(commit.commit_id)
    with sqlite3.connect(graph.settings.database) as conn:
        conn.executemany("""INSERT INTO commits(commit_id,repo_id,parent_commit_id,author_agent,
                            message,manifest_json,frame_count) VALUES(?,?,?,?,?,?,?)""", rows)
        conn.execute("UPDATE branches SET head_commit_id=? WHERE repo_id=? AND branch_name='main'", (parents[-1], repo))
        conn.execute("UPDATE commits SET created_at='2026-12-23 00:00:00' WHERE repo_id=?", (repo,))
    first = await graph.log_commits(repo, limit=100)
    assert first.anchor_commit_id == parents[-1] and len(first.commits) == 100
    second = await graph.log_commits(repo, cursor=first.next_cursor, limit=100)
    assert len(second.commits) == 100
    expected = [parents[-1], *sorted(parents[:-1], reverse=True)]
    assert [c.commit_id for c in first.commits+second.commits] == expected[:200]
