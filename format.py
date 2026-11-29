"""Формирование красивых текстов расписания (HTML для Telegram)."""
from __future__ import annotations

import html
from datetime import date, timedelta

from sched import Lesson

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

_KIND_EMOJI = [
    ("лекц", "🎓"),
    ("практик", "📝"),
    ("лаборатор", "🔬"),
    ("семинар", "🗣"),
    ("консультац", "💬"),
    ("экзамен", "📄"),
    ("зачёт", "📄"),
    ("зачет", "📄"),
]
_DIGITS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]


def esc(value: str) -> str:
    return html.escape(str(value), quote=False)


def kind_emoji(kind: str) -> str:
    low = (kind or "").lower()
    for needle, emoji in _KIND_EMOJI:
        if needle in low:
            return emoji
    return "📘"


def day_name(day: date) -> str:
    return WEEKDAYS[day.weekday()]


def human_date(day: date) -> str:
    return f"{day.day:02d}.{day.month:02d}.{day.year}"


def heading_for(day: date, today: date) -> str:
    delta = (day - today).days
    rel = {0: "Сегодня", 1: "Завтра", 2: "Послезавтра", -1: "Вчера"}.get(delta)
    base = f"{human_date(day)} ({day_name(day)})"
    return f"{rel} · {base}" if rel else base


def week_relation(monday: date, today: date) -> str:
    """Положение недели относительно текущей: текущая / следующая / прошлая."""
    today_monday = today - timedelta(days=today.weekday())
    diff = (monday - today_monday).days // 7
    if diff == 0:
        return "текущая неделя"
    if diff == 1:
        return "следующая неделя"
    if diff == -1:
        return "прошлая неделя"
    if diff > 0:
        return f"через {diff} нед."
    return f"{abs(diff)} нед. назад"


def format_lesson(lesson: Lesson, number: int | None = None) -> str:
    """Один ровный блок: Предмет: тип / время / место / преподаватель."""
    num = ""
    if number is not None:
        num = _DIGITS[number - 1] if number <= len(_DIGITS) else f"{number}."
        num += " "

    title = f"<b>{esc(lesson.subject) or 'Без названия'}</b>"
    if lesson.kind:
        title += f": {kind_emoji(lesson.kind)} {esc(lesson.kind)}"

    lines = [num + title]
    if lesson.start or lesson.end:
        lines.append(f"🕘 <b>{esc(lesson.start)}–{esc(lesson.end)}</b>")
    if lesson.place:
        lines.append(f"📍 {esc(lesson.place)}")
    if lesson.teacher:
        lines.append(f"👤 {esc(lesson.teacher)}")
    return "\n".join(lines)


def format_lessons(lessons: list[Lesson], *, numbered: bool = False) -> str:
    blocks = [
        format_lesson(lesson, index if numbered else None)
        for index, lesson in enumerate(lessons, 1)
    ]
    return "\n\n".join(blocks)


def format_day(day: date, lessons: list[Lesson], today: date) -> str:
    lines = [f"📅 <b>{heading_for(day, today)}</b>", ""]
    if lessons:
        lines.append(format_lessons(lessons, numbered=True))
    else:
        lines.append("🎉 Занятий нет")
    return "\n".join(lines)


def format_week(anchor: date, by_day: dict[date, list[Lesson]], today: date) -> str:
    monday = anchor - timedelta(days=anchor.weekday())
    blocks: list[str] = []
    for offset in range(7):
        day = monday + timedelta(days=offset)
        lessons = by_day.get(day, [])
        head = f"<b>{day_name(day).upper()} · {human_date(day)}</b>"
        if day == today:
            head += "  ← сегодня"
        if lessons:
            blocks.append(head + "\n\n" + format_lessons(lessons))
        else:
            blocks.append(head + "\n<i>нет занятий</i>")

    sunday = monday + timedelta(days=6)
    header = f"🗓 <b>Неделя {human_date(monday)} – {human_date(sunday)}</b>"
    relation = week_relation(monday, today)
    if relation:
        header += f" · <i>{relation}</i>"
    return header + "\n\n" + "\n\n".join(blocks)


def chunk_text(text: str, limit: int = 4000) -> list[str]:
    """Режет длинный текст на части по границам блоков (пустая строка)."""
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = (current + "\n\n" + block) if current else block
        if len(candidate) > limit and current:
            chunks.append(current)
            current = block
        else:
            current = candidate
        while len(current) > limit:
            chunks.append(current[:limit])
            current = current[limit:]
    if current:
        chunks.append(current)
    return chunks
