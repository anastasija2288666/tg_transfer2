import asyncio
import json
import logging
import os
import random
from datetime import datetime
from typing import Any, Dict, List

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
    ChatWriteForbiddenError,
    FloodWaitError,
    SessionPasswordNeededError,
    UserBannedInChannelError,
)

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0").strip() or "0")

API_ID = int(os.getenv("API_ID", "2040").strip() or "2040")
API_HASH = os.getenv("API_HASH", "b18441a1ff607e10a989891a5462e627").strip()

DATA_DIR = os.getenv("DATA_DIR", "/app/data")
if not os.path.exists(DATA_DIR):
    os.makedirs(DATA_DIR, exist_ok=True)

SESSION_PATH = os.path.join(DATA_DIR, "poster_worker")
CONFIG_PATH = os.path.join(DATA_DIR, "scheduler_config.json")
MEDIA_DIR = os.path.join(DATA_DIR, "ad_media")
os.makedirs(MEDIA_DIR, exist_ok=True)


def load_config() -> Dict[str, Any]:
    default_cfg = {
        "chats": [],
        "ad_text": "",
        "ad_photo": "",
        "interval_hours": 2,
        "is_running": False,
        "last_run": "Ещё не запускался",
    }
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                default_cfg.update(data)
        except Exception as e:
            logging.error(f"Ошибка чтения конфига: {e}")
    return default_cfg


def save_config(cfg: Dict[str, Any]) -> None:
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"Ошибка сохранения конфига: {e}")


class AuthStates(StatesGroup):
    waiting_phone = State()
    waiting_code = State()
    waiting_password = State()


class ChatStates(StatesGroup):
    waiting_add_chat = State()


class AdStates(StatesGroup):
    waiting_ad_content = State()


bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

auth_clients: Dict[int, Dict[str, Any]] = {}
scheduler_task: asyncio.Task | None = None


def is_admin(user_id: int) -> bool:
    return ADMIN_ID == 0 or user_id == ADMIN_ID


def has_session() -> bool:
    return os.path.exists(SESSION_PATH + ".session")


def main_keyboard() -> InlineKeyboardMarkup:
    cfg = load_config()
    acc_status = "🟢 Аккаунт подключён" if has_session() else "🔴 1. Подключить аккаунт"
    run_btn = (
        "⏹ Остановить автопостинг"
        if cfg.get("is_running")
        else f"▶️ Запустить цикл (раз в {cfg.get('interval_hours', 2)} ч.)"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=acc_status, callback_data="menu_auth")],
            [
                InlineKeyboardButton(
                    text=f"📋 Мои чаты ({len(cfg.get('chats', []))})",
                    callback_data="menu_chats",
                )
            ],
            [InlineKeyboardButton(text="📝 Текст объявления", callback_data="menu_ad")],
            [
                InlineKeyboardButton(
                    text=f"⏱ Интервал круга: {cfg.get('interval_hours', 2)} ч.",
                    callback_data="menu_interval",
                )
            ],
            [InlineKeyboardButton(text=run_btn, callback_data="toggle_run")],
            [InlineKeyboardButton(text="🚀 Отправить один круг сейчас", callback_data="run_once")],
        ]
    )


def back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back_main")]]
    )


def get_status_text() -> str:
    cfg = load_config()
    acc = "✅ Подключён" if has_session() else "❌ Не подключён"
    chats_cnt = len(cfg.get("chats", []))
    ad_status = "✅ Задано" if cfg.get("ad_text") else "❌ Не задано"
    state = "🟢 Работает по таймеру" if cfg.get("is_running") else "⏸ Остановлен"
    return (
        "<b>📢 Планировщик публикаций в разрешённые чаты</b>\n\n"
        f"• <b>Рабочий аккаунт:</b> {acc}\n"
        f"• <b>Чатов в базе:</b> {chats_cnt} шт.\n"
        f"• <b>Объявление:</b> {ad_status}\n"
        f"• <b>Пауза между чатами:</b> случайная 10–30 сек.\n"
        f"• <b>Интервал круга:</b> каждые {cfg.get('interval_hours', 2)} ч.\n"
        f"• <b>Статус:</b> {state}\n"
        f"• <b>Последний круг:</b> {cfg.get('last_run')}"
    )


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ разрешён только владельцу бота.")
        return
    await state.clear()
    await message.answer(get_status_text(), reply_markup=main_keyboard())


