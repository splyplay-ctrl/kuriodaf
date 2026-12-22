import asyncio
import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from urllib.parse import urlparse

import aiohttp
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

DATA_DIR = Path(os.environ.get("DATA_DIR", "."))
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "autosmm_config.json"

DEFAULT_TWIBOOST_URL = "https://twiboost.com/api/v2"
DEFAULT_TIKTOK_LIKES_SERVICE = 5379

DEFAULT_DOMAINS = [
    "t.me",
    "vk.com",
    "instagram.com",
    "tiktok.com",
    "youtube.com",
    "youtu.be",
    "twitch.tv",
    "twitter.com",
    "x.com",
    "vt.tiktok.com",
    "vm.tiktok.com",
]

DEFAULT_CONFIG: Dict[str, Any] = {
    "greeting_template": "Здравствуйте, [namebuy]! Я скоро отвечу, напишите пока детали заказа.",
    "welcomed_chats": [],
    "autosmm": {
        "enabled": True,
        "api_url": DEFAULT_TWIBOOST_URL,
        "api_key": "",
        "default_service": DEFAULT_TIKTOK_LIKES_SERVICE,
        "confirm_link": True,
        "auto_refund": True,
        "wait_hours": 24,
        "poll_sec": 300,
        "domains": DEFAULT_DOMAINS,
        "maps": [
            {
                "match": "tiktok",
                "service": DEFAULT_TIKTOK_LIKES_SERVICE,
                "mult": 1.0,
            }
        ],
        "messages": {
            "after_payment": "Спасибо за оплату! Пришлите ссылку на цель накрутки (https://...).",
            "after_confirmation": "Заказ создан у поставщика. ID: {provider_order_id}. Проверить статус: !прогресс",
            "success": "Заказ выполнен! ID: {provider_order_id}. Подтвердите заказ на FunPay.",
            "failure": "Заказ не выполнен. Средства будут возвращены.",
        },
    },
    "waiting": {},      # chat_id -> dict
    "active": {},       # chat_id -> dict
    "orders": [],       # list of order dicts
    "seen_orders": [],  # list of order_id str
}


def load_config() -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        save_config(cfg)
        return cfg
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
    except Exception:
        raw = {}

    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in raw.items():
        if k == "autosmm" and isinstance(v, dict):
            cfg["autosmm"].update(v)
            if isinstance(v.get("messages"), dict):
                cfg["autosmm"]["messages"].update(v["messages"])
        else:
            cfg[k] = v
    return cfg


config: Dict[str, Any] = load_config()
config_lock = threading.Lock()


