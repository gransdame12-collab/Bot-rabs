# -*- coding: utf-8 -*-
"""
Бот семейной группы (Родина RP).
Меню с кнопками, МП (только для админов), личные карточки,
система ЗП (1 балл = 50 000 игровых рублей) и вывод с подтверждением лидера.

Установка и запуск:
    pip install "python-telegram-bot[job-queue]"
    python bot.py
"""

import logging
import re
import sqlite3
import datetime as dt
from collections import defaultdict, deque

from telegram import Update, ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import Forbidden
from telegram.ext import (ApplicationBuilder, CommandHandler, MessageHandler,
                          CallbackQueryHandler, ChatMemberHandler,
                          ContextTypes, filters)

# ==================== НАСТРОЙКИ ====================
TOKEN = "9290386868:AAFB1c_pcO4TIWIK1EnLebzuZqdqs8W8FDA"   # токен от @BotFather
LEADER_ID = 7305669560                         # твой Telegram ID (узнать: /id у своего бота)

RUB_PER_POINT = 50_000      # 1 балл = 50 000 игровых рублей
MIN_WITHDRAW = 500_000      # минимальная сумма вывода
WARN_LIMIT = 3              # предупреждений до автобана
FLOOD_LIMIT = 5             # сообщений...
FLOOD_WINDOW = 10           # ...за 10 секунд = флуд
FLOOD_MUTE_MIN = 5          # мут за флуд, минут
RANKS = ["Стажёр", "Боец", "Старший боец", "Зам. лидера", "Лидер"]

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("family-bot")

