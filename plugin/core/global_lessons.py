"""Cross-session federated engineering lessons store (SQLite + FTS5 with safe LIKE fallback)."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class GlobalLessonsStore:
    """Lightweight global database for verified fixes, root causes, and dead-ends across repos."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._fts_available = False
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS global_lessons (
                    lesson_id TEXT PRIMARY KEY,
                    fingerprint TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    symptom TEXT NOT NULL DEFAULT '',
                    root_cause TEXT NOT NULL DEFAULT '',
                    fix_summary TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    workspace_key TEXT NOT NULL DEFAULT '',
                    hit_count INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS global_lessons_fts USING fts5(
                        lesson_id UNINDEXED,
                        title,
                        symptom,
                        root_cause,
                        fix_summary,
                        tags
                    )
                    """
                )
                self._fts_available = True
            except sqlite3.OperationalError:
                self._fts_available = False

    def record_lesson(
        self,
        *,
        title: str,
        symptom: str = "",
        root_cause: str = "",
        fix_summary: str = "",
        tags: list[str] | str = "",
        workspace_key: str = "",
    ) -> dict[str, Any]:
        clean_title = " ".join(str(title or "").split()).strip()[:160]
        if not clean_title:
            raise ValueError("title is required")
        tag_str = (
            ",".join(sorted({t.strip().lower() for t in tags if t and t.strip()}))
            if isinstance(tags, list)
            else ",".join(sorted({t.strip().lower() for t in str(tags or "").split(",") if t.strip()}))
        )
        fp_src = f"{clean_title.lower()}|{symptom.strip().lower()[:120]}|{root_cause.strip().lower()[:120]}"
        fp = hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:24]
        now = _utc_now_iso()

        with self._connect() as conn:
            row = conn.execute(
                "SELECT lesson_id, hit_count FROM global_lessons WHERE fingerprint = ?",
                (fp,),
            ).fetchone()
            if row:
                lid = str(row["lesson_id"])
                new_hits = int(row["hit_count"]) + 1
                conn.execute(
                    """
                    UPDATE global_lessons
                    SET hit_count = ?, updated_at = ?, fix_summary = COALESCE(NULLIF(?, ''), fix_summary),
                        tags = CASE WHEN ? != '' THEN ? ELSE tags END
                    WHERE lesson_id = ?
                    """,
                    (new_hits, now, fix_summary.strip(), tag_str, tag_str, lid),
                )
                if self._fts_available:
                    conn.execute("DELETE FROM global_lessons_fts WHERE lesson_id = ?", (lid,))
                    cur_row = conn.execute("SELECT * FROM global_lessons WHERE lesson_id = ?", (lid,)).fetchone()
                    if cur_row:
                        conn.execute(
                            "INSERT INTO global_lessons_fts VALUES (?, ?, ?, ?, ?, ?)",
                            (lid, cur_row["title"], cur_row["symptom"], cur_row["root_cause"], cur_row["fix_summary"], cur_row["tags"]),
                        )
                return {"status": "UPDATED", "lesson_id": lid, "hit_count": new_hits}

            lid = f"gl_{fp[:10]}"
            conn.execute(
                """
                INSERT INTO global_lessons (
                    lesson_id, fingerprint, title, symptom, root_cause, fix_summary, tags, workspace_key, hit_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (lid, fp, clean_title, symptom.strip()[:600], root_cause.strip()[:600], fix_summary.strip()[:800], tag_str, workspace_key.strip()[:120], now, now),
            )
            if self._fts_available:
                conn.execute(
                    "INSERT INTO global_lessons_fts VALUES (?, ?, ?, ?, ?, ?)",
                    (lid, clean_title, symptom.strip()[:600], root_cause.strip()[:600], fix_summary.strip()[:800], tag_str),
                )
            return {"status": "CREATED", "lesson_id": lid, "hit_count": 1}

    def search_lessons(
        self,
        query: str,
        *,
        tag: str | None = None,
        workspace_key: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search global lessons pushing `tag` and `workspace_key` filters into SQL BEFORE `LIMIT`."""
        q = str(query or "").strip()
        lim = max(1, min(50, int(limit or 10)))
        tag_l = (tag or "").strip().lower()
        ws_l = (workspace_key or "").strip()

        extra_clauses: list[str] = []
        extra_params: list[Any] = []
        if tag_l:
            extra_clauses.append("(',' || lower(g.tags) || ',') LIKE ?")
            extra_params.append(f"%,{tag_l},%")
        if ws_l:
            extra_clauses.append("g.workspace_key = ?")
            extra_params.append(ws_l)
        extra_sql = (" AND " + " AND ".join(extra_clauses)) if extra_clauses else ""

        rows: list[sqlite3.Row] = []
        with self._connect() as conn:
            if q and self._fts_available:
                tokens = [t.replace('"', "") for t in q.split() if t.strip()]
                fts_q = " AND ".join(f'"{t}"' for t in tokens[:8])
                if fts_q:
                    try:
                        rows = conn.execute(
                            f"""
                            SELECT g.* FROM global_lessons_fts f
                            JOIN global_lessons g ON f.lesson_id = g.lesson_id
                            WHERE global_lessons_fts MATCH ?{extra_sql}
                            ORDER BY bm25(global_lessons_fts), g.hit_count DESC, g.updated_at DESC
                            LIMIT ?
                            """,
                            (fts_q, *extra_params, lim),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
            if not rows:
                like = f"%{q}%"
                rows = conn.execute(
                    f"""
                    SELECT g.* FROM global_lessons g
                    WHERE (g.title LIKE ? OR g.symptom LIKE ? OR g.root_cause LIKE ? OR g.fix_summary LIKE ? OR g.tags LIKE ?){extra_sql}
                    ORDER BY g.hit_count DESC, g.updated_at DESC
                    LIMIT ?
                    """,
                    (like, like, like, like, like, *extra_params, lim),
                ).fetchall()

        return [{k: r[k] for k in r.keys()} for r in rows]

    def list_lessons(
        self,
        *,
        tag: str | None = None,
        workspace_key: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(100, int(limit or 20)))
        tag_l = (tag or "").strip().lower()
        ws_l = (workspace_key or "").strip()
        clauses: list[str] = []
        params: list[Any] = []
        if tag_l:
            clauses.append("(',' || lower(tags) || ',') LIKE ?")
            params.append(f"%,{tag_l},%")
        if ws_l:
            clauses.append("workspace_key = ?")
            params.append(ws_l)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM global_lessons{where_sql} ORDER BY updated_at DESC, hit_count DESC LIMIT ?",
                (*params, lim),
            ).fetchall()
        return [{k: r[k] for k in r.keys()} for r in rows]

    def prune_lesson(self, lesson_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM global_lessons WHERE lesson_id = ?", (str(lesson_id),))
            if self._fts_available:
                conn.execute("DELETE FROM global_lessons_fts WHERE lesson_id = ?", (str(lesson_id),))
        return {"deleted": cur.rowcount > 0, "lesson_id": str(lesson_id)}
