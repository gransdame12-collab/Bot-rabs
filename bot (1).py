# -*- coding: utf-8 -*-
"""
Telegram-бот семьи для Rodina RP (aiogram 3 + SQLite).
Запуск: BOT_TOKEN="123:ABC..." python bot.py
"""

import asyncio
import datetime as dt
import os
import re

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery, ChatPermissions, InlineKeyboardButton,
    InlineKeyboardMarkup, Message,
)

# ============================ НАСТРОЙКИ ============================

BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬТЕ_ТОКЕН_СЮДА")
FAMILY_NAME = "Семья Rodina RP"
COIN_RATE = 50_000          # 1 монета = 50 000 игровой валюты
ACTIVE_SECONDS = 15 * 60    # окно активности для статуса online
WARN_LIMIT = 3
DB_PATH = "family.db"
MSK = dt.timezone(dt.timedelta(hours=3))

FULL_PERMS = ChatPermissions(
    can_send_messages=True, can_send_audios=True, can_send_documents=True,
    can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
    can_send_voice_notes=True, can_send_polls=True,
    can_add_web_page_previews=True, can_send_other_messages=True,
)
ZERO_PERMS = ChatPermissions(
    can_send_messages=False, can_send_audios=False, can_send_documents=False,
    can_send_photos=False, can_send_videos=False, can_send_video_notes=False,
    can_send_voice_notes=False, can_send_polls=False,
    can_add_web_page_previews=False, can_send_other_messages=False,
)

NICK_RE = re.compile(r"^[A-Z][a-z]+_[A-Z][a-z]+$")

WELCOME = (
    f"👋 Добро пожаловать в <b>{FAMILY_NAME}</b>!\n\n"
    "📜 <b>Правила семьи:</b>\n"
    "1. Уважай соклановцев — без токсичности и оскорблений.\n"
    "2. Оскорбления в чате, флуд и спам — мут.\n"
    "3. Выполнение распоряжений лидера и зама обязательно.\n"
    "4. Систематические прогулы МП — выговор (3/3 = кик).\n"
    "5. Внутрисемейные конфликты решаем через лидерство, а не в чате.\n"
    "6. Действия вопреки семье — кик без предупреждения.\n\n"
    "Чтобы получить доступ к чату — нажми кнопку ниже 👇"
)

router = Router()
bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
dp.include_router(router)

# ============================ БАЗА ДАННЫХ ===========================

