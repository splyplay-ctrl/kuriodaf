import asyncio
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from FunPayAPI import Account, Runner, enums

logging.basicConfig(level=logging.INFO)
logging.info("BOOT_MAIN_PY_FULL_FIX")

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
FUNPAY_GOLDEN_KEY = os.environ["FUNPAY_GOLDEN_KEY"].strip()
ADMIN_ID = int(os.environ["ADMIN_ID"].strip())

DATA_DIR = Path(os.environ.get("DATA_DIR", "/app/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_PATH = DATA_DIR / "autosmm_config.json"

DEFAULT_TWIBOOST_URL = "https://twiboost.com/api/v2"
DEFAULT_TIKTOK_LIKES_SERVICE = 5379

DEFAULT_DOMAINS = [
    "t.me", "vk.com", "instagram.com", "tiktok.com", "youtube.com",
    "youtu.be", "twitch.tv", "twitter.com", "x.com", "vt.tiktok.com", "vm.tiktok.com",
]

DEFAULT_CONFIG: Dict[str, Any] = {
    "greeting_template": "Здравствуйте, [namebuy]! Я скоро отвечу, напишите пока детали заказа.",
    "welcomed_chats": [],
    "auto_reply": {
        "enabled": True,
        "cooldown_sec": 5,
        "rules": [
            {"keywords": ["привет", "здравствуй", "хай", "hello"], "reply": "Здравствуйте, [namebuy]! Напишите ссылку и детали заказа."},
            {"keywords": ["цена", "сколько", "стоимость", "прайс"], "reply": "Актуальная цена указана в карточке лота. Если нужно уточнить — напишите количество."},
            {"keywords": ["ссылк", "куда кидать", "куда скинуть"], "reply": "Пришлите ссылку на цель (https://...), после оплаты запустим заказ."},
        ],
    },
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
        "maps": [{"match": "tiktok", "service": DEFAULT_TIKTOK_LIKES_SERVICE, "mult": 1.0}],
        "messages": {
            "after_payment": "Спасибо за оплату! Пришлите ссылку на цель накрутки (https://...).",
            "after_confirmation": "Заказ создан у поставщика. ID: {provider_order_id}. Проверить статус: !прогресс",
            "success": "Заказ выполнен! ID: {provider_order_id}. Подтвердите заказ на FunPay.",
            "failure": "Заказ не выполнен. Средства будут возвращены.",
        },
    },
    "waiting": {},
    "active": {},
    "orders": [],
    "seen_orders": [],
}

config_lock = threading.Lock()


def save_config(cfg: Dict[str, Any]) -> None:
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def load_config() -> Dict[str, Any]:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if not CONFIG_PATH.exists():
        save_config(cfg)
        return cfg
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k == "autosmm" and isinstance(v, dict):
                    cfg["autosmm"].update(v)
                    if isinstance(v.get("messages"), dict):
                        cfg["autosmm"]["messages"].update(v["messages"])
                elif k == "auto_reply" and isinstance(v, dict):
                    cfg["auto_reply"].update(v)
                    if not isinstance(cfg["auto_reply"].get("rules"), list):
                        cfg["auto_reply"]["rules"] = list(DEFAULT_CONFIG["auto_reply"]["rules"])
                else:
                    cfg[k] = v
    except Exception as exc:
        logging.warning("Config load error: %s", exc)
    return cfg


config: Dict[str, Any] = load_config()

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
funpay_account: Optional[Account] = None
loop: Optional[asyncio.AbstractEventLoop] = None
auto_reply_last_ts: Dict[str, float] = {}


class AdminStates(StatesGroup):
    waiting_for_greeting = State()
    waiting_for_api_key = State()
    waiting_for_service_id = State()
    waiting_for_map_input = State()
    waiting_for_autoreply_rule = State()


def is_admin(user_id: Optional[int]) -> bool:
    return user_id == ADMIN_ID


def format_greeting(template: str, buyer_name: str) -> str:
    return (
        template.replace("[namebuy]", buyer_name)
        .replace("{buyer}", buyer_name)
        .replace("[ник]", buyer_name)
    )


def fill_vars(template: str, vars_map: Dict[str, Any]) -> str:
    def repl(m: re.Match) -> str:
        key = m.group(1)
        return str(vars_map[key]) if key in vars_map else m.group(0)
    return re.sub(r"\{(\w+)\}", repl, template)


def extract_valid_link(text: str, domains: List[str]) -> Optional[str]:
    matches = re.findall(r"https?://\S+", text or "", flags=re.IGNORECASE)
    allowed = [d.strip().lower().lstrip(".") for d in domains if d.strip()]
    for raw_url in matches:
        url = raw_url.rstrip(".,);]>\"\x27")
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:
            continue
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


def match_smm_rule(title: str, lot_id: str, maps: List[Dict[str, Any]]) -> Tuple[int, float, str]:
    desc = (title or "").lower()
    lid = str(lot_id or "").strip()
    with config_lock:
        default_service = int(config["autosmm"].get("default_service") or DEFAULT_TIKTOK_LIKES_SERVICE)
    for m in maps or []:
        pattern = str(m.get("match", "")).strip()
        if not pattern:
            continue
        if pattern.isdigit() and lid and lid == pattern:
            return int(m.get("service") or default_service), float(m.get("mult") or 1.0), pattern
        if pattern.lower() in desc:
            return int(m.get("service") or default_service), float(m.get("mult") or 1.0), pattern
    if any(k in desc for k in ("tiktok", "тикток", "лайк", "like", "накрут")):
        return default_service, 1.0, "default_fallback"
    return 0, 1.0, ""


def _parse_balance_value(val: Any) -> Optional[str]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return f"{val:g} ₽"
    if isinstance(val, dict):
        parts = [f"{k}: {v:g}" for k, v in val.items() if isinstance(v, (int, float))]
        return ", ".join(parts) + " ₽" if parts else None
    for attr in ("total_rub", "rub", "balance", "amount", "value"):
        v = getattr(val, attr, None)
        if isinstance(v, (int, float)):
            return f"{v:g} ₽"
    return None


def fetch_funpay_balance(acc: Optional[Account]) -> str:
    if acc is None:
        return "не подключён"
    for method_name in ("get_balance", "update_balance"):
        fn = getattr(acc, method_name, None)
        if callable(fn):
            try:
                parsed = _parse_balance_value(fn())
                if parsed:
                    return parsed
            except TypeError:
                try:
                    parsed = _parse_balance_value(fn(getattr(acc, "id", None)))
                    if parsed:
                        return parsed
                except Exception:
                    pass
            except Exception as exc:
                logging.warning("FunPay %s failed: %s", method_name, exc)
    for attr in ("balance", "rub_balance", "balance_rub", "subbalances"):
        parsed = _parse_balance_value(getattr(acc, attr, None))
        if parsed:
            return parsed
    for path in ("/", "/account/balance/"):
        try:
            method = getattr(acc, "method", None)
            if callable(method):
                resp = method("get", path, {}, {}, raise_not_200=False)
                html = getattr(resp, "text", "") or ""
                m = re.search(r"([0-9]+(?:[.,][0-9]+)?)\s*(?:₽|RUB|руб)", html)
                if m:
                    return f"{m.group(1)} ₽"
        except Exception:
            continue
    return "недоступен"


def resolve_buyer_chat_id(acc: Optional[Account], order: Any) -> str:
    raw_chat_id = getattr(order, "chat_id", None)
    if raw_chat_id:
        return str(raw_chat_id)
    buyer_name = str(getattr(order, "buyer_username", "") or "").strip()
    if not buyer_name or acc is None:
        return ""
    for fn_name in ("get_chat_by_name", "get_chat"):
        fn = getattr(acc, fn_name, None)
        if callable(fn):
            try:
                chat = fn(buyer_name)
                cid = getattr(chat, "id", None) or (chat.get("id") if isinstance(chat, dict) else None)
                if cid:
                    return str(cid)
            except Exception:
                continue
    return ""


def send_funpay_message_safe(chat_id: str, text: str) -> bool:
    acc = funpay_account
    if acc is None or not chat_id:
        return False
    try:
        cid = int(chat_id) if str(chat_id).isdigit() else chat_id
        acc.send_message(cid, text)
        return True
    except Exception as exc:
        logging.warning("FunPay send_message failed (%s): %s", chat_id, exc)
        return False


def notify_admin_sync(text: str) -> None:
    if loop is None:
        return
    asyncio.run_coroutine_threadsafe(bot.send_message(chat_id=ADMIN_ID, text=text), loop)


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
    with config_lock:
        ar_enabled = bool(config.get("auto_reply", {}).get("enabled", True))
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="📊 Статус", callback_data="status"),
            InlineKeyboardButton(text="🔌 AutoSMM / Twiboost", callback_data="smm_menu"),
        ],
        [
            InlineKeyboardButton(text=("🤖 Автоответчик: ВКЛ" if ar_enabled else "🤖 Автоответчик: ВЫКЛ"), callback_data="ar_menu"),
            InlineKeyboardButton(text="✏️ Приветствие", callback_data="edit_greeting"),
        ],
        [
            InlineKeyboardButton(text="🔄 Сброс чатов", callback_data="reset_chats"),
        ],
    ])