# ==================== БАЗА ДАННЫХ ====================
db = sqlite3.connect("family_bot.db", check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL")
db.executescript("""
CREATE TABLE IF NOT EXISTS members(
    user_id  INTEGER NOT NULL,
    chat_id  INTEGER NOT NULL,
    name     TEXT DEFAULT '',
    username TEXT DEFAULT '',
    rank     TEXT DEFAULT 'Стажёр',
    points   INTEGER DEFAULT 0,
    balance  INTEGER DEFAULT 0,
    messages INTEGER DEFAULT 0,
    PRIMARY KEY (user_id, chat_id)
);
CREATE TABLE IF NOT EXISTS warns(
    user_id INTEGER, chat_id INTEGER, reason TEXT, date TEXT
);
CREATE TABLE IF NOT EXISTS mp(
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER,
    number  INTEGER,
    title   TEXT,
    time    TEXT,
    place   TEXT,
    reward  TEXT,
    message_id INTEGER
);
CREATE TABLE IF NOT EXISTS mp_go(
    mp_id INTEGER, user_id INTEGER, PRIMARY KEY (mp_id, user_id)
);
CREATE TABLE IF NOT EXISTS withdrawals(
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    chat_id INTEGER,
    amount  INTEGER,
    status  TEXT DEFAULT 'pending',
    created TEXT
);
""")
db.commit()

# состояние пошаговых диалогов (добавление МП, вывод ЗП)
flows = {}
# журнал сообщений для антиспама
flood_log = defaultdict(deque)


# ==================== ВСПОМОГАТЕЛЬНОЕ ====================
def money(n: int) -> str:
    return f"{n:,}".replace(",", ".") + "р"


def ensure_member(user_id: int, chat_id: int, username: str = ""):
    db.execute("INSERT OR IGNORE INTO members(user_id, chat_id) VALUES (?, ?)",
               (user_id, chat_id))
    if username:
        db.execute("UPDATE members SET username=? WHERE user_id=? AND chat_id=? AND username=''",
                   (username, user_id, chat_id))
    db.commit()


def get_member(user_id: int, chat_id: int):
    ensure_member(user_id, chat_id)
    return db.execute("SELECT * FROM members WHERE user_id=? AND chat_id=?",
                      (user_id, chat_id)).fetchone()


def family_chat_id():
    """ID семейной группы, если она известна боту одна."""
    rows = db.execute("SELECT DISTINCT chat_id FROM members").fetchall()
    return rows[0][0] if len(rows) == 1 else None


def display_name(row) -> str:
    return row[2] or ("@" + row[3] if row[3] else "Без имени")


async def is_admin(update: Update) -> bool:
    user = update.effective_user
    if user is None:
        return False
    if user.id == LEADER_ID:
        return True
    try:
        m = await update.effective_chat.get_member(user.id)
        return m.status in ("administrator", "creator")
    except Exception:
        return False


async def resolve_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Цель команды: ответом на сообщение, @упоминанием или по имени из карточки.
    Возвращает (user_id, mention_html, user) или (None, None, None)."""
    msg = update.effective_message
    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        return u.id, u.mention_html(), u
    if context.args:
        first = context.args[0]
        if first.startswith("@"):
            try:
                m = await update.effective_chat.get_member(first)
                u = m.user
                return u.id, u.mention_html(), u
            except Exception:
                pass
        key = first.lstrip("@").lower()
        rows = db.execute(
            "SELECT user_id, name, username FROM members WHERE chat_id=? AND "
            "(lower(name) LIKE ? OR lower(username) LIKE ?)",
            (update.effective_chat.id, f"%{key}%", f"%{key}%")).fetchall()
        if len(rows) == 1:
            uid, name, uname = rows[0]
            who = name or ("@" + uname if uname else "игрок")
            return uid, f"<b>{who}</b>", None
        if len(rows) > 1:
            await msg.reply_text("Нашёл несколько игроков с похожим именем, уточни: " +
                                 ", ".join(r[1] or "@" + r[2] for r in rows))
            return None, None, None
    await msg.reply_text("Укажи игрока: ответом на его сообщение, через @ник или по имени из карточки.")
    return None, None, None


async def notify(bot, user_id: int, text: str, kb=None):
    try:
        await bot.send_message(user_id, text, parse_mode="Markdown", reply_markup=kb)
        return True
    except Exception:
        return False


# ==================== МЕНЮ ====================
def build_menu(is_adm: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("🪪 Моя карточка", callback_data="card"),
         InlineKeyboardButton("💰 Мой баланс", callback_data="balance")],
        [InlineKeyboardButton("🏧 Вывод ЗП", callback_data="withdraw"),
         InlineKeyboardButton("📋 Список МП", callback_data="events")],
        [InlineKeyboardButton("📜 Правила", callback_data="rules"),
         InlineKeyboardButton("👨‍👩‍👧‍👦 Состав семьи", callback_data="family")],
    ]
    if is_adm:
        rows.append([InlineKeyboardButton("➕ Добавить МП", callback_data="mp_add"),
                     InlineKeyboardButton("🗑 Удалить МП", callback_data="mp_del")])
        rows.append([InlineKeyboardButton("✏️ Изменить МП", callback_data="mp_edit"),
                     InlineKeyboardButton("🎖 Ранг игроку", callback_data="hint_rank")])
        rows.append([InlineKeyboardButton("🎖 Выдать ЗП", callback_data="hint_zp"),
                     InlineKeyboardButton("🏠 Главное меню", callback_data="back")])
    else:
        rows.append([InlineKeyboardButton("🏠 Главное меню", callback_data="back")])
    return InlineKeyboardMarkup(rows)


MENU_TEXT = "🎮 *Главное меню*\n\nВыбери раздел — или смотри все команды в /help."


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_adm = await is_admin(update)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(
            MENU_TEXT, reply_markup=build_menu(is_adm), parse_mode="Markdown")
    else:
        await update.effective_message.reply_text(
            MENU_TEXT, reply_markup=build_menu(is_adm), parse_mode="Markdown")


# ==================== МП (только для админов) ====================
MP_STEPS = ["title", "time", "place", "reward"]
MP_PROMPTS = {
    "title": "1/4 — Название МП? (например: Эйр Дроп)\n\nОтмена: /cancel",
    "time": "2/4 — Время начала? (например: 23:24 или 25.12 21:00)\n\nОтмена: /cancel",
    "place": "3/4 — Место сбора и время сбора? (например: Семейная кв в 23:00)\n\nОтмена: /cancel",
    "reward": "4/4 — Награда? (например: 3.000.000р)\n\nОтмена: /cancel",
}


def parse_mp_time(s: str):
    s = s.strip()
    for fmt in ("%d.%m.%Y %H:%M", "%d.%m %H:%M", "%H:%M"):
        try:
            t = dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
        if "%d" not in fmt:
            now = dt.datetime.now()
            t = t.replace(year=now.year, month=now.month, day=now.day)
            if t < now:
                t += dt.timedelta(days=1)
        return t
    return None


def mp_row_text(row, gone: int = None) -> str:
    _id, num, title, tm, place, reward = row
    who = f"👥 Идут: {gone} чел." if gone else "👥 Идут: пока никто"
    return (f"🪂 *{title.upper()} — МП №{num}*\n"
            f"⏰ Начало: {tm}\n"
            f"📍 Сбор: {place}\n"
            f"💰 Награда: {reward}\n\n{who}")


def get_mp(mp_id: int):
    return db.execute("SELECT id, number, title, time, place, reward FROM mp WHERE id=?",
                      (mp_id,)).fetchone()


async def publish_mp(bot, chat_id: int, mp_id: int):
    row = get_mp(mp_id)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("➕ Я иду", callback_data=f"go:{mp_id}")]])
    try:
        if row[6]:
            await bot.edit_message_text(mp_row_text(row), chat_id=chat_id,
                                        message_id=row[6], parse_mode="Markdown", reply_markup=kb)
            return
    except Exception:
        pass
    msg = await bot.send_message(chat_id, mp_row_text(row), parse_mode="Markdown", reply_markup=kb)
    db.execute("UPDATE mp SET message_id=? WHERE id=?", (msg.message_id, mp_id))
    db.commit()


def schedule_reminder(app, chat_id: int, mp_id: int, time_str: str):
    if not app.job_queue:
        return
    start = parse_mp_time(time_str)
    if not start:
        return
    when = start - dt.timedelta(hours=1)
    if when > dt.datetime.now():
        app.job_queue.run_once(mp_reminder, when,
                               data={"mp_id": mp_id, "chat_id": chat_id})


async def mp_reminder(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    row = get_mp(data["mp_id"])
    if not row:
        return
    count = db.execute("SELECT COUNT(*) FROM mp_go WHERE mp_id=?",
                       (row[0],)).fetchone()[0]
    try:
        await context.bot.send_message(
            data["chat_id"],
            f"⏰ Через час начинается МП №{row[1]} — «{row[2]}»!\n"
            f"📍 Сбор: {row[4]}. Уже идут: {count} чел.")
    except Exception:
        pass


async def handle_mp_flow(update, context, flow, text):
    msg = update.effective_message
    step = flow["step"]
    if step == "preview":
        await msg.reply_text("Идёт предпросмотр — нажми кнопку под сообщением или /cancel.")
        return
    flow["data"][step] = text
    idx = MP_STEPS.index(step)
    if idx + 1 < len(MP_STEPS):
        flow["step"] = MP_STEPS[idx + 1]
        await msg.reply_text(MP_PROMPTS[flow["step"]])
        return
    # предпросмотр
    d = flow["data"]
    row = (0, "(предпросмотр)", d["title"], d["time"], d["place"], d["reward"])
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Опубликовать", callback_data="mp_publish"),
         InlineKeyboardButton("✏️ Исправить", callback_data="mp_restart")],
        [InlineKeyboardButton("❌ Отмена", callback_data="cancel_flow")],
    ])
    await msg.reply_text("🔍 *Предпросмотр МП:*\n\n" + mp_row_text(row),
                         parse_mode="Markdown", reply_markup=kb)


def events_text(chat_id: int) -> str:
    rows = db.execute("SELECT id, number, title, time, place, reward FROM mp "
                      "WHERE chat_id=? ORDER BY number DESC", (chat_id,)).fetchall()
    if not rows:
        return "📭 Активных МП нет. Ждём объявлений от лидера!"
    lines = ["📋 *Список МП:*\n"]
    for r in rows:
        lines.append(f"• МП №{r[1]} — *{r[2]}*\n"
                     f"  ⏰ {r[3]} · 📍 {r[4]} · 💰 {r[5]}")
    return "\n".join(lines)


async def events_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id if update.effective_chat.type != "private" else family_chat_id()
    if chat_id is None:
        await update.effective_message.reply_text("Открой эту команду в семейной группе.")
        return
    await update.effective_message.reply_text(events_text(chat_id), parse_mode="Markdown")


# ==================== КАРТОЧКИ, РАНГИ, ЗП ====================
async def show_card(update, context, user_id: int, chat_id: int, mention: str = None):
    row = get_member(user_id, chat_id)
    name = mention or (row[2] or ("@" + row[3] if row[3] else "Без имени"))
    text = (f"🪪 *Карточка игрока*\n\n"
            f"👤 Имя: {name}\n"
            f"🎖 Ранг в семье: {row[4]}\n"
            f"📱 Активность: {row[7]} сообщ.\n"
            f"🎯 Баллы: {row[5]}\n"
            f"💰 Баланс: {money(row[6])}")
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, parse_mode="Markdown",
                                                      reply_markup=build_menu(False))
    else:
        await update.effective_message.reply_text(text, parse_mode="Markdown")


async def card_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id if update.effective_chat.type != "private" else family_chat_id()
    if chat_id is None:
        await update.effective_message.reply_text("Напиши /card в семейной группе, чтобы я понял, о какой семье речь.")
        return
    await show_card(update, context, user.id, chat_id)


async def balance_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = update.effective_chat.id if update.effective_chat.type != "private" else family_chat_id()
    if chat_id is None:
        await update.effective_message.reply_text("Напиши /balance в семейной группе.")
        return
    row = get_member(user.id, chat_id)
    await update.effective_message.reply_text(
        f"💰 *Баланс:* {money(row[6])}\n🎯 Баллов: {row[5]}\n\n"
        f"Вывод от {money(MIN_WITHDRAW)}: кнопка «🏧 Вывод ЗП» в /menu.",
        parse_mode="Markdown")


async def name_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id if update.effective_chat.type != "private" else family_chat_id()
    if chat_id is None:
        await update.effective_message.reply_text("Задай имя в семейной группе.")
        return
    if not context.args:
        await update.effective_message.reply_text("Использование: /name Rodion Yanekin")
        return
    name = " ".join(context.args)
    ensure_member(update.effective_user.id, chat_id, update.effective_user.username or "")
    db.execute("UPDATE members SET name=? WHERE user_id=? AND chat_id=?",
               (name, update.effective_user.id, chat_id))
    db.commit()
    await update.effective_message.reply_text(f"✅ Имя сохранено: *{name}*", parse_mode="Markdown")


async def rank_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    if len(context.args) < 2:
        await update.effective_message.reply_text(
            "Использование: /rank @игрок Ранг\n"
            "Ранги: " + " → ".join(RANKS))
        return
    target = context.args[0]
    context.args = context.args[1:]
    uid, mention, _ = await resolve_target(update, context)
    if uid is None:
        return
    rank = " ".join(context.args)
    ensure_member(uid, update.effective_chat.id)
    db.execute("UPDATE members SET rank=? WHERE user_id=? AND chat_id=?",
               (rank, uid, update.effective_chat.id))
    db.commit()
    await update.effective_message.reply_text(f"🎖 {mention} теперь *{rank}*.", parse_mode="HTML")
    await notify(context.bot, uid, f"🎖 Твой новый ранг в семье: *{rank}*.")


async def zp_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    if len(context.args) < 2 or not context.args[-1].isdigit():
        await update.effective_message.reply_text("Использование: /zp имя_из_карточки балл (от 1 до 10)")
        return
    points = int(context.args[-1])
    if not 1 <= points <= 10:
        await update.effective_message.reply_text("Балл — число от 1 до 10.")
        return
    rest = context.args[:-1]
    if rest and rest[0].startswith("@"):
        uid, mention, _ = await resolve_target(update, context)
        if uid is None:
            return
    else:
        key = " ".join(rest).lower()
        rows = db.execute("SELECT user_id, name, username FROM members WHERE chat_id=? AND lower(name) LIKE ?",
                          (update.effective_chat.id, f"%{key}%")).fetchall()
        if len(rows) != 1:
            await update.effective_message.reply_text("Игрок не найден или найден неоднозначно. Используй @ник или точное имя.")
            return
        uid = rows[0][0]
        mention = f"<b>{rows[0][1] or '@' + rows[0][2]}</b>"
    ensure_member(uid, update.effective_chat.id)
    row = get_member(uid, update.effective_chat.id)
    new_points = row[5] + points
    new_balance = row[6] + points * RUB_PER_POINT
    db.execute("UPDATE members SET points=?, balance=? WHERE user_id=? AND chat_id=?",
               (new_points, new_balance, uid, update.effective_chat.id))
    db.commit()
    amount = points * RUB_PER_POINT
    ok = await notify(context.bot, uid,
                      f"🎖 Ты получил *{points}* балл(ов) за выполнение заданий — *{money(amount)}*.\n"
                      f"💰 Баланс: {money(new_balance)}.")
    await update.effective_message.reply_text(
        f"✅ {mention}: +{points} балл(ов) = *{money(amount)}*."
        + ("" if ok else "\n(он получит уведомление, когда напишет боту в ЛС)"),
        parse_mode="HTML")


# ==================== ВЫВОД ЗП ====================
async def start_withdraw(update, context, chat_id: int):
    user = update.effective_user
    row = get_member(user.id, chat_id)
    flows[user.id] = {"type": "wd", "step": "amount", "chat_id": chat_id}
    text = (f"🏧 *Вывод ЗП*\n\n"
            f"💰 Баланс: {money(row[6])}\n"
            f"Минимальная сумма: {money(MIN_WITHDRAW)}.\n\n"
            f"Напиши сумму вывода цифрами, например: 500000\n\nОтмена: /cancel")
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, parse_mode="Markdown")
    else:
        await update.effective_message.reply_text(text, parse_mode="Markdown")


async def handle_wd_flow(update, context, flow, text):
    msg = update.effective_message
    user = update.effective_user
    digits = re.sub(r"[^\d]", "", text)
    if not digits:
        await msg.reply_text("Напиши сумму цифрами, например: 500000")
        return
    amount = int(digits)
    chat_id = flow["chat_id"]
    row = get_member(user.id, chat_id)
    if amount < MIN_WITHDRAW:
        await msg.reply_text(f"Минимальная сумма вывода — {money(MIN_WITHDRAW)}.")
        return
    if amount > row[6]:
        await msg.reply_text(f"На балансе только {money(row[6])}.")
        return
    now_iso = dt.datetime.now().isoformat(timespec="seconds")
    db.execute("INSERT INTO withdrawals(user_id, chat_id, amount, created) VALUES (?,?,?,?)",
               (user.id, chat_id, amount, now_iso))
    wid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
    db.commit()
    flows.pop(user.id, None)
    await msg.reply_text("📨 Заявка на вывод отправлена на обработку. Ожидай ответа лидера.")
    name = row[2] or ("@" + row[3] if row[3] else str(user.id))
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Подтвердить", callback_data=f"wd_ok:{wid}"),
        InlineKeyboardButton("❌ Отказ", callback_data=f"wd_no:{wid}"),
    ]])
    await notify(context.bot, LEADER_ID,
                 f"💳 *Заявка на вывод*\n\n"
                 f"👤 Игрок: *{name}*\n"
                 f"💰 Сумма: *{money(amount)}* игровой валюты\n"
                 f"🏦 Баланс после вывода: {money(row[6] - amount)}\n\n"
                 f"Нажми кнопку для решения по заявке №{wid}.", kb)


async def withdraw_decision(update, context, wid: int, approved: bool):
    q = update.callback_query
    if update.effective_user.id != LEADER_ID:
        await q.answer("Решение принимает только лидер.", show_alert=True)
        return
    row = db.execute("SELECT user_id, chat_id, amount, status FROM withdrawals WHERE id=?",
                     (wid,)).fetchone()
    if not row or row[3] != "pending":
        await q.answer("Заявка уже обработана.", show_alert=True)
        return
    if approved:
        db.execute("UPDATE withdrawals SET status='approved' WHERE id=?", (wid,))
        db.execute("UPDATE members SET balance = balance - ? WHERE user_id=? AND chat_id=?",
                   (row[2], row[0], row[1]))
        db.commit()
        await q.edit_message_text(q.message.text + f"\n\n✅ Подтверждено лидером.")
        await notify(context.bot, row[0],
                     "✅ *Ваш вывод подтверждён.*\nЗайдите в игру для получения денег. "
                     f"Сумма: {money(row[2])}.")
    else:
        db.execute("UPDATE withdrawals SET status='rejected' WHERE id=?", (wid,))
        db.commit()
        await q.edit_message_text(q.message.text + f"\n\n❌ Отменено лидером.")
        await notify(context.bot, row[0],
                     "❌ *Вывод отменён.*\nНапишите лидеру, чтобы узнать причину. "
                     "Деньги остались на вашем балансе.")


# ==================== АДМИН-КОМАНДЫ ====================
async def mute_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    minutes = 10
    if len(context.args) > 1 and context.args[1].isdigit():
        minutes = int(context.args[1])
        context.args = context.args[:1]
    uid, mention, _ = await resolve_target(update, context)
    if uid is None:
        return
    until = dt.datetime.now() + dt.timedelta(minutes=minutes)
    await update.effective_chat.restrict_chat_member(uid, ChatPermissions(), until_date=until)
    await update.effective_message.reply_text(
        f"🔇 {mention} в муте на {minutes} мин.", parse_mode="HTML")


async def kick_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    uid, mention, _ = await resolve_target(update, context)
    if uid is None:
        return
    await update.effective_chat.ban_member(uid)
    await update.effective_chat.unban_member(uid)
    await update.effective_message.reply_text(f"👢 {mention} кикнут.", parse_mode="HTML")


async def ban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    uid, mention, _ = await resolve_target(update, context)
    if uid is None:
        return
    await update.effective_chat.ban_member(uid)
    await update.effective_message.reply_text(f"🚫 {mention} забанен.", parse_mode="HTML")


async def unban_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    if not context.args:
        await update.effective_message.reply_text("Использование: /unban @ник")
        return
    await update.effective_chat.unban_member(context.args[0])
    await update.effective_message.reply_text(f"✅ {context.args[0]} разбанен.")


async def warn_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    uid, mention, _ = await resolve_target(update, context)
    if uid is None:
        return
    reason = " ".join(context.args) or "без причины"
    db.execute("INSERT INTO warns VALUES (?, ?, ?, ?)",
               (uid, update.effective_chat.id, reason,
                dt.datetime.now().isoformat(timespec="seconds")))
    db.commit()
    count = db.execute("SELECT COUNT(*) FROM warns WHERE user_id=? AND chat_id=?",
                       (uid, update.effective_chat.id)).fetchone()[0]
    await update.effective_message.reply_text(
        f"⚠️ Предупреждение {mention}: {reason}. Всего: {count}/{WARN_LIMIT}.",
        parse_mode="HTML")
    if count >= WARN_LIMIT:
        await update.effective_chat.ban_member(uid)
        db.execute("DELETE FROM warns WHERE user_id=? AND chat_id=?",
                   (uid, update.effective_chat.id))
        db.commit()
        await update.effective_message.reply_text(
            f"🚫 {mention} получил {WARN_LIMIT} варна и забанен.", parse_mode="HTML")


async def warns_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if msg.reply_to_message:
        uid, chat_id = msg.reply_to_message.from_user.id, update.effective_chat.id
    elif context.args:
        uid, _, _ = await resolve_target(update, context)
        if uid is None:
            return
        chat_id = update.effective_chat.id
    else:
        uid, chat_id = msg.from_user.id, update.effective_chat.id
    rows = db.execute("SELECT reason, date FROM warns WHERE user_id=? AND chat_id=?",
                      (uid, chat_id)).fetchall()
    if not rows:
        await msg.reply_text("✅ Предупреждений нет.")
        return
    text = "⚠️ *Предупреждения:*\n" + "\n".join(f"• {r[0]} ({r[1][:10]})" for r in rows)
    await msg.reply_text(text, parse_mode="Markdown")


async def unwarn_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    uid, mention, _ = await resolve_target(update, context)
    if uid is None:
        return
    row = db.execute("SELECT id FROM warns WHERE user_id=? AND chat_id=? ORDER BY id DESC LIMIT 1",
                     (uid, update.effective_chat.id)).fetchone()
    if not row:
        await update.effective_message.reply_text(f"У {mention} нет предупреждений.", parse_mode="HTML")
        return
    db.execute("DELETE FROM warns WHERE id=?", (row[0],))
    db.commit()
    await update.effective_message.reply_text(f"✅ Снял последнее предупреждение у {mention}.", parse_mode="HTML")


async def clear_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    n = int(context.args[0]) if context.args and context.args[0].isdigit() else 10
    chat = update.effective_chat
    last = update.effective_message.message_id
    deleted = 0
    for mid in range(last - 1, last - 1 - n, -1):
        try:
            await context.bot.delete_message(chat.id, mid)
            deleted += 1
        except Exception:
            pass
    await chat.send_message(f"🧹 Удалил {deleted} сообщ.")


async def pin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update):
        await update.effective_message.reply_text("Команда только для админов 🛡")
        return
    msg = update.effective_message
    if not msg.reply_to_message:
        await msg.reply_text("Ответь этой командой на сообщение, которое закрепить.")
        return
    await context.bot.pin_chat_message(chat_id=update.effective_chat.id,
                                       message_id=msg.reply_to_message.message_id)


# ==================== СПРАВОЧНЫЕ КОМАНДЫ ====================
RULES_TEXT = ("📜 *Правила семьи:*\n\n"
              "1. Уважай всех участников.\n"
              "2. Не спамить и не флудить.\n"
              "3. Играем вместе — это семейный сговор.\n"
              "4. Не опаздывать на МП — если не можешь, предупреди заранее.\n\n"
              "(Лидер допишет свои пункты в коде бота)")


async def rules_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(RULES_TEXT, parse_mode="Markdown")


async def family_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id if update.effective_chat.type != "private" else family_chat_id()
    if chat_id is None:
        await update.effective_message.reply_text("Напиши /family в семейной группе.")
        return
    rows = db.execute("SELECT name, username, rank FROM members WHERE chat_id=? AND name != '' "
                      "ORDER BY CASE rank WHEN 'Лидер' THEN 0 WHEN 'Зам. лидера' THEN 1 "
                      "ELSE 2 END, name", (chat_id,)).fetchall()
    if not rows:
        await update.effective_message.reply_text("Пока никто не задал имя через /name.")
        return
    lines = ["👨‍👩‍👧‍👦 *Состав семьи:*\n"]
    lines += [f"• {r[0]} — {r[2]}" for r in rows]
    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


async def id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(f"🆔 Твой ID: `{update.effective_user.id}`",
                                              parse_mode="Markdown")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_adm = await is_admin(update)
    text = ("📖 *Команды бота:*\n\n"
            "/menu — меню с кнопками\n"
            "/card — моя карточка\n"
            "/name Имя Фамилия — задать игровое имя\n"
            "/balance — мой баланс\n"
            "/events — список МП\n"
            "/rules — правила семьи\n"
            "/family — состав семьи\n"
            "/id — мой ID\n"
            "/help — этот список")
    if is_adm:
        text += ("\n\n*Для админов:*\n"
                 "/mute @игрок минуты причина — мут\n"
                 "/kick @игрок — кик\n"
                 "/ban @игрок причина — бан\n"
                 "/unban @ник — разбан\n"
                 "/warn @игрок причина — предупреждение\n"
                 "/warns @игрок — варны игрока\n"
                 "/unwarn @игрок — снять последнее\n"
                 "/clear N — удалить N сообщений\n"
                 "/pin — закрепить (ответом на сообщение)\n"
                 "/rank @игрок Ранг — назначить ранг\n"
                 "/zp имя балл(1-10) — выдать ЗП за задания")
    await update.effective_message.reply_text(text, parse_mode="Markdown")


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if flows.pop(update.effective_user.id, None):
        await update.effective_message.reply_text("Отменено. Возвращайся: /menu")
    else:
        await update.effective_message.reply_text("Активных диалогов нет. Меню: /menu")


# ==================== КНОПКИ ====================
async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data
    user = update.effective_user
    chat = update.effective_chat
    await q.answer()

    if data.startswith("wd_ok:") or data.startswith("wd_no:"):
        await withdraw_decision(update, context, int(data.split(":")[1]), data.startswith("wd_ok:"))
        return

    if data.startswith("go:"):
        mp_id = int(data.split(":")[1])
        row = get_mp(mp_id)
        if not row:
            return
        exists = db.execute("SELECT 1 FROM mp_go WHERE mp_id=? AND user_id=?",
                            (mp_id, user.id)).fetchone()
        if exists:
            db.execute("DELETE FROM mp_go WHERE mp_id=? AND user_id=?", (mp_id, user.id))
        else:
            db.execute("INSERT INTO mp_go VALUES (?, ?)", (mp_id, user.id))
        db.commit()
        count = db.execute("SELECT COUNT(*) FROM mp_go WHERE mp_id=?", (mp_id,)).fetchone()[0]
        try:
            await q.edit_message_text(mp_row_text(row, count), parse_mode="Markdown",
                                      reply_markup=InlineKeyboardMarkup(
                                          [[InlineKeyboardButton("➕ Я иду", callback_data=f"go:{mp_id}")]]))
        except Exception:
            pass
        return

    if data == "mp_publish":
        flow = flows.get(user.id)
        if not flow or flow["type"] != "mp":
            return
        d = flow["data"]
        num = db.execute("SELECT COALESCE(MAX(number), 0) + 1 FROM mp WHERE chat_id=?",
                         (flow["chat_id"],)).fetchone()[0]
        db.execute("INSERT INTO mp(chat_id, number, title, time, place, reward) VALUES (?,?,?,?,?,?)",
                   (flow["chat_id"], num, d["title"], d["time"], d["place"], d["reward"]))
        mp_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        db.commit()
        flows.pop(user.id, None)
        if flow.get("mp_id"):
            db.execute("DELETE FROM mp WHERE id=?", (flow["mp_id"],))
            db.commit()
        await publish_mp(context.bot, flow["chat_id"], mp_id)
        schedule_reminder(context.application, flow["chat_id"], mp_id, d["time"])
        await q.edit_message_text("✅ МП опубликовано в группе!")
        return

    if data == "mp_restart":
        flow = flows.get(user.id)
        if not flow or flow["type"] != "mp":
            return
        flow["step"] = "title"
        await q.edit_message_text(MP_PROMPTS["title"])
        return

    if data == "cancel_flow":
        flows.pop(user.id, None)
        await q.edit_message_text("Отменено. Возвращайся: /menu")
        return

    if data in ("mp_add", "mp_edit", "mp_del"):
        if not await is_admin(update):
            await q.answer("Только для админов.", show_alert=True)
            return
        chat_id = chat.id if chat.type != "private" else family_chat_id()
        if chat_id is None:
            await q.edit_message_text("Открой меню в семейной группе.")
            return
        if data == "mp_add":
            flows[user.id] = {"type": "mp", "step": "title", "chat_id": chat_id}
            await q.edit_message_text(MP_PROMPTS["title"])
        else:
            rows = db.execute("SELECT id, number, title FROM mp WHERE chat_id=? ORDER BY number DESC",
                              (chat_id,)).fetchall()
            if not rows:
                await q.edit_message_text("📭 Активных МП нет.")
                return
            mark = "🗑" if data == "mp_del" else "✏️"
            action = "mpdel" if data == "mp_del" else "mpedit"
            kb = InlineKeyboardMarkup(
                [[InlineKeyboardButton(f"{mark} МП №{r[1]} — {r[2]}",
                                       callback_data=f"{action}:{r[0]}")] for r in rows]
                + [[InlineKeyboardButton("🏠 Главное меню", callback_data="back")]])
            await q.edit_message_text("Выбери МП:" if data == "mp_del" else
                                      "Выбери МП — и заполним его заново по шагам:", reply_markup=kb)
        return

    if data.startswith("mpdel:"):
        if not await is_admin(update):
            return
        mp_id = int(data.split(":")[1])
        row = get_mp(mp_id)
        if row and row[6]:
            try:
                await context.bot.delete_message(update.effective_chat.id, row[6])
            except Exception:
                pass
        db.execute("DELETE FROM mp WHERE id=?", (mp_id,))
        db.execute("DELETE FROM mp_go WHERE mp_id=?", (mp_id,))
        db.commit()
        await q.edit_message_text(f"🗑 МП №{row[1] if row else '?'} удалено. Список: /events")
        return

    if data.startswith("mpedit:"):
        if not await is_admin(update):
            return
        mp_id = int(data.split(":")[1])
        row = get_mp(mp_id)
        if not row:
            await q.edit_message_text("Это МП уже удалено.")
            return
        flows[user.id] = {"type": "mp", "step": "title", "chat_id": chat.id, "mp_id": mp_id}
        await q.edit_message_text(f"✏️ Заполним МП №{row[1]} заново.\n\n" + MP_PROMPTS["title"])
        return

    if data == "hint_rank":
        await q.edit_message_text(
            "🎖 *Назначить ранг:*\n\n"
            "/rank @игрок Боец\n\n"
            "Рекомендуемые ранги: " + " → ".join(RANKS) +
            "\nМожно задать любой свой ранг свободным текстом.",
            parse_mode="Markdown", reply_markup=build_menu(True))
        return

    if data == "hint_zp":
        await q.edit_message_text(
            f"🎖 *Выдать ЗП за задания:*\n\n"
            "/zp имя_из_карточки балл\n"
            "Например: /zp Rodion Yanekin 8\n\n"
            f"1 балл = {money(RUB_PER_POINT)}. Баланс игрока растёт автоматически, "
            "он получит уведомление в ЛС.",
            parse_mode="Markdown", reply_markup=build_menu(True))
        return

    if data == "rules":
        await q.edit_message_text(RULES_TEXT, parse_mode="Markdown",
                                  reply_markup=build_menu(await is_admin(update)))
        return

    if data == "family":
        chat_id = chat.id if chat.type != "private" else family_chat_id()
        if chat_id is None:
            await q.edit_message_text("Открой меню в семейной группе.")
            return
        rows = db.execute("SELECT name, username, rank FROM members WHERE chat_id=? AND name != '' "
                          "ORDER BY CASE rank WHEN 'Лидер' THEN 0 WHEN 'Зам. лидера' THEN 1 "
                          "ELSE 2 END, name", (chat_id,)).fetchall()
        text = "👨‍👩‍👧‍👦 *Состав семьи:*\n\n"
        text += ("\n".join(f"• {r[0]} — {r[2]}" for r in rows) if rows
                 else "Пока никто не задал имя через /name.")
        await q.edit_message_text(text, parse_mode="Markdown",
                                  reply_markup=build_menu(await is_admin(update)))
        return

    if data == "events":
        chat_id = chat.id if chat.type != "private" else family_chat_id()
        if chat_id is None:
            await q.edit_message_text("Открой меню в семейной группе.")
            return
        await q.edit_message_text(events_text(chat_id), parse_mode="Markdown",
                                  reply_markup=build_menu(await is_admin(update)))
        return

    if data == "card":
        chat_id = chat.id if chat.type != "private" else family_chat_id()
        if chat_id is None:
            await q.edit_message_text("Открой меню в семейной группе.")
            return
        await show_card(update, context, user.id, chat_id)
        return

    if data == "balance":
        chat_id = chat.id if chat.type != "private" else family_chat_id()
        if chat_id is None:
            await q.edit_message_text("Открой меню в семейной группе.")
            return
        row = get_member(user.id, chat_id)
        await q.edit_message_text(
            f"💰 *Баланс:* {money(row[6])}\n🎯 Баллов: {row[5]}",
            parse_mode="Markdown", reply_markup=build_menu(await is_admin(update)))
        return

    if data == "withdraw":
        chat_id = chat.id if chat.type != "private" else family_chat_id()
        if chat_id is None:
            await q.edit_message_text("Открой меню в семейной группе.")
            return
        await start_withdraw(update, context, chat_id)
        return

    if data == "back":
        await menu_cmd(update, context)


# ==================== СООБЩЕНИЯ ====================
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    if not user or not msg or not msg.text:
        return
    flow = flows.get(user.id)
    if flow:
        if flow["type"] == "wd":
            await handle_wd_flow(update, context, flow, msg.text)
        else:
            await handle_mp_flow(update, context, flow, msg.text)
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("Основная работа — в семейной группе. Меню: /menu")
        return
    ensure_member(user.id, chat.id, user.username or "")
    db.execute("UPDATE members SET messages = messages + 1 WHERE user_id=? AND chat_id=?",
               (user.id, chat.id))
    db.commit()
    adm = await is_admin(update)
    if not adm and re.search(r"(?:https?://|www\.|t\.me/)", msg.text, re.I):
        try:
            await msg.delete()
            await chat.send_message(f"🔗 Ссылки в группе разрешены только админам.", parse_mode=None)
        except Exception:
            pass
        return
    q = flood_log[(chat.id, user.id)]
    now = dt.datetime.now().timestamp()
    q.append(now)
    while q and now - q[0] > FLOOD_WINDOW:
        q.popleft()
    if len(q) > FLOOD_LIMIT:
        q.clear()
        try:
            await chat.restrict_chat_member(
                user.id, ChatPermissions(),
                until_date=dt.datetime.now() + dt.timedelta(minutes=FLOOD_MUTE_MIN))
            await chat.send_message(
                f"🔇 {user.mention_html()} — флуд. Мут на {FLOOD_MUTE_MIN} мин.",
                parse_mode="HTML")
        except Exception:
            pass


async def welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    for m in cm.new_chat_members:
        if m.is_bot:
            continue
        try:
            await context.bot.send_message(
                cm.chat.id,
                f"🏎 Добро пожаловать в семью, {m.mention_html()}!\n"
                "Прочитай правила: /rules\n"
                "Меню бота: /menu — карточка, баланс и МП.",
                parse_mode="HTML")
        except Exception:
            pass


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    is_adm = await is_admin(update)
    await update.effective_message.reply_text(
        MENU_TEXT, reply_markup=build_menu(is_adm), parse_mode="Markdown")


async def withdraw_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id if update.effective_chat.type != "private" else family_chat_id()
    if chat_id is None:
        await update.effective_message.reply_text("Напиши /withdraw в семейной группе или через /menu.")
        return
    await start_withdraw(update, context, chat_id)


# ==================== ЗАПУСК ====================
def main():
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(ChatMemberHandler(welcome, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("rules", rules_cmd))
    app.add_handler(CommandHandler("family", family_cmd))
    app.add_handler(CommandHandler("events", events_cmd))
    app.add_handler(CommandHandler("id", id_cmd))
    app.add_handler(CommandHandler("name", name_cmd))
    app.add_handler(CommandHandler("rank", rank_cmd))
    app.add_handler(CommandHandler("zp", zp_cmd))
    app.add_handler(CommandHandler("card", card_cmd))
    app.add_handler(CommandHandler("balance", balance_cmd))
    app.add_handler(CommandHandler("withdraw", withdraw_cmd))
    app.add_handler(CommandHandler("mute", mute_cmd))
    app.add_handler(CommandHandler("kick", kick_cmd))
    app.add_handler(CommandHandler("ban", ban_cmd))
    app.add_handler(CommandHandler("unban", unban_cmd))
    app.add_handler(CommandHandler("warn", warn_cmd))
    app.add_handler(CommandHandler("warns", warns_cmd))
    app.add_handler(CommandHandler("unwarn", unwarn_cmd))
    app.add_handler(CommandHandler("clear", clear_cmd))
    app.add_handler(CommandHandler("pin", pin_cmd))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    log.info("Бот запущен — Ctrl+C для остановки")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
