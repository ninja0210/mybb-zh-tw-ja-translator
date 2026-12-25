# -*- coding: utf-8 -*-
"""
SQLite persistent translation cache and per-file progress tracker.
Stores a separate database file per target language (e.g. translation_cache_zh-TW.sqlite,
translation_cache_ja.sqlite) so translations never mix across languages.
Automatically migrates the legacy single-language `translation_cache.sqlite` to `zh-TW`
without deleting the original file.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def resolve_cache_db_path(cache_dir: Path, target_lang: str) -> Tuple[Path, Optional[Tuple[str, int]]]:
    """
    Return (db_path, migration_info) where migration_info is (new_path_str, count)
    if a legacy zh-TW cache was copied over, otherwise None.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    safe_lang = target_lang.strip().replace("/", "_").replace("\\", "_")
    target_db = cache_dir / f"translation_cache_{safe_lang}.sqlite"
    legacy_db = cache_dir / "translation_cache.sqlite"
    migration_info: Optional[Tuple[str, int]] = None

    if safe_lang == "zh-TW" and not target_db.exists() and legacy_db.exists():
        shutil.copy2(legacy_db, target_db)
        try:
            conn = sqlite3.connect(str(target_db))
            cnt = int(conn.execute("SELECT COUNT(*) FROM translations").fetchone()[0])
            conn.close()
        except Exception:
            cnt = 0
        migration_info = (str(target_db), cnt)

    return target_db, migration_info


class CacheStore:
    def __init__(self, db_path: str) -> None:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS translations (
                source_key TEXT PRIMARY KEY,
                translated_masked TEXT NOT NULL,
                model TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS file_state (
                rel_path TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                total_keys INTEGER NOT NULL,
                translatable_keys INTEGER NOT NULL,
                translated_keys INTEGER NOT NULL,
                skipped_complex INTEGER NOT NULL,
                output_written INTEGER NOT NULL,
                php_lint_status TEXT NOT NULL,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _now() -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    def get_many(self, keys: List[str]) -> Dict[str, Tuple[str, str]]:
        """Return {source_key: (translated_masked, status)} for cached keys."""
        result: Dict[str, Tuple[str, str]] = {}
        if not keys:
            return result
        unique_keys = list(dict.fromkeys(keys))
        chunk_size = 500
        for i in range(0, len(unique_keys), chunk_size):
            chunk = unique_keys[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.conn.execute(
                f"SELECT source_key, translated_masked, status FROM translations WHERE source_key IN ({placeholders})",
                chunk,
            ).fetchall()
            for sk, tm, st in rows:
                result[sk] = (tm, st)
        return result

    def put_many(self, rows: List[Tuple[str, str, str, str]]) -> None:
        """Insert or update [(source_key, translated_masked, model, status), ...] and commit immediately."""
        if not rows:
            return
        now = self._now()
        self.conn.executemany(
            """
            INSERT INTO translations (source_key, translated_masked, model, status, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                translated_masked=excluded.translated_masked,
                model=excluded.model,
                status=excluded.status,
                updated_at=excluded.updated_at
            """,
            [(sk, tm, model, st, now) for sk, tm, model, st in rows],
        )
        self.conn.commit()

    def delete_keys(self, keys: List[str]) -> None:
        if not keys:
            return
        chunk_size = 500
        for i in range(0, len(keys), chunk_size):
            chunk = keys[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            self.conn.execute(
                f"DELETE FROM translations WHERE source_key IN ({placeholders})",
                chunk,
            )
        self.conn.commit()

    def count_translations(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) FROM translations").fetchone()
        return int(row[0]) if row else 0

    def save_file_state(
        self,
        rel_path: str,
        scope: str,
        total_keys: int,
        translatable_keys: int,
        translated_keys: int,
        skipped_complex: int,
        output_written: bool,
        php_lint_status: str,
        status: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO file_state (
                rel_path, scope, total_keys, translatable_keys, translated_keys,
                skipped_complex, output_written, php_lint_status, status, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rel_path) DO UPDATE SET
                scope=excluded.scope,
                total_keys=excluded.total_keys,
                translatable_keys=excluded.translatable_keys,
                translated_keys=excluded.translated_keys,
                skipped_complex=excluded.skipped_complex,
                output_written=excluded.output_written,
                php_lint_status=excluded.php_lint_status,
                status=excluded.status,
                updated_at=excluded.updated_at
            """,
            (
                rel_path,
                scope,
                total_keys,
                translatable_keys,
                translated_keys,
                skipped_complex,
                1 if output_written else 0,
                php_lint_status,
                status,
                self._now(),
            ),
        )
        self.conn.commit()

    def get_all_file_states(self) -> List[Dict]:
        cur = self.conn.execute(
            """
            SELECT rel_path, scope, total_keys, translatable_keys, translated_keys,
                   skipped_complex, output_written, php_lint_status, status, updated_at
            FROM file_state
            ORDER BY scope DESC, rel_path ASC
            """
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
