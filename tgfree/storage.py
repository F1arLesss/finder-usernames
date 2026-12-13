"""Хранение: SQLite (резюм + дедупликация), потоковая запись результатов."""

from __future__ import annotations

import csv
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .checker import Result, Status

SCHEMA = """
CREATE TABLE IF NOT EXISTS results (
    username    TEXT PRIMARY KEY,
    status      TEXT NOT NULL,
    kind        TEXT,
    extra       TEXT,
    title       TEXT,
    score       INTEGER,
    tags        TEXT,
    api_checked INTEGER DEFAULT 0,
    checked_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_results_status ON results(status);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Колонки, добавленные позже: миграция существующей базы без потери данных.
MIGRATIONS = (
    ("score", "ALTER TABLE results ADD COLUMN score INTEGER"),
    ("tags", "ALTER TABLE results ADD COLUMN tags TEXT"),
    ("api_checked", "ALTER TABLE results ADD COLUMN api_checked INTEGER DEFAULT 0"),
)


class Storage:
    def __init__(self, results_dir: Path) -> None:
        results_dir.mkdir(parents=True, exist_ok=True)
        self.dir = results_dir
        self.db_path = results_dir / "results.db"
        self.free_path = results_dir / "free.txt"
        self.csv_path = results_dir / "all.csv"

        self.conn = sqlite3.connect(self.db_path)
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.conn.commit()

        self._known: set[str] = {
            row[0] for row in self.conn.execute("SELECT username FROM results")
        }
        self._csv_ready = self.csv_path.exists() and self.csv_path.stat().st_size > 0
        self._free_handle = self.free_path.open("a", encoding="utf-8")
        self._free_written: set[str] = set()
        if self.free_path.exists():
            self._free_written = {
                line.strip().lstrip("@")
                for line in self.free_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if line.strip()
            }
        self._csv_handle = self.csv_path.open("a", encoding="utf-8", newline="")
        self._csv_writer = csv.writer(self._csv_handle)
        self._ensure_csv_header()

    # ---------------- дедупликация ---------------- #
    def knows(self, username: str) -> bool:
        return username in self._known

    # ---------------- CSV ---------------- #
    CSV_HEADER = [
        "username", "status", "kind", "extra", "title", "score", "tags", "api_checked", "checked_at"
    ]

    def _ensure_csv_header(self) -> None:
        """Приводит заголовок all.csv к актуальному.

        Старый файл мог быть создан без колонок score/tags — тогда строки
        разной длины ломают CSV. В таком случае переписываем файл целиком.
        """
        if not self.csv_path.exists() or self.csv_path.stat().st_size == 0:
            self._csv_writer.writerow(self.CSV_HEADER)
            self._csv_handle.flush()
            self._csv_ready = True
            return

        with self.csv_path.open("r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline().strip()
        current = [part.strip() for part in first.split(",")]
        if current == self.CSV_HEADER:
            self._csv_ready = True
            return

        # Заголовок устарел — пересобираем файл с новыми колонками,
        # перенося старые значения по ИМЕНАМ колонок, а не по позициям.
        with self.csv_path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
            reader = csv.reader(handle)
            rows = list(reader)
        old_header = [part.strip() for part in rows[0]] if rows else []
        index_of = {name: position for position, name in enumerate(old_header)}

        rebuilt: list[list[str]] = []
        for row in rows[1:]:
            rebuilt.append(
                [row[index_of[name]] if name in index_of and index_of[name] < len(row) else ""
                 for name in self.CSV_HEADER]
            )
        self._csv_handle.close()
        with self.csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(self.CSV_HEADER)
            writer.writerows(rebuilt)
        self._csv_handle = self.csv_path.open("a", encoding="utf-8", newline="")
        self._csv_writer = csv.writer(self._csv_handle)
        self._csv_ready = True

    # ---------------- миграции ---------------- #
    def _migrate(self) -> None:
        existing = {row[1] for row in self.conn.execute("PRAGMA table_info(results)")}
        for column, statement in MIGRATIONS:
            if column not in existing:
                self.conn.execute(statement)

    # ---------------- сохранение ---------------- #
    def save(self, result: Result) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        tags = ",".join(result.tags) if result.tags else None
        # Причину ошибки складываем в extra — отдельной колонки для неё нет.
        extra = result.extra
        if result.error and not extra:
            extra = result.error
        api_flag = 1 if result.api_checked else 0
        self.conn.execute(
            "INSERT OR REPLACE INTO results"
            " (username, status, kind, extra, title, score, tags, api_checked, checked_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                result.username,
                result.status.value,
                result.kind,
                extra,
                result.title,
                result.score,
                tags,
                api_flag,
                now,
            ),
        )
        self._known.add(result.username)

        if result.status is Status.FREE and result.username not in self._free_written:
            self._free_handle.write(f"@{result.username}\n")
            self._free_handle.flush()
            self._free_written.add(result.username)

        self._csv_writer.writerow(
            [
                result.username,
                result.status.value,
                result.kind or "",
                extra or "",
                result.title or "",
                result.score if result.score is not None else "",
                tags or "",
                api_flag,
                now,
            ]
        )
        self._csv_handle.flush()

    def commit(self) -> None:
        self.conn.commit()

    # ---------------- перепроверка и синхронизация ---------------- #
    def free_breakdown(self) -> tuple[int, int]:
        """Возвращает (подтверждено API, не проверено API) среди FREE (длина >= 5)."""
        verified = self.conn.execute(
            "SELECT COUNT(*) FROM results WHERE status = 'FREE' AND length(username) >= 5"
            " AND COALESCE(api_checked, 0) = 1"
        ).fetchone()[0]
        unverified = self.conn.execute(
            "SELECT COUNT(*) FROM results WHERE status = 'FREE' AND length(username) >= 5"
            " AND COALESCE(api_checked, 0) = 0"
        ).fetchone()[0]
        return int(verified), int(unverified)

    def get_free_for_recheck(
        self, include_verified: bool = False, limit: int | None = None
    ) -> list[Result]:
        """Возвращает FREE-ники (длина >= 5) из БД для перепроверки через Telegram API."""
        sql = (
            "SELECT username, kind, extra, title, score, tags, COALESCE(api_checked, 0)"
            " FROM results WHERE status = 'FREE' AND length(username) >= 5"
        )
        if not include_verified:
            sql += " AND COALESCE(api_checked, 0) = 0"
        sql += " ORDER BY (score IS NULL), score DESC, rowid DESC"
        if limit and limit > 0:
            sql += f" LIMIT {int(limit)}"

        out: list[Result] = []
        for username, kind, extra, title, score, tags_raw, api_flag in self.conn.execute(sql):
            tags = [t for t in (tags_raw or "").split(",") if t]
            out.append(
                Result(
                    username=username,
                    status=Status.FREE,
                    kind=kind,
                    extra=extra,
                    title=title,
                    score=score,
                    tags=tags,
                    api_checked=bool(api_flag),
                )
            )
        return out

    def recent_free(self, limit: int = 15) -> list[tuple[str, int | None, bool, str]]:
        """Последние найденные свободные ники для отображения в статистике."""
        rows = self.conn.execute(
            "SELECT username, score, COALESCE(api_checked, 0), COALESCE(tags, '')"
            " FROM results WHERE status = 'FREE' ORDER BY rowid DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [(u, s, bool(a), t) for u, s, a, t in rows]

    def sync_output_files(self) -> int:
        """Пересобирает free.txt и all.csv строго по актуальной базе SQLite."""
        self.conn.commit()
        self._free_handle.close()
        self._csv_handle.close()

        free_rows = [
            row[0]
            for row in self.conn.execute(
                "SELECT username FROM results WHERE status = 'FREE' ORDER BY rowid ASC"
            )
        ]
        with self.free_path.open("w", encoding="utf-8") as handle:
            for uname in free_rows:
                handle.write(f"@{uname}\n")
        self._free_written = set(free_rows)
        self._free_handle = self.free_path.open("a", encoding="utf-8")

        all_rows = self.conn.execute(
            "SELECT username, status, kind, extra, title, score, tags,"
            " COALESCE(api_checked, 0), checked_at FROM results ORDER BY rowid ASC"
        ).fetchall()
        with self.csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(self.CSV_HEADER)
            for row in all_rows:
                writer.writerow(
                    [
                        row[0],
                        row[1],
                        row[2] or "",
                        row[3] or "",
                        row[4] or "",
                        row[5] if row[5] is not None else "",
                        row[6] or "",
                        row[7],
                        row[8],
                    ]
                )
        self._csv_handle = self.csv_path.open("a", encoding="utf-8", newline="")
        self._csv_writer = csv.writer(self._csv_handle)
        return len(free_rows)

    # ---------------- курсор для scan ---------------- #
    def get_cursor(self, key: str) -> int:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return int(row[0]) if row else 0

    def set_cursor(self, key: str, value: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value))
        )
        self.conn.commit()

    # ---------------- экспорт ---------------- #
    def export(self, destination: Path, status: str | None, fmt: str) -> int:
        sql = (
            "SELECT username, status, kind, extra, title, score, tags,"
            " COALESCE(api_checked, 0), checked_at FROM results"
        )
        params: tuple = ()
        if status:
            sql += " WHERE status = ?"
            params = (status.upper(),)
        sql += " ORDER BY (score IS NULL), score DESC, username"
        rows = list(self.conn.execute(sql, params))
        destination.parent.mkdir(parents=True, exist_ok=True)

        if fmt == "csv":
            with destination.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(self.CSV_HEADER)
                writer.writerows(rows)
        else:
            with destination.open("w", encoding="utf-8") as handle:
                for row in rows:
                    handle.write(f"@{row[0]}\n")
        return len(rows)

    def stats(self) -> dict[str, int]:
        out = {s.value: 0 for s in Status}
        for status, count in self.conn.execute(
            "SELECT status, COUNT(*) FROM results GROUP BY status"
        ):
            out[status] = count
        return out

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()
        self._free_handle.close()
        self._csv_handle.close()
