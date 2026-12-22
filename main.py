import asyncio
import logging
import os
import threading
from typing import Dict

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

auto_replies: Dict[str, str] = {
    "привет": "Привет! Сейчас отвечу, напиши свой вопрос по заказу.",
    "цена": "Актуальная цена указана в карточке лота.",
}

funpay_account: Account | None = None
loop: asyncio.AbstractEventLoop | None = None


class ReplyStates(StatesGroup):
    waiting_for_trigger = State()
    waiting_for_answer = State()


def is_admin(user_id: int | None) -> bool:
    return user_id == ADMIN_ID


def get_main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Статус FunPay", callback_data="status"),
                InlineKeyboardButton(text="💬 Автоответы", callback_data="replies"),
            ],
            [
                InlineKeyboardButton(text="➕ Добавить ответ", callback_data="add_reply"),
                InlineKeyboardButton(text="🗑 Удалить ответ", callback_data="del_menu"),
            ],
        ]
    )


def get_back_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="◀️ В меню", callback_data="menu")]
        ]
    )


def get_delete_menu() -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(text=f"❌ {key}", callback_data=f"del:{key[:40]}")]
        for key in list(auto_replies.keys())
    ]
    buttons.append([InlineKeyboardButton(text="◀️ В меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def get_balance_safe(acc: Account) -> str:
    bal = getattr(acc, "balance", None)
    if bal is not None:
        return f"{bal} ₽"
    get_bal = getattr(acc, "get_balance", None)
    if callable(get_bal):
        try:
            res = get_bal()
            return f"{res} ₽" if res is not None else "недоступен"
        except Exception:
            return "недоступен"
    return "недоступен"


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

            text_lower = (msg.text or "").strip().lower()
            reply = auto_replies.get(text_lower)
            if reply:
                acc.send_message(msg.chat_id, reply)
                notify_admin_sync(
                    "\n".join([
                        f"🤖 Автоответ в чате с {msg.author}:",
                        f"Клиент: {msg.text}",
                        f"Бот: {reply}",
                    ])
                )
            else:
                notify_admin_sync(f"✉️ Новое сообщение от {msg.author}: {msg.text}")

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
        "Панель управления FunPay-помощником:",
        reply_markup=get_main_menu(),
    )


@dp.message(Command("status"))
async def cmd_status(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    if funpay_account is None:
        await message.answer("FunPay ещё подключается...", reply_markup=get_back_menu())
        return
    acc = await asyncio.to_thread(funpay_account.get)
    balance_text = await asyncio.to_thread(get_balance_safe, acc)
    await message.answer(
        "\n".join([
            f"Аккаунт: {acc.username}",
            f"Баланс: {balance_text}",
            f"Активных автоответов: {len(auto_replies)}",
        ]),
        reply_markup=get_back_menu(),
    )


@dp.message(Command("replies"))
async def cmd_replies(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    if not auto_replies:
        await message.answer("Автоответчиков пока нет.", reply_markup=get_back_menu())
        return
    lines = [f"• <b>{k}</b> → {v}" for k, v in auto_replies.items()]
    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=get_back_menu(),
    )


@dp.message(Command("set_reply"))
async def cmd_set_reply(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    payload = (message.text or "").replace("/set_reply", "", 1).strip()
    if "|" not in payload:
        await message.answer("Формат: /set_reply триггер | текст ответа")
        return
    key, value = [part.strip() for part in payload.split("|", 1)]
    if not key or not value:
        await message.answer("Укажи и триггер, и текст ответа.")
        return
    auto_replies[key.lower()] = value
    await message.answer(
        f"Сохранено: <b>{key.lower()}</b> → {value}",
        parse_mode="HTML",
        reply_markup=get_main_menu(),
    )


@dp.message(Command("del_reply"))
async def cmd_del_reply(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    key = (message.text or "").replace("/del_reply", "", 1).strip().lower()
    if key in auto_replies:
        del auto_replies[key]
        await message.answer(f"Удалено: {key}", reply_markup=get_main_menu())
    else:
        await message.answer("Такого триггера нет.", reply_markup=get_main_menu())


@dp.callback_query(F.data == "menu")
async def cb_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(
        "Панель управления FunPay-помощником:",
        reply_markup=get_main_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "status")
async def cb_status(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    if funpay_account is None:
        await callback.message.edit_text(
            "FunPay ещё подключается...",
            reply_markup=get_back_menu(),
        )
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
            f"Активных автоответов: {len(auto_replies)}",
        ]),
        parse_mode="HTML",
        reply_markup=get_back_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "replies")
async def cb_replies(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    if not auto_replies:
        await callback.message.edit_text(
            "Автоответчиков пока нет.",
            reply_markup=get_back_menu(),
        )
        await callback.answer()
        return
    lines = [f"• <b>{k}</b> → {v}" for k, v in auto_replies.items()]
    await callback.message.edit_text(
        "💬 <b>Список автоответов:</b>\n\n" + "\n".join(lines),
        parse_mode="HTML",
        reply_markup=get_back_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "add_reply")
async def cb_add_reply(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.set_state(ReplyStates.waiting_for_trigger)
    await callback.message.edit_text(
        "Отправь <b>триггер</b> (слово или фразу, на которую будет отвечать бот):",
        parse_mode="HTML",
        reply_markup=get_back_menu(),
    )
    await callback.answer()


@dp.message(ReplyStates.waiting_for_trigger, F.text)
async def state_trigger(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    trigger = message.text.strip().lower()
    if not trigger:
        await message.answer("Триггер не может быть пустым. Попробуй ещё раз.")
        return
    await state.update_data(trigger=trigger)
    await state.set_state(ReplyStates.waiting_for_answer)
    await message.answer(
        "\n".join([
            f"Триггер: <b>{trigger}</b>",
            "Теперь отправь <b>текст автоответа</b>:",
        ]),
        parse_mode="HTML",
        reply_markup=get_back_menu(),
    )


@dp.message(ReplyStates.waiting_for_answer, F.text)
async def state_answer(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    trigger = data.get("trigger", "")
    answer = message.text.strip()
    if not answer:
        await message.answer("Текст ответа не может быть пустым. Попробуй ещё раз.")
        return
    auto_replies[trigger] = answer
    await state.clear()
    await message.answer(
        "\n".join([
            "✅ Сохранено:",
            f"<b>{trigger}</b> → {answer}",
        ]),
        parse_mode="HTML",
        reply_markup=get_main_menu(),
    )


@dp.callback_query(F.data == "del_menu")
async def cb_del_menu(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    if not auto_replies:
        await callback.message.edit_text(
            "Удалять нечего — список автоответов пуст.",
            reply_markup=get_back_menu(),
        )
        await callback.answer()
        return
    await callback.message.edit_text(
        "Выбери триггер для удаления:",
        reply_markup=get_delete_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("del:"))
async def cb_del_item(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    key_prefix = callback.data.split("del:", 1)[1]
    target_key = next((k for k in auto_replies if k.startswith(key_prefix)), None)
    if target_key:
        del auto_replies[target_key]
        await callback.answer(f"Удалено: {target_key}")
    else:
        await callback.answer("Триггер не найден")

    if not auto_replies:
        await callback.message.edit_text(
            "Все автоответы удалены.",
            reply_markup=get_back_menu(),
        )
    else:
        await callback.message.edit_text(
            "Выбери триггер для удаления:",
            reply_markup=get_delete_menu(),
        )


@dp.message(F.text)
async def fallback(message: Message) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    await message.answer(
        "Используй кнопки меню или /start.",
        reply_markup=get_main_menu(),
    )


async def main() -> None:
    global loop
    loop = asyncio.get_running_loop()

    worker = threading.Thread(target=funpay_worker, daemon=True)
    worker.start()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
