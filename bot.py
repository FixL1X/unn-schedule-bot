"""Telegram-бот: расписание с rasp.unn.ru.

Мульти-пользовательский: у каждого участника свой логин на сайте.
Логин спрашивается один раз, хранится в SQLite (storage.py).
Утренние напоминания с расписанием на сегодня — по МСК, настраиваются в боте.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import format as fmt
import storage
from sched import Lesson, ScheduleClient, ScheduleError

try:  # аккуратный вывод кириллицы в консоль Windows
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:  # pragma: no cover
    pass

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("unn_bot")

MSK = timezone(timedelta(hours=3))  # УНН в московском времени, перехода на летнее нет

REMIND_PRESETS = ("07:00", "07:30", "08:00", "08:30", "09:00")
REMIND_CHECK_INTERVAL = 30  # как часто проверять, кому пора напомнить (секунды)

client: ScheduleClient | None = None

# Кэш расписания: (login, date) -> (время_получения, занятия)
_cache: dict[tuple[str, date], tuple[float, list[Lesson]]] = {}
CACHE_TTL = 600  # секунд

LOGIN_LOOSE = re.compile(r"^[A-Za-zА-Яа-я0-9_.\-]{3,20}$")
LOGIN_STRICT = re.compile(r"^[sS]\d{6,12}$")
TIME_RE = re.compile(r"^\s*(\d{1,2})\s*[:.\-]?\s*(\d{2})\s*$")

HELP_TEXT = (
    "👋 <b>Бот расписания УНН</b>\n\n"
    "Показываю расписание с сайта rasp.unn.ru по твоему логину.\n\n"
    "<b>Команды</b>\n"
    "/today — на сегодня\n"
    "/tomorrow — на завтра\n"
    "/week — на текущую неделю (листается стрелками)\n"
    "/date 2026-12-01 — на конкретную дату\n"
    "/settings — логин и напоминание\n"
    "/help — эта справка\n\n"
    "Удобнее всего пользоваться кнопками под сообщением или меню команд."
)

LOGIN_PROMPT = (
    "👋 Привет! Я показываю расписание с сайта rasp.unn.ru.\n\n"
    "Пришли свой <b>логин</b>, например <code>s26380066</code>:\n"
    "• командой <code>/login s26380066</code>\n"
    "• или просто сообщением с логином"
)


def today_msk() -> date:
    return datetime.now(MSK).date()


def monday_of(day: date) -> date:
    return day - timedelta(days=day.weekday())


def is_private(update: Update) -> bool:
    return update.effective_chat is not None and update.effective_chat.type == "private"


def _message(update: Update):
    """Сообщение, в которое можно отвечать (из команды или из нажатия кнопки)."""
    if update.callback_query is not None:
        return update.callback_query.message
    return update.effective_message


# --- клавиатуры -------------------------------------------------------------

def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📅 Сегодня", callback_data="d:today"),
                InlineKeyboardButton("➡️ Завтра", callback_data="d:tomorrow"),
            ],
            [
                InlineKeyboardButton("🗓 Неделя", callback_data="week"),
                InlineKeyboardButton("⚙️ Настройки", callback_data="settings"),
            ],
        ]
    )


def week_keyboard(monday: date, today: date) -> InlineKeyboardMarkup:
    prev_monday = monday - timedelta(days=7)
    next_monday = monday + timedelta(days=7)
    this_monday = monday_of(today)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"⬅️ {prev_monday.strftime('%d.%m')}",
                    callback_data=f"w:{prev_monday.isoformat()}",
                ),
                InlineKeyboardButton(
                    "🏠 Текущая",
                    callback_data=f"w:{this_monday.isoformat()}",
                ),
                InlineKeyboardButton(
                    f"{next_monday.strftime('%d.%m')} ➡️",
                    callback_data=f"w:{next_monday.isoformat()}",
                ),
            ],
            [
                InlineKeyboardButton("📅 Сегодня", callback_data="d:today"),
                InlineKeyboardButton("➡️ Завтра", callback_data="d:tomorrow"),
            ],
            [InlineKeyboardButton("⚙️ Настройки", callback_data="settings")],
        ]
    )


def reminder_state(user_id: int) -> tuple[str, bool]:
    """(время 'HH:MM', включено). По умолчанию — включено со временем из storage."""
    reminder = storage.get_reminder(user_id)
    if reminder is None:
        return storage.DEFAULT_REMIND_TIME, True
    return reminder[0], reminder[1]


def settings_text(user_id: int) -> str:
    login = storage.get_login(user_id)
    remind_time, enabled = reminder_state(user_id)
    status = f"<b>{remind_time}</b> · включено" if enabled else "<b>выключено</b>"
    return (
        "⚙️ <b>Настройки</b>\n\n"
        f"🔑 Логин: <code>{fmt.esc(login or 'не задан')}</code>\n"
        f"⏰ Напоминание: {status} (МСК)\n\n"
        "<i>Напоминание приходит утром с расписанием на сегодня.</i>"
    )


def settings_keyboard(user_id: int) -> InlineKeyboardMarkup:
    remind_time, enabled = reminder_state(user_id)
    toggle_label = (
        "🔕 Выключить напоминание" if enabled else "🔔 Включить напоминание"
    )
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔑 Сменить логин", callback_data="login")],
            [
                InlineKeyboardButton(
                    f"⏰ Время напоминания: {remind_time}", callback_data="r:time"
                )
            ],
            [InlineKeyboardButton(toggle_label, callback_data="r:toggle")],
            [InlineKeyboardButton("⬅️ Назад", callback_data="home")],
        ]
    )


def time_keyboard(user_id: int) -> InlineKeyboardMarkup:
    current, _ = reminder_state(user_id)
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for preset in REMIND_PRESETS:
        label = f"· {preset} ·" if preset == current else preset
        row.append(InlineKeyboardButton(label, callback_data=f"r:set:{preset}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("✏️ Другое время", callback_data="r:custom")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="settings")])
    return InlineKeyboardMarkup(rows)


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Назад", callback_data="settings")]]
    )


# --- разбор ввода -----------------------------------------------------------

def parse_date(raw: str) -> date | None:
    raw = raw.strip()
    for pattern in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y.%m.%d"):
        try:
            return datetime.strptime(raw, pattern).date()
        except ValueError:
            continue
    return None


def parse_time(raw: str) -> str | None:
    match = TIME_RE.match(raw or "")
    if not match:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    if 0 <= hours <= 23 and 0 <= minutes <= 59:
        return f"{hours:02d}:{minutes:02d}"
    return None


def normalize_login(text: str, *, loose: bool = False) -> str | None:
    candidate = (text or "").strip().lstrip("@").strip()
    if not candidate or " " in candidate or len(candidate) > 20:
        return None
    pattern = LOGIN_LOOSE if loose else LOGIN_STRICT
    if not pattern.match(candidate):
        return None
    if loose and not any(ch.isdigit() for ch in candidate):
        return None
    return candidate


def detect_intent(low: str) -> str | None:
    if "недел" in low:
        if "следующ" in low:
            return "week_next"
        if "прошл" in low or "предыдущ" in low:
            return "week_prev"
        return "week"
    if "завтра" in low or low == "tomorrow":
        return "tomorrow"
    if low == "week":
        return "week"
    if "сегодня" in low or low == "today":
        return "today"
    if "настрой" in low or low == "settings":
        return "settings"
    return None


# --- загрузка расписания ---------------------------------------------------

async def fetch_day(login: str, day: date) -> list[Lesson]:
    cached = _cache.get((login, day))
    if cached is not None:
        stamp, lessons = cached
        if time.time() - stamp <= CACHE_TTL:
            return lessons
        _cache.pop((login, day), None)
    lessons = await client.get_day(login, day)
    _cache[(login, day)] = (time.time(), lessons)
    return lessons


async def load_week_text(login: str, monday: date) -> str:
    days = [monday + timedelta(days=offset) for offset in range(7)]
    by_day = await client.get_days(login, days)
    return fmt.format_week(monday, by_day, today_msk())


def error_text(exc: Exception) -> str:
    return (
        "😕 Не удалось получить расписание.\n"
        f"<code>{html.escape(str(exc))}</code>"
    )


async def reply_long(message, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
    chunks = fmt.chunk_text(text)
    for index, chunk in enumerate(chunks):
        await message.reply_text(
            chunk,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard if index == len(chunks) - 1 else None,
        )


async def safe_edit(query, text: str, keyboard: InlineKeyboardMarkup | None = None) -> None:
    chunks = fmt.chunk_text(text)
    try:
        await query.edit_message_text(
            chunks[0],
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard if len(chunks) == 1 else None,
        )
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise
    for index, chunk in enumerate(chunks[1:], start=2):
        await query.message.reply_text(
            chunk,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard if index == len(chunks) else None,
        )


# --- логин -----------------------------------------------------------------

async def ask_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data["awaiting_login"] = True
    await _message(update).reply_text(LOGIN_PROMPT, parse_mode=ParseMode.HTML)


async def require_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> str | None:
    login = storage.get_login(update.effective_user.id)
    if login:
        return login
    await ask_login(update, context)
    return None


async def save_login(update: Update, context: ContextTypes.DEFAULT_TYPE, login: str) -> None:
    user = update.effective_user
    storage.set_login(user.id, login, user.username, user.full_name)
    for key in [key for key in _cache if key[0] == login]:
        _cache.pop(key, None)
    context.user_data.pop("awaiting_login", None)

    message = _message(update)
    await message.reply_text(
        f"✅ Логин сохранён: <code>{fmt.esc(login)}</code>",
        parse_mode=ParseMode.HTML,
    )

    await message.chat.send_action("typing")
    today = today_msk()
    try:
        lessons = await fetch_day(login, today)
    except ScheduleError as exc:
        await message.reply_text(error_text(exc), parse_mode=ParseMode.HTML)
        return
    await reply_long(message, fmt.format_day(today, lessons, today), main_keyboard())

    if not lessons:
        await warn_if_empty(message, login, today)


async def warn_if_empty(message, login: str, today: date) -> None:
    days = [today + timedelta(days=offset) for offset in range(7)]
    try:
        by_day = await client.get_days(login, days)
    except ScheduleError:
        return
    if not any(by_day.values()):
        await message.reply_text(
            "⚠️ На текущую неделю расписание тоже пустое. Если это не так — "
            "проверь логин командой <code>/login</code>.",
            parse_mode=ParseMode.HTML,
        )


# --- напоминания ------------------------------------------------------------

def adjust_last_sent(user_id: int, remind_time: str) -> None:
    """Не даём напоминанию сработать сразу после смены настроек.

    Если выбранное время уже прошло — считаем, что сегодня уже отправлено;
    если время ещё впереди — сбрасываем отметку, чтобы сегодня сработало.
    """
    now = datetime.now(MSK)
    if now.strftime("%H:%M") >= remind_time:
        storage.mark_reminder_sent(user_id, now.date().isoformat())
    else:
        storage.clear_reminder_sent(user_id)


async def check_reminders(app: Application) -> None:
    now = datetime.now(MSK)
    today = now.date()
    today_iso = today.isoformat()
    now_hm = now.strftime("%H:%M")

    for user_id, login, remind_time, last_sent in storage.iter_reminders():
        if last_sent == today_iso:
            continue
        if now_hm < remind_time:
            continue

        try:
            lessons = await fetch_day(login, today)
        except ScheduleError as exc:
            log.warning("Напоминание %s: не удалось получить расписание: %s", user_id, exc)
            continue

        try:
            await app.bot.send_message(
                user_id,
                "⏰ <b>Расписание на сегодня</b>\n\n"
                + fmt.format_day(today, lessons, today),
                parse_mode=ParseMode.HTML,
                reply_markup=main_keyboard(),
            )
        except Forbidden:
            log.info("Напоминание %s: пользователь заблокировал бота, выключаю", user_id)
            storage.set_reminder(user_id, enabled=False)
            continue
        except TelegramError as exc:
            log.warning("Напоминание %s: не отправлено: %s", user_id, exc)
            continue

        storage.mark_reminder_sent(user_id, today_iso)


async def reminder_loop(app: Application) -> None:
    log.info("Цикл напоминаний запущен (интервал %s с).", REMIND_CHECK_INTERVAL)
    while True:
        try:
            await check_reminders(app)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — цикл не должен падать
            log.warning("Ошибка в цикле напоминаний: %s", exc)
        await asyncio.sleep(REMIND_CHECK_INTERVAL)


# --- отправка расписания ----------------------------------------------------

async def send_day(update: Update, login: str, day: date) -> None:
    message = _message(update)
    await message.chat.send_action("typing")
    try:
        lessons = await fetch_day(login, day)
    except ScheduleError as exc:
        await message.reply_text(error_text(exc), parse_mode=ParseMode.HTML)
        return
    await reply_long(message, fmt.format_day(day, lessons, today_msk()), main_keyboard())


async def send_week(update: Update, login: str, monday: date) -> None:
    message = _message(update)
    await message.chat.send_action("typing")
    try:
        text = await load_week_text(login, monday)
    except ScheduleError as exc:
        await message.reply_text(error_text(exc), parse_mode=ParseMode.HTML)
        return
    await reply_long(message, text, week_keyboard(monday, today_msk()))


async def send_settings(update: Update, user_id: int) -> None:
    await _message(update).reply_text(
        settings_text(user_id),
        parse_mode=ParseMode.HTML,
        reply_markup=settings_keyboard(user_id),
    )


# --- команды ----------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    login = storage.get_login(update.effective_user.id)
    if login is None:
        await ask_login(update, context)
        return
    await update.message.reply_text(
        HELP_TEXT, parse_mode=ParseMode.HTML, reply_markup=main_keyboard()
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await cmd_start(update, context)


async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    login = await require_login(update, context)
    if login:
        await send_day(update, login, today_msk())


async def cmd_tomorrow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    login = await require_login(update, context)
    if login:
        await send_day(update, login, today_msk() + timedelta(days=1))


async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    login = await require_login(update, context)
    if not login:
        return
    monday = monday_of(today_msk())
    if context.args:
        arg = context.args[0].lower()
        if arg in ("next", "след", "следующая", "+1"):
            monday += timedelta(days=7)
        elif arg in ("prev", "прош", "предыдущая", "-1"):
            monday -= timedelta(days=7)
        else:
            parsed = parse_date(context.args[0])
            if parsed:
                monday = monday_of(parsed)
    await send_week(update, login, monday)


async def cmd_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text(
            "Укажи дату, например: <code>/date 2026-12-01</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    parsed = parse_date(context.args[0])
    if parsed is None:
        await update.message.reply_text(
            "Не понял дату 🤔 Используй формат <code>2026-12-01</code> "
            "или <code>01.12.2026</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    login = await require_login(update, context)
    if login:
        await send_day(update, login, parsed)


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.args:
        candidate = normalize_login(" ".join(context.args), loose=True)
        if candidate:
            await save_login(update, context, candidate)
        else:
            await update.message.reply_text(
                "Не похоже на логин 🤔 Он выглядит примерно так: "
                "<code>s26380066</code>. Попробуй ещё раз: "
                "<code>/login s26380066</code>",
                parse_mode=ParseMode.HTML,
            )
        return
    await ask_login(update, context)


async def cmd_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_settings(update, update.effective_user.id)


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (update.message.text or "").strip()
    if not text:
        return
    user_id = update.effective_user.id
    low = text.lower()

    # В группах бот молчит на посторонние сообщения; реагирует только на ввод логина.
    if not is_private(update):
        awaiting = bool(context.user_data.get("awaiting_login"))
        login = storage.get_login(user_id)
        candidate = normalize_login(text, loose=awaiting)
        if candidate and (awaiting or login is None):
            await save_login(update, context, candidate)
        return

    # Ожидаем время напоминания (после нажатия «Другое время»).
    if context.user_data.get("awaiting_remind_time"):
        parsed_time = parse_time(text)
        if parsed_time is None:
            await update.message.reply_text(
                "Не понял время 🤔 Пришли в формате <code>ЧЧ:ММ</code>, "
                "например <code>07:00</code>.",
                parse_mode=ParseMode.HTML,
                reply_markup=back_keyboard(),
            )
            return
        context.user_data.pop("awaiting_remind_time", None)
        storage.set_reminder(user_id, remind_time=parsed_time, enabled=True)
        adjust_last_sent(user_id, parsed_time)
        await update.message.reply_text(
            f"✅ Время напоминания: <b>{parsed_time}</b> (МСК).",
            parse_mode=ParseMode.HTML,
        )
        await send_settings(update, user_id)
        return

    intent = detect_intent(low)
    login = storage.get_login(user_id)

    if intent:
        if intent == "settings":
            await send_settings(update, user_id)
            return
        if login is None:
            await ask_login(update, context)
            return
        if intent == "week_next":
            await send_week(update, login, monday_of(today_msk()) + timedelta(days=7))
        elif intent == "week_prev":
            await send_week(update, login, monday_of(today_msk()) - timedelta(days=7))
        elif intent == "week":
            await send_week(update, login, monday_of(today_msk()))
        elif intent == "tomorrow":
            await send_day(update, login, today_msk() + timedelta(days=1))
        else:
            await send_day(update, login, today_msk())
        return

    awaiting = bool(context.user_data.get("awaiting_login"))
    candidate = normalize_login(text, loose=awaiting)
    if candidate and (awaiting or login is None):
        await save_login(update, context, candidate)
        return

    if awaiting:
        await ask_login(update, context)
        return

    await update.message.reply_text(
        "Не понял 🤔 Напиши «сегодня», «завтра», «следующая неделя», "
        "или открой /settings.",
        reply_markup=main_keyboard(),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user_id = update.effective_user.id

    # --- разделы, не требующие логина ---
    if data == "home":
        await safe_edit(query, HELP_TEXT, main_keyboard())
        return

    if data == "login":
        await ask_login(update, context)
        return

    if data == "settings":
        await safe_edit(query, settings_text(user_id), settings_keyboard(user_id))
        return

    if data == "r:time":
        await safe_edit(
            query,
            "⏰ <b>Время напоминания</b> (МСК)\n\n"
            "Выбери готовое или нажми «Другое время».",
            time_keyboard(user_id),
        )
        return

    if data.startswith("r:set:"):
        remind_time = data[len("r:set:"):]
        if parse_time(remind_time):
            storage.set_reminder(user_id, remind_time=remind_time, enabled=True)
            adjust_last_sent(user_id, remind_time)
            await safe_edit(query, settings_text(user_id), settings_keyboard(user_id))
        return

    if data == "r:custom":
        context.user_data["awaiting_remind_time"] = True
        await safe_edit(
            query,
            "✏️ Пришли время в формате <code>ЧЧ:ММ</code>, например <code>07:00</code>.",
            back_keyboard(),
        )
        return

    if data == "r:toggle":
        remind_time, enabled = reminder_state(user_id)
        storage.set_reminder(user_id, enabled=not enabled)
        if not enabled:  # включаем — чтобы не сработало мгновенно, если время прошло
            adjust_last_sent(user_id, remind_time)
        await safe_edit(query, settings_text(user_id), settings_keyboard(user_id))
        return

    # --- расписание (нужен логин) ---
    login = await require_login(update, context)
    if login is None:
        return

    today = today_msk()

    if data == "week":
        try:
            text = await load_week_text(login, monday_of(today))
        except ScheduleError as exc:
            text = error_text(exc)
        await safe_edit(query, text, week_keyboard(monday_of(today), today))
        return

    if data.startswith("w:"):
        target = parse_date(data[2:])
        monday = monday_of(target) if target else monday_of(today)
        try:
            text = await load_week_text(login, monday)
        except ScheduleError as exc:
            text = error_text(exc)
        await safe_edit(query, text, week_keyboard(monday, today))
        return

    if data.startswith("d:"):
        key = data[2:]
        day = today + timedelta(days=1) if key == "tomorrow" else today
        try:
            lessons = await fetch_day(login, day)
        except ScheduleError as exc:
            await safe_edit(query, error_text(exc))
            return
        await safe_edit(query, fmt.format_day(day, lessons, today), main_keyboard())


# --- жизненный цикл ---------------------------------------------------------

async def post_init(app: Application) -> None:
    global client
    client = ScheduleClient(
        timeout=config.REQUEST_TIMEOUT,
        max_conn=config.MAX_CONNECTIONS,
    )
    storage.init_db()
    app.bot_data["reminder_task"] = asyncio.create_task(reminder_loop(app))
    await app.bot.set_my_commands(
        [
            BotCommand("today", "Расписание на сегодня"),
            BotCommand("tomorrow", "Расписание на завтра"),
            BotCommand("week", "Расписание на неделю (стрелки для листания)"),
            BotCommand("date", "Расписание на дату: /date 2026-12-01"),
            BotCommand("settings", "Логин и напоминание"),
            BotCommand("help", "Помощь"),
        ]
    )
    log.info("Готов: клиент расписания создан, команды установлены.")


async def post_shutdown(app: Application) -> None:
    task = app.bot_data.get("reminder_task")
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    if client is not None:
        await client.close()
    storage.close()


def build_application() -> Application:
    application = (
        Application.builder()
        .token(config.BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("today", cmd_today))
    application.add_handler(CommandHandler("tomorrow", cmd_tomorrow))
    application.add_handler(CommandHandler("week", cmd_week))
    application.add_handler(CommandHandler("date", cmd_date))
    application.add_handler(CommandHandler("login", cmd_login))
    application.add_handler(CommandHandler("settings", cmd_settings))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return application


def main() -> None:
    config.validate()
    application = build_application()
    log.info("Запускаю бота…")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