def save_config(cfg: Optional[Dict[str, Any]] = None) -> None:
    target = cfg if cfg is not None else config
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(target, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
funpay_account: Optional[Account] = None
loop: Optional[asyncio.AbstractEventLoop] = None


class AdminStates(StatesGroup):
    waiting_for_greeting = State()
    waiting_for_api_key = State()
    waiting_for_service_id = State()
    waiting_for_map_input = State()


def is_admin(user_id: Optional[int]) -> bool:
    return user_id == ADMIN_ID


def format_greeting(template: str, buyer_name: str) -> str:
    return template.replace("[namebuy]", buyer_name).replace("[ник]", buyer_name)


def fill_vars(template: str, vars_map: Dict[str, Any]) -> str:
    def repl(m: re.Match) -> str:
        key = m.group(1)
        return str(vars_map[key]) if key in vars_map else m.group(0)
    return re.sub(r"\{(\w+)\}", repl, template)


def extract_valid_link(text: str, domains: List[str]) -> Optional[str]:
    matches = re.findall(r"https?://[^\s<>"]+", text or "", flags=re.IGNORECASE)
    allowed = [d.strip().lower().lstrip(".") for d in domains if d.strip()]
    for raw_url in matches:
        url = raw_url.rstrip(".,);]")
        try:
            parsed = urlparse(url)
        except Exception:
            continue
        host = (parsed.hostname or "").lower()
        if not host:
            continue
        for dom in allowed:
            if host == dom or host.endswith("." + dom):
                return url
    return None


def classify_status(status: Any, remains: Any) -> str:
    s = str(status or "").strip().lower()
    if s in {"completed", "done", "success", "partial"}:
        return "success"
    if remains is not None and str(remains).strip() != "":
        try:
            if int(float(remains)) == 0:
                return "success"
        except Exception:
            pass
    if s in {"failed", "error", "canceled", "cancelled", "refunded"}:
        return "failure"
    return "in_progress"


def match_map(title: str, lot_id: str, maps: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    desc = (title or "").lower()
    lid = str(lot_id or "").strip()
    for m in maps:
        pattern = str(m.get("match", "")).strip()
        if not pattern:
            continue
        if pattern.isdigit() and lid and lid == pattern:
            return m
        if pattern.lower() in desc:
            return m
    return None


def _extract_balance_from_obj(obj: Any) -> Optional[str]:
    if obj is None:
        return None
    if isinstance(obj, (int, float)):
        return f"{obj} ₽"
    if isinstance(obj, dict):
        parts = [f"{k}: {v}" for k, v in obj.items()]
        return ", ".join(parts) if parts else None
    for attr in ("total_rub", "rub", "balance", "amount", "value"):
        val = getattr(obj, attr, None)
        if isinstance(val, (int, float)):
            return f"{val} ₽"
    return None


def get_funpay_balance_safe(acc: Account) -> str:
    for attr in ("balance", "rub_balance", "balance_rub"):
        parsed = _extract_balance_from_obj(getattr(acc, attr, None))
        if parsed:
            return parsed
    get_bal = getattr(acc, "get_balance", None)
    if callable(get_bal):
        for fn in (lambda: get_bal(), lambda: get_bal(getattr(acc, "id", None))):
            try:
                parsed = _extract_balance_from_obj(fn())
                if parsed:
                    return parsed
            except Exception:
                continue
    return "недоступен"


def notify_admin_sync(text: str) -> None:
    if loop is None:
        return
    asyncio.run_coroutine_threadsafe(
        bot.send_message(chat_id=ADMIN_ID, text=text),
        loop,
    )


async def twiboost_request(payload: Dict[str, Any]) -> Dict[str, Any]:
    with config_lock:
        smm = config["autosmm"]
        api_url = (smm.get("api_url") or DEFAULT_TWIBOOST_URL).strip()
        api_key = (smm.get("api_key") or "").strip()

    if not api_key:
        return {"error": "API-ключ Twiboost не задан"}

    form_data = {"key": api_key}
    for k, v in payload.items():
        form_data[k] = str(v)

    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(api_url, data=form_data) as resp:
                text = await resp.text()
                if resp.status == 429:
                    return {"rate": True, "error": "HTTP 429"}
                try:
                    data = json.loads(text)
                except Exception:
                    data = {"raw": text}
                if resp.status >= 400:
                    return {"error": f"HTTP {resp.status}: {text[:200]}"}
                return {"data": data}
    except Exception as exc:
        return {"error": str(exc)}


def run_coro_sync(coro: Any) -> Any:
    if loop is None:
        return None
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=30)


def funpay_refund_safe(order_id: str) -> bool:
    acc = funpay_account
    if acc is None:
        return False
    refund_fn = getattr(acc, "refund", None)
    if callable(refund_fn):
        try:
            refund_fn(order_id)
            return True
        except Exception as exc:
            logging.warning("Refund error for #%s: %s", order_id, exc)
    return False


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Статус", callback_data="status"),
                InlineKeyboardButton(text="🔌 AutoSMM / Twiboost", callback_data="smm_menu"),
            ],
            [
                InlineKeyboardButton(text="✏️ Приветствие", callback_data="edit_greeting"),
                InlineKeyboardButton(text="🔄 Сброс чатов", callback_data="reset_chats"),
            ],
        ]
    )


