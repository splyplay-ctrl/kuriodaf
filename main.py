import asyncio
import logging
import os
import threading
from typing import Dict

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import Message
from FunPayAPI import Account, Runner, enums

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.environ["BOT_TOKEN"]
FUNPAY_GOLDEN_KEY = os.environ["FUNPAY_GOLDEN_KEY"]
ADMIN_ID = int(os.environ["ADMIN_ID"])

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Простое хранилище автоответчика: {ключевое_слово_в_нижнем_регистре: ответ}
auto_replies: Dict[str, str] = {
    "привет": "Привет! Сейчас отвечу, напиши свой вопрос по заказу.",
    "цена": "Актуальная цена указана в карточке лота.",
}

funpay_account: Account | None = None
loop: asyncio.AbstractEventLoop | None = None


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
    notify_admin_sync(f"FunPay подключён: {acc.username} (баланс: {acc.balance} ₽)")

    runner = Runner(acc)
    for event in runner.listen(requests_delay=4):
        if event.type is enums.EventTypes.NEW_MESSAGE:
            msg = event.message
            # Не отвечаем на собственные сообщения
            if msg.author_id == acc.id:
                continue

            text_lower = (msg.text or "").strip().lower()
            reply = auto_replies.get(text_lower)
            if reply:
                acc.send_message(msg.chat_id, reply)
                notify_admin_sync(
                    f"Автоответ в чате с {msg.author}:\n"
                    f"Клиент: {msg.text}\n"
                    f"Бот: {reply}"
                )
            else:
                notify_admin_sync(f"Новое сообщение от {msg.author}: {msg.text}")

        elif event.type is enums.EventTypes.NEW_ORDER:
            order = event.order
            notify_admin_sync(
                f"Новый заказ #{order.id}\n"
                f"Покупатель: {order.buyer_username}\n"
                f"Товар: {order.description}\n"
                f"Сумма: {order.price} ₽"
            )


@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    if message.from_user and message.from_user.id != ADMIN_ID:
        return
    await message.answer(
        "Панель FunPay-помощника:\n"
        "/status — статус аккаунта и баланс\n"
        "/replies — список автоответов\n"
        "/set_reply слово | ответ — добавить/обновить автоответ\n"
        "/del_reply слово — удалить автоответ"
    )


@dp.message(Command("status"))
async def cmd_status(message: Message) -> None:
    if message.from_user and message.from_user.id != ADMIN_ID:
        return
    if funpay_account is None:
        await message.answer("FunPay ещё подключается...")
        return
    acc = await asyncio.to_thread(funpay_account.get)
    await message.answer(
        f"Аккаунт: {acc.username}\n"
        f"Баланс: {acc.balance} ₽\n"
        f"Активных автоответов: {len(auto_replies)}"
    )


@dp.message(Command("replies"))
async def cmd_replies(message: Message) -> None:
    if message.from_user and message.from_user.id != ADMIN_ID:
        return
    if not auto_replies:
        await message.answer("Автоответчиков пока нет.")
        return
    lines = [f"• {k} -> {v}" for k, v in auto_replies.items()]
    await message.answer("\n".join(lines))


@dp.message(Command("set_reply"))
async def cmd_set_reply(message: Message) -> None:
    if message.from_user and message.from_user.id != ADMIN_ID:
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
    await message.answer(f"Сохранено: {key.lower()} -> {value}")


@dp.message(Command("del_reply"))
async def cmd_del_reply(message: Message) -> None:
    if message.from_user and message.from_user.id != ADMIN_ID:
        return
    key = (message.text or "").replace("/del_reply", "", 1).strip().lower()
    if key in auto_replies:
        del auto_replies[key]
        await message.answer(f"Удалено: {key}")
    else:
        await message.answer("Такого триггера нет.")


@dp.message(F.text)
async def fallback(message: Message) -> None:
    if message.from_user and message.from_user.id != ADMIN_ID:
        return
    await message.answer("Неизвестная команда. Напиши /start.")


async def main() -> None:
    global loop
    loop = asyncio.get_running_loop()

    worker = threading.Thread(target=funpay_worker, daemon=True)
    worker.start()

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