@dp.callback_query(F.data == "back_main")
async def cb_back_main(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    await callback.message.edit_text(get_status_text(), reply_markup=main_keyboard())


# --- АВТОРИЗАЦИЯ РАБОЧЕГО АККАУНТА ---
@dp.callback_query(F.data == "menu_auth")
async def cb_menu_auth(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    if has_session():
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🗑 Сбросить сессию аккаунта", callback_data="reset_session")],
                [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")],
            ]
        )
        await callback.message.edit_text(
            "🟢 <b>Рабочий аккаунт уже подключён.</b>\n\n"
            "Убедитесь, что вы вручную вступили с этого аккаунта во все добавленные пиар-чаты и прошли их правила при входе.",
            reply_markup=kb,
        )
        return

    await state.set_state(AuthStates.waiting_phone)
    await callback.message.edit_text(
        "📱 <b>Подключение рабочего аккаунта</b>\n\n"
        "Введите номер телефона отдельного рабочего аккаунта в международном формате (например: <code>+79991234567</code>):",
        reply_markup=back_keyboard(),
    )


@dp.callback_query(F.data == "reset_session")
async def cb_reset_session(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    for ext in [".session", ".session-journal"]:
        p = SESSION_PATH + ext
        if os.path.exists(p):
            os.remove(p)
    cfg = load_config()
    cfg["is_running"] = False
    save_config(cfg)
    await callback.answer("Сессия удалена!", show_alert=True)
    await callback.message.edit_text(get_status_text(), reply_markup=main_keyboard())


@dp.message(AuthStates.waiting_phone)
async def process_phone(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    phone = message.text.strip()
    client = TelegramClient(SESSION_PATH, API_ID, API_HASH)
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
        auth_clients[message.from_user.id] = {
            "client": client,
            "phone": phone,
            "phone_code_hash": sent.phone_code_hash,
        }
        await state.set_state(AuthStates.waiting_code)
        await message.answer(
            "🔑 Код подтверждения отправлен в Telegram на этот аккаунт.\n"
            "Введите полученный код (можно с пробелами или дефисом, например <code>12-345</code>):",
            reply_markup=back_keyboard(),
        )
    except Exception as e:
        await client.disconnect()
        await message.answer(f"❌ Ошибка отправки кода: <code>{e}</code>", reply_markup=back_keyboard())


@dp.message(AuthStates.waiting_code)
async def process_code(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = auth_clients.get(message.from_user.id)
    if not data:
        await state.clear()
        await message.answer("⚠️ Сессия авторизации истекла. Начните заново.", reply_markup=main_keyboard())
        return

    code = "".join(ch for ch in message.text if ch.isdigit())
    client: TelegramClient = data["client"]
    try:
        await client.sign_in(
            phone=data["phone"],
            code=code,
            phone_code_hash=data["phone_code_hash"],
        )
        await client.disconnect()
        auth_clients.pop(message.from_user.id, None)
        await state.clear()
        await message.answer("✅ <b>Рабочий аккаунт успешно подключён!</b>", reply_markup=main_keyboard())
    except SessionPasswordNeededError:
        await state.set_state(AuthStates.waiting_password)
        await message.answer(
            "🔐 На аккаунте включена двухэтапная аутентификация (облачный пароль).\nВведите пароль:",
            reply_markup=back_keyboard(),
        )
    except Exception as e:
        await message.answer(f"❌ Ошибка входа: <code>{e}</code>\nПопробуйте ввести код ещё раз:", reply_markup=back_keyboard())


@dp.message(AuthStates.waiting_password)
async def process_password(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = auth_clients.get(message.from_user.id)
    if not data:
        await state.clear()
        return
    client: TelegramClient = data["client"]
    try:
        await client.sign_in(password=message.text.strip())
        await client.disconnect()
        auth_clients.pop(message.from_user.id, None)
        await state.clear()
        await message.answer("✅ <b>Рабочий аккаунт успешно подключён!</b>", reply_markup=main_keyboard())
    except Exception as e:
        await message.answer(f"❌ Неверный пароль: <code>{e}</code>", reply_markup=back_keyboard())


# --- УПРАВЛЕНИЕ СПИСКОМ ЧАТОВ ---
def chats_keyboard(chats: List[str]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="➕ Добавить чат / список чатов", callback_data="add_chat")]
    ]
    for idx, ch in enumerate(chats):
        rows.append([InlineKeyboardButton(text=f"❌ Удалить {ch}", callback_data=f"del_chat:{idx}")])
    rows.append([InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "menu_chats")
async def cb_menu_chats(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    cfg = load_config()
    chats = cfg.get("chats", [])
    list_text = "\n".join([f"{i+1}. <code>{c}</code>" for i, c in enumerate(chats)]) or "<i>Список пока пуст</i>"
    await callback.message.edit_text(
        f"📋 <b>Ваши проверенные чаты ({len(chats)} шт.):</b>\n\n{list_text}\n\n"
        "<i>Добавляйте только открытые чаты, куда вы уже вступили вручную и где разрешены объявления.</i>",
        reply_markup=chats_keyboard(chats),
    )


@dp.callback_query(F.data == "add_chat")
async def cb_add_chat(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(ChatStates.waiting_add_chat)
    await callback.message.edit_text(
        "➕ <b>Добавление чатов</b>\n\n"
        "Отправьте <code>@username</code> чата или ссылку вида <code>https://t.me/username</code>.\n"
        "Можно отправить сразу несколько чатов — каждый с новой строки!",
        reply_markup=back_keyboard(),
    )


@dp.message(ChatStates.waiting_add_chat)
async def process_add_chat(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    lines = [line.strip() for line in message.text.splitlines() if line.strip()]
    cfg = load_config()
    chats = cfg.get("chats", [])
    added = 0
    for raw in lines:
        clean = raw.replace("https://t.me/", "@").replace("http://t.me/", "@").replace("t.me/", "@")
        if not clean.startswith("@") and not clean.startswith("-100"):
            clean = "@" + clean
        if clean not in chats:
            chats.append(clean)
            added += 1
    cfg["chats"] = chats
    save_config(cfg)
    await state.clear()
    await message.answer(
        f"✅ Добавлено чатов: <b>{added}</b>. Всего в списке: <b>{len(chats)}</b>.",
        reply_markup=chats_keyboard(chats),
    )


@dp.callback_query(F.data.startswith("del_chat:"))
async def cb_del_chat(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    idx = int(callback.data.split(":")[1])
    cfg = load_config()
    chats = cfg.get("chats", [])
    if 0 <= idx < len(chats):
        removed = chats.pop(idx)
        cfg["chats"] = chats
        save_config(cfg)
        await callback.answer(f"Удалён {removed}")
    list_text = "\n".join([f"{i+1}. <code>{c}</code>" for i, c in enumerate(chats)]) or "<i>Список пока пуст</i>"
    await callback.message.edit_text(
        f"📋 <b>Ваши проверенные чаты ({len(chats)} шт.):</b>\n\n{list_text}",
        reply_markup=chats_keyboard(chats),
    )


# --- НАСТРОЙКА ТЕКСТА ОБЪЯВЛЕНИЯ ---
@dp.callback_query(F.data == "menu_ad")
async def cb_menu_ad(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    cfg = load_config()
    current_text = cfg.get("ad_text") or "<i>Не задано</i>"
    has_photo = "Да (прикреплено фото)" if cfg.get("ad_photo") else "Нет (только текст)"
    await state.set_state(AdStates.waiting_ad_content)
    await callback.message.edit_text(
        "📝 <b>Настройка рекламного объявления</b>\n\n"
        f"<b>Текущий текст:</b>\n{current_text}\n\n"
        f"<b>Картинка:</b> {has_photo}\n\n"
        "👉 Отправьте сюда новый текст объявления (или фото с подписью), чтобы обновить пост:",
        reply_markup=back_keyboard(),
    )


@dp.message(AdStates.waiting_ad_content)
async def process_ad_content(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    cfg = load_config()
    if message.photo:
        photo = message.photo[-1]
        file_path = os.path.join(MEDIA_DIR, "ad_banner.jpg")
        await bot.download(photo, destination=file_path)
        cfg["ad_photo"] = file_path
        cfg["ad_text"] = message.caption or ""
    elif message.text:
        cfg["ad_photo"] = ""
        cfg["ad_text"] = message.text
    else:
        await message.answer("⚠️ Пожалуйста, отправьте текст или фото с текстом.")
        return

    save_config(cfg)
    await state.clear()
    await message.answer("✅ <b>Объявление успешно сохранено!</b>", reply_markup=main_keyboard())


# --- ВЫБОР ИНТЕРВАЛА ---
@dp.callback_query(F.data == "menu_interval")
async def cb_menu_interval(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Раз в 1 час", callback_data="set_int:1"),
                InlineKeyboardButton(text="Раз в 2 часа", callback_data="set_int:2"),
            ],
            [
                InlineKeyboardButton(text="Раз в 4 часа", callback_data="set_int:4"),
                InlineKeyboardButton(text="Раз в 6 часов", callback_data="set_int:6"),
            ],
            [
                InlineKeyboardButton(text="Раз в 12 часов", callback_data="set_int:12"),
                InlineKeyboardButton(text="Раз в 24 часа", callback_data="set_int:24"),
            ],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back_main")],
        ]
    )
    await callback.message.edit_text(
        "⏱ <b>Выберите интервал между кругами рассылки:</b>\n\n"
        "<i>Внутри одного круга бот всегда делает случайную паузу 10–30 секунд между чатами.</i>",
        reply_markup=kb,
    )


@dp.callback_query(F.data.startswith("set_int:"))
async def cb_set_interval(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    hours = int(callback.data.split(":")[1])
    cfg = load_config()
    cfg["interval_hours"] = hours
    save_config(cfg)
    await callback.answer(f"Установлен интервал: {hours} ч.")
    await callback.message.edit_text(get_status_text(), reply_markup=main_keyboard())


# --- ФУНКЦИЯ ВЫПОЛНЕНИЯ ОДНОГО КРУГА ---
async def run_broadcast_round(notify_chat_id: int | None = None) -> None:
    cfg = load_config()
    chats = cfg.get("chats", [])
    ad_text = cfg.get("ad_text", "").strip()
    ad_photo = cfg.get("ad_photo", "").strip()

    if not has_session() or not chats or (not ad_text and not ad_photo):
        if notify_chat_id:
            await bot.send_message(
                notify_chat_id,
                "⚠️ Проверьте перед запуском: подключён ли аккаунт, добавлены ли чаты и задан ли текст объявления.",
            )
        return

    if notify_chat_id:
        await bot.send_message(
            notify_chat_id,
            f"🚀 Начинаю круг отправки по <b>{len(chats)}</b> чатам со случайной паузой 10–30 сек...",
        )

    client = TelegramClient(SESSION_PATH, API_ID, API_HASH)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        if notify_chat_id:
            await bot.send_message(notify_chat_id, "❌ Сессия аккаунта недействительна. Переподключите аккаунт.")
        return

    sent_ok = 0
    skipped = []

    for idx, chat in enumerate(chats):
        try:
            if ad_photo and os.path.exists(ad_photo):
                await client.send_file(chat, ad_photo, caption=ad_text)
            else:
                await client.send_message(chat, ad_text)
            sent_ok += 1
        except FloodWaitError as fw:
            skipped.append(f"{chat} (лимит ожидания {fw.seconds} сек.)")
            await asyncio.sleep(min(fw.seconds, 60))
        except (ChatWriteForbiddenError, UserBannedInChannelError):
            skipped.append(f"{chat} (отправка закрыта или нужна проверка в чате)")
        except Exception as e:
            skipped.append(f"{chat} ({type(e).__name__})")

        if idx < len(chats) - 1:
            delay = random.randint(10, 30)
            await asyncio.sleep(delay)

    await client.disconnect()

    cfg = load_config()
    cfg["last_run"] = datetime.now().strftime("%d.%m.%Y %H:%M")
    save_config(cfg)

    report = (
        f"✅ <b>Круг отправки завершён!</b>\n\n"
        f"• Успешно отправлено: <b>{sent_ok}</b> из <b>{len(chats)}</b>"
    )
    if skipped:
        skipped_str = "\n".join([f"— <code>{s}</code>" for s in skipped[:15]])
        report += f"\n\n⚠️ <b>Пропущены (проверьте правила чата вручную):</b>\n{skipped_str}"

    target_id = notify_chat_id or ADMIN_ID
    if target_id:
        try:
            await bot.send_message(target_id, report)
        except Exception:
            pass


async def scheduler_worker():
    while True:
        cfg = load_config()
        if cfg.get("is_running"):
            await run_broadcast_round()
            cfg = load_config()
            wait_sec = max(1, int(cfg.get("interval_hours", 2))) * 3600
            for _ in range(wait_sec // 5):
                if not load_config().get("is_running"):
                    break
                await asyncio.sleep(5)
        else:
            await asyncio.sleep(5)


@dp.callback_query(F.data == "toggle_run")
async def cb_toggle_run(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    cfg = load_config()
    if not cfg.get("is_running"):
        if not has_session() or not cfg.get("chats") or not cfg.get("ad_text"):
            await callback.answer(
                "Сначала подключите аккаунт, добавьте хотя бы 1 чат и задайте текст объявления!",
                show_alert=True,
            )
            return
        cfg["is_running"] = True
        save_config(cfg)
        await callback.answer("Автопостинг запущен!", show_alert=True)
    else:
        cfg["is_running"] = False
        save_config(cfg)
        await callback.answer("Автопостинг остановлен!", show_alert=True)

    await callback.message.edit_text(get_status_text(), reply_markup=main_keyboard())


@dp.callback_query(F.data == "run_once")
async def cb_run_once(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.answer("Запускаю тестовый круг...")
    asyncio.create_task(run_broadcast_round(notify_chat_id=callback.from_user.id))


async def main():
    global scheduler_task
    scheduler_task = asyncio.create_task(scheduler_worker())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