def smm_menu_kb() -> InlineKeyboardMarkup:
    with config_lock:
        smm = config["autosmm"]
        enabled = bool(smm.get("enabled", True))
        confirm = bool(smm.get("confirm_link", True))
        refund = bool(smm.get("auto_refund", True))
        has_key = bool((smm.get("api_key") or "").strip())

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=("🟢 AutoSMM: ВКЛ" if enabled else "🔴 AutoSMM: ВЫКЛ"),
                    callback_data="smm_toggle",
                ),
                InlineKeyboardButton(
                    text=("🔑 API: задан" if has_key else "🔑 API: не задан"),
                    callback_data="smm_set_key",
                ),
            ],
            [
                InlineKeyboardButton(text="💰 Баланс Twiboost", callback_data="smm_balance"),
                InlineKeyboardButton(text="🎬 ID услуги (5379)", callback_data="smm_set_service"),
            ],
            [
                InlineKeyboardButton(text="🔗 Привязки лотов", callback_data="smm_maps"),
                InlineKeyboardButton(text="📦 Заказы SMM", callback_data="smm_orders"),
            ],
            [
                InlineKeyboardButton(
                    text=("✅ Подтверждать ссылку" if confirm else "☑️ Без подтверждения"),
                    callback_data="smm_toggle_confirm",
                ),
                InlineKeyboardButton(
                    text=("💸 Автовозврат: ВКЛ" if refund else "💸 Автовозврат: ВЫКЛ"),
                    callback_data="smm_toggle_refund",
                ),
            ],
            [InlineKeyboardButton(text="◀️ В меню", callback_data="menu")],
        ]
    )


def back_menu_kb(target: str = "menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data=target)]]
    )


def format_status_text() -> str:
    acc = funpay_account
    username = getattr(acc, "username", "подключается...") if acc else "подключается..."
    balance = get_funpay_balance_safe(acc) if acc else "недоступен"
    with config_lock:
        smm = config["autosmm"]
        welcomed = len(config.get("welcomed_chats", []))
        waiting_cnt = len(config.get("waiting", {}))
        active_cnt = len(config.get("active", {}))
        has_key = bool((smm.get("api_key") or "").strip())
        service_id = smm.get("default_service", DEFAULT_TIKTOK_LIKES_SERVICE)
        enabled = bool(smm.get("enabled", True))
    return "
".join([
        "📊 <b>Статус системы</b>",
        "",
        f"FunPay: <b>{username}</b> (баланс: {balance})",
        f"AutoSMM: <b>{'ВКЛ' if enabled else 'ВЫКЛ'}</b>",
        f"Twiboost API: {'задан' if has_key else 'НЕ задан'}",
        f"Услуга по умолчанию (TikTok лайки): <code>{service_id}</code>",
        f"Приветствий отправлено: {welcomed}",
        f"Ждут ссылку: {waiting_cnt} · В работе: {active_cnt}",
    ])


def handle_new_order_sync(order_id: str, chat_id: str, buyer_name: str, title: str, amount: int, price: float, lot_id: str) -> None:
    with config_lock:
        smm = config["autosmm"]
        if not smm.get("enabled", True):
            return
        seen = config.setdefault("seen_orders", [])
        if order_id in seen:
            return
        seen.append(order_id)
        if len(seen) > 1000:
            config["seen_orders"] = seen[-1000:]

        matched = match_map(title, lot_id, smm.get("maps", []))
        if not matched:
            save_config()
            return

        service_id = int(matched.get("service") or smm.get("default_service") or DEFAULT_TIKTOK_LIKES_SERVICE)
        mult = float(matched.get("mult") or 1.0)
        qty = max(1, int(round(amount * mult)))

        active_map = config.setdefault("active", {})
        waiting_map = config.setdefault("waiting", {})

        if chat_id and chat_id in active_map:
            save_config()
            if funpay_account is not None:
                funpay_account.send_message(
                    int(chat_id),
                    "У вас уже есть активный заказ в обработке. Проверить статус: !прогресс",
                )
            return

        waiting_map[chat_id] = {
            "order_id": order_id,
            "buyer": buyer_name,
            "service": service_id,
            "qty": qty,
            "price": price,
            "title": title,
            "confirm": False,
            "link": "",
            "ts": asyncio.get_running_loop().time() if loop else 0,
            "created_unix": __import__("time").time(),
        }
        after_payment_msg = smm["messages"].get("after_payment") or DEFAULT_CONFIG["autosmm"]["messages"]["after_payment"]
        save_config()

    if funpay_account is not None and chat_id:
        try:
            funpay_account.send_message(int(chat_id), after_payment_msg)
        except Exception as exc:
            logging.warning("Failed to send link request: %s", exc)
    notify_admin_sync(
        f"🛒 AutoSMM: заказ #{order_id} ({buyer_name}, {qty} шт., услуга {service_id}) — ждём ссылку."
    )


