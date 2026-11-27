import asyncio
import json
import logging
import os
import random
import re
import sqlite3
import subprocess
import sys
from datetime import datetime

# Автоматическая установка недостающих библиотек при старте
def ensure_packages():
    required = {
        "aiogram": "aiogram>=3.18.0",
        "telethon": "telethon",
    }
    for module_name, package_spec in required.items():
        try:
            __import__(module_name)
        except ImportError:
            print(f"Устанавливаю {package_spec}...")
            subprocess.check_call([sys.executable, "-m", "pip", "install", package_spec])

ensure_packages()

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from telethon import TelegramClient
from telethon.errors import (
    ChatAdminRequiredError,
    ChatWriteForbiddenError,
    FloodWaitError,
    SessionPasswordNeededError,
    UserBannedInChannelError,
)

# ================= НАСТРОЙКИ =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "0").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.isdigit() else 0

API_ID = int(os.getenv("API_ID", "2040"))
API_HASH = os.getenv("API_HASH", "b18441a1ff607e10a989891a5462e627")

SESSION_NAME = "scheduler_session"
DB_PATH = "scheduler.db"
MEDIA_DIR = "media_cache"
os.makedirs(MEDIA_DIR, exist_ok=True)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ================= БАЗА ДАННЫХ =================
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_link TEXT UNIQUE NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    defaults = {
        "post_text": "Привет! Разрабатываю Telegram-ботов под ключ на Python без ежемесячных подписок. Пишите в ЛС!",
        "post_photo": "",
        "interval_hours": "2",
        "is_running": "0",
        "total_sent": "0",
        "last_run": "Ещё не запускался",
    }
    for k, v in defaults.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()


def get_setting(key: str, default: str = "") -> str:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else default


def set_setting(key: str, value: str):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()
    conn.close()


def get_chats() -> list[str]:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT chat_link FROM chats ORDER BY id ASC")
    rows = [r[0] for r in cur.fetchall()]
    conn.close()
    return rows


def add_chat(link: str) -> bool:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    try:
        cur.execute("INSERT INTO chats (chat_link) VALUES (?)", (link,))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()


def remove_chat(link: str):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM chats WHERE chat_link = ?", (link,))
    conn.commit()
    conn.close()


def clear_chats():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM chats")
    conn.commit()
    conn.close()


# ================= СОСТОЯНИЯ =================
class AuthStates(StatesGroup):
    waiting_phone = State()
    waiting_code = State()
    waiting_password = State()


class ContentStates(StatesGroup):
    waiting_post = State()
    waiting_chats_add = State()


# ================= ГЛОБАЛЬНЫЕ ПЕРЕМЕННЫЕ =================
auth_clients: dict[int, TelegramClient] = {}
scheduler_task: asyncio.Task | None = None


def normalize_chat_link(raw: str) -> str:
    s = raw.strip()
    s = re.sub(r"^https?://t\.me/", "@", s)
    s = re.sub(r"^t\.me/", "@", s)
    if not s.startswith("@") and not s.startswith("-100") and "+" not in s:
        s = "@" + s
    return s


async def is_account_authorized() -> bool:
    if not os.path.exists(f"{SESSION_NAME}.session"):
        return False
    client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
    try:
        await client.connect()
        ok = await client.is_user_authorized()
        return ok
    except Exception:
        return False
    finally:
        await client.disconnect()


# ================= КЛАВИАТУРЫ =================
def main_menu_kb(is_running: bool) -> InlineKeyboardMarkup:
    run_btn = (
        InlineKeyboardButton(text="⏹ Остановить рассылку", callback_data="toggle_run", style="danger")
        if is_running
        else InlineKeyboardButton(text="▶️ Запустить автопостинг", callback_data="toggle_run", style="success")
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔑 1. Подключить рабочий аккаунт", callback_data="auth_start", style="primary")],
            [InlineKeyboardButton(text="📋 2. Список моих чатов", callback_data="manage_chats")],
            [InlineKeyboardButton(text="📝 3. Текст / фото объявления", callback_data="edit_post")],
            [InlineKeyboardButton(text="⏱ 4. Интервал между кругами", callback_data="choose_interval")],
            [run_btn],
            [InlineKeyboardButton(text="🚀 Сделать 1 круг прямо сейчас", callback_data="run_once")],
            [InlineKeyboardButton(text="🗑 Сбросить сессию аккаунта", callback_data="logout_account", style="danger")],
        ]
    )


