import asyncio
import logging
import os
import re
import threading
from typing import Any, Dict, Set

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from FunPayAPI import Account, Runner, enums

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.environ["BOT_TOKEN"]
FUNPAY_GOLDEN_KEY = os.environ["FUNPAY_GOLDEN_KEY"]
ADMIN_ID = int(os.environ["ADMIN_ID"])

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

greeting_template: str = (
    "Здравствуйте, [namebuy]! Я скоро отвечу, напишите пока детали заказа."
)
welcomed_chats: Set[int] = set()

funpay_account: Account | None = None
loop: asyncio.AbstractEventLoop | None = None


class GreetingStates(StatesGroup):
    waiting_for_template = State()


def is_admin(user_id: int | None) -> bool:
    return user_id == ADMIN_ID


def get_main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Статус FunPay", callback_data="status"),
                InlineKeyboardButton(text="✏️ Приветствие", callback_data="edit_greeting"),
            ],
            [
                InlineKeyboardButton(text="🔄 Сброс чатов", callback_data="reset_chats"),
            ],
        ]
    )


def get_back_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="◀️ В меню", callback_data="menu")]
        ]
    )


def format_greeting(template: str, buyer_name: str) -> str:
    result = template.replace("[namebuy]", buyer_name)
    result = result.replace("[ник]", buyer_name)
    return result


def _extract_balance_from_obj(obj: Any) -> str | None:
    if obj is None:
        return None
    if isinstance(obj, (int, float)):
        return f"{obj} ₽"
    if isinstance(obj, dict):
        parts = []
        for k, v in obj.items():
            parts.append(f"{k}: {v}")
        return ", ".join(parts) if parts else None
    for attr in ("total_rub", "rub", "balance", "amount", "value"):
        val = getattr(obj, attr, None)
        if isinstance(val, (int, float)):
            return f"{val} ₽"
    return None


def get_balance_safe(acc: Account) -> str:
    """Пробует достать баланс из разных версий FunPayAPI без падения."""
    for attr in ("balance", "rub_balance", "balance_rub"):
        val = getattr(acc, attr, None)
        parsed = _extract_balance_from_obj(val)
        if parsed:
            return parsed

    get_bal = getattr(acc, "get_balance", None)
    if callable(get_bal):
        for call in (
            lambda: get_bal(),
            lambda: get_bal(getattr(acc, "id", None)),
        ):
            try:
                res = call()
                parsed = _extract_balance_from_obj(res)
                if parsed:
                    return parsed
            except Exception:
                continue

    # Резервный парсинг со страницы аккаунта/финансов, если html доступен
    html = getattr(acc, "html", None)
    if isinstance(html, str) and html:
        match = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:₽|RUB|руб)", html)
        if match:
            return f"{match.group(1)} ₽"

    return "недоступен (проверь в кабинете FunPay)"


def notify_admin_sync(text: str) -> None:
    if loop is None:
        return
    asyncio.run_coroutine_threadsafe(
        bot.send_message(chat_id=ADMIN_ID, text=text),
        loop,
    )


def funpay_worker() -> None:
    global funpay_account
    acc = Account(FUNPAY_GOLDEN_KEY).get()
    funpay_account = acc
    balance_text = get_balance_safe(acc)
    notify_admin_sync(
        "\n".join([
            f"✅ FunPay подключён: {acc.username}",
            f"Баланс: {balance_text}",
        ])
    )

    runner = Runner(acc)
    for event in runner.listen(requests_delay=4):
        if event.type is enums.EventTypes.NEW_MESSAGE:
            msg = event.message
            if msg.author_id == acc.id:
                continue

            chat_id = msg.chat_id
            buyer_name = msg.author or "покупатель"

            if chat_id not in welcomed_chats:
                welcomed_chats.add(chat_id)
                reply_text = format_greeting(greeting_template, buyer_name)
                acc.send_message(chat_id, reply_text)
                notify_admin_sync(
                    "\n".join([
                        f"👋 Первый контакт в чате с {buyer_name}:",
                        f"Клиент: {msg.text}",
                        f"Бот: {reply_text}",
                    ])
                )
            else:
                notify_admin_sync(f"✉️ Новое сообщение от {buyer_name}: {msg.text}")

        elif event.type is enums.EventTypes.NEW_ORDER:
            order = event.order
            notify_admin_sync(
                "\n".join([
                    f"🛒 Новый заказ #{order.id}",
                    f"Покупатель: {order.buyer_username}",
                    f"Товар: {order.description}",
                    f"Сумма: {order.price} ₽",
                ])
            )