async def place_twiboost_order(chat_id: str, wait_item: Dict[str, Any], link: str) -> None:
    service_id = int(wait_item.get("service") or DEFAULT_TIKTOK_LIKES_SERVICE)
    qty = max(1, int(wait_item.get("qty") or 1))
    order_id = str(wait_item.get("order_id") or "")

    res = await twiboost_request({
        "action": "add",
        "service": service_id,
        "link": link,
        "quantity": qty,
    })

    if res.get("rate"):
        with config_lock:
            wait_item["link"] = link
            wait_item["retry_at"] = __import__("time").time() + 120
            config["waiting"][chat_id] = wait_item
            save_config()
        if funpay_account is not None and chat_id:
            await asyncio.to_thread(
                funpay_account.send_message,
                int(chat_id),
                "Сервис временно перегружен, повторим запуск заказа через пару минут.",
            )
        return

    data = res.get("data") or {}
    poid = data.get("order") if isinstance(data, dict) else None
    if res.get("error") or not poid:
        err_msg = res.get("error") or (data.get("error") if isinstance(data, dict) else str(data))
        with config_lock:
            config["waiting"].pop(chat_id, None)
            auto_refund = bool(config["autosmm"].get("auto_refund", True))
            fail_msg = config["autosmm"]["messages"].get("failure") or DEFAULT_CONFIG["autosmm"]["messages"]["failure"]
            save_config()
        if funpay_account is not None and chat_id:
            await asyncio.to_thread(funpay_account.send_message, int(chat_id), fail_msg)
        if auto_refund and order_id:
            refunded = await asyncio.to_thread(funpay_refund_safe, order_id)
            notify_admin_sync(
                f"❌ Twiboost ошибка по заказу #{order_id}: {err_msg}
Возврат: {'выполнен' if refunded else 'нужен вручную'}"
            )
        else:
            notify_admin_sync(f"❌ Twiboost ошибка по заказу #{order_id}: {err_msg}")
        return

    with config_lock:
        config["waiting"].pop(chat_id, None)
        config["active"][chat_id] = {
            "order_id": order_id,
            "poid": poid,
            "service": service_id,
            "qty": qty,
            "link": link,
            "created": __import__("time").time(),
        }
        orders_list = config.setdefault("orders", [])
        orders_list.append({
            "order_id": order_id,
            "chat_id": chat_id,
            "buyer": wait_item.get("buyer", ""),
            "poid": poid,
            "service": service_id,
            "qty": qty,
            "price": wait_item.get("price", 0),
            "link": link,
            "status": "in_progress",
            "created": __import__("time").time(),
        })
        if len(orders_list) > 500:
            config["orders"] = orders_list[-500:]
        msg_tpl = config["autosmm"]["messages"].get("after_confirmation") or DEFAULT_CONFIG["autosmm"]["messages"]["after_confirmation"]
        save_config()

    reply_text = fill_vars(msg_tpl, {"provider_order_id": poid})
    if funpay_account is not None and chat_id:
        await asyncio.to_thread(funpay_account.send_message, int(chat_id), reply_text)
    notify_admin_sync(
        f"✅ Создан заказ в Twiboost: #{poid} (FunPay #{order_id}, услуга {service_id}, {qty} шт.)"
    )


