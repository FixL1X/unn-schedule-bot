"""Конфигурация бота: читает переменные окружения из .env."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# Логин на rasp.unn.ru теперь спрашивается у каждого пользователя и хранится
# в базе (storage.py). Переменная ниже необязательна и служит только для
# отладки/тестов — ботом не используется.
UNN_LOGIN = os.getenv("UNN_LOGIN", "").strip()
# Оставлено для справки — сайтом не используется.
UNN_PASSWORD = os.getenv("UNN_PASSWORD", "").strip()

REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "20"))
MAX_CONNECTIONS = int(os.getenv("MAX_CONNECTIONS", "6"))


def validate() -> None:
    """Проверяет, что заполнены обязательные переменные."""
    if not BOT_TOKEN:
        raise SystemExit(
            "Не задана переменная BOT_TOKEN в .env.\n"
            "Скопируй .env.example в .env и вставь токен от @BotFather."
        )
