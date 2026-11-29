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

# Время напоминания по умолчанию (московское). Пользователь может сменить.
DEFAULT_REMIND_TIME = "07:00"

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
        # Настройки напоминаний. Отсутствие строки = напоминание включено со
        # временем по умолчанию (DEFAULT_REMIND_TIME); строка нужна только,
        # чтобы хранить изменённое время, выключение или дату последней отправки.
        _conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reminders (
                user_id     INTEGER PRIMARY KEY,
                remind_time TEXT NOT NULL,
                enabled     INTEGER NOT NULL DEFAULT 1,
                last_sent   TEXT,
                updated_at  TEXT NOT NULL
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


# --- напоминания ------------------------------------------------------------


def get_reminder(user_id: int) -> tuple[str, bool] | None:
    """Возвращает (время 'HH:MM', включено) или None, если строки нет."""
    row = _connect().execute(
        "SELECT remind_time, enabled FROM reminders WHERE user_id = ?", (user_id,)
    ).fetchone()
    if row is None:
        return None
    return row["remind_time"], bool(row["enabled"])


def set_reminder(
    user_id: int,
    *,
    remind_time: str | None = None,
    enabled: bool | None = None,
) -> None:
    """Создаёт/обновляет настройки напоминания, сохраняя заданные поля."""
    conn = _connect()
    existing = conn.execute(
        "SELECT remind_time, enabled FROM reminders WHERE user_id = ?", (user_id,)
    ).fetchone()

    time_val = (
        remind_time
        if remind_time is not None
        else (existing["remind_time"] if existing else DEFAULT_REMIND_TIME)
    )
    enabled_val = (
        enabled
        if enabled is not None
        else (bool(existing["enabled"]) if existing else True)
    )

    conn.execute(
        """
        INSERT INTO reminders (user_id, remind_time, enabled, last_sent, updated_at)
        VALUES (?, ?, ?, NULL, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            remind_time = excluded.remind_time,
            enabled     = excluded.enabled,
            updated_at  = excluded.updated_at
        """,
        (user_id, time_val, 1 if enabled_val else 0, _now()),
    )
    conn.commit()


def mark_reminder_sent(user_id: int, day_iso: str) -> None:
    """Запоминает, что напоминание за день уже отправлено (защита от дублей)."""
    conn = _connect()
    conn.execute(
        """
        INSERT INTO reminders (user_id, remind_time, enabled, last_sent, updated_at)
        VALUES (?, ?, 1, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            last_sent  = excluded.last_sent,
            updated_at = excluded.updated_at
        """,
        (user_id, DEFAULT_REMIND_TIME, day_iso, _now()),
    )
    conn.commit()


def clear_reminder_sent(user_id: int) -> None:
    """Сбрасывает отметку об отправке (чтобы сегодня ещё сработало)."""
    conn = _connect()
    conn.execute("UPDATE reminders SET last_sent = NULL WHERE user_id = ?", (user_id,))
    conn.commit()


def iter_reminders() -> list[tuple[int, str, str, str | None]]:
    """Все пользователи с включённым напоминанием.

    Возвращает список (user_id, login, remind_time, last_sent). Пользователи
    без строки в reminders считаются включёнными со временем по умолчанию.
    """
    rows = _connect().execute(
        """
        SELECT u.user_id AS user_id,
               u.login   AS login,
               COALESCE(r.remind_time, ?) AS remind_time,
               r.last_sent AS last_sent
        FROM users u
        LEFT JOIN reminders r ON r.user_id = u.user_id
        WHERE COALESCE(r.enabled, 1) = 1
        """,
        (DEFAULT_REMIND_TIME,),
    ).fetchall()
    return [
        (row["user_id"], row["login"], row["remind_time"], row["last_sent"])
        for row in rows
    ]


def close() -> None:
    global _conn
    if _conn is not None:
        _conn.close()
        _conn = None
