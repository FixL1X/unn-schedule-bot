"""Хранилище логинов пользователей (SQLite).

Хранит соответствие Telegram user_id -> логин на rasp.unn.ru.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# На хостинге (Bothost) постоянный диск — это DATA_DIR (=/app/data), поэтому
# базу кладём туда, чтобы логины переживали перезапуск контейнера. Локально
# DATA_DIR не задан — база лежит рядом со скриптом.
DATA_DIR = Path(os.getenv("DATA_DIR") or BASE_DIR)
DB_PATH = DATA_DIR / "users.db"

_conn: sqlite3.Connection | None = None


def _connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                login      TEXT NOT NULL,
                username   TEXT,
                full_name  TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        _conn.commit()
    return _conn


def init_db() -> None:
    _connect()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_login(user_id: int) -> str | None:
    row = _connect().execute(
        "SELECT login FROM users WHERE user_id = ?", (user_id,)
    ).fetchone()
    return row["login"] if row else None


def set_login(
    user_id: int,
    login: str,
    username: str | None = None,
    full_name: str | None = None,
) -> None:
    conn = _connect()
    conn.execute(
        """
        INSERT INTO users (user_id, login, username, full_name, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            login = excluded.login,
            username = excluded.username,
            full_name = excluded.full_name,
            updated_at = excluded.updated_at
        """,
        (user_id, login, username, full_name, _now()),
    )
    conn.commit()


def delete_login(user_id: int) -> None:
    conn = _connect()
    conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
    conn.commit()


def close() -> None:
    global _conn
    if _conn is not None:
        _conn.close()
        _conn = None