def smm_menu_kb() -> InlineKeyboardMarkup:
    with config_lock:
        smm = config["autosmm"]
        enabled = bool(smm.get("enabled", True))
        confirm = bool(smm.get("confirm_link", True))
        refund = bool(smm.get("auto_refund", True))
        has_key = bool((smm.get("api_key") or "").strip())
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=("🟢 AutoSMM: ВКЛ" if enabled else "🔴 AutoSMM: ВЫКЛ"), callback_data="smm_toggle"),
            InlineKeyboardButton(text=("🔑 API: задан" if has_key else "🔑 API: не задан"), callback_data="smm_set_key"),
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
            InlineKeyboardButton(text=("✅ Подтверждать ссылку" if confirm else "☑️ Без подтверждения"), callback_data="smm_toggle_confirm"),
            InlineKeyboardButton(text=("💸 Автовозврат: ВКЛ" if refund else "💸 Автовозврат: ВЫКЛ"), callback_data="smm_toggle_refund"),
        ],
        [InlineKeyboardButton(text="◀️ В меню", callback_data="menu")],
    ])


def ar_menu_kb() -> InlineKeyboardMarkup:
    with config_lock:
        enabled = bool(config.get("auto_reply", {}).get("enabled", True))
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=("🟢 ВКЛ" if enabled else "🔴 ВЫКЛ"), callback_data="ar_toggle"),
            InlineKeyboardButton(text="➕ Добавить правило", callback_data="ar_add"),
        ],
        [InlineKeyboardButton(text="◀️ В меню", callback_data="menu")],
    ])