@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(
        "\n".join([
            "Панель управления FunPay-помощником:",
            f"Текущее приветствие: {greeting_template}",
            "Переменные: [namebuy] (имя покупателя)",
        ]),
        reply_markup=get_main_menu(),
    )


@dp.message(Command("set_greeting"))
async def cmd_set_greeting(message: Message) -> None:
    global greeting_template
    if not message.from_user or not is_admin(message.from_user.id):
        return
    text = (message.text or "").replace("/set_greeting", "", 1).strip()
    if not text:
        await message.answer("Формат: /set_greeting Здравствуйте, [namebuy]! Скоро отвечу.")
        return
    greeting_template = text
    await message.answer(f"✅ Приветствие обновлено:\n{greeting_template}", reply_markup=get_main_menu())


@dp.callback_query(F.data == "menu")
async def cb_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(
        "\n".join([
            "Панель управления FunPay-помощником:",
            f"Текущее приветствие: {greeting_template}",
            "Переменные: [namebuy] (имя покупателя)",
        ]),
        reply_markup=get_main_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "status")
async def cb_status(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    if funpay_account is None:
        await callback.message.edit_text("FunPay ещё подключается...", reply_markup=get_back_menu())
        await callback.answer()
        return
    acc = await asyncio.to_thread(funpay_account.get)
    balance_text = await asyncio.to_thread(get_balance_safe, acc)
    await callback.message.edit_text(
        "\n".join([
            "📊 <b>Статус FunPay</b>",
            "",
            f"Аккаунт: <b>{acc.username}</b>",
            f"Баланс: {balance_text}",
            f"Приветствие отправлено в чатов: {len(welcomed_chats)}",
        ]),
        parse_mode="HTML",
        reply_markup=get_back_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "edit_greeting")
async def cb_edit_greeting(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(GreetingStates.waiting_for_template)
    await callback.message.edit_text(
        "\n".join([
            "Отправь новый текст приветствия.",
            "Доступная переменная: <code>[namebuy]</code>",
            "",
            f"Сейчас: <code>{greeting_template}</code>",
        ]),
        parse_mode="HTML",
        reply_markup=get_back_menu(),
    )
    await callback.answer()


@dp.message(GreetingStates.waiting_for_template, F.text)
async def state_greeting(message: Message, state: FSMContext) -> None:
    global greeting_template
    if not message.from_user or not is_admin(message.from_user.id):
        return
    new_text = message.text.strip()
    if not new_text:
        await message.answer("Текст не может быть пустым.")
        return
    greeting_template = new_text
    await state.clear()
    preview = format_greeting(greeting_template, "Buyer")
    await message.answer(
        "\n".join([
            "✅ Приветствие сохранено:",
            f"Шаблон: {greeting_template}",
            f"Пример: {preview}",
        ]),
        reply_markup=get_main_menu(),
    )


@dp.callback_query(F.data == "reset_chats")
async def cb_reset_chats(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    welcomed_chats.clear()
    await callback.answer("Список приветствованных чатов очищен", show_alert=True)
    await callback.message.edit_text(
        "Список чатов сброшен. При следующем сообщении покупатели снова получат приветствие.",
        reply_markup=get_back_menu(),
    )


@dp.message(F.text)
async def fallback(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    await message.answer("Используй кнопки меню или /start.", reply_markup=get_main_menu())


async def main() -> None:
    global loop
    loop = asyncio.get_running_loop()

    worker = threading.Thread(target=funpay_worker, daemon=True)
    worker.start()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
