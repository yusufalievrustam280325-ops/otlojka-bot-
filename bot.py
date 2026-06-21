import logging
import os
import re
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN не задан в переменных окружения Railway!")

# ─── База данных (в памяти) ───────────────────────────────────────────────────
# tasks[user_id] = [ {id, text, remind_at, done} ]
tasks: dict[str, list] = {}
# Состояние диалога пользователя
state: dict[str, dict] = {}
# Планировщик напоминаний
scheduler = AsyncIOScheduler()


# ─── Вспомогательные функции ─────────────────────────────────────────────────

def get_tasks(uid: str) -> list:
    return tasks.get(uid, [])


def save_task(uid: str, task: dict):
    tasks.setdefault(uid, [])
    tasks[uid].append(task)


def next_id(uid: str) -> int:
    existing = get_tasks(uid)
    return max((t["id"] for t in existing), default=0) + 1


def parse_remind(text: str) -> datetime | None:
    """
    Поддерживаемые форматы:
      через 30м / через 2ч / через 1д
      25.06 18:00
      25.06.2026 18:00
      25.06
    """
    text = text.strip().lower()
    now = datetime.now()

    # "через Xм/ч/д"
    m = re.match(r"через\s+(\d+)\s*([мчд])", text)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"м": timedelta(minutes=n), "ч": timedelta(hours=n), "д": timedelta(days=n)}[unit]
        return now + delta

    # Форматы дат
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m %H:%M", "%d.%m.%Y", "%d.%m"):
        try:
            dt = datetime.strptime(text, fmt)
            if "%Y" not in fmt:
                dt = dt.replace(year=now.year)
            if "%H" not in fmt:
                dt = dt.replace(hour=9, minute=0)
            if dt < now:
                dt = dt.replace(year=dt.year + 1)
            return dt
        except ValueError:
            continue
    return None


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Добавить задачу", callback_data="add")],
        [InlineKeyboardButton("📋 Мои задачи", callback_data="list")],
        [InlineKeyboardButton("✅ Выполненные", callback_data="done_list")],
    ])


