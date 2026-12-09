# -*- coding: utf-8 -*-
"""
Бот Beauty Supply Moscow (версия под бесплатный хостинг Render.com):
1) Принимает заказы из мини-приложения (POST /api/order) и шлёт их вам в личку.
2) Пересылает вам сообщения от клиентов; ваш "Ответить" на пересланное
   сообщение уходит обратно клиенту.

Работает через вебхук (Telegram сам стучится на ваш сервер), а не через
постоянное подключение — это подходит под бесплатный тариф Render.

Настройки задаются через переменные окружения (Environment Variables
в панели Render), а не прямо в коде — так секреты не попадут в GitHub.
"""

import os
import re
import asyncio
import json
import hashlib
import hmac
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import parse_qsl

import asyncpg
from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# ==================== НАСТРОЙКИ (из переменных окружения) ====================
BOT_TOKEN = os.environ["BOT_TOKEN"]                        # токен от @BotFather
OWNER_CHAT_ID = int(os.environ.get("OWNER_CHAT_ID", "0"))  # ваш telegram id
BASE_WEBHOOK_URL = os.environ.get("BASE_WEBHOOK_URL", "")  # https://ваш-сервис.onrender.com
STATS_CHANNEL = os.environ.get("STATS_CHANNEL", "")         # @username канала-хранилища для учёта пользователей
DATABASE_URL = os.environ.get("DATABASE_URL", "")           # строка подключения к Postgres (Neon / Supabase)
PORT = int(os.environ.get("PORT", 8080))
WEBHOOK_PATH = "/webhook"

# Время получения заказа
MSK = ZoneInfo("Europe/Moscow")
MIN_LEAD = timedelta(hours=2)      # не раньше чем через 2 часа от текущего момента
WORK_START_HOUR = 10               # режим работы: 10:00-18:00
WORK_END_HOUR = 18

# Статусы заказа: код -> (подпись, сообщение клиенту)
STATUSES = {
    "new": ("🆕 Новый", None),
    "accepted": ("✅ Принят", "Заказ №{n} принят в работу 🌸"),
    "ready": ("📦 Собран", "Заказ №{n} собран и ждёт вас 🌸"),
    "done": ("🏁 Выдан", "Заказ №{n} выдан. Спасибо, что выбираете Beauty Supply Moscow 🌸"),
    "cancelled": ("❌ Отменён", "Заказ №{n} отменён. Если есть вопросы, напишите нам в этот чат."),
}
FINAL_STATUSES = {"done", "cancelled"}

# Способы оплаты
PAYMENTS = {"Наличными": "💵 Наличными", "Онлайн": "💳 Онлайн"}
# ===============================================================================

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# ==================== БАЗА ДАННЫХ (заказы) ====================
# Postgres на бесплатном тарифе (Neon или Supabase). Если DATABASE_URL не задан или база
# недоступна, бот продолжает работать как раньше: заказы приходят вам в личку,
# просто без вкладки «Мои заказы» у клиента.

pool = None