def back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ В главное меню", callback_data="main_menu")]]
    )


# ================= ТЕКСТ СТАТУСА =================
async def build_status_text() -> str:
    acc_ok = await is_account_authorized()
    chats = get_chats()
    interval = get_setting("interval_hours", "2")
    is_running = get_setting("is_running", "0") == "1"
    total_sent = get_setting("total_sent", "0")
    last_run = get_setting("last_run", "Ещё не запускался")
    post_text = get_setting("post_text", "")
    has_photo = bool(get_setting("post_photo", ""))

    acc_status = "✅ Подключён" if acc_ok else "❌ Не подключён"
    run_status = "🟢 Работает по таймеру" if is_running else "🔴 Остановлен"
    media_label = "🖼 Фото + текст" if has_photo else "📄 Только текст"
    preview = (post_text[:90] + "...") if len(post_text) > 90 else post_text

    return (
        "<b>📢 Планировщик публикаций по проверенным чатам</b>\n\n"
        f"• <b>Рабочий аккаунт:</b> {acc_status}\n"
        f"• <b>Статус цикла:</b> {run_status}\n"
        f"• <b>Чатов в базе:</b> {len(chats)} шт.\n"
        f"• <b>Интервал круга:</b> каждые {interval} ч.\n"
        f"• <b>Пауза между чатами:</b> 10–30 сек. (случайная)\n"
        f"• <b>Формат поста:</b> {media_label}\n"
        f"• <b>Всего отправлено:</b> {total_sent} сообщ.\n"
        f"• <b>Последний круг:</b> {last_run}\n\n"
        f"<b>Текущий текст объявления:</b>\n<i>{preview}</i>"
    )


# ================= ОТПРАВКА ОДНОГО КРУГА =================
async def send_one_round(bot: Bot, notify_admin: bool = True):
    chats = get_chats()
    if not chats:
        if notify_admin and ADMIN_ID:
            await bot.send_message(ADMIN_ID, "⚠️ Список чатов пуст! Добавьте проверенные чаты в меню.")
        return

    if not await is_account_authorized():
        set_setting("is_running", "0")
        if notify_admin and ADMIN_ID:
            await bot.send_message(ADMIN_ID, "⚠️ Рабочий аккаунт не подключён или сессия слетела. Подключите его заново.")
        return

    post_text = get_setting("post_text", "")
    post_photo = get_setting("post_photo", "")

    client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
    sent_count = 0
    skipped_list = []

    try:
        await client.connect()
        for idx, chat in enumerate(chats, start=1):
            try:
                if post_photo and os.path.exists(post_photo):
                    await client.send_file(chat, post_photo, caption=post_text)
                else:
                    await client.send_message(chat, post_text)
                sent_count += 1
            except FloodWaitError as fw:
                wait_sec = min(fw.seconds + 5, 120)
                skipped_list.append(f"{chat} (пауза лимита {fw.seconds}с)")
                await asyncio.sleep(wait_sec)
            except (ChatWriteForbiddenError, ChatAdminRequiredError, UserBannedInChannelError):
                skipped_list.append(f"{chat} (закрыта отправка / нужна подписка)")
            except Exception as e:
                skipped_list.append(f"{chat} ({type(e).__name__})")

            if idx < len(chats):
                delay = random.randint(10, 30)
                await asyncio.sleep(delay)

    finally:
        await client.disconnect()

    prev_total = int(get_setting("total_sent", "0"))
    set_setting("total_sent", str(prev_total + sent_count))
    set_setting("last_run", datetime.now().strftime("%d.%m %H:%M"))

    if notify_admin and ADMIN_ID:
        report = (
            f"✅ <b>Круг публикации завершён!</b>\n\n"
            f"• Отправлено в чаты: <b>{sent_count} из {len(chats)}</b>\n"
        )
        if skipped_list:
            skipped_str = "\n".join(f"— {item}" for item in skipped_list[:15])
            report += f"\n⚠️ <b>Пропущены чаты:</b>\n{skipped_str}"
        await bot.send_message(ADMIN_ID, report)