async def handle_buyer_message_async(chat_id: str, buyer_name: str, text: str) -> None:
    low = text.strip().lower()
    if low == "!прогресс":
        with config_lock:
            act = config.get("active", {}).get(chat_id)
        if not act:
            if funpay_account is not None:
                await asyncio.to_thread(funpay_account.send_message, int(chat_id), "У вас нет активных заказов.")
            return
        st = await twiboost_request({"action": "status", "order": act["poid"]})
        data = st.get("data") if isinstance(st.get("data"), dict) else {}
        if st.get("error") or not data:
            reply = f"Заказ #{act['order_id']} в работе (ID Twiboost: {act['poid']})."
        else:
            reply = (
                f"Прогресс заказа #{act['order_id']}
"
                f"ID Twiboost: {act['poid']}
"
                f"Статус: {data.get('status', '?')}
"
                f"Осталось: {data.get('remains', '?')}"
            )
        if funpay_account is not None:
            await asyncio.to_thread(funpay_account.send_message, int(chat_id), reply)
        return

    with config_lock:
        if not config["autosmm"].get("enabled", True):
            return
        wait_item = config.get("waiting", {}).get(chat_id)
        if not wait_item:
            return
        confirm_enabled = bool(config["autosmm"].get("confirm_link", True))
        domains = list(config["autosmm"].get("domains") or DEFAULT_DOMAINS)

    if wait_item.get("confirm"):
        if low in {"+", "да", "yes", "ок", "ok"}:
            await place_twiboost_order(chat_id, wait_item, wait_item["link"])
            return
        if low in {"-", "нет", "no", "отмена", "cancel"}:
            order_id = str(wait_item.get("order_id") or "")
            with config_lock:
                config["waiting"].pop(chat_id, None)
                auto_refund = bool(config["autosmm"].get("auto_refund", True))
                save_config()
            if funpay_account is not None:
                await asyncio.to_thread(funpay_account.send_message, int(chat_id), "Заказ отменён. Средства будут возвращены.")
            if auto_refund and order_id:
                await asyncio.to_thread(funpay_refund_safe, order_id)
            return

    link = extract_valid_link(text, domains)
    if not link:
        if funpay_account is not None:
            await asyncio.to_thread(
                funpay_account.send_message,
                int(chat_id),
                "Не вижу корректной ссылки. Пришлите ссылку на цель накрутки (https://...).",
            )
        return

    if confirm_enabled:
        with config_lock:
            wait_item["confirm"] = True
            wait_item["link"] = link
            config["waiting"][chat_id] = wait_item
            save_config()
        if funpay_account is not None:
            await asyncio.to_thread(
                funpay_account.send_message,
                int(chat_id),
                f"Запускаем накрутку на:
{link}
Всё верно? Ответьте "+" или "-".",
            )
        return

    await place_twiboost_order(chat_id, wait_item, link)


async def background_autosmm_loop() -> None:
    while True:
        await asyncio.sleep(30)
        try:
            now_ts = __import__("time").time()
            with config_lock:
                smm = config["autosmm"]
                if not smm.get("enabled", True):
                    continue
                wait_hours = max(1, int(smm.get("wait_hours", 24)))
                poll_sec = max(30, int(smm.get("poll_sec", 300)))
                auto_refund = bool(smm.get("auto_refund", True))
                waiting_items = list(config.get("waiting", {}).items())
                active_items = list(config.get("active", {}).items())

            # Повторная отправка отложенных по rate-limit и проверка таймаута ожидания ссылки
            for chat_id, w in waiting_items:
                retry_at = w.get("retry_at")
                if retry_at and now_ts >= float(retry_at) and w.get("link"):
                    await place_twiboost_order(chat_id, w, w["link"])
                    continue
                created_unix = float(w.get("created_unix") or now_ts)
                if now_ts - created_unix >= wait_hours * 3600:
                    order_id = str(w.get("order_id") or "")
                    with config_lock:
                        config["waiting"].pop(chat_id, None)
                        save_config()
                    if funpay_account is not None:
                        await asyncio.to_thread(
                            funpay_account.send_message,
                            int(chat_id),
                            "Время на отправку ссылки истекло. Средства будут возвращены.",
                        )
                    if auto_refund and order_id:
                        await asyncio.to_thread(funpay_refund_safe, order_id)

            # Проверка статусов активных заказов раз в poll_sec
            last_poll = getattr(background_autosmm_loop, "_last_poll", 0.0)
            if now_ts - last_poll >= poll_sec:
                setattr(background_autosmm_loop, "_last_poll", now_ts)
                for chat_id, act in active_items:
                    st = await twiboost_request({"action": "status", "order": act["poid"]})
                    data = st.get("data")
                    if not isinstance(data, dict) or "status" not in data:
                        continue
                    verdict = classify_status(data.get("status"), data.get("remains"))
                    if verdict == "in_progress":
                        continue
                    with config_lock:
                        config["active"].pop(chat_id, None)
                        for rec in reversed(config.get("orders", [])):
                            if str(rec.get("poid")) == str(act["poid"]):
                                rec["status"] = verdict
                                break
                        msg_tpl = config["autosmm"]["messages"].get(verdict) or DEFAULT_CONFIG["autosmm"]["messages"][verdict]
                        save_config()
                    reply = fill_vars(msg_tpl, {"provider_order_id": act["poid"]})
                    if funpay_account is not None:
                        await asyncio.to_thread(funpay_account.send_message, int(chat_id), reply)
                    if verdict == "failure" and auto_refund and act.get("order_id"):
                        await asyncio.to_thread(funpay_refund_safe, str(act["order_id"]))
                    notify_admin_sync(
                        f"📦 Заказ Twiboost #{act['poid']} (FunPay #{act.get('order_id')}): {verdict}"
                    )
        except Exception as exc:
            logging.warning("AutoSMM background loop error: %s", exc)