def tasks_kb(uid: str, show_done=False) -> InlineKeyboardMarkup:
    rows = []
    for t in get_tasks(uid):
        if t["done"] != show_done:
            continue
        label = ("✅ " if t["done"] else "⏰ ") + t["text"][:30]
        rows.append([InlineKeyboardButton(label, callback_data=f"view_{t['id']}")])
    rows.append([InlineKeyboardButton("« Назад", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


def task_detail_kb(task_id: int, done: bool) -> InlineKeyboardMarkup:
    rows = []
    if not done:
        rows.append([InlineKeyboardButton("✅ Выполнено", callback_data=f"mark_{task_id}")])
        rows.append([InlineKeyboardButton("🗑 Удалить", callback_data=f"del_{task_id}")])
    else:
        rows.append([InlineKeyboardButton("🗑 Удалить", callback_data=f"del_{task_id}")])
    rows.append([InlineKeyboardButton("« Назад к списку", callback_data="list")])
    return InlineKeyboardMarkup(rows)


# ─── Отправка напоминания ─────────────────────────────────────────────────────

async def fire_reminder(bot, uid: str, task_id: int):
    for t in get_tasks(uid):
        if t["id"] == task_id and not t["done"]:
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Выполнено", callback_data=f"mark_{task_id}")],
                [InlineKeyboardButton("⏰ Отложить на 1ч", callback_data=f"snooze_{task_id}")],
            ])
            await bot.send_message(
                chat_id=int(uid),
                text=f"🔔 *Напоминание!*\n\n📌 {t['text']}",
                parse_mode="Markdown",
                reply_markup=kb,
            )
            break


def schedule_reminder(bot, uid: str, task_id: int, remind_at: datetime):
    job_id = f"r_{uid}_{task_id}"
    scheduler.add_job(
        fire_reminder,
        "date",
        run_date=remind_at,
        args=[bot, uid, task_id],
        id=job_id,
        replace_existing=True,
    )


# ─── Хендлеры ─────────────────────────────────────────────────────────────────

async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обрабатывает текстовые сообщения в зависимости от состояния пользователя."""
    uid = str(update.effective_user.id)
    text = update.message.text.strip()
    s = state.get(uid, {})

    if s.get("step") == "wait_text":
        state[uid] = {"step": "wait_date", "text": text}
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("через 30м", callback_data="quick_30м"),
             InlineKeyboardButton("через 1ч", callback_data="quick_1ч")],
            [InlineKeyboardButton("через 3ч", callback_data="quick_3ч"),
             InlineKeyboardButton("через 1д", callback_data="quick_1д")],
            [InlineKeyboardButton("❌ Отмена", callback_data="menu")],
        ])
        await update.message.reply_text(
            "⏰ *Когда напомнить?*\n\n"
            "Выбери быстрый вариант или напиши вручную:\n"
            "• `через 2ч` — через 2 часа\n"
            "• `через 30м` — через 30 минут\n"
            "• `25.06 18:00` — конкретная дата\n"
            "• `25.06` — дата, время 9:00",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        return

    if s.get("step") == "wait_date":
        remind_at = parse_remind(text)
        if not remind_at:
            await update.message.reply_text(
                "❌ Не понял формат. Попробуй: `через 2ч`, `25.06 18:00`",
                parse_mode="Markdown"
            )
            return
        await _create_task(update.message.reply_text, context.bot, uid, s["text"], remind_at)
        return

    # Если нет активного диалога — показываем меню
    await update.message.reply_text(
        "👋 Привет! Я твой задачник-напоминалка.",
        reply_markup=main_menu_kb()
    )


async def _create_task(reply_fn, bot, uid: str, text: str, remind_at: datetime):
    tid = next_id(uid)
    task = {"id": tid, "text": text, "remind_at": remind_at.strftime("%d.%m.%Y %H:%M"), "done": False}
    save_task(uid, task)
    schedule_reminder(bot, uid, tid, remind_at)
    state.pop(uid, None)

    await reply_fn(
        f"✅ *Задача добавлена!*\n\n"
        f"📌 {text}\n"
        f"🔔 Напомню: {remind_at.strftime('%d.%m.%Y в %H:%M')}",
        parse_mode="Markdown",
        reply_markup=main_menu_kb(),
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = str(update.effective_user.id)
    data = q.data

    # ── Главное меню ──
    if data == "menu":
        state.pop(uid, None)
        await q.edit_message_text("🏠 Главное меню", reply_markup=main_menu_kb())

    # ── Начало добавления задачи ──
    elif data == "add":
        state[uid] = {"step": "wait_text"}
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data="menu")]])
        await q.edit_message_text(
            "📝 *Напиши текст задачи или напоминания:*",
            parse_mode="Markdown",
            reply_markup=kb,
        )

    # ── Быстрый выбор времени ──
    elif data.startswith("quick_"):
        s = state.get(uid, {})
        if s.get("step") != "wait_date":
            await q.edit_message_text("❌ Начни заново", reply_markup=main_menu_kb())
            return
        remind_str = data.replace("quick_", "через ")
        remind_at = parse_remind(remind_str)
        if not remind_at:
            await q.edit_message_text("❌ Ошибка времени", reply_markup=main_menu_kb())
            return
        await _create_task(q.edit_message_text, context.bot, uid, s["text"], remind_at)

    # ── Список активных задач ──
    elif data == "list":
        active = [t for t in get_tasks(uid) if not t["done"]]
        if not active:
            await q.edit_message_text(
                "📭 Нет активных задач.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ Добавить", callback_data="add")],
                    [InlineKeyboardButton("« Меню", callback_data="menu")],
                ])
            )
            return
        await q.edit_message_text(
            f"📋 *Активные задачи ({len(active)}):*\nВыбери задачу:",
            parse_mode="Markdown",
            reply_markup=tasks_kb(uid, show_done=False),
        )

    # ── Список выполненных ──
    elif data == "done_list":
        done = [t for t in get_tasks(uid) if t["done"]]
        if not done:
            await q.edit_message_text(
                "📭 Нет выполненных задач.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("« Меню", callback_data="menu")]])
            )
            return
        await q.edit_message_text(
            f"✅ *Выполненные ({len(done)}):*",
            parse_mode="Markdown",
            reply_markup=tasks_kb(uid, show_done=True),
        )

    # ── Просмотр задачи ──
    elif data.startswith("view_"):
        tid = int(data.split("_")[1])
        for t in get_tasks(uid):
            if t["id"] == tid:
                status = "✅ Выполнено" if t["done"] else "⏳ Активна"
                await q.edit_message_text(
                    f"📌 *{t['text']}*\n\n"
                    f"🔔 Напоминание: {t['remind_at']}\n"
                    f"Статус: {status}",
                    parse_mode="Markdown",
                    reply_markup=task_detail_kb(tid, t["done"]),
                )
                return

    # ── Отметить выполненной ──
    elif data.startswith("mark_"):
        tid = int(data.split("_")[1])
        for t in get_tasks(uid):
            if t["id"] == tid:
                t["done"] = True
                try:
                    scheduler.remove_job(f"r_{uid}_{tid}")
                except Exception:
                    pass
                await q.edit_message_text(
                    f"✅ *Выполнено!*\n\n📌 {t['text']}",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("« К задачам", callback_data="list")],
                        [InlineKeyboardButton("🏠 Меню", callback_data="menu")],
                    ])
                )
                return

    # ── Удалить задачу ──
    elif data.startswith("del_"):
        tid = int(data.split("_")[1])
        user_tasks = get_tasks(uid)
        for t in user_tasks:
            if t["id"] == tid:
                user_tasks.remove(t)
                try:
                    scheduler.remove_job(f"r_{uid}_{tid}")
                except Exception:
                    pass
                await q.edit_message_text(
                    f"🗑 Задача удалена.",
                    reply_markup=main_menu_kb(),
                )
                return

    # ── Отложить напоминание на 1ч ──
    elif data.startswith("snooze_"):
        tid = int(data.split("_")[1])
        for t in get_tasks(uid):
            if t["id"] == tid and not t["done"]:
                new_time = datetime.now() + timedelta(hours=1)
                t["remind_at"] = new_time.strftime("%d.%m.%Y %H:%M")
                schedule_reminder(context.bot, uid, tid, new_time)
                await q.edit_message_text(
                    f"⏰ Напомню через 1 час!\n\n📌 {t['text']}",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("« К задачам", callback_data="list")]
                    ])
                )
                return


# ─── Запуск ───────────────────────────────────────────────────────────────────

def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    app.add_handler(CallbackQueryHandler(on_callback))

    scheduler.start()
    logger.info("✅ Бот-задачник запущен!")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