def back_menu_kb(target: str = "menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Назад", callback_data=target)]])


def format_status_text() -> str:
    acc = funpay_account
    username = getattr(acc, "username", "подключается...") if acc else "подключается..."
    balance = fetch_funpay_balance(acc) if acc else "недоступен"
    with config_lock:
        smm = config["autosmm"]
        ar = config.get("auto_reply", {})
        welcomed = len(config.get("welcomed_chats", []))
        waiting_cnt = len(config.get("waiting", {}))
        active_cnt = len(config.get("active", {}))
        has_key = bool((smm.get("api_key") or "").strip())
        service_id = smm.get("default_service", DEFAULT_TIKTOK_LIKES_SERVICE)
        enabled = bool(smm.get("enabled", True))
        ar_enabled = bool(ar.get("enabled", True))
        ar_rules_cnt = len(ar.get("rules", []))
    return "\n".join([
        "📊 <b>Статус системы</b>",
        "",
        f"FunPay: <b>{username}</b> (баланс: {balance})",
        f"AutoSMM: <b>{'ВКЛ' if enabled else 'ВЫКЛ'}</b>",
        f"Автоответчик: <b>{'ВКЛ' if ar_enabled else 'ВЫКЛ'}</b> (правил: {ar_rules_cnt})",
        f"Twiboost API: {'задан' if has_key else 'НЕ задан'}",
        f"Услуга по умолчанию (TikTok лайки): <code>{service_id}</code>",
        f"Приветствий отправлено: {welcomed}",
        f"Ждут ссылку: {waiting_cnt} · В работе: {active_cnt}",
    ])