async def init_db():
    global pool
    if not DATABASE_URL:
        print("DATABASE_URL не задан: вкладка 'Мои заказы' отключена")
        return
    try:
        # statement_cache_size=0 нужен для пулеров Supabase/Neon (pgbouncer);
        # короткое время жизни простаивающих соединений, чтобы не ловить обрывы после "засыпания" базы
        pool = await asyncpg.create_pool(
            DATABASE_URL, min_size=1, max_size=3,
            statement_cache_size=0, max_inactive_connection_lifetime=60,
        )
        async with pool.acquire() as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    customer_name TEXT,
                    status TEXT NOT NULL DEFAULT 'new',
                    items JSONB NOT NULL,
                    total INTEGER NOT NULL,
                    delivery TEXT,
                    delivery_method TEXT,
                    address TEXT,
                    delivery_time TEXT,
                    note TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_users (
                    user_id BIGINT PRIMARY KEY,
                    name TEXT,
                    username TEXT,
                    source TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            await conn.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment TEXT")
            await conn.execute("CREATE INDEX IF NOT EXISTS orders_user_idx ON orders (user_id, created_at DESC)")
        print("База данных подключена")
    except Exception as e:
        print("Не удалось подключиться к базе:", e)
        pool = None


async def _db(method: str, query: str, *args):
    """Один запрос с одной повторной попыткой (база на бесплатном тарифе может 'просыпаться')."""
    if pool is None:
        return None
    for attempt in (1, 2):
        try:
            async with pool.acquire() as conn:
                return await getattr(conn, method)(query, *args)
        except Exception as e:
            print(f"DB error (попытка {attempt}):", e)
    return None


async def db_create_order(user_id, customer_name, items, total, delivery, delivery_method, address, delivery_time, note, payment=None):
    row = await _db(
        "fetchrow",
        "INSERT INTO orders (user_id, customer_name, items, total, delivery, delivery_method, address, delivery_time, note, payment) "
        "VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7, $8, $9, $10) RETURNING id",
        user_id, customer_name, json.dumps(items, ensure_ascii=False), total,
        delivery, delivery_method, address, delivery_time, note, payment,
    )
    return row["id"] if row else None


async def db_set_status(order_id: int, status: str):
    await _db("execute", "UPDATE orders SET status = $1 WHERE id = $2", status, order_id)


async def db_user_orders(user_id: int, limit: int = 15):
    rows = await _db(
        "fetch",
        "SELECT id, status, items, total, delivery, delivery_time, payment, created_at FROM orders "
        "WHERE user_id = $1 ORDER BY created_at DESC LIMIT $2",
        user_id, limit,
    )
    return rows


async def db_active_orders(limit: int = 30):
    return await _db(
        "fetch",
        "SELECT id, user_id, customer_name, status, total, delivery, delivery_time, payment, created_at FROM orders "
        "WHERE status NOT IN ('done', 'cancelled') ORDER BY created_at DESC LIMIT $1",
        limit,
    )


def user_id_from_init_data(init_data: str):
    """Достаёт id пользователя из проверенного initData (а не из тела запроса, которое можно подделать)."""
    try:
        return int(json.loads(dict(parse_qsl(init_data))["user"])["id"])
    except Exception:
        return None



def validate_init_data(init_data: str) -> bool:
    """Проверяет, что заказ пришёл именно из вашего Telegram Mini App."""
    if not init_data:
        return False
    try:
        parsed = dict(parse_qsl(init_data))
        received_hash = parsed.pop("hash", "")
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        return calculated_hash == received_hash
    except Exception:
        return False


# ==================== УЧЁТ ПОЛЬЗОВАТЕЛЕЙ ====================
# Хранит список id всех, кто хоть раз написал боту, в закреплённом сообщении
# отдельного Telegram-канала — это переживает перезапуски бесплатного Render,
# в отличие от памяти процесса.

# ==================== УЧЁТ ПОЛЬЗОВАТЕЛЕЙ ====================
# Хранит данные всех, кто хоть раз написал боту (id, имя, username, дата первого
# захода) в закреплённом сообщении отдельного Telegram-канала — это переживает
# перезапуски бесплатного Render, в отличие от памяти процесса.

async def get_known_users() -> dict:
    """Возвращает {user_id (str): {"name":..., "username":..., "date":...}}"""
    if not STATS_CHANNEL:
        return {}
    try:
        chat = await bot.get_chat(STATS_CHANNEL)
        pinned = chat.pinned_message
        if not pinned or not pinned.text:
            return {}
        return json.loads(pinned.text)
    except Exception:
        return {}


async def add_known_user(user_id: int, name: str = "", username: str = "", source: str = ""):
    # Основное хранилище: база (если подключена). Закреплённое сообщение в канале вмещает
    # лишь около 40 человек (лимит Telegram 4096 символов), поэтому оно только запасное.
    await _db(
        "execute",
        "INSERT INTO bot_users (user_id, name, username, source) VALUES ($1, $2, $3, $4) ON CONFLICT (user_id) DO NOTHING",
        user_id, name, username or "", source,
    )
    if not STATS_CHANNEL:
        return
    try:
        users = await get_known_users()
        key = str(user_id)
        if key in users:
            return  # уже учтён, дату первого захода не перезаписываем
        users[key] = {
            "name": name,
            "username": username or "",
            "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "source": source,
        }
        chat = await bot.get_chat(STATS_CHANNEL)
        pinned = chat.pinned_message
        text = json.dumps(users, ensure_ascii=False)
        if pinned:
            await bot.edit_message_text(chat_id=chat.id, message_id=pinned.message_id, text=text)
        else:
            msg = await bot.send_message(chat.id, text)
            await bot.pin_chat_message(chat.id, msg.message_id, disable_notification=True)
    except Exception:
        pass  # не срываем работу бота, если с каналом-хранилищем что-то не так


# ==================== TELEGRAM-ЧАСТЬ ====================

@dp.message(Command("start"))
async def start_handler(message: types.Message):
    print("Ваш telegram id:", message.from_user.id)  # смотрите в логах Render один раз
    if message.from_user.id == OWNER_CHAT_ID:
        await message.answer("Бот запущен. Сюда будут приходить заказы и сообщения клиентов.")
    else:
        await add_known_user(message.from_user.id, message.from_user.full_name, message.from_user.username, source="/start")
        await message.answer("Здравствуйте! Напишите ваш вопрос — ответим в ближайшее время 🌸")


@dp.message(Command("stats"))
async def stats_handler(message: types.Message):
    if message.from_user.id != OWNER_CHAT_ID:
        return
    if not STATS_CHANNEL:
        await message.answer("Учёт пользователей не настроен — не задана переменная STATS_CHANNEL.")
        return

    users = await get_known_users()
    if not users:
        await message.answer("Пока никто не заходил в бота.")
        return

    rows = sorted(users.items(), key=lambda kv: kv[1].get("date", ""), reverse=True)

    lines = [f"👥 Всего уникальных пользователей: {len(rows)}\n"]
    for user_id, info in rows[:50]:
        uname = f" (@{info['username']})" if info.get("username") else ""
        src = f" — {info['source']}" if info.get("source") else ""
        lines.append(f"• {info.get('name', '—')}{uname} — id {user_id}, {info.get('date', '?')}{src}")

    text = "\n".join(lines)
    if len(rows) > 50:
        text += f"\n\n...и ещё {len(rows) - 50} чел. (показаны последние 50 по дате)"

    # Telegram режет сообщения после 4096 символов — на всякий случай разбиваем
    for i in range(0, len(text), 4000):
        await message.answer(text[i:i + 4000])


@dp.message(Command("orders"))
async def orders_handler(message: types.Message):
    if message.from_user.id != OWNER_CHAT_ID:
        return
    if pool is None:
        await message.answer("База данных не подключена: не задана переменная DATABASE_URL.")
        return
    rows = await db_active_orders()
    if not rows:
        await message.answer("Активных заказов нет 🌸")
        return
    lines = [f"📋 Активные заказы: {len(rows)}\n"]
    for r in rows:
        label = STATUSES.get(r["status"], (r["status"], None))[0]
        when = r["created_at"].astimezone(MSK).strftime("%d.%m %H:%M")
        t = f", к {r['delivery_time'].replace('T', ' ')}" if r["delivery_time"] else ""
        pay = " · 💳 онлайн" if r["payment"] == "Онлайн" else ""
        lines.append(f"№{r['id']} · {label} · {r['total']}₽{pay} · {r['customer_name'] or '—'} · {r['delivery'] or '—'}{t} · от {when} — id {r['user_id']}")
    text = "\n".join(lines)
    for i in range(0, len(text), 4000):
        await message.answer(text[i:i + 4000])


# ==================== РАССЫЛКА ====================
# Как пользоваться: напишите боту само сообщение (текст, фото с подписью, видео),
# затем сделайте на него «Ответить» и отправьте команду /broadcast. Бот покажет,
# сколько получателей, и спросит подтверждение. Сообщение копируется получателям как есть.

broadcast_running = False


async def collect_recipients() -> list:
    ids = set()
    for k in (await get_known_users()).keys():
        try:
            ids.add(int(k))
        except ValueError:
            pass
    rows = await _db("fetch", "SELECT user_id FROM bot_users UNION SELECT user_id FROM orders")
    for r in rows or []:
        ids.add(r["user_id"])
    ids.discard(OWNER_CHAT_ID)
    return sorted(ids)


async def run_broadcast(message_id: int):
    global broadcast_running
    broadcast_running = True
    ok = unavailable = failed = 0
    try:
        for uid in await collect_recipients():
            try:
                await bot.copy_message(chat_id=uid, from_chat_id=OWNER_CHAT_ID, message_id=message_id)
                ok += 1
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                try:
                    await bot.copy_message(chat_id=uid, from_chat_id=OWNER_CHAT_ID, message_id=message_id)
                    ok += 1
                except Exception:
                    failed += 1
            except (TelegramForbiddenError, TelegramBadRequest):
                unavailable += 1  # заблокировал бота или никогда его не запускал
            except Exception:
                failed += 1
            await asyncio.sleep(0.07)  # около 14 сообщений в секунду, с запасом до лимита Telegram
    finally:
        broadcast_running = False
    await bot.send_message(
        OWNER_CHAT_ID,
        f"📣 Рассылка завершена\n✅ Доставлено: {ok}\n🚫 Недоступны (заблокировали бота или не запускали его): {unavailable}\n⚠️ Другие ошибки: {failed}",
    )


@dp.message(Command("broadcast"))
async def broadcast_handler(message: types.Message):
    if message.from_user.id != OWNER_CHAT_ID:
        return
    src = message.reply_to_message
    if not src:
        await message.answer(
            "Как сделать рассылку:\n"
            "1) Напишите мне само сообщение (текст, фото с подписью, видео).\n"
            "2) Сделайте на него «Ответить» и отправьте /broadcast.\n"
            "3) Проверьте число получателей и нажмите «Отправить»."
        )
        return
    if broadcast_running:
        await message.answer("Предыдущая рассылка ещё идёт. Дождитесь отчёта.")
        return
    ids = await collect_recipients()
    if not ids:
        await message.answer("Пока некому отправлять: в базе нет ни одного пользователя.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"✅ Отправить ({len(ids)})", callback_data=f"bc:go:{src.message_id}"),
        InlineKeyboardButton(text="❌ Отмена", callback_data="bc:no"),
    ]])
    await message.answer(f"Разослать это сообщение {len(ids)} получателям?", reply_markup=kb, reply_to_message_id=src.message_id)


