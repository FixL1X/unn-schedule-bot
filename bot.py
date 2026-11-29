"""Telegram-бот: расписание с rasp.unn.ru.

Мульти-пользовательский: у каждого участника свой логин на сайте.
Логин спрашивается один раз, хранится в SQLite (storage.py).
"""
from __future__ import annotations

import html
import logging
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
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

client: ScheduleClient | None = None

# Кэш расписания: (login, date) -> (время_получения, занятия)
_cache: dict[tuple[str, date], tuple[float, list[Lesson]]] = {}
CACHE_TTL = 600  # секунд

LOGIN_LOOSE = re.compile(r"^[A-Za-zА-Яа-я0-9_.\-]{3,20}$")
LOGIN_STRICT = re.compile(r"^[sS]\d{6,12}$")

HELP_TEXT = (
    "👋 <b>Бот расписания УНН</b>\n\n"
    "Показываю расписание с сайта rasp.unn.ru по твоему логину.\n\n"
    "<b>Команды</b>\n"
    "/today — на сегодня\n"
    "/tomorrow — на завтра\n"
    "/week — на текущую неделю\n"
    "/date 2026-12-01 — на конкретную дату\n"
    "/login s26380066 — задать или сменить логин\n"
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


def is_private(update: Update) -> bool:
    return update.effective_chat is not None and update.effective_chat.type == "private"


def _message(update: Update):
    """Сообщение, в которое можно отвечать (из команды или из нажатия кнопки)."""
    if update.callback_query is not None:
        return update.callback_query.message
    return update.effective_message


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📅 Сегодня", callback_data="d:today"),
                InlineKeyboardButton("➡️ Завтра", callback_data="d:tomorrow"),
            ],
            [
                InlineKeyboardButton("🗓 Неделя", callback_data="week"),
                InlineKeyboardButton("🔑 Логин", callback_data="login"),
            ],
        ]
    )


def parse_date(raw: str) -> date | None:
    raw = raw.strip()
    for pattern in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y.%m.%d"):
        try:
            return datetime.strptime(raw, pattern).date()
        except ValueError:
            continue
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
    if "завтра" in low or low == "tomorrow":
        return "tomorrow"
    if "недел" in low or low == "week":
        return "week"
    if "сегодня" in low or low == "today":
        return "today"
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


async def load_week_text(login: str) -> str:
    today = today_msk()
    monday = today - timedelta(days=today.weekday())
    days = [monday + timedelta(days=offset) for offset in range(7)]
    by_day = await client.get_days(login, days)
    return fmt.format_week(monday, by_day, today)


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


async def send_week(update: Update, login: str) -> None:
    message = _message(update)
    await message.chat.send_action("typing")
    try:
        text = await load_week_text(login)
    except ScheduleError as exc:
        await message.reply_text(error_text(exc), parse_mode=ParseMode.HTML)
        return
    await reply_long(message, text, main_keyboard())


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
    if login:
        await send_week(update, login)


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

    intent = detect_intent(low)
    login = storage.get_login(user_id)

    if intent:
        if login is None:
            await ask_login(update, context)
            return
        if intent == "week":
            await send_week(update, login)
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
        "Не понял 🤔 Напиши «сегодня», «завтра», «неделя», "
        "или используй /date 2026-12-01.",
        reply_markup=main_keyboard(),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data or ""

    if data == "login":
        await ask_login(update, context)
        return

    login = await require_login(update, context)
    if login is None:
        return

    today = today_msk()
    if data == "week":
        try:
            text = await load_week_text(login)
        except ScheduleError as exc:
            text = error_text(exc)
        await safe_edit(query, text, main_keyboard())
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
    await app.bot.set_my_commands(
        [
            BotCommand("today", "Расписание на сегодня"),
            BotCommand("tomorrow", "Расписание на завтра"),
            BotCommand("week", "Расписание на текущую неделю"),
            BotCommand("date", "Расписание на дату: /date 2026-12-01"),
            BotCommand("login", "Задать или сменить свой логин"),
            BotCommand("help", "Помощь"),
        ]
    )
    log.info("Готов: клиент расписания создан, команды установлены.")


async def post_shutdown(app: Application) -> None:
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