async def autosmm_on_order(
    order_id: str,
    chat_id: str,
    buyer_name: str,
    title: str,
    amount: int,
    price: float,
    lot_id: str,
) -> None:
    with config_lock:
        smm = config["autosmm"]
        if not smm.get("enabled", True):
            return
        seen = config.setdefault("seen_orders", [])
        if order_id in seen:
            return
        seen.append(order_id)
        config["seen_orders"] = seen[-1000:]

        service_id, mult, rule_name = match_smm_rule(title, lot_id, smm.get("maps", []))
        if not service_id:
            save_config(config)
            notify_admin_sync(f"ℹ️ AutoSMM: заказ #{order_id} пропущен (нет привязки для «{title}»)")
            return

        qty = max(1, int(round((amount or 1) * mult)))
        active_map = config.setdefault("active", {})
        waiting_map = config.setdefault("waiting", {})
        if chat_id and chat_id in active_map:
            save_config(config)
            await asyncio.to_thread(
                send_funpay_message_safe,
                chat_id,
                "У вас уже есть активный заказ в обработке. Проверить статус: !прогресс",
            )
            return

        wait_key = chat_id or f"order_{order_id}"
        waiting_map[wait_key] = {
            "order_id": order_id,
            "chat_id": chat_id,
            "buyer": buyer_name,
            "service": service_id,
            "qty": qty,
            "price": price,
            "title": title,
            "rule": rule_name,
            "confirm": False,
            "link": "",
            "created_unix": time.time(),
        }
        after_payment_msg = (
            smm.get("messages", {}).get("after_payment")
            or DEFAULT_CONFIG["autosmm"]["messages"]["after_payment"]
        )
        save_config(config)

    if chat_id:
        await asyncio.to_thread(send_funpay_message_safe, chat_id, after_payment_msg)
        notify_admin_sync(
            f"🛒 AutoSMM #{order_id} ({buyer_name}): правило «{rule_name}», услуга {service_id}, {qty} шт. Запросил ссылку."
        )
    else:
        notify_admin_sync(
            f"⚠️ AutoSMM #{order_id}: не найден chat_id для {buyer_name}."
        )


async def place_twiboost_order(chat_id: str, wait_key: str, wait_item: Dict[str, Any], link: str) -> None:
    service_id = int(wait_item.get("service") or DEFAULT_TIKTOK_LIKES_SERVICE)
    qty = max(1, int(wait_item.get("qty") or 1))
    order_id = str(wait_item.get("order_id") or "")
    res = await twiboost_request({"action": "add", "service": service_id, "link": link, "quantity": qty})
    if res.get("rate"):
        with config_lock:
            wait_item["link"] = link
            wait_item["retry_at"] = time.time() + 120
            config["waiting"][wait_key] = wait_item
            save_config(config)
        await asyncio.to_thread(send_funpay_message_safe, chat_id, "Сервис временно перегружен, повторим запуск через 2 минуты.")
        return
    data = res.get("data") or {}
    poid = data.get("order") if isinstance(data, dict) else None
    if res.get("error") or not poid:
        err_msg = res.get("error") or (data.get("error") if isinstance(data, dict) else str(data))
        with config_lock:
            config["waiting"].pop(wait_key, None)
            auto_refund = bool(config["autosmm"].get("auto_refund", True))
            fail_msg = config["autosmm"]["messages"].get("failure") or DEFAULT_CONFIG["autosmm"]["messages"]["failure"]
            save_config(config)
        await asyncio.to_thread(send_funpay_message_safe, chat_id, fail_msg)
        refunded = await asyncio.to_thread(funpay_refund_safe, order_id) if (auto_refund and order_id) else False
        notify_admin_sync(f"❌ Twiboost ошибка #{order_id} (svc {service_id}): {err_msg}\nВозврат: {'да' if refunded else 'нет'}")
        return
    with config_lock:
        config["waiting"].pop(wait_key, None)
        config["active"][chat_id or wait_key] = {
            "order_id": order_id, "chat_id": chat_id, "poid": poid,
            "service": service_id, "qty": qty, "link": link, "created": time.time(),
        }
        orders_list = config.setdefault("orders", [])
        orders_list.append({
            "order_id": order_id, "chat_id": chat_id, "buyer": wait_item.get("buyer", ""),
            "poid": poid, "service": service_id, "qty": qty, "price": wait_item.get("price", 0),
            "link": link, "status": "in_progress", "created": time.time(),
        })
        config["orders"] = orders_list[-500:]
        msg_tpl = config["autosmm"]["messages"].get("after_confirmation") or DEFAULT_CONFIG["autosmm"]["messages"]["after_confirmation"]
        save_config(config)
    reply_text = fill_vars(msg_tpl, {"provider_order_id": poid})
    await asyncio.to_thread(send_funpay_message_safe, chat_id, reply_text)
    notify_admin_sync(f"✅ Twiboost заказ #{poid} создан (FP #{order_id}, услуга {service_id}, {qty} шт.)")