@dp.callback_query(F.data.startswith("bc:"))
async def broadcast_callback(call: types.CallbackQuery):
    if call.from_user.id != OWNER_CHAT_ID:
        await call.answer("Недоступно", show_alert=True)
        return
    parts = call.data.split(":")
    if parts[1] == "no":
        await call.message.edit_text("Рассылка отменена.")
        await call.answer()
        return
    if broadcast_running:
        await call.answer("Рассылка уже идёт", show_alert=True)
        return
    await call.message.edit_text("⏳ Рассылка запущена. Пришлю отчёт, когда закончу.")
    await call.answer()
    asyncio.create_task(run_broadcast(int(parts[2])))


CLIENT_ID_PATTERN = re.compile(r"— id (\d+)")


@dp.message()
async def relay(message: types.Message):
    if message.from_user.id == OWNER_CHAT_ID:
        # Владелец отвечает клиенту через "Ответить" на пересланное сообщение.
        # id клиента достаём прямо из текста пересланного сообщения (не из памяти,
        # чтобы это переживало перезапуск бесплатного сервиса на Render).
        if message.reply_to_message and message.reply_to_message.text:
            m = CLIENT_ID_PATTERN.search(message.reply_to_message.text)
            if m:
                client_id = int(m.group(1))
                try:
                    await bot.send_message(client_id, message.text or "")
                    await message.answer("✅ Отправлено клиенту")
                except Exception:
                    await message.answer("⚠️ Не удалось отправить — возможно, клиент заблокировал бота")
            else:
                await message.answer("Не нашёл id клиента в этом сообщении — отвечайте именно на пересланное сообщение клиента (там, где написано «— id ...»).")
        else:
            await message.answer("Чтобы ответить клиенту — сделайте «Ответить» (Reply) прямо на его пересланное сообщение.")
        return

    sender = message.from_user
    await add_known_user(sender.id, sender.full_name, sender.username, source="сообщение в чат")
    header = f"✉️ {sender.full_name}"
    if sender.username:
        header += f" (@{sender.username})"
    header += f" — id {sender.id}\n\n"

    await bot.send_message(OWNER_CHAT_ID, header + (message.text or "[не текстовое сообщение]"))
    await message.answer("Спасибо! Мы получили ваше сообщение и скоро ответим 🌸")


