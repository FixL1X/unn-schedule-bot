"""Клиент расписания с сайта rasp.unn.ru.

Схема работы сайта (выяснено экспериментально):
  1. Авторизация = cookie ``login=<номер студента>``. Пароль не требуется.
  2. POST /schedule.php  (date=YYYY-MM-DD, type=3 "день", view=2 "лист",
     typemenu=0 "моё расписание") -> HTML, внутри строка ``events: [ ... ]`` (JSON).
  3. Вид занятия (Лекция/Практикум/Лабораторная) в JSON нет — он приходит
     отдельным запросом POST /eventinfo.php?id=<id>.
"""
from __future__ import annotations

import asyncio
import html
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

import httpx

BASE_URL = "https://rasp.unn.ru"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class ScheduleError(Exception):
    """Не удалось получить расписание (сеть/сайт/формат)."""


@dataclass
class Lesson:
    """Одно занятие в расписании."""

    start: str          # "07:30"
    end: str            # "09:00"
    subject: str        # "Математический анализ"
    kind: str = ""      # "Лекция" / "Практикум" / "Лабораторная"
    teacher: str = ""   # "Федоткин Андрей Михайлович"
    place: str = ""     # "Корпус № 6, 404"
    event_id: str = ""

    def sort_key(self) -> str:
        return self.start


_ROW_RE = re.compile(
    r"(?is)<td>\s*<strong>(.*?)</strong>\s*</td>\s*<td>(.*?)</td>"
)
_TAG_RE = re.compile(r"(?is)<[^>]+>")
_BR_RE = re.compile(r"(?is)<br\s*/?>")
_TITLE_TIME_RE = re.compile(r"^\s*\d{1,2}:\d{2}\s*[-–]\s*\d{1,2}:\d{2}\s*")


def _strip_tags(value: str) -> str:
    return html.unescape(_TAG_RE.sub("", value)).strip()


def _fmt_time(iso: str) -> str:
    """'2026-11-30T07:30:00' -> '07:30'."""
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso).strftime("%H:%M")
    except ValueError:
        m = re.search(r"(\d{2}:\d{2})", iso)
        return m.group(1) if m else iso


def _parse_tooltip(tip: str) -> tuple[str, str, str]:
    """'Предмет<br>Преподаватель<br>Место<br>время' -> (subject, teacher, place)."""
    parts = []
    for chunk in _BR_RE.split(tip or ""):
        clean = html.unescape(_TAG_RE.sub("", chunk)).strip()
        if clean:
            parts.append(clean)
    subject = parts[0] if parts else ""
    teacher = parts[1] if len(parts) > 1 else ""
    place = parts[2] if len(parts) > 2 else ""
    return subject, teacher, place


def extract_events(html_doc: str) -> list[dict]:
    """Вырезает JSON-массив из строки ``events: [ ... ]`` в ответе schedule.php."""
    key = html_doc.find("events:")
    if key == -1:
        return []
    start = html_doc.find("[", key)
    if start == -1:
        return []

    depth = 0
    in_str = False
    escaped = False
    for pos in range(start, len(html_doc)):
        ch = html_doc[pos]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                raw = html_doc[start : pos + 1]
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    return []
                return data if isinstance(data, list) else []
    return []


def parse_event_info(html_doc: str) -> dict:
    """Парсит всплывашку eventinfo.php в словарь нужных полей."""
    fields: dict[str, str] = {}
    for label, value in _ROW_RE.findall(html_doc):
        key = _strip_tags(label).strip().rstrip(":").strip().lower()
        if key and key not in fields:
            fields[key] = _strip_tags(value)

    result: dict[str, str] = {}
    for key, val in fields.items():
        if key.startswith("название предмета"):
            result.setdefault("subject", val)
        elif key.startswith("вид учебной деятельности"):
            result.setdefault("kind", val)
        elif key in ("преподаватель", "фио"):
            result.setdefault("teacher", val)
        elif key.startswith("место проведения"):
            result.setdefault("place", val)
    return result


class ScheduleClient:
    """Асинхронный клиент расписания. Используй как async context manager.

    Логин передаётся в каждый запрос (cookie ``login``), поэтому один клиент
    обслуживает всех пользователей бота.
    """

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        max_conn: int = 6,
    ) -> None:
        self._sem = asyncio.Semaphore(max_conn)
        self._client = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=timeout,
            follow_redirects=True,
            headers={
                "User-Agent": USER_AGENT,
                "X-Requested-With": "XMLHttpRequest",
                "Accept-Language": "ru,en;q=0.8",
            },
        )

    async def __aenter__(self) -> "ScheduleClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, login: str, data: dict) -> str:
        try:
            resp = await self._client.post(
                path,
                data=data,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Cookie": f"login={login}",
                },
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise ScheduleError(f"сайт недоступен: {exc}") from exc
        return resp.text

    async def _event_info(self, login: str, event_id: str) -> dict:
        async with self._sem:
            try:
                doc = await self._post(
                    "/eventinfo.php", login, {"id": event_id, "lang": "0"}
                )
            except ScheduleError:
                return {}
        return parse_event_info(doc)

    async def _build_lesson(self, login: str, event: dict) -> Optional[Lesson]:
        start = _fmt_time(str(event.get("start") or ""))
        end = _fmt_time(str(event.get("end") or ""))

        subject, teacher, place = _parse_tooltip(str(event.get("tooltip") or ""))
        if not subject:
            subject = _TITLE_TIME_RE.sub("", str(event.get("title") or "")).strip()

        event_id = str(event.get("description") or event.get("id") or "")
        kind = ""
        if event_id:
            info = await self._event_info(login, event_id)
            subject = info.get("subject") or subject
            kind = info.get("kind") or ""
            teacher = info.get("teacher") or teacher
            place = info.get("place") or place

        if not subject and not start:
            return None
        return Lesson(start, end, subject, kind, teacher, place, event_id)

    async def get_day(self, login: str, day: date) -> list[Lesson]:
        """Расписание на один день (отсортировано по времени)."""
        doc = await self._post(
            "/schedule.php",
            login,
            {
                "disabled": "",
                "visibled": "",
                "date": day.strftime("%Y-%m-%d"),
                "type": "3",      # день
                "view": "2",      # режим "Лист" -> отдаёт JSON
                "typemenu": "0",  # моё расписание
                "lang": "0",
                "wid": "1200",
            },
        )
        events = extract_events(doc)
        if not events:
            return []

        lessons = await asyncio.gather(
            *(self._build_lesson(login, ev) for ev in events)
        )
        result = [lesson for lesson in lessons if lesson is not None]
        result.sort(key=lambda lesson: lesson.sort_key())
        return result

    async def get_days(self, login: str, days: list[date]) -> dict[date, list[Lesson]]:
        """Расписание сразу на несколько дней (параллельно)."""
        results = await asyncio.gather(*(self.get_day(login, day) for day in days))
        return dict(zip(days, results))