def match_auto_reply(text: str, buyer_name: str) -> Optional[str]:
    low = (text or "").strip().lower()
    if not low:
        return None
    with config_lock:
        ar = config.get("auto_reply", {})
        if not ar.get("enabled", True):
            return None
        rules = list(ar.get("rules", []))
    for rule in rules:
        kws = [str(k).strip().lower() for k in (rule.get("keywords") or []) if str(k).strip()]
        reply = str(rule.get("reply") or "").strip()
        if not kws or not reply:
            continue
        if any(kw in low for kw in kws):
            return format_greeting(reply, buyer_name)
    return None


async def handle_buyer_message_async(chat_id: str, buyer_name: str, text: str, is_first_contact: bool) -> None:
    low = (text or "").strip().lower()
    if low == "!прогресс":
        with config_lock:
            act = config.get("active", {}).get(chat_id)
        if not act:
            await asyncio.to_thread(send_funpay_message_safe, chat_id, "У вас нет активных заказов.")
            return
        st = await twiboost_request({"action": "status", "order": act["poid"]})
        data = st.get("data") if isinstance(st.get("data"), dict) else {}
        if st.get("error") or not data:
            reply = f"Заказ #{act['order_id']} в работе (ID Twiboost: {act['poid']})."
        else:
            reply = f"Прогресс #{act['order_id']} | ID: {act['poid']} | Статус: {data.get('status', '?')} | Осталось: {data.get('remains', '?')}"
        await asyncio.to_thread(send_funpay_message_safe, chat_id, reply)
        return

    with config_lock:
        smm_enabled = bool(config["autosmm"].get("enabled", True))
        wait_key = chat_id if chat_id in config.get("waiting", {}) else ""
        wait_item = config.get("waiting", {}).get(wait_key) if wait_key else None
        confirm_enabled = bool(config["autosmm"].get("confirm_link", True))
        domains = list(config["autosmm"].get("domains") or DEFAULT_DOMAINS)

    if smm_enabled and wait_item:
        if wait_item.get("confirm"):
            if low in {"+", "да", "yes", "ок", "ok"}:
                await place_twiboost_order(chat_id, wait_key, wait_item, wait_item["link"])
                return
            if low in {"-", "нет", "no", "отмена", "cancel"}:
                order_id = str(wait_item.get("order_id") or "")
                with config_lock:
                    config["waiting"].pop(wait_key, None)
                    auto_refund = bool(config["autosmm"].get("auto_refund", True))
                    save_config(config)
                await asyncio.to_thread(send_funpay_message_safe, chat_id, "Заказ отменён. Средства будут возвращены.")
                if auto_refund and order_id:
                    await asyncio.to_thread(funpay_refund_safe, order_id)
                return
        link = extract_valid_link(text, domains)
        if not link:
            await asyncio.to_thread(send_funpay_message_safe, chat_id, "Не вижу корректной ссылки. Пришлите ссылку (https://...).")
            return
        if confirm_enabled:
            with config_lock:
                wait_item["confirm"] = True
                wait_item["link"] = link
                config["waiting"][wait_key] = wait_item
                save_config(config)
            await asyncio.to_thread(send_funpay_message_safe, chat_id, f"Запускаем накрутку на: {link}\nВсё верно? Ответьте + или -.")
            return
        await place_twiboost_order(chat_id, wait_key, wait_item, link)
        return

    # Автоответчик (не дублируем приветствие на первом контакте, чтобы не спамить)
    if is_first_contact:
        return
    with config_lock:
        cooldown = max(1, int(config.get("auto_reply", {}).get("cooldown_sec", 5)))
    now_ts = time.time()
    if now_ts - auto_reply_last_ts.get(chat_id, 0.0) < cooldown:
        return
    reply = match_auto_reply(text, buyer_name)
    if reply:
        sent = await asyncio.to_thread(send_funpay_message_safe, chat_id, reply)
        if sent:
            auto_reply_last_ts[chat_id] = now_ts
            notify_admin_sync(f"🤖 Автоответ для {buyer_name}: {reply}")