# ==================== ВРЕМЯ ПОЛУЧЕНИЯ И СТАТУСЫ ====================

def parse_delivery_time(raw: str):
    """Принимает 'YYYY-MM-DDTHH:MM' (московское время). Возвращает (datetime | None, ошибка | None)."""
    raw = (raw or "").strip()
    if not raw:
        return None, None  # поле не передано (старая версия мини-аппа)
    try:
        dt = datetime.strptime(raw, "%Y-%m-%dT%H:%M").replace(tzinfo=MSK)
    except ValueError:
        return None, "Неверный формат времени."
    now = datetime.now(MSK)
    if dt < now + MIN_LEAD:
        return None, "Выберите время не раньше чем через 2 часа от текущего момента."
    start = dt.replace(hour=WORK_START_HOUR, minute=0)
    end = dt.replace(hour=WORK_END_HOUR, minute=0)
    if dt < start or dt > end:
        return None, f"Выберите время в часы работы: {WORK_START_HOUR}:00-{WORK_END_HOUR}:00."
    return dt, None


def status_keyboard(current: str):
    if current in FINAL_STATUSES:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=STATUSES["accepted"][0], callback_data="st:accepted"),
            InlineKeyboardButton(text=STATUSES["ready"][0], callback_data="st:ready"),
        ],
        [
            InlineKeyboardButton(text=STATUSES["done"][0], callback_data="st:done"),
            InlineKeyboardButton(text=STATUSES["cancelled"][0], callback_data="st:cancelled"),
        ],
    ])