async def db(query, params=(), fetch="none"):
    async with aiosqlite.connect(DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute(query, params)
        if fetch == "one":
            return await cur.fetchone()
        if fetch == "all":
            return await cur.fetchall()
        await conn.commit()


async def init_db():
    await db("""CREATE TABLE IF NOT EXISTS users(
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        nick TEXT,
        rank INTEGER DEFAULT 1,
        coins INTEGER DEFAULT 0,
        warns INTEGER DEFAULT 0,
        messages INTEGER DEFAULT 0,
        active_at REAL DEFAULT 0)""")
    await db("""CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY, value TEXT)""")
    await db("""CREATE TABLE IF NOT EXISTS mp(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        author_id INTEGER,
        description TEXT,
        reward TEXT,
        gather_time TEXT,
        meeting TEXT,
        gather_ts REAL,
        published INTEGER DEFAULT 0)""")
    await db("""CREATE TABLE IF NOT EXISTS withdrawals(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        coins INTEGER,
        status TEXT DEFAULT 'pending')""")


async def get_user(uid):
    return await db("SELECT * FROM users WHERE user_id=?", (uid,), fetch="one")


async def ensure_user(user):
    username = (user.username or "").lower() or None
    await db("""INSERT INTO users(user_id, username) VALUES(?, ?)
                ON CONFLICT(user_id) DO UPDATE SET username=COALESCE(?, username)""",
             (user.id, username, username))
    return await get_user(user.id)


async def get_setting(key):
    row = await db("SELECT value FROM settings WHERE key=?", (key,), fetch="one")
    return row["value"] if row else None


async def set_setting(key, value):
    await db("""INSERT INTO settings(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (key, str(value)))


async def bound_chat():
    v = await get_setting("chat_id")
    return int(v) if v else None


def fmt_money(coins: int) -> str:
    return f"{coins:,}".replace(",", " ")


def rank_ok(user, min_rank=9):
    return bool(user) and user["rank"] >= min_rank


def now_msk():
    return dt.datetime.now(MSK)


# ============================ КЛАВИАТУРЫ ============================

def main_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📊 Стата", callback_data="menu_stats"),
         InlineKeyboardButton(text="💰 Зарплата", callback_data="menu_salary")],
        [InlineKeyboardButton(text="📌 МП", callback_data="menu_mp")],
        [InlineKeyboardButton(text="👥 Состав семьи", callback_data="menu_family")],
    ])


def mp_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🟢 Текущее МП", callback_data="mp_current")],
        [InlineKeyboardButton(text="📋 Все МП", callback_data="mp_all")],
        [InlineKeyboardButton(text="➕ Создать МП", callback_data="mp_create")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_main")],
    ])


# ========================== ВХОД И ПРАВИЛА ==========================

@router.message(F.new_chat_members)
async def on_join(message: Message):
    if message.chat.id != await bound_chat():
        return
    for member in message.new_chat_members:
        if member.is_bot:
            continue
        try:
            await message.chat.restrict(member.id, permissions=ZERO_PERMS)
        except TelegramBadRequest:
            await message.answer("⚠️ Дайте боту право «Ограничивать участников», чтобы работал вход по правилам.")
            return
        await message.answer(WELCOME, reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="✅ Прочитал(а)", callback_data=f"rules:{member.id}")
        ]]))


@router.callback_query(F.data.startswith("rules:"))
async def on_rules_ok(cb: CallbackQuery):
    target_id = int(cb.data.split(":")[1])
    chat_id = cb.message.chat.id
    if cb.from_user.id != target_id:
        return await cb.answer("Эта кнопка не для вас 👀", show_alert=True)
    member = await cb.bot.get_chat_member(chat_id, target_id)
    if member.status == ChatMemberStatus.RESTRICTED and not member.can_send_messages:
        await cb.bot.restrict_chat_member(chat_id, target_id, permissions=FULL_PERMS)
        await ensure_user(cb.from_user)
        await cb.answer("Доступ открыт!")
        await cb.message.edit_text(
            f"{cb.from_user.first_name}, правила приняты! ✅\n"
            "Теперь укажи игровой ник командой:\n/nick Rodion_Yanekin"
        )
    else:
        await cb.answer("Ты уже допущен(а) 🙂", show_alert=True)


# ========================= НИК И СТАТИСТИКА =========================

@router.message(Command("nick"))
async def cmd_nick(message: Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        return await message.answer(
            "Формат: /nick Rodion_Yanekin\n"
            "Только латиница, ровно одно «_», заглавные — первые буквы имени и фамилии.")
    nick = parts[1].strip()
    if not NICK_RE.match(nick):
        return await message.answer(
            "❌ Неверный формат.\nНужно: Name_Surname — латиница, одно «_», "
            "заглавные только первые буквы (например Rodion_Yanekin).")
    await ensure_user(message.from_user)
    await db("UPDATE users SET nick=? WHERE user_id=?", (nick, message.from_user.id))
    await message.answer(f"✅ Ник сохранён: <b>{nick}</b>")


async def stats_text(user) -> str:
    coins = user["coins"]
    return (f"📊 <b>Статистика</b>\n"
            f"👤 Имя: <b>{user['nick']}</b>\n"
            f"🎖 Ранг в семье: <b>{user['rank']} ранг</b>\n"
            f"💰 Баланс: <b>{fmt_money(coins)}</b> монет "
            f"({fmt_money(coins * COIN_RATE)} вирт)\n"
            f"⚠️ Выговоры: <b>{user['warns']}/{WARN_LIMIT}</b>")


@router.message(Command("stats"))
async def cmd_stats(message: Message):
    u = await get_user(message.from_user.id)
    if not u or not u["nick"]:
        return await message.answer("Сначала укажите ник: /nick Name_Surname")
    await message.answer(await stats_text(u))


@router.message(Command("chatstats"))
async def cmd_chatstats(message: Message):
    if message.chat.id != await bound_chat():
        return await message.answer("Эта команда — только в чате семьи.")
    rows = await db("""SELECT nick, username, messages FROM users
                       WHERE messages > 0 ORDER BY messages DESC LIMIT 10""", fetch="all")
    total = await db("SELECT COALESCE(SUM(messages),0) AS t FROM users", fetch="one")
    lines = [f"💬 <b>Статистика чата {FAMILY_NAME}</b>",
             f"Всего сообщений: <b>{fmt_money(total['t'])}</b>", ""]
    if rows:
        for i, r in enumerate(rows, 1):
            name = r["nick"] or ("@" + r["username"] if r["username"] else str(r["user_id"]))
            lines.append(f"{i}. {name} — {r['messages']} сообщ.")
    await message.answer("\n".join(lines))

# ================== ПРИВЯЗКА ГРУППЫ И ЛИДЕРСТВО =====================

@router.message(Command("setchat"))
async def cmd_setchat(message: Message):
    if message.chat.type == "private":
        return await message.answer("Эта команда — только в группе.")
    u = await get_user(message.from_user.id)
    try:
        member = await message.bot.get_chat_member(message.chat.id, message.from_user.id)
        is_chat_admin = member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)
    except TelegramBadRequest:
        is_chat_admin = False
    if not (rank_ok(u) or is_chat_admin):
        return await message.answer("Доступно лидерству (9–10 ранг) или админам чата.")
    await set_setting("chat_id", message.chat.id)
    await message.answer(f"✅ Группа «{message.chat.title}» привязана как основной чат семьи.")


@router.message(Command("setleadersrodionyanekin"))
async def cmd_setleader(message: Message):
    if message.chat.type != "private":
        return await message.answer("🔐 Эта команда работает только в ЛС бота.")
    await ensure_user(message.from_user)
    await db("UPDATE users SET rank=10 WHERE user_id=?", (message.from_user.id,))
    await message.answer("👑 Вы получили <b>10 ранг</b> (лидер семьи) и сохранены как лидер.")

# ======================= АДМИН-КОМАНДЫ (9–10) =======================

class Target:
    def __init__(self, uid, name):
        self.id = uid
        self.name = name


async def resolve_target(message: Message, arg: str):
    if message.reply_to_message:
        user = message.reply_to_message.from_user
        return Target(user.id, user.username or user.full_name)
    if arg and arg.startswith("@"):
        username = arg[1:].lower()
        row = await db("SELECT * FROM users WHERE LOWER(username)=?", (username,), fetch="one")
        if row:
            return Target(row["user_id"], row["nick"] or ("@" + username))
        try:
            member = await message.bot.get_chat_member(message.chat.id, f"@{username}")
            return Target(member.user.id, member.user.username or member.user.full_name)
        except TelegramBadRequest:
            return None
    return None


async def apply_punish(chat_id, target_id, action, minutes=60):
    try:
        if action == "mute":
            until = dt.datetime.now(MSK) + dt.timedelta(minutes=minutes)
            await bot.restrict_chat_member(chat_id, target_id, permissions=ZERO_PERMS,
                                           until_date=until)
            return f"🔇 мут на {minutes} мин."
        if action == "unmute":
            await bot.restrict_chat_member(chat_id, target_id, permissions=FULL_PERMS)
            return "🔊 размут."
        if action == "ban":
            await bot.ban_chat_member(chat_id, target_id)
            return "🚫 бан."
        if action == "kick":
            await bot.ban_chat_member(chat_id, target_id, until_date=dt.datetime.now(MSK) + dt.timedelta(seconds=60))
            await bot.unban_chat_member(chat_id, target_id)
            return "👢 кик."
    except TelegramBadRequest as e:
        return f"⚠️ Ошибка: {e.message}"
    return "❌ Неизвестное действие."


async def notify_target(target_id, text):
    try:
        await bot.send_message(target_id, text)
    except TelegramBadRequest:
        pass


@router.message(Command("kick", "ban", "mute", "unmute", "warn", "unwarn", "rank", "addbal"))
async def cmd_admin(message: Message):
    cmd = message.text.split()[0][1:].split("@")[0].lower()
    u = await get_user(message.from_user.id)
    if not rank_ok(u):
        return await message.answer("⛔ Эта команда доступна с 9 ранга.")
    args = message.text.split()
    chat_id = message.chat.id

    if cmd == "addbal":
        if len(args) < 3 and not message.reply_to_message:
            return await message.answer("Формат: /addbal @username 100 (или ответом на сообщение)")
        target = await resolve_target(message, args[1] if len(args) > 1 else "")
        if not target:
            return await message.answer("❌ Игрок не найден (он должен быть известен боту).")
        if target.id == message.from_user.id:
            return await message.answer("🚫 Выдавать монеты самому себе нельзя.")
        try:
            amount = int(args[2])
        except (ValueError, IndexError):
            return await message.answer("❌ Сумма должна быть числом.")
        if amount <= 0:
            return await message.answer("❌ Сумма должна быть больше нуля.")
        await ensure_user(message.from_user)
        await db("UPDATE users SET coins = coins + ? WHERE user_id=?", (amount, target.id))
        t = await get_user(target.id)
        await message.answer(f"✅ {target.name}: выдано {fmt_money(amount)} монет. "
                             f"Баланс: {fmt_money(t['coins'])}.")
        await notify_target(target.id, f"💰 Вам начислено {fmt_money(amount)} монет "
                                       f"({fmt_money(amount * COIN_RATE)} вирт).")
        return

    if cmd == "rank":
        if len(args) >= 3:
            target = await resolve_target(message, args[1])
            value = args[2]
        elif len(args) == 2:
            target = Target(message.from_user.id, u["nick"] or "Вы")
            value = args[1]
        else:
            return await message.answer("Формат: /rank @username [1-10]")
        if not target or not value.isdigit() or not 1 <= int(value) <= 10:
            return await message.answer("❌ Укажите цель и ранг от 1 до 10.")
        await ensure_user(message.from_user)
        await db("UPDATE users SET rank=? WHERE user_id=?", (int(value), target.id))
        await message.answer(f"✅ {target.name}: теперь <b>{value} ранг</b>.")
        return

    if cmd in ("warn", "unwarn"):
        target = await resolve_target(message, args[1] if len(args) > 1 else "")
        if not target:
            return await message.answer("❌ Укажите цель: @username или ответом на сообщение.")
        if cmd == "warn":
            await ensure_user(message.from_user)
            await db("UPDATE users SET warns = warns + 1 WHERE user_id=?", (target.id,))
            row = await get_user(target.id)
            warns = row["warns"]
            if warns >= WARN_LIMIT:
                await db("UPDATE users SET warns=0 WHERE user_id=?", (target.id,))
                res = await apply_punish(chat_id, target.id, "kick")
                await message.answer(f"⚠️ {target.name}: {WARN_LIMIT}/{WARN_LIMIT} выговоров — "
                                     f"автоматический кик ({res})")
                await notify_target(target.id, f"⚠️ Вы получили {WARN_LIMIT} выговора и исключены из семьи.")
            else:
                await message.answer(f"⚠️ {target.name}: выговор {warns}/{WARN_LIMIT}.")
                await notify_target(target.id, f"⚠️ Выговор {warns}/{WARN_LIMIT} в семье.")
        else:
            await db("UPDATE users SET warns = MAX(0, warns - 1) WHERE user_id=?", (target.id,))
            await message.answer(f"✅ {target.name}: выговор снят.")
        return

    # kick / ban / mute / unmute
    minutes = 60
    if cmd == "mute":
        if len(args) > 1 and args[1].isdigit():
            minutes = max(1, min(int(args[1]), 24 * 60))
            target = await resolve_target(message, args[2] if len(args) > 2 else "")
        else:
            target = await resolve_target(message, args[1] if len(args) > 1 else "")
    else:
        target = await resolve_target(message, args[1] if len(args) > 1 else "")
    if not target:
        return await message.answer("❌ Укажите цель: @username или ответом на сообщение.")
    res = await apply_punish(chat_id, target.id, cmd, minutes)
    await message.answer(f"✅ {target.name}: {res}")
    if cmd in ("kick", "ban"):
        await db("UPDATE users SET rank=1 WHERE user_id=?", (int(target.id),))

# ================== ЛС: ГЛАВНОЕ МЕНЮ И ЗАРПЛАТА =====================

class SalaryState(StatesGroup):
    amount = State()


class TransferState(StatesGroup):
    amount = State()


class MPState(StatesGroup):
    description = State()
    reward = State()
    gather = State()
    meeting = State()


@router.message(CommandStart())
@router.message(Command("menu"))
async def cmd_start(message: Message):
    await ensure_user(message.from_user)
    await message.answer(
        f"🎮 <b>Меню {FAMILY_NAME}</b>\nВыбери раздел:", reply_markup=main_menu_kb())


@router.callback_query(F.data == "menu_main")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text(f"🎮 <b>Меню {FAMILY_NAME}</b>", reply_markup=main_menu_kb())


@router.callback_query(F.data == "menu_stats")
async def cb_stats(cb: CallbackQuery):
    u = await get_user(cb.from_user.id)
    if not u or not u["nick"]:
        return await cb.message.edit_text("Сначала укажите ник: /nick Name_Surname")
    await cb.message.edit_text(await stats_text(u), reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_main")]]))


@router.callback_query(F.data == "menu_salary")
async def cb_salary_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    u = await get_user(cb.from_user.id)
    if not u or not u["nick"]:
        return await cb.message.edit_text("Сначала укажите ник: /nick Name_Surname")
    coins = u["coins"]
    await cb.message.edit_text(
        f"💰 <b>Зарплата / Кошелёк</b>\n"
        f"👤 {u['nick']}\n"
        f"Баланс: <b>{fmt_money(coins)}</b> монет ({fmt_money(coins * COIN_RATE)} вирт)\n\n"
        f"Курс: 1 монета = {fmt_money(COIN_RATE)} вирт",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💸 Вывести зарплату", callback_data="salary_withdraw")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_main")]]))


@router.callback_query(F.data == "salary_withdraw")
async def cb_withdraw_start(cb: CallbackQuery, state: FSMContext):
    await state.set_state(SalaryState.amount)
    await cb.message.edit_text("💸 Введите сумму вывода в монетах (например: 25):")


@router.message(SalaryState.amount)
async def salary_amount(message: Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit():
        return await message.answer("❌ Введите целое число монет.")
    amount = int(message.text.strip())
    u = await get_user(message.from_user.id)
    if amount <= 0:
        return await message.answer("❌ Сумма должна быть больше нуля.")
    if amount > u["coins"]:
        return await message.answer(
            f"❌ Недостаточно монет. Ваш баланс: {fmt_money(u['coins'])}.")
    await db("INSERT INTO withdrawals(user_id, coins) VALUES(?, ?)",
             (message.from_user.id, amount))
    row_id = (await db("SELECT last_insert_rowid() AS i", fetch="one"))["i"]
    await message.answer("✅ Ваша зп на обработке.")
    await state.clear()
    text = (f"🔔 <b>Заявка на вывод зарплаты</b>\n"
            f"👤 Ник: <b>{u['nick']}</b>\n"
            f"🎖 Ранг: <b>{u['rank']} ранг</b>\n"
            f"💵 Сумма: <b>{fmt_money(amount)}</b> монет "
            f"({fmt_money(amount * COIN_RATE)} вирт)")
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ Отказ", callback_data=f"wd_no:{row_id}"),
        InlineKeyboardButton(text="✅ Добро", callback_data=f"wd_ok:{row_id}"),
    ]])
    leaders = await db("SELECT user_id FROM users WHERE rank=10", fetch="all")
    for l in leaders:
        try:
            await bot.send_message(l["user_id"], text, reply_markup=kb)
        except TelegramBadRequest:
            pass


@router.callback_query(F.data.startswith("wd_"))
async def cb_withdraw_decide(cb: CallbackQuery):
    row_id = int(cb.data.split(":")[1])
    row = await db("SELECT * FROM withdrawals WHERE id=?", (row_id,), fetch="one")
    if not row or row["status"] != "pending":
        return await cb.answer("Заявка уже обработана.", show_alert=True)
    decision = "approved" if cb.data.startswith("wd_ok") else "rejected"
    await db("UPDATE withdrawals SET status=? WHERE id=?", (decision, row_id))
    if decision == "approved":
        await db("UPDATE users SET coins = coins - ? WHERE user_id=?", (row["coins"], row["user_id"]))
        await cb.answer("Заявка одобрена.")
        await cb.message.edit_text(cb.message.html_text + "\n\n✅ <b>Одобрено.</b>")
        await notify_target(row["user_id"], "✅ Заходите в игру, лидер выдаст вам деньги.")
    else:
        await cb.answer("Заявка отклонена.")
        await cb.message.edit_text(cb.message.html_text + "\n\n❌ <b>Отказано.</b>")
        await notify_target(row["user_id"], "❌ Вам отказано, узнайте у лидера/зама.")

# ============================ МЕНЮ «МП» =============================

@router.callback_query(F.data == "menu_mp")
async def cb_mp_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.edit_text("📌 <b>Меню МП</b> (время по МСК):", reply_markup=mp_menu_kb())


def mp_text(r) -> str:
    return (f"📌 <b>МП</b>\n"
            f"📝 Описание: {r['description']}\n"
            f"💰 ЗП/награда: {r['reward']}\n"
            f"⏰ Начало МП: {r['gather_time']} МСК\n"
            f"🚩 Сбор: {r['meeting']} МСК")


@router.callback_query(F.data == "mp_current")
async def cb_mp_current(cb: CallbackQuery):
    now = now_msk().timestamp()
    r = await db("SELECT * FROM mp WHERE published=1 AND gather_ts > ? ORDER BY gather_ts LIMIT 1",
                 (now,), fetch="one")
    if not r:
        return await cb.message.edit_text("📭 Активных МП нет.")
    await cb.message.edit_text(mp_text(r), reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_mp")]]))


@router.callback_query(F.data == "mp_all")
async def cb_mp_all(cb: CallbackQuery):
    rows = await db("SELECT * FROM mp ORDER BY gather_ts DESC LIMIT 20", fetch="all")
    if not rows:
        return await cb.message.edit_text("📭 МП ещё не проводились.")
    text = "📋 <b>Все МП (последние 20):</b>\n\n" + "\n\n".join(mp_text(r) for r in rows)
    await cb.message.edit_text(text, reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_mp")]]))


@router.callback_query(F.data == "mp_create")
async def cb_mp_create(cb: CallbackQuery, state: FSMContext):
    u = await get_user(cb.from_user.id)
    if not rank_ok(u):
        return await cb.answer("Создание МП доступно с 9 ранга.", show_alert=True)
    await state.set_state(MPState.description)
    await cb.message.edit_text("📝 Шаг 1/4 — Описание МП (например: Аир дроп, поедем на дроп):")


@router.message(MPState.description)
async def mp_step1(message: Message, state: FSMContext):
    await state.update_data(description=message.text)
    await state.set_state(MPState.reward)
    await message.answer("💰 Шаг 2/4 — ЗП / награда (например: 3кк / монеты):")


@router.message(MPState.reward)
async def mp_step2(message: Message, state: FSMContext):
    await state.update_data(reward=message.text)
    await state.set_state(MPState.gather)
    await message.answer("⏰ Шаг 3/4 — Время начала МП по МСК (например: 23:24):")


@router.message(MPState.gather)
async def mp_step3(message: Message, state: FSMContext):
    m = re.match(r"^(\d{1,2}):(\d{2})$", message.text.strip())
    if not m or not (0 <= int(m.group(1)) < 24) or not (0 <= int(m.group(2)) < 60):
        return await message.answer("❌ Формат времени: ЧЧ:ММ (например 23:24)")
    await state.update_data(gather_time=message.text.strip())
    await state.set_state(MPState.meeting)
    await message.answer("🚩 Шаг 4/4 — Сбор: во сколько и где по МСК (например: 23:00 на хате):")


@router.message(MPState.meeting)
async def mp_step4(message: Message, state: FSMContext):
    data = await state.get_data()
    h, mnt = map(int, data["gather_time"].split(":"))
    base = now_msk().replace(hour=h, minute=mnt, second=0, microsecond=0)
    if base <= now_msk():
        base += dt.timedelta(days=1)
    await db("""INSERT INTO mp(author_id, description, reward, gather_time, meeting, gather_ts)
                VALUES(?,?,?,?,?,?)""",
             (message.from_user.id, data["description"], data["reward"],
              data["gather_time"], message.text, base.timestamp()))
    await state.clear()
    await message.answer("✅ МП создано! Объявление выйдет в группе за 20 минут до сбора.",
                         reply_markup=main_menu_kb())


async def mp_scheduler():
    """Каждые 30 секунд публикует объявление о МП за 20 минут до сбора."""
    while True:
        try:
            chat_id = await bound_chat()
            now = now_msk().timestamp()
            if chat_id:
                rows = await db("SELECT * FROM mp WHERE published=0 AND gather_ts <= ?",
                                (now + 20 * 60,), fetch="all")
                for r in rows:
                    if now > r["gather_ts"] + 6 * 3600:  # совсем просроченные — не публикуем
                        await db("UPDATE mp SET published=2 WHERE id=?", (r["id"],))
                        continue
                    try:
                        await bot.send_message(chat_id,
                            f"📢 <b>ОБЪЯВЛЕНИЕ О МП!</b>\n\n{mp_text(r)}\n\n"
                            "Ждём всех в игре! 💪")
                        await db("UPDATE mp SET published=1 WHERE id=?", (r["id"],))
                    except TelegramBadRequest:
                        pass
        except Exception as e:
            print("mp_scheduler error:", e)
        await asyncio.sleep(30)

# ======================= СОСТАВ СЕМЬИ (МЕНЮ) ========================

@router.callback_query(F.data == "menu_family")
async def cb_family(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = await db("SELECT * FROM users WHERE nick IS NOT NULL ORDER BY rank DESC, nick", fetch="all")
    if not rows:
        return await cb.message.edit_text("👥 Пока никто не указал ник. Пусть все введут /nick.")
    now = now_msk().timestamp()
    kb = []
    for r in rows:
        status = "🟢 online" if now - r["active_at"] < ACTIVE_SECONDS else "⚪ offline"
        kb.append([InlineKeyboardButton(
            text=f"{r['rank']} ранг | {r['nick']} | {status}",
            callback_data=f"member:{r['user_id']}")])
    kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_main")])
    await cb.message.edit_text(f"👥 <b>Состав семьи</b> ({len(rows)} чел.):",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


@router.callback_query(F.data.startswith("member:"))
async def cb_member(cb: CallbackQuery):
    uid = int(cb.data.split(":")[1])
    u = await get_user(uid)
    if not u:
        return await cb.answer("Игрок не найден.", show_alert=True)
    me = await get_user(cb.from_user.id)
    viewer_rank = me["rank"] if me else 0
    text = (f"👤 <b>Карточка игрока</b>\n"
            f"Ник: <b>{u['nick']}</b>\n"
            f"Ранг: <b>{u['rank']} ранг</b>\n"
            f"Баланс: <b>{fmt_money(u['coins'])}</b> монет\n"
            f"Выговоры: <b>{u['warns']}/{WARN_LIMIT}</b>")
    kb = []
    if cb.from_user.id != uid:
        kb.append([InlineKeyboardButton(text="💸 Перевести монеты",
                                        callback_data=f"transfer:{uid}")])
    if rank_ok(viewer_rank) and cb.from_user.id != uid:
        kb.append([
            InlineKeyboardButton(text="🔇 Мут", callback_data=f"punish:mute:{uid}"),
            InlineKeyboardButton(text="⚠️ Варн", callback_data=f"punish:warn:{uid}")])
        kb.append([
            InlineKeyboardButton(text="👢 Кик", callback_data=f"punish:kick:{uid}"),
            InlineKeyboardButton(text="🚫 Бан", callback_data=f"punish:ban:{uid}")])
    kb.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="menu_family")])
    await cb.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb))


@router.callback_query(F.data.startswith("transfer:"))
async def cb_transfer_start(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id == int(cb.data.split(":")[1]):
        return await cb.answer("Себе переводить нельзя 🙂", show_alert=True)
    await state.set_state(TransferState.amount)
    await state.update_data(target=int(cb.data.split(":")[1]))
    await cb.message.edit_text("💸 Введите сумму перевода в монетах:")


@router.message(TransferState.amount)
async def cb_transfer_amount(message: Message, state: FSMContext):
    if not message.text or not message.text.strip().isdigit():
        return await message.answer("❌ Введите целое число монет.")
    amount = int(message.text.strip())
    data = await state.get_data()
    target = data["target"]
    me = await get_user(message.from_user.id)
    if amount <= 0:
        return await message.answer("❌ Сумма должна быть больше нуля.")
    if amount > me["coins"]:
        return await message.answer(f"❌ Недостаточно монет. Баланс: {fmt_money(me['coins'])}.")
    await db("UPDATE users SET coins = coins - ? WHERE user_id=?", (amount, message.from_user.id))
    await db("UPDATE users SET coins = coins + ? WHERE user_id=?", (amount, target))
    await state.clear()
    await message.answer(f"✅ Перевод выполнен: {fmt_money(amount)} монет.")
    await notify_target(target, f"💰 Вам перевели {fmt_money(amount)} монет игрок "
                                f"{me['nick']}.")


@router.callback_query(F.data.startswith("punish:"))
async def cb_punish(cb: CallbackQuery):
    _, action, uid = cb.data.split(":")
    u = await get_user(cb.from_user.id)
    if not rank_ok(u):
        return await cb.answer("Доступно с 9 ранга.", show_alert=True)
    chat_id = await bound_chat()
    if not chat_id:
        return await cb.answer("Сначала привяжите группу командой /setchat.", show_alert=True)
    if action == "warn":
        await db("UPDATE users SET warns = warns + 1 WHERE user_id=?", (int(uid),))
        row = await get_user(int(uid))
        if row["warns"] >= WARN_LIMIT:
            await db("UPDATE users SET warns=0 WHERE user_id=?", (int(uid),))
            res = await apply_punish(chat_id, int(uid), "kick")
            await cb.answer(f"{WARN_LIMIT}/{WARN_LIMIT} — кик! {res}", show_alert=True)
            await notify_target(int(uid), f"⚠️ Вы получили {WARN_LIMIT} выговора и исключены из семьи.")
        else:
            await cb.answer(f"Выговор {row['warns']}/{WARN_LIMIT}.", show_alert=True)
            await notify_target(int(uid), f"⚠️ Выговор {row['warns']}/{WARN_LIMIT} в семье.")
    else:
        res = await apply_punish(chat_id, int(uid), action)
        await cb.answer(res, show_alert=True)
        if action in ("kick", "ban"):
            await db("UPDATE users SET rank=1 WHERE user_id=?", (int(uid),))
            await notify_target(int(uid), f"Вы наказаны ({action}) в семье {FAMILY_NAME}.")

# ================== УЧЁТ АКТИВНОСТИ (РЕГИСТРИРУЕТСЯ ПОСЛЕДНИМ) ======

@router.message(F.chat.type != "private", F.from_user.is_bot == False)
async def track_activity(message: Message):
    if message.chat.id == await bound_chat():
        u = await ensure_user(message.from_user)
        await db("UPDATE users SET active_at=?, messages=messages+1 WHERE user_id=?",
                 (now_msk().timestamp(), u["user_id"]))

# ============================== ЗАПУСК ==============================

async def main():
    await init_db()
    asyncio.create_task(mp_scheduler())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