async def background_autosmm_loop() -> None:
    last_poll = 0.0
    while True:
        await asyncio.sleep(30)
        try:
            now_ts = time.time()
            with config_lock:
                smm = config["autosmm"]
                if not smm.get("enabled", True):
                    continue
                wait_hours = max(1, int(smm.get("wait_hours", 24)))
                poll_sec = max(30, int(smm.get("poll_sec", 300)))
                auto_refund = bool(smm.get("auto_refund", True))
                waiting_items = list(config.get("waiting", {}).items())
                active_items = list(config.get("active", {}).items())
            for wait_key, w in waiting_items:
                chat_id = str(w.get("chat_id") or wait_key)
                retry_at = w.get("retry_at")
                if retry_at and now_ts >= float(retry_at) and w.get("link"):
                    await place_twiboost_order(chat_id, wait_key, w, w["link"])
                    continue
                created_unix = float(w.get("created_unix") or now_ts)
                if now_ts - created_unix >= wait_hours * 3600:
                    order_id = str(w.get("order_id") or "")
                    with config_lock:
                        config["waiting"].pop(wait_key, None)
                        save_config(config)
                    await asyncio.to_thread(send_funpay_message_safe, chat_id, "Время на отправку ссылки истекло.")
                    if auto_refund and order_id:
                        await asyncio.to_thread(funpay_refund_safe, order_id)
            if now_ts - last_poll >= poll_sec:
                last_poll = now_ts
                for act_key, act in active_items:
                    chat_id = str(act.get("chat_id") or act_key)
                    st = await twiboost_request({"action": "status", "order": act["poid"]})
                    data = st.get("data")
                    if not isinstance(data, dict) or "status" not in data:
                        continue
                    verdict = classify_status(data.get("status"), data.get("remains"))
                    if verdict == "in_progress":
                        continue
                    with config_lock:
                        config["active"].pop(act_key, None)
                        for rec in reversed(config.get("orders", [])):
                            if str(rec.get("poid")) == str(act["poid"]):
                                rec["status"] = verdict
                                break
                        msg_tpl = config["autosmm"]["messages"].get(verdict) or DEFAULT_CONFIG["autosmm"]["messages"][verdict]
                        save_config(config)
                    reply = fill_vars(msg_tpl, {"provider_order_id": act["poid"]})
                    await asyncio.to_thread(send_funpay_message_safe, chat_id, reply)
                    if verdict == "failure" and auto_refund and act.get("order_id"):
                        await asyncio.to_thread(funpay_refund_safe, str(act["order_id"]))
                    notify_admin_sync(f"📦 Заказ Twiboost #{act['poid']} (FunPay #{act.get('order_id')}): {verdict}")
        except Exception as exc:
            logging.warning("AutoSMM background loop error: %s", exc)