ORDER_NO_PATTERN = re.compile(r"Новый заказ №(\S+)")
STATUS_LINE_PATTERN = re.compile(r"^Статус: .*$", re.MULTILINE)


@dp.callback_query(F.data.startswith("st:"))
async def status_callback(call: types.CallbackQuery):
    if call.from_user.id != OWNER_CHAT_ID:
        await call.answer("Недоступно", show_alert=True)
        return
    code = call.data.split(":", 1)[1]
    if code not in STATUSES or not call.message or not call.message.text:
        await call.answer("Не удалось обновить статус")
        return

    label, client_text = STATUSES[code]
    text = call.message.text
    if STATUS_LINE_PATTERN.search(text):
        text = STATUS_LINE_PATTERN.sub(f"Статус: {label}", text, count=1)
    await call.message.edit_text(text, reply_markup=status_keyboard(code))

    # Уведомляем клиента (его id и номер заказа берём из текста сообщения)
    m_id = CLIENT_ID_PATTERN.search(text)
    m_no = ORDER_NO_PATTERN.search(text)
    if m_no and m_no.group(1).isdigit():
        await db_set_status(int(m_no.group(1)), code)
    if client_text and m_id and m_no:
        try:
            await bot.send_message(int(m_id.group(1)), client_text.format(n=m_no.group(1)))
            await call.answer("Статус обновлён, клиент уведомлён")
            return
        except Exception:
            await call.answer("Статус обновлён, но клиенту отправить не удалось", show_alert=True)
            return
    await call.answer("Статус обновлён")


# ==================== HTTP API ДЛЯ MINI APP ====================

