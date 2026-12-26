"""Read-only anchored history with repository-scoped keyset pagination."""
from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass

import aiosqlite

from .config import Settings
from .models import HistoryEntry, HistoryError, HistoryPage

MAX_PAGE_SIZE = 100
_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class _Cursor:
    repo_id: str
    anchor: str
    after: str

    def encode(self) -> str:
        raw = json.dumps({"v": 1, "repo": self.repo_id, "anchor": self.anchor,
                          "after": self.after}, separators=(",", ":"), sort_keys=True).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @classmethod
    def decode(cls, token: str, repo_id: str) -> _Cursor:
        try:
            if not isinstance(token, str) or not 1 <= len(token) <= 1024 or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
                raise ValueError("invalid token")
            raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
            value = json.loads(raw)
            if (not isinstance(value, dict) or set(value) != {"v", "repo", "anchor", "after"}
                    or type(value["v"]) is not int or value["v"] != 1
                    or not isinstance(value["repo"], str)
                    or not all(isinstance(value[k], str) and _DIGEST.fullmatch(value[k])
                               for k in ("anchor", "after"))):
                raise ValueError("invalid cursor fields")
        except (ValueError, TypeError, UnicodeError, binascii.Error) as exc:
            raise HistoryError("history_invalid_cursor", "Invalid or unsupported history cursor") from exc
        if value["repo"] != repo_id:
            raise HistoryError("history_cursor_scope", "History cursor belongs to a different repository")
        return cls(repo_id, value["anchor"], value["after"])


# UNION deduplicates shared ancestors (and terminates on corrupt cycles).
# The recursive working set is IDs only, never manifest or frame JSON.
# The keyset order is independent of insertion order and SQLite row IDs.
# The status row ensures bad parent/cursor references are not silently omitted
# even when the requested page has no entries.
_PAGE_SQL = """
WITH RECURSIVE reachable(id) AS (
    SELECT :anchor
    UNION
    SELECT c.parent_commit_id
      FROM reachable AS r JOIN commits AS c ON c.commit_id=r.id AND c.repo_id=:repo
      WHERE c.parent_commit_id IS NOT NULL
    UNION
    SELECT c.second_parent_id
      FROM reachable AS r JOIN commits AS c ON c.commit_id=r.id AND c.repo_id=:repo
      WHERE c.second_parent_id IS NOT NULL
),
ordered AS (
    SELECT c.commit_id, c.created_at, (c.commit_id=:anchor) AS anchor_first
      FROM reachable AS r JOIN commits AS c ON c.commit_id=r.id AND c.repo_id=:repo
),
page AS (
    SELECT commit_id,created_at,anchor_first FROM ordered
      WHERE :after IS NULL OR (anchor_first,created_at,commit_id) <
          (SELECT anchor_first,created_at,commit_id FROM ordered WHERE commit_id=:after)
      ORDER BY anchor_first DESC,created_at DESC,commit_id DESC
      LIMIT :fetch
),
status AS (
    SELECT
        (SELECT r.id FROM reachable AS r
         LEFT JOIN commits AS c ON c.commit_id=r.id AND c.repo_id=:repo
         WHERE c.commit_id IS NULL
         ORDER BY r.id LIMIT 1) AS missing,
        (:after IS NULL OR EXISTS(SELECT 1 FROM ordered WHERE commit_id=:after)) AS after_found
)
SELECT status.missing,status.after_found,p.commit_id,p.created_at,
       c.parent_commit_id,c.second_parent_id,c.author_agent,c.message,c.frame_count
  FROM status LEFT JOIN page AS p ON 1=1
  LEFT JOIN commits AS c ON c.commit_id=p.commit_id AND c.repo_id=:repo
  ORDER BY p.anchor_first DESC,p.created_at DESC,p.commit_id DESC
"""


async def log_commits(settings: Settings, repo_id: str, ref: str | None = None,
                      limit: int = 50, cursor: str | None = None) -> HistoryPage:
    """Read up to 100 reachable commit summaries with an anchored continuation.

    Reachability is re-evaluated in SQLite on each page. Only page metadata
    crosses the Python/SQL boundary; no media manifests or CAS reads.
    """
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
        raise HistoryError("history_invalid_limit", f"History limit must be an integer from 1 to {MAX_PAGE_SIZE}")
    if cursor is not None and ref is not None:
        raise HistoryError("history_ref_cursor_conflict", "Use either a ref or a history cursor, not both")
    continuation = _Cursor.decode(cursor, repo_id) if cursor is not None else None
    if not settings.database.is_file():
        raise HistoryError("history_missing_database", "FrameGraft database does not exist")
    try:
        async with aiosqlite.connect(settings.database.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=30) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA query_only=ON")
            await conn.execute("BEGIN")
            if continuation is None:
                requested = "main" if ref is None else ref
                async with conn.execute("""SELECT commit_id FROM commits WHERE repo_id=? AND
                      commit_id=COALESCE((SELECT head_commit_id FROM branches
                                         WHERE repo_id=? AND branch_name=?),?)""",
                      (repo_id, repo_id, requested, requested)) as cur:
                    row = await cur.fetchone()
                if row is None:
                    raise HistoryError("history_unknown_ref", f"Unknown commit or branch: {requested}")
                anchor, after = row["commit_id"], None
            else:
                anchor, after = continuation.anchor, continuation.after
                async with conn.execute("SELECT 1 FROM commits WHERE repo_id=? AND commit_id=?",
                                        (repo_id, anchor)) as cur:
                    if await cur.fetchone() is None:
                        raise HistoryError("history_cursor_anchor", "History cursor anchor is not in this repository")
            if not isinstance(anchor, str) or not _DIGEST.fullmatch(anchor):
                raise HistoryError("history_invalid_graph", "History anchor has an invalid identifier; run fsck")
            async with conn.execute(_PAGE_SQL, {"anchor": anchor, "repo": repo_id,
                                                  "after": after, "fetch": limit+1}) as cur:
                rows = await cur.fetchall()
            # A LEFT JOIN on the single status row returns at least one row.
            if rows[0]["missing"] is not None:
                raise HistoryError("history_invalid_graph", "History has a missing or cross-repository parent reference; run fsck")
            if not rows[0]["after_found"]:
                raise HistoryError("history_cursor_boundary", "History cursor boundary is not reachable from its anchor")
            entries = []
            for row in rows:
                if row["commit_id"] is None:
                    continue
                if row["parent_commit_id"] is None and row["second_parent_id"] is not None:
                    raise HistoryError("history_invalid_graph", "History has an invalid parent order; run fsck")
                entries.append(HistoryEntry(commit_id=row["commit_id"],
                    parents=[p for p in (row["parent_commit_id"], row["second_parent_id"]) if p is not None],
                    author=row["author_agent"], message=row["message"],
                    frame_count=row["frame_count"], created_at=row["created_at"]))
    except (aiosqlite.Error, ValueError) as exc:
        raise HistoryError("history_read_error", f"Cannot read repository history: {exc}") from exc
    has_more = len(entries) > limit
    entries = entries[:limit]
    token = _Cursor(repo_id, anchor, entries[-1].commit_id).encode() if has_more else None
    return HistoryPage(repo_id=repo_id, anchor_commit_id=anchor, commits=entries, next_cursor=token)