def funpay_worker() -> None:
    global funpay_account
    while True:
        try:
            acc = Account(FUNPAY_GOLDEN_KEY).get()
            funpay_account = acc
            balance_text = fetch_funpay_balance(acc)
            notify_admin_sync(f"✅ FunPay подключён: {acc.username}\nБаланс: {balance_text}")
            runner = Runner(acc)
            for event in runner.listen(requests_delay=4):
                if event.type is enums.EventTypes.NEW_MESSAGE:
                    msg = event.message
                    if getattr(msg, "author_id", None) == acc.id:
                        continue
                    chat_id = str(getattr(msg, "chat_id", "") or "")
                    if not chat_id:
                        continue
                    buyer_name = getattr(msg, "author", None) or "покупатель"
                    text = getattr(msg, "text", None) or ""
                    with config_lock:
                        welcomed: Set[str] = set(config.get("welcomed_chats", []))
                        greeting_tpl = config.get("greeting_template") or DEFAULT_CONFIG["greeting_template"]
                        is_first_contact = chat_id not in welcomed
                        if is_first_contact:
                            welcomed.add(chat_id)
                            config["welcomed_chats"] = sorted(welcomed)
                            save_config(config)
                    if is_first_contact:
                        greeting = format_greeting(greeting_tpl, buyer_name)
                        send_funpay_message_safe(chat_id, greeting)
                        notify_admin_sync(f"👋 Первый контакт с {buyer_name}\nКлиент: {text}\nБот: {greeting}")
                    else:
                        notify_admin_sync(f"✉️ {buyer_name}: {text}")
                    if loop is not None:
                        asyncio.run_coroutine_threadsafe(
                            handle_buyer_message_async(chat_id, buyer_name, text, is_first_contact),
                            loop,
                        )
                elif event.type is enums.EventTypes.NEW_ORDER:
                    order = event.order
                    order_id = str(getattr(order, "id", "") or "")
                    buyer_name = str(getattr(order, "buyer_username", "") or "")
                    title = str(getattr(order, "description", "") or "")
                    price = float(getattr(order, "price", 0) or 0)
                    amount = int(getattr(order, "amount", 1) or 1)
                    lot_id = str(getattr(order, "lot_id", "") or "")
                    chat_id = resolve_buyer_chat_id(acc, order)
                    notify_admin_sync(f"🛒 Новый заказ #{order_id} | {buyer_name} | {title} | {price} ₽")
                    if loop is not None:
                        asyncio.run_coroutine_threadsafe(
                            autosmm_on_order(order_id, chat_id, buyer_name, title, amount, price, lot_id),
                            loop,
                        )
        except Exception as exc:
            logging.error("FunPay worker error: %s", exc)
            notify_admin_sync(f"⚠️ Ошибка FunPay (проверь FUNPAY_GOLDEN_KEY): {exc}")
            time.sleep(30)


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
    await callback.message.edit_text(f"Отправь текст приветствия ([namebuy]).\nСейчас: <code>{tpl}</code>", parse_mode="HTML", reply_markup=back_menu_kb("menu"))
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
        save_config(config)
    await state.clear()
    await message.answer(f"✅ Сохранено. Пример: {format_greeting(new_tpl, 'Buyer')}", reply_markup=main_menu_kb())