async def scheduler_loop(bot: Bot):
    while True:
        try:
            if get_setting("is_running", "0") == "1":
                await send_one_round(bot, notify_admin=True)
                hours = float(get_setting("interval_hours", "2"))
                await asyncio.sleep(max(hours * 3600, 60))
            else:
                await asyncio.sleep(10)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Ошибка в цикле рассылки: {e}")
            await asyncio.sleep(30)


# ================= ОБРАБОТЧИКИ БОТА =================
def is_owner(user_id: int) -> bool:
    return ADMIN_ID == 0 or user_id == ADMIN_ID


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения!")

    init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())

    global scheduler_task
    scheduler_task = asyncio.create_task(scheduler_loop(bot))

    @dp.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext):
        if not is_owner(message.from_user.id):
            await message.answer(f"⛔ Доступ закрыт. Ваш ID: <code>{message.from_user.id}</code>")
            return
        await state.clear()
        text = await build_status_text()
        is_running = get_setting("is_running", "0") == "1"
        await message.answer(text, reply_markup=main_menu_kb(is_running))

    @dp.callback_query(F.data == "main_menu")
    async def cb_main_menu(call: CallbackQuery, state: FSMContext):
        if not is_owner(call.from_user.id):
            return
        await state.clear()
        text = await build_status_text()
        is_running = get_setting("is_running", "0") == "1"
        await call.message.edit_text(text, reply_markup=main_menu_kb(is_running))

    # --- АВТОРИЗАЦИЯ АККАУНТА ---
    @dp.callback_query(F.data == "auth_start")
    async def cb_auth_start(call: CallbackQuery, state: FSMContext):
        if not is_owner(call.from_user.id):
            return
        await state.set_state(AuthStates.waiting_phone)
        await call.message.edit_text(
            "📱 <b>Подключение рабочего аккаунта</b>\n\n"
            "Введите номер телефона в международном формате (например: <code>+79991234567</code>):",
            reply_markup=back_kb(),
        )

    @dp.message(AuthStates.waiting_phone)
    async def process_phone(message: Message, state: FSMContext):
        if not is_owner(message.from_user.id):
            return
        phone = re.sub(r"[^\d+]", "", message.text or "")
        if not phone.startswith("+"):
            phone = "+" + phone

        client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
        await client.connect()
        try:
            sent = await client.send_code_request(phone)
            auth_clients[message.from_user.id] = client
            await state.update_data(phone=phone, phone_code_hash=sent.phone_code_hash)
            await state.set_state(AuthStates.waiting_code)
            await message.answer(
                "📩 <b>Код отправлен в Telegram!</b>\n\n"
                "⚠️ <b>Важно:</b> чтобы Telegram не заблокировал вход, вводите цифры кода <b>через пробел</b> (например: <code>4 8 2 9 1</code>):",
                reply_markup=back_kb(),
            )
        except Exception as e:
            await client.disconnect()
            await message.answer(f"❌ Ошибка отправки кода: <code>{e}</code>", reply_markup=back_kb())

    @dp.message(AuthStates.waiting_code)
    async def process_code(message: Message, state: FSMContext):
        if not is_owner(message.from_user.id):
            return
        code = re.sub(r"\D", "", message.text or "")
        data = await state.get_data()
        client = auth_clients.get(message.from_user.id)
        if not client:
            await message.answer("⚠️ Сессия авторизации устарела, начните заново.", reply_markup=back_kb())
            return

        try:
            await client.sign_in(phone=data["phone"], code=code, phone_code_hash=data["phone_code_hash"])
            await client.disconnect()
            auth_clients.pop(message.from_user.id, None)
            await state.clear()
            text = await build_status_text()
            await message.answer("✅ <b>Рабочий аккаунт успешно подключён!</b>\n\n" + text, reply_markup=main_menu_kb(False))
        except SessionPasswordNeededError:
            await state.set_state(AuthStates.waiting_password)
            await message.answer("🔐 На аккаунте включена двухфакторная защита (2FA). Введите облачный пароль:", reply_markup=back_kb())
        except Exception as e:
            await message.answer(f"❌ Ошибка входа: <code>{e}</code>\nПопробуйте ввести код ещё раз через пробел:", reply_markup=back_kb())

    @dp.message(AuthStates.waiting_password)
    async def process_password(message: Message, state: FSMContext):
        if not is_owner(message.from_user.id):
            return
        client = auth_clients.get(message.from_user.id)
        if not client:
            await message.answer("⚠️ Сессия устарела, начните заново.", reply_markup=back_kb())
            return
        try:
            await client.sign_in(password=(message.text or "").strip())
            await client.disconnect()
            auth_clients.pop(message.from_user.id, None)
            await state.clear()
            text = await build_status_text()
            await message.answer("✅ <b>Аккаунт подключён с 2FA!</b>\n\n" + text, reply_markup=main_menu_kb(False))
        except Exception as e:
            await message.answer(f"❌ Неверный пароль: <code>{e}</code>", reply_markup=back_kb())

    @dp.callback_query(F.data == "logout_account")
    async def cb_logout(call: CallbackQuery):
        if not is_owner(call.from_user.id):
            return
        set_setting("is_running", "0")
        for ext in ("", "-journal"):
            path = f"{SESSION_NAME}.session{ext}"
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
        text = await build_status_text()
        await call.message.edit_text("🗑 <b>Сессия аккаунта удалена.</b>\n\n" + text, reply_markup=main_menu_kb(False))

    # --- УПРАВЛЕНИЕ СПИСКОМ ЧАТОВ ---
    @dp.callback_query(F.data == "manage_chats")
    async def cb_manage_chats(call: CallbackQuery):
        if not is_owner(call.from_user.id):
            return
        chats = get_chats()
        chat_lines = "\n".join(f"{i}. {c}" for i, c in enumerate(chats, 1)) if chats else "<i>Список пока пуст</i>"
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="➕ Добавить чаты", callback_data="add_chats", style="success")],
                [InlineKeyboardButton(text="🧹 Очистить весь список", callback_data="clear_all_chats", style="danger")],
                [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="main_menu")],
            ]
        )
        await call.message.edit_text(
            f"📋 <b>Проверенные чаты для публикации ({len(chats)} шт.):</b>\n\n{chat_lines}\n\n"
            "<i>Добавляйте только те открытые чаты, в которые вы вступили вручную и где разрешены объявления.</i>",
            reply_markup=kb,
        )

    @dp.callback_query(F.data == "add_chats")
    async def cb_add_chats(call: CallbackQuery, state: FSMContext):
        if not is_owner(call.from_user.id):
            return
        await state.set_state(ContentStates.waiting_chats_add)
        await call.message.edit_text(
            "➕ <b>Добавление чатов</b>\n\n"
            "Отправьте список ссылок или <code>@username</code> чатов (каждый с новой строки или через пробел):\n"
            "<code>@piar_chat1\nhttps://t.me/freelance_chat2</code>",
            reply_markup=back_kb(),
        )

    @dp.message(ContentStates.waiting_chats_add)
    async def process_add_chats(message: Message, state: FSMContext):
        if not is_owner(message.from_user.id):
            return
        items = re.split(r"[\s,;]+", (message.text or "").strip())
        added = 0
        for item in items:
            if len(item) >= 3:
                norm = normalize_chat_link(item)
                if add_chat(norm):
                    added += 1
        await state.clear()
        await message.answer(f"✅ Добавлено новых чатов: <b>{added}</b> (всего в базе: {len(get_chats())}).", reply_markup=back_kb())

    @dp.callback_query(F.data == "clear_all_chats")
    async def cb_clear_all_chats(call: CallbackQuery):
        if not is_owner(call.from_user.id):
            return
        clear_chats()
        await call.message.edit_text("🧹 Список чатов полностью очищен.", reply_markup=back_kb())

    # --- РЕДАКТИРОВАНИЕ ОБЪЯВЛЕНИЯ ---
    @dp.callback_query(F.data == "edit_post")
    async def cb_edit_post(call: CallbackQuery, state: FSMContext):
        if not is_owner(call.from_user.id):
            return
        await state.set_state(ContentStates.waiting_post)
        await call.message.edit_text(
            "📝 <b>Настройка рекламного объявления</b>\n\n"
            "Отправьте новым сообщением <b>текст объявления</b> или <b>фотографию с подписью</b>, которое бот будет публиковать в чаты:",
            reply_markup=back_kb(),
        )

    @dp.message(ContentStates.waiting_post)
    async def process_edit_post(message: Message, state: FSMContext):
        if not is_owner(message.from_user.id):
            return
        if message.photo:
            photo = message.photo[-1]
            file_path = os.path.join(MEDIA_DIR, "ad_banner.jpg")
            await message.bot.download(photo, destination=file_path)
            set_setting("post_photo", file_path)
            set_setting("post_text", message.caption or "")
        else:
            set_setting("post_photo", "")
            set_setting("post_text", message.text or "")

        await state.clear()
        await message.answer("✅ Объявление успешно сохранено!", reply_markup=back_kb())

    # --- ВЫБОР ИНТЕРВАЛА ---
    @dp.callback_query(F.data == "choose_interval")
    async def cb_choose_interval(call: CallbackQuery):
        if not is_owner(call.from_user.id):
            return
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Каждые 1 ч.", callback_data="set_int_1"),
                    InlineKeyboardButton(text="Каждые 2 ч.", callback_data="set_int_2"),
                ],
                [
                    InlineKeyboardButton(text="Каждые 4 ч.", callback_data="set_int_4"),
                    InlineKeyboardButton(text="Каждые 6 ч.", callback_data="set_int_6"),
                ],
                [
                    InlineKeyboardButton(text="Каждые 12 ч.", callback_data="set_int_12"),
                    InlineKeyboardButton(text="Раз в 24 ч.", callback_data="set_int_24"),
                ],
                [InlineKeyboardButton(text="⬅️ В главное меню", callback_data="main_menu")],
            ]
        )
        await call.message.edit_text("⏱ <b>Выберите интервал между полными кругами публикации:</b>", reply_markup=kb)

    @dp.callback_query(F.data.startswith("set_int_"))
    async def cb_set_interval(call: CallbackQuery):
        if not is_owner(call.from_user.id):
            return
        hours = call.data.replace("set_int_", "")
        set_setting("interval_hours", hours)
        text = await build_status_text()
        is_running = get_setting("is_running", "0") == "1"
        await call.message.edit_text(f"✅ Установлен интервал: <b>каждые {hours} ч.</b>\n\n" + text, reply_markup=main_menu_kb(is_running))

    # --- ЗАПУСК И ОСТАНОВКА ---
    @dp.callback_query(F.data == "toggle_run")
    async def cb_toggle_run(call: CallbackQuery):
        if not is_owner(call.from_user.id):
            return
        cur_state = get_setting("is_running", "0") == "1"
        new_state = not cur_state
        set_setting("is_running", "1" if new_state else "0")
        text = await build_status_text()
        await call.message.edit_text(text, reply_markup=main_menu_kb(new_state))

    @dp.callback_query(F.data == "run_once")
    async def cb_run_once(call: CallbackQuery):
        if not is_owner(call.from_user.id):
            return
        await call.answer("🚀 Запускаю 1 круг публикации в фоне...")
        asyncio.create_task(send_one_round(bot, notify_admin=True))

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