def funpay_worker() -> None:
    global funpay_account
    acc = Account(FUNPAY_GOLDEN_KEY).get()
    funpay_account = acc
    balance_text = get_funpay_balance_safe(acc)
    notify_admin_sync(
        "
".join([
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

            chat_id = int(msg.chat_id)
            chat_key = str(chat_id)
            buyer_name = msg.author or "покупатель"
            text = msg.text or ""

            with config_lock:
                welcomed: Set[str] = set(config.get("welcomed_chats", []))
                greeting_tpl = config.get("greeting_template") or DEFAULT_CONFIG["greeting_template"]
                should_greet = chat_key not in welcomed
                if should_greet:
                    welcomed.add(chat_key)
                    config["welcomed_chats"] = sorted(welcomed)
                    save_config()

            if should_greet:
                greeting = format_greeting(greeting_tpl, buyer_name)
                try:
                    acc.send_message(chat_id, greeting)
                except Exception as exc:
                    logging.warning("Greeting send error: %s", exc)
                notify_admin_sync(
                    "
".join([
                        f"👋 Первый контакт в чате с {buyer_name}:",
                        f"Клиент: {text}",
                        f"Бот: {greeting}",
                    ])
                )
            else:
                notify_admin_sync(f"✉️ Новое сообщение от {buyer_name}: {text}")

            if loop is not None:
                asyncio.run_coroutine_threadsafe(
                    handle_buyer_message_async(chat_key, buyer_name, text),
                    loop,
                )

        elif event.type is enums.EventTypes.NEW_ORDER:
            order = event.order
            order_id = str(order.id)
            buyer_name = str(getattr(order, "buyer_username", "") or "")
            title = str(getattr(order, "description", "") or "")
            price = float(getattr(order, "price", 0) or 0)
            amount = int(getattr(order, "amount", 1) or 1)
            chat_id = str(getattr(order, "chat_id", "") or "")
            lot_id = str(getattr(order, "lot_id", "") or "")

            notify_admin_sync(
                "
".join([
                    f"🛒 Новый заказ #{order_id}",
                    f"Покупатель: {buyer_name}",
                    f"Товар: {title}",
                    f"Сумма: {price} ₽",
                ])
            )
            if loop is not None:
                asyncio.run_coroutine_threadsafe(
                    asyncio.to_thread(
                        handle_new_order_sync,
                        order_id,
                        chat_id,
                        buyer_name,
                        title,
                        amount,
                        price,
                        lot_id,
                    ),
                    loop,
                )


@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(format_status_text(), parse_mode="HTML", reply_markup=main_menu_kb())