@dp.callback_query(F.data == "reset_chats")
async def cb_reset_chats(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    with config_lock:
        config["welcomed_chats"] = []
        save_config(config)
    await callback.answer("Очищено", show_alert=True)
    await callback.message.edit_text("Список приветствованных чатов сброшен.", reply_markup=back_menu_kb("menu"))


@dp.callback_query(F.data == "ar_menu")
async def cb_ar_menu(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    with config_lock:
        ar = config.get("auto_reply", {})
        enabled = bool(ar.get("enabled", True))
        rules = list(ar.get("rules", []))
    lines = [
        "🤖 <b>Автоответчик FunPay</b>",
        f"Статус: <b>{'ВКЛ' if enabled else 'ВЫКЛ'}</b>",
        "",
    ]
    for i, r in enumerate(rules, 1):
        kws = ", ".join(r.get("keywords") or [])
        lines.append(f"{i}. <code>{kws}</code> -> {r.get('reply', '')}")
    lines.append("\nДобавить правило: <code>ключ1, ключ2 | текст ответа</code>")
    await callback.message.edit_text("\n".join(lines), parse_mode="HTML", reply_markup=ar_menu_kb())
    await callback.answer()


@dp.callback_query(F.data == "ar_toggle")
async def cb_ar_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        ar = config.setdefault("auto_reply", dict(DEFAULT_CONFIG["auto_reply"]))
        ar["enabled"] = not bool(ar.get("enabled", True))
        save_config(config)
    await cb_ar_menu(callback, state)


@dp.callback_query(F.data == "ar_add")
async def cb_ar_add(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_for_autoreply_rule)
    await callback.message.edit_text("Отправь правило в формате:\n<code>ключ1, ключ2 | текст ответа</code>", parse_mode="HTML", reply_markup=back_menu_kb("ar_menu"))
    await callback.answer()


@dp.message(AdminStates.waiting_for_autoreply_rule, F.text)
async def state_ar_rule(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    if "|" not in message.text:
        await message.answer("Формат: <code>ключ1, ключ2 | текст ответа</code>", parse_mode="HTML")
        return
    left, right = message.text.split("|", 1)
    kws = [k.strip().lower() for k in left.split(",") if k.strip()]
    reply = right.strip()
    if not kws or not reply:
        await message.answer("Нужны ключевые слова и текст ответа.")
        return
    with config_lock:
        config.setdefault("auto_reply", dict(DEFAULT_CONFIG["auto_reply"])).setdefault("rules", []).append({"keywords": kws, "reply": reply})
        save_config(config)
    await state.clear()
    await message.answer("✅ Правило автоответчика добавлено.", reply_markup=ar_menu_kb())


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
    await callback.message.edit_text(f"🔌 <b>AutoSMM / Twiboost</b>\nURL: <code>{url}</code>\nКлюч: <code>{key_masked}</code>\nУслуга: <code>{svc}</code>", parse_mode="HTML", reply_markup=smm_menu_kb())
    await callback.answer()


@dp.callback_query(F.data == "smm_toggle")
async def cb_smm_toggle(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        config["autosmm"]["enabled"] = not bool(config["autosmm"].get("enabled", True))
        save_config(config)
    await cb_smm_menu(callback, state)


@dp.callback_query(F.data == "smm_toggle_confirm")
async def cb_smm_toggle_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        config["autosmm"]["confirm_link"] = not bool(config["autosmm"].get("confirm_link", True))
        save_config(config)
    await cb_smm_menu(callback, state)


@dp.callback_query(F.data == "smm_toggle_refund")
async def cb_smm_toggle_refund(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        config["autosmm"]["auto_refund"] = not bool(config["autosmm"].get("auto_refund", True))
        save_config(config)
    await cb_smm_menu(callback, state)


@dp.callback_query(F.data == "smm_set_key")
async def cb_smm_set_key(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_for_api_key)
    await callback.message.edit_text("Отправь API-ключ с <b>twiboost.com</b>:", parse_mode="HTML", reply_markup=back_menu_kb("smm_menu"))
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
        save_config(config)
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
        text = f"⚠️ Ошибка: <code>{res.get('error') or data}</code>"
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=back_menu_kb("smm_menu"))
    await callback.answer()


@dp.callback_query(F.data == "smm_set_service")
async def cb_smm_set_service(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_for_service_id)
    await callback.message.edit_text("Отправь ID услуги Twiboost (например, <code>5379</code>):", parse_mode="HTML", reply_markup=back_menu_kb("smm_menu"))
    await callback.answer()


@dp.message(AdminStates.waiting_for_service_id, F.text)
async def state_smm_service(message: Message, state: FSMContext) -> None:
    if not message.from_user or not is_admin(message.from_user.id):
        return
    raw = message.text.strip()
    if not raw.isdigit():
        await message.answer("Нужно число, например 5379.")
        return
    svc_id = int(raw)
    with config_lock:
        config["autosmm"]["default_service"] = svc_id
        if config["autosmm"].get("maps"):
            config["autosmm"]["maps"][0]["service"] = svc_id
        save_config(config)
    await state.clear()
    await message.answer(f"✅ ID услуги обновлён: {svc_id}", reply_markup=smm_menu_kb())


@dp.callback_query(F.data == "smm_maps")
async def cb_smm_maps(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        return
    with config_lock:
        maps = config["autosmm"].get("maps", [])
    lines = ["🔗 <b>Привязки лотов</b>", ""]
    for idx, m in enumerate(maps, 1):
        lines.append(f"{idx}. <code>{m.get('match')}</code> -> <code>{m.get('service')}</code> (x{m.get('mult', 1)})")
    lines.append("\nФормат: <code>tiktok | 5379 | 1</code>")
    await state.set_state(AdminStates.waiting_for_map_input)
    await callback.message.edit_text("\n".join(lines), parse_mode="HTML", reply_markup=back_menu_kb("smm_menu"))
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
        config["autosmm"].setdefault("maps", []).append({"match": match_val, "service": svc_id, "mult": mult})
        save_config(config)
    await state.clear()
    await message.answer(f"✅ Привязка добавлена: {match_val} -> {svc_id} (x{mult})", reply_markup=smm_menu_kb())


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
            lines.append(f"• FP #{o.get('order_id')} -> ID <code>{o.get('poid')}</code> | {o.get('service')} | {o.get('qty')} шт. | {o.get('status')}")
        text = "\n".join(lines)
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