@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        resp = web.Response()
    else:
        resp = await handler(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return resp


async def handle_order(request: web.Request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad json"}, status=400)

    items = data.get("items", [])
    note = (data.get("note") or "").strip()
    user = data.get("user", {})
    init_data = data.get("initData", "")
    customer_name = (data.get("customer_name") or "").strip()
    customer_type = data.get("customer_type") or "—"
    delivery = data.get("delivery") or "—"
    delivery_method = data.get("delivery_method")
    address = (data.get("address") or "").strip()
    payment = data.get("payment") if data.get("payment") in PAYMENTS else None
    delivery_time, time_error = parse_delivery_time(data.get("delivery_time"))

    if not items:
        return web.json_response({"ok": False, "error": "empty cart"}, status=400)

    if not validate_init_data(init_data):
        return web.json_response({"ok": False, "error": "invalid init data"}, status=403)

    if time_error:
        return web.json_response({"ok": False, "error": "bad_time", "message": time_error}, status=400)

    total = sum(i["price"] * i["qty"] for i in items)
    init_user_id = user_id_from_init_data(init_data) or user.get("id")

    # Сохраняем заказ в базе (если она подключена); номер заказа = id в базе
    order_id = None
    if init_user_id:
        order_id = await db_create_order(
            init_user_id, customer_name,
            [{"name": i["name"], "qty": i["qty"], "price": i["price"]} for i in items],
            total, delivery, delivery_method, address,
            delivery_time.strftime("%Y-%m-%dT%H:%M") if delivery_time else None, note, payment,
        )
    order_no = str(order_id) if order_id else datetime.now(MSK).strftime("%d%m-%H%M%S")

    text = f"🛍 Новый заказ №{order_no}\n"
    text += f"Статус: {STATUSES['new'][0]}\n"
    text += f"Имя: {customer_name}\n"
    text += f"Тип клиента: {customer_type}\n"
    text += f"Получение: {delivery}"
    if delivery == "Доставка" and delivery_method:
        text += f" — {delivery_method}"
    text += "\n"
    if delivery == "Доставка" and address:
        text += f"Адрес: {address}\n"
    if payment == "Онлайн":
        text += f"Оплата: {PAYMENTS[payment]} (свяжитесь с клиентом для оплаты)\n"
    elif payment:
        text += f"Оплата: {PAYMENTS[payment]}\n"
    if delivery_time:
        label = "Время доставки" if delivery == "Доставка" else "Время получения"
        text += f"{label}: {delivery_time.strftime('%d.%m.%Y %H:%M')}\n"
    text += f"От: {user.get('first_name', '')}"
    if user.get("username"):
        text += f" (@{user['username']})"
    text += f" — id {init_user_id or user.get('id')}\n\n"
    for i in items:
        text += f"• {i['name']} — {i['qty']} шт × {i['price']}₽ = {i['qty'] * i['price']}₽\n"
    text += f"\nИтого: {total}₽"
    if note:
        text += f"\n\nКомментарий: {note}"

    if user.get("id"):
        full_name = (user.get("first_name") or "").strip()
        await add_known_user(user["id"], full_name, user.get("username"), source="заказ в мини-аппе")
    await bot.send_message(OWNER_CHAT_ID, text, reply_markup=status_keyboard("new"))
    return web.json_response({"ok": True, "order_no": order_no})


async def handle_my_orders(request: web.Request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "bad json"}, status=400)
    init_data = data.get("initData", "")
    if not validate_init_data(init_data):
        return web.json_response({"ok": False, "error": "invalid init data"}, status=403)
    user_id = user_id_from_init_data(init_data)
    if not user_id:
        return web.json_response({"ok": False, "error": "no user"}, status=403)
    if pool is None:
        return web.json_response({"ok": True, "enabled": False, "orders": []})

    rows = await db_user_orders(user_id)
    if rows is None:
        return web.json_response({"ok": False, "error": "db unavailable"}, status=503)
    orders = []
    for r in rows:
        items = r["items"]
        if isinstance(items, str):
            items = json.loads(items)
        orders.append({
            "id": r["id"],
            "status": r["status"],
            "active": r["status"] not in FINAL_STATUSES,
            "items": items,
            "total": r["total"],
            "delivery": r["delivery"],
            "delivery_time": r["delivery_time"],
            "payment": r["payment"],
            "created": r["created_at"].astimezone(MSK).strftime("%d.%m %H:%M"),
        })
    return web.json_response({"ok": True, "enabled": True, "orders": orders})


async def healthz(request: web.Request):
    """Используется UptimeRobot, чтобы сервис не 'засыпал' на бесплатном тарифе."""
    return web.Response(text="ok")


# ==================== ЗАПУСК ====================

async def on_startup(bot: Bot):
    await init_db()
    if BASE_WEBHOOK_URL:
        await bot.set_webhook(f"{BASE_WEBHOOK_URL}{WEBHOOK_PATH}")


def main():
    dp.startup.register(on_startup)

    app = web.Application(middlewares=[cors_middleware])
    app.router.add_post("/api/order", handle_order)
    app.router.add_route("OPTIONS", "/api/order", handle_order)
    app.router.add_post("/api/my-orders", handle_my_orders)
    app.router.add_route("OPTIONS", "/api/my-orders", handle_my_orders)
    app.router.add_get("/healthz", healthz)

    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    web.run_app(app, host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