@dp.callback_query(F.data == "menu")
async def cb_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await callback.message.edit_text(format_status_text(), parse_mode="HTML", reply_markup=main_menu_kb())
    await callback.answer()


@dp.callback_query(F.data == "status")
async def cb_status(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await callback.message.edit_text(format_status_text(), parse_mode="HTML", reply_markup=back_menu_kb("menu"))
    await callback.answer()


@dp.callback_query(F.data == "edit_greeting")
async def cb_edit_greeting(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    with config_lock:
        tpl = config.get("greeting_template") or DEFAULT_CONFIG["greeting_template"]
    await state.set_state(AdminStates.waiting_for_greeting)
    await callback.message.edit_text(
        f"Отправь новый текст приветствия (поддерживается <code>[namebuy]</code>).

Сейчас: <code>{tpl}</code>",
        parse_mode="HTML",
        reply_markup=back_menu_kb("menu"),
    )
    await callback.answer()


@dp.message(AdminStates.waiting_for_greeting, F.text)
async def state_greeting(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    new_tpl = message.text.strip()
    if not new_tpl:
        await message.answer("Текст не может быть пустым.")
        return
    with config_lock:
        config["greeting_template"] = new_tpl
        save_config()
    await state.clear()
    await message.answer(
        f"✅ Приветствие сохранено.
Пример: {format_greeting(new_tpl, 'Buyer')}",
        reply_markup=main_menu_kb(),
    )


@dp.callback_query(F.data == "reset_chats")
async def cb_reset_chats(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    with config_lock:
        config["welcomed_chats"] = []
        save_config()
    await callback.answer("Список чатов очищен", show_alert=True)
    await callback.message.edit_text("Список приветствованных чатов сброшен.", reply_markup=back_menu_kb("menu"))


@dp.callback_query(F.data == "smm_menu")
async def cb_smm_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    with config_lock:
        smm = config["autosmm"]
        url = smm.get("api_url", DEFAULT_TWIBOOST_URL)
        svc = smm.get("default_service", DEFAULT_TIKTOK_LIKES_SERVICE)
        key_masked = "***" + smm["api_key"][-4:] if len(smm.get("api_key", "")) >= 4 else "не задан"
    await callback.message.edit_text(
        f"🔌 <b>AutoSMM / Twiboost</b>

URL: <code>{url}</code>
Ключ: <code>{key_masked}</code>
Услуга по умолчанию: <code>{svc}</code>",
        parse_mode="HTML",
        reply_markup=smm_menu_kb(),
    )
    await callback.answer()


@dp.callback_query(F.data == "smm_toggle")
async def cb_smm_toggle(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        config["autosmm"]["enabled"] = not bool(config["autosmm"].get("enabled", True))
        save_config()
    await cb_smm_menu(callback, None)  # type: ignore[arg-type]


@dp.callback_query(F.data == "smm_toggle_confirm")
async def cb_smm_toggle_confirm(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        config["autosmm"]["confirm_link"] = not bool(config["autosmm"].get("confirm_link", True))
        save_config()
    await cb_smm_menu(callback, None)  # type: ignore[arg-type]


@dp.callback_query(F.data == "smm_toggle_refund")
async def cb_smm_toggle_refund(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        config["autosmm"]["auto_refund"] = not bool(config["autosmm"].get("auto_refund", True))
        save_config()
    await cb_smm_menu(callback, None)  # type: ignore[arg-type]


@dp.callback_query(F.data == "smm_set_key")
async def cb_smm_set_key(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_for_api_key)
    await callback.message.edit_text(
        "Отправь API-ключ с сайта <b>twiboost.com</b> одним сообщением:",
        parse_mode="HTML",
        reply_markup=back_menu_kb("smm_menu"),
    )
    await callback.answer()


@dp.message(AdminStates.waiting_for_api_key, F.text)
async def state_smm_key(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    key = message.text.strip()
    if not key:
        await message.answer("Ключ не может быть пустым.")
        return
    with config_lock:
        config["autosmm"]["api_key"] = key
        save_config()
    await state.clear()
    await message.answer("✅ API-ключ Twiboost сохранён.", reply_markup=smm_menu_kb())


@dp.callback_query(F.data == "smm_balance")
async def cb_smm_balance(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        return
    res = await twiboost_request({"action": "balance"})
    data = res.get("data")
    if isinstance(data, dict) and "balance" in data:
        text = f"💰 Баланс Twiboost: <b>{data['balance']}</b> {data.get('currency', '')}"
    else:
        text = f"⚠️ Ошибка проверки баланса: <code>{res.get('error') or data}</code>"
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=back_menu_kb("smm_menu"))
    await callback.answer()


@dp.callback_query(F.data == "smm_set_service")
async def cb_smm_set_service(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_for_service_id)
    await callback.message.edit_text(
        "Отправь числовой ID услуги Twiboost (например, <code>5379</code> для TikTok лайков):",
        parse_mode="HTML",
        reply_markup=back_menu_kb("smm_menu"),
    )
    await callback.answer()


@dp.message(AdminStates.waiting_for_service_id, F.text)
async def state_smm_service(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    raw = message.text.strip()
    if not raw.isdigit():
        await message.answer("Нужно отправить только число, например 5379.")
        return
    svc_id = int(raw)
    with config_lock:
        config["autosmm"]["default_service"] = svc_id
        if config["autosmm"].get("maps"):
            config["autosmm"]["maps"][0]["service"] = svc_id
        save_config()
    await state.clear()
    await message.answer(f"✅ ID услуги обновлён: {svc_id}", reply_markup=smm_menu_kb())


@dp.callback_query(F.data == "smm_maps")
async def cb_smm_maps(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        maps = config["autosmm"].get("maps", [])
    lines = ["🔗 <b>Привязки лотов FunPay → Twiboost</b>", ""]
    if not maps:
        lines.append("Привязок пока нет.")
    else:
        for idx, m in enumerate(maps, 1):
            lines.append(f"{idx}. <code>{m.get('match')}</code> → услуга <code>{m.get('service')}</code> (x{m.get('mult', 1)})")
    lines.append("")
    lines.append("Чтобы добавить/заменить первую привязку, отправь: <code>слово_или_id_лота | id_услуги | множитель</code>")
    lines.append("Пример: <code>tiktok | 5379 | 1</code>")
    await state.set_state(AdminStates.waiting_for_map_input)
    await callback.message.edit_text("
".join(lines), parse_mode="HTML", reply_markup=back_menu_kb("smm_menu"))
    await callback.answer()


@dp.message(AdminStates.waiting_for_map_input, F.text)
async def state_smm_map(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    parts = [p.strip() for p in message.text.split("|")]
    if len(parts) < 2 or not parts[0] or not parts[1].isdigit():
        await message.answer("Формат: <code>tiktok | 5379 | 1</code>", parse_mode="HTML")
        return
    match_val = parts[0]
    svc_id = int(parts[1])
    mult = float(parts[2]) if len(parts) >= 3 else 1.0
    with config_lock:
        config["autosmm"].setdefault("maps", []).append({
            "match": match_val,
            "service": svc_id,
            "mult": mult,
        })
        save_config()
    await state.clear()
    await message.answer(f"✅ Привязка добавлена: {match_val} → {svc_id} (x{mult})", reply_markup=smm_menu_kb())


@dp.callback_query(F.data == "smm_orders")
async def cb_smm_orders(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        recent = list(reversed(config.get("orders", [])[-10:]))
    if not recent:
        text = "📦 Заказов в Twiboost пока не было."
    else:
        lines = ["📦 <b>Последние заказы Twiboost</b>", ""]
        for o in recent:
            lines.append(
                f"• FP #{o.get('order_id')} → ID <code>{o.get('poid')}</code> | услуга {o.get('service')} | {o.get('qty')} шт. | {o.get('status')}"
            )
        text = "
".join(lines)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=back_menu_kb("smm_menu"))
    await callback.answer()


async def main() -> None:
    global loop
    loop = asyncio.get_running_loop()

    worker = threading.Thread(target=funpay_worker, daemon=True)
    worker.start()

    asyncio.create_task(background_autosmm_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
