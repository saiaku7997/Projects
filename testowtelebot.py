import asyncio
import html
import logging
import os
import re
import sqlite3
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder


# ============ НАСТРОЙКИ ============
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
# ID менеджеров через запятую, например "123456789,987654321"
MANAGER_IDS = {
    int(x)
    for x in os.getenv("MANAGER_IDS", "id admin").split(",")
    if x.strip()
}
CHANNEL_URL = os.getenv("CHANNEL_URL", "https://t.me/your_channel")
# Ссылка на чат с менеджером: https://t.me/username_менеджера
MANAGER_CHAT_URL = os.getenv("MANAGER_CHAT_URL", "https://t.me/affe_rgb")
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "shop.db")
# Точка внутри названия склеивает слова в один вкус: Cherry.Blackberry -> CherryBlackberry
# Хочешь, чтобы вместо точки был пробел (Cherry Blackberry), поставь " "
DOT_JOINER = ""
# ===================================

logging.basicConfig(level=logging.INFO)
router = Router()


# ---------- База данных ----------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                price INTEGER NOT NULL,
                stock INTEGER NOT NULL DEFAULT 0
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                product_id INTEGER NOT NULL,
                product_name TEXT NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 1,
                pickup_time TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new',
                created_at TEXT NOT NULL
            )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT
            )"""
        )
        # миграция старой базы: добавляем столбец количества
        cols = [r["name"] for r in c.execute("PRAGMA table_info(orders)").fetchall()]
        if "quantity" not in cols:
            c.execute("ALTER TABLE orders ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1")

        if c.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            c.executemany(
                "INSERT INTO products (name, price, stock) VALUES (?, ?, ?)",
                [("Пример 1", 500, 5), ("Пример 2", 550, 3)],
            )
        renumber_products(c)


def is_manager(user_id: int) -> bool:
    return user_id in MANAGER_IDS


def renumber_products(c):
    """Пересчитывает ID товаров: 1, 2, 3... без пропусков."""
    rows = c.execute("SELECT id FROM products ORDER BY id").fetchall()
    for new_id, r in enumerate(rows, 1):
        if r["id"] != new_id:
            c.execute("UPDATE products SET id=? WHERE id=?", (new_id, r["id"]))
            c.execute(
                "UPDATE orders SET product_id=? WHERE product_id=?", (new_id, r["id"])
            )
    # следующий добавленный товар получит номер len(rows)+1
    c.execute(
        "UPDATE sqlite_sequence SET seq=? WHERE name='products'", (len(rows),)
    )


def save_user(user):
    with db() as c:
        c.execute(
            "INSERT OR REPLACE INTO users (user_id, username, full_name) VALUES (?, ?, ?)",
            (user.id, user.username, user.full_name),
        )


def get_recipients(audience: str) -> list[int]:
    with db() as c:
        if audience == "orders":
            rows = c.execute(
                "SELECT DISTINCT user_id FROM orders WHERE status IN ('new', 'confirmed')"
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT user_id FROM users UNION SELECT user_id FROM orders"
            ).fetchall()
    return [r["user_id"] for r in rows]


# ---------- Состояния ----------
class OrderFlow(StatesGroup):
    waiting_qty = State()


class BroadcastFlow(StatesGroup):
    waiting_time = State()
    waiting_place = State()
    confirm = State()


# ---------- Клавиатуры ----------
def main_kb(user_id: int | None = None):
    kb = InlineKeyboardBuilder()
    kb.button(text="🧴 Наличие", callback_data="catalog")
    kb.button(text="📍 Место встречи", url=CHANNEL_URL)
    kb.button(text="💬 Написать менеджеру", url=MANAGER_CHAT_URL)
    if user_id is not None and is_manager(user_id):
        kb.button(text="🛠 Панель менеджера", callback_data="adm:panel")
    kb.adjust(1)
    return kb.as_markup()


def catalog_kb(products):
    kb = InlineKeyboardBuilder()
    for num, p in enumerate(products, 1):
        kb.button(text=f"№{num}", callback_data=f"pick:{p['id']}")
    kb.adjust(4)
    kb.row(
        *InlineKeyboardBuilder()
        .button(text="⬅️ Назад", callback_data="home")
        .as_markup()
        .inline_keyboard[0]
    )
    return kb.as_markup()


def cancel_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="home")
    return kb.as_markup()


def admin_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="📋 Новые заказы", callback_data="adm:orders")
    kb.button(text="🗂 История заказов", callback_data="adm:history")
    kb.button(text="📦 Товары", callback_data="adm:products")
    kb.button(text="📣 Рассылка времени и места", callback_data="adm:broadcast")
    kb.button(text="🧹 Очистить заказы", callback_data="adm:clear")
    kb.adjust(2, 1, 1, 1)
    return kb.as_markup()


ADMIN_TEXT = (
    "<b>Панель менеджера</b>\n\n"
    "Кнопки ниже — быстрый доступ. Команды:\n"
    "/orders — новые заказы\n"
    "/history — все заказы (последние 50)\n"
    "/products — товары и остатки\n"
    "/add — добавить товары (см. подсказку после команды)\n"
    "/stock ID кол-во — изменить остаток\n"
    "/del ID — удалить товар"
)


# ---------- Клиентская часть ----------
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    save_user(message.from_user)
    await message.answer(
        "Привет! Выбери действие:\n\n"
        "Встреча для получения заказа проходит <b>сегодня</b>. "
        "Время и место пришлёт менеджер.\n\n"
        "<i>Сервис только для совершеннолетних (18+).</i>",
        reply_markup=main_kb(message.from_user.id),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "home")
async def cb_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_text(
        "Выбери действие:", reply_markup=main_kb(call.from_user.id)
    )
    await call.answer()


@router.callback_query(F.data == "catalog")
async def cb_catalog(call: CallbackQuery, state: FSMContext):
    await state.clear()
    with db() as c:
        products = c.execute(
            "SELECT * FROM products WHERE stock > 0 ORDER BY id"
        ).fetchall()
    if not products:
        await call.message.edit_text(
            "Сейчас ничего нет в наличии 😔", reply_markup=main_kb(call.from_user.id)
        )
        return await call.answer()

    lines = [
        f"<b>№{num}</b> — {html.escape(p['name'])} — {p['price']}€ "
        f"(в наличии: {p['stock']} шт.)"
        for num, p in enumerate(products, 1)
    ]
    await call.message.edit_text(
        "В наличии:\n\n" + "\n".join(lines) + "\n\nНажми номер товара:",
        reply_markup=catalog_kb(products),
        parse_mode="HTML",
    )
    await call.answer()


@router.callback_query(F.data.startswith("pick:"))
async def cb_pick(call: CallbackQuery, state: FSMContext):
    product_id = int(call.data.split(":")[1])
    with db() as c:
        p = c.execute(
            "SELECT * FROM products WHERE id = ? AND stock > 0", (product_id,)
        ).fetchone()
    if not p:
        await call.answer("Этот товар уже закончился", show_alert=True)
        return
    await state.set_state(OrderFlow.waiting_qty)
    await state.update_data(product_id=product_id)
    await call.message.edit_text(
        f"Ты выбрал: <b>{html.escape(p['name'])}</b> — {p['price']}€\n"
        f"В наличии: <b>{p['stock']} шт.</b>\n\n"
        "Сколько штук нужно? Напиши число.",
        reply_markup=cancel_kb(),
        parse_mode="HTML",
    )
    await call.answer()


@router.message(OrderFlow.waiting_qty, F.text, ~F.text.startswith("/"))
async def got_qty(message: Message, state: FSMContext, bot: Bot):
    text = (message.text or "").strip()
    if not text.isdigit() or int(text) <= 0:
        return await message.answer(
            "Напиши количество числом, например 1 или 2.", reply_markup=cancel_kb()
        )
    qty = int(text)

    data = await state.get_data()
    with db() as c:
        p = c.execute(
            "SELECT * FROM products WHERE id = ?", (data["product_id"],)
        ).fetchone()

        if not p or p["stock"] <= 0:
            await state.clear()
            return await message.answer(
                "Увы, этот товар только что закончился.",
                reply_markup=main_kb(message.from_user.id),
            )

        if qty > p["stock"]:
            return await message.answer(
                f"❗ Столько нет в наличии. Доступно только <b>{p['stock']} шт.</b>\n"
                "Выбери другое число.",
                reply_markup=cancel_kb(),
                parse_mode="HTML",
            )

        c.execute("UPDATE products SET stock = stock - ? WHERE id = ?", (qty, p["id"]))
        cur = c.execute(
            """INSERT INTO orders
               (user_id, username, full_name, product_id, product_name, quantity,
                pickup_time, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                message.from_user.id,
                message.from_user.username,
                message.from_user.full_name,
                p["id"],
                p["name"],
                qty,
                "—",
                datetime.now().strftime("%Y-%m-%d %H:%M"),
            ),
        )
        order_id = cur.lastrowid

    save_user(message.from_user)
    await state.clear()
    await message.answer(
        f"✅ Заказ #{order_id} принят!\n"
        f"Товар: {html.escape(p['name'])}\n"
        f"Количество: {qty} шт.\n"
        f"Сумма: {p['price'] * qty}€\n\n"
        "Время и место пришлёт менеджер сообщением в этом боте. "
        "Также следи за каналом 👇",
        reply_markup=main_kb(message.from_user.id),
        parse_mode="HTML",
    )
    await notify_managers(bot, order_id)


# ---------- Уведомления менеджерам ----------
def order_text(o) -> str:
    user = f"@{o['username']}" if o["username"] else "без username"
    return (
        f"🛒 <b>Заказ #{o['id']}</b>\n"
        f"Клиент: {html.escape(o['full_name'] or '')} ({user})\n"
        f"ID клиента: <code>{o['user_id']}</code>\n"
        f"Товар: {html.escape(o['product_name'])}\n"
        f"Количество: <b>{o['quantity']} шт.</b>\n"
        f"Статус: {o['status']}"
    )


def order_kb(order_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить", callback_data=f"ord_ok:{order_id}")
    kb.button(text="❌ Отклонить", callback_data=f"ord_no:{order_id}")
    kb.adjust(2)
    return kb.as_markup()


async def notify_managers(bot: Bot, order_id: int):
    with db() as c:
        o = c.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    for mid in MANAGER_IDS:
        try:
            await bot.send_message(
                mid, order_text(o), reply_markup=order_kb(order_id), parse_mode="HTML"
            )
        except Exception as e:
            logging.warning("Не удалось отправить менеджеру %s: %s", mid, e)


@router.callback_query(F.data.startswith("ord_"))
async def cb_order_action(call: CallbackQuery, bot: Bot):
    if not is_manager(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)

    action, oid = call.data.split(":")
    order_id = int(oid)
    with db() as c:
        o = c.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not o or o["status"] != "new":
            return await call.answer("Заказ уже обработан", show_alert=True)
        if action == "ord_ok":
            c.execute("UPDATE orders SET status='confirmed' WHERE id=?", (order_id,))
            client_msg = (
                f"✅ Заказ #{order_id} подтверждён.\n"
                "Время и место пришлёт менеджер, следи за сообщениями и каналом."
            )
            mark = "✅ Подтверждён"
        else:
            c.execute("UPDATE orders SET status='rejected' WHERE id=?", (order_id,))
            c.execute(
                "UPDATE products SET stock = stock + ? WHERE id=?",
                (o["quantity"], o["product_id"]),
            )
            client_msg = f"❌ Заказ #{order_id} отклонён. Попробуй выбрать другое время или товар."
            mark = "❌ Отклонён"

    await call.message.edit_text(
        call.message.html_text + f"\n\n<b>{mark}</b>", parse_mode="HTML"
    )
    try:
        await bot.send_message(o["user_id"], client_msg)
    except Exception:
        pass
    await call.answer("Готово")


# ---------- Панель менеджера ----------
async def show_orders(message: Message):
    with db() as c:
        rows = c.execute(
            "SELECT * FROM orders WHERE status='new' ORDER BY id"
        ).fetchall()
    if not rows:
        return await message.answer("Новых заказов нет.")
    for o in rows:
        await message.answer(
            order_text(o), reply_markup=order_kb(o["id"]), parse_mode="HTML"
        )


async def show_history(message: Message):
    with db() as c:
        rows = c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 50").fetchall()
    if not rows:
        return await message.answer("Заказов пока не было.")

    icons = {"new": "🆕", "confirmed": "✅", "rejected": "❌"}
    lines = [
        f"{icons.get(o['status'], '')} <b>#{o['id']}</b> | {o['created_at']}\n"
        f"{html.escape(o['full_name'] or '')} "
        f"({('@' + o['username']) if o['username'] else 'без username'})\n"
        f"{html.escape(o['product_name'])} × {o['quantity']}\n"
        for o in rows
    ]

    # Telegram не принимает сообщения длиннее 4096 символов, поэтому режем на части
    chunk = ""
    for ln in lines:
        if len(chunk) + len(ln) > 3500:
            await message.answer(chunk, parse_mode="HTML")
            chunk = ""
        chunk += ln + "\n"
    if chunk:
        await message.answer(chunk, reply_markup=clear_open_kb(), parse_mode="HTML")


async def show_products(message: Message):
    with db() as c:
        rows = c.execute("SELECT * FROM products ORDER BY id").fetchall()
    if not rows:
        return await message.answer("Товаров нет.")
    lines = [
        f"ID {p['id']} — {html.escape(p['name'])} - {p['price']}€ - "
        + (f"остаток: {p['stock']}" if p["stock"] > 0 else "❌ нет в наличии")
        for p in rows
    ]
    await message.answer(
        "\n".join(lines)
        + "\n\nЭто ID для команд /stock и /del. Покупатели видят только товары "
        "в наличии и с нумерацией заново: 1, 2, 3...",
        parse_mode="HTML",
    )


@router.message(Command("admin"))
async def cmd_admin(message: Message):
    if not is_manager(message.from_user.id):
        return
    await message.answer(ADMIN_TEXT, reply_markup=admin_kb(), parse_mode="HTML")


@router.message(Command("orders"))
async def cmd_orders(message: Message):
    if not is_manager(message.from_user.id):
        return
    await show_orders(message)


@router.message(Command("history"))
async def cmd_history(message: Message):
    if not is_manager(message.from_user.id):
        return
    await show_history(message)


@router.message(Command("products"))
async def cmd_products(message: Message):
    if not is_manager(message.from_user.id):
        return
    await show_products(message)


# --- очистка заказов ---
def clear_open_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="🧹 Очистить заказы", callback_data="adm:clear")
    return kb.as_markup()


async def ask_clear(message: Message):
    with db() as c:
        total = c.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        new = c.execute("SELECT COUNT(*) FROM orders WHERE status='new'").fetchone()[0]
    done = total - new
    if total == 0:
        return await message.answer("Список заказов уже пуст.")

    kb = InlineKeyboardBuilder()
    kb.button(text=f"🧹 Очистить обработанные ({done})", callback_data="clr:done")
    kb.button(text=f"🗑 Очистить все ({total})", callback_data="clr:all")
    kb.button(text="❌ Отмена", callback_data="clr:cancel")
    kb.adjust(1)
    await message.answer(
        "<b>Очистка заказов</b>\n\n"
        f"Всего: {total} (новых: {new}, обработанных: {done})\n\n"
        "• «Обработанные» удалит подтверждённые и отклонённые, новые заказы останутся.\n"
        "• «Все» удалит вообще всё, включая новые. Остатки товаров при этом "
        "не вернутся, поправь их через /stock.\n\n"
        "Список клиентов для рассылки сохранится.",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("clr:"))
async def cb_clear(call: CallbackQuery):
    if not is_manager(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)

    action = call.data.split(":")[1]
    if action == "cancel":
        await call.message.edit_text("Очистка отменена.")
        return await call.answer()

    with db() as c:
        # сохраняем клиентов из заказов, чтобы рассылка «всем» их не потеряла
        c.execute(
            "INSERT OR IGNORE INTO users (user_id, username, full_name) "
            "SELECT user_id, username, full_name FROM orders GROUP BY user_id"
        )
        if action == "done":
            cur = c.execute("DELETE FROM orders WHERE status IN ('confirmed', 'rejected')")
        else:
            cur = c.execute("DELETE FROM orders")
    await call.message.edit_text(f"🧹 Готово. Удалено заказов: {cur.rowcount}")
    await call.answer()


# --- кнопки панели ---
@router.callback_query(F.data.startswith("adm:"))
async def cb_admin(call: CallbackQuery, state: FSMContext):
    if not is_manager(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)

    action = call.data.split(":")[1]
    if action == "panel":
        await state.clear()
        await call.message.answer(ADMIN_TEXT, reply_markup=admin_kb(), parse_mode="HTML")
    elif action == "orders":
        await show_orders(call.message)
    elif action == "history":
        await show_history(call.message)
    elif action == "products":
        await show_products(call.message)
    elif action == "clear":
        await ask_clear(call.message)
    elif action == "broadcast":
        await state.clear()
        kb = InlineKeyboardBuilder()
        kb.button(text="👥 Всем пользователям", callback_data="bc_aud:all")
        kb.button(text="🛒 Только с активными заказами", callback_data="bc_aud:orders")
        kb.button(text="❌ Отмена", callback_data="bc_cancel")
        kb.adjust(1)
        await call.message.answer("Кому отправить сообщение?", reply_markup=kb.as_markup())
    await call.answer()


# --- рассылка времени и места ---
def bc_cancel_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="bc_cancel")
    return kb.as_markup()


def build_broadcast_text(time_str: str, place: str) -> str:
    return (
        "📍 <b>Встреча сегодня</b>\n\n"
        f"🕒 Время: <b>{html.escape(time_str)}</b>\n"
        f"📌 Место: <b>{html.escape(place)}</b>"
    )


@router.callback_query(F.data.startswith("bc_aud:"))
async def cb_bc_audience(call: CallbackQuery, state: FSMContext):
    if not is_manager(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)
    audience = call.data.split(":")[1]
    await state.set_state(BroadcastFlow.waiting_time)
    await state.update_data(audience=audience)
    count = len(get_recipients(audience))
    await call.message.answer(
        f"Получателей: <b>{count}</b>\n\n"
        "Во сколько <b>сегодня</b> встреча? Напиши время в формате <b>ЧЧ:ММ</b>, "
        "например <code>18:30</code>",
        reply_markup=bc_cancel_kb(),
        parse_mode="HTML",
    )
    await call.answer()


@router.message(BroadcastFlow.waiting_time, F.text, ~F.text.startswith("/"))
async def bc_got_time(message: Message, state: FSMContext):
    if not is_manager(message.from_user.id):
        return
    m = re.fullmatch(r"([01]?\d|2[0-3])[:.]([0-5]\d)", (message.text or "").strip())
    if not m:
        return await message.answer(
            "Не понял время. Напиши в формате ЧЧ:ММ, например 18:30",
            reply_markup=bc_cancel_kb(),
        )
    await state.update_data(time=f"{int(m.group(1)):02d}:{m.group(2)}")
    await state.set_state(BroadcastFlow.waiting_place)
    await message.answer(
        "Теперь напиши место встречи (адрес или описание).",
        reply_markup=bc_cancel_kb(),
    )


@router.message(BroadcastFlow.waiting_place, F.text, ~F.text.startswith("/"))
async def bc_got_place(message: Message, state: FSMContext):
    if not is_manager(message.from_user.id):
        return
    place = (message.text or "").strip()[:300]
    await state.update_data(place=place)
    await state.set_state(BroadcastFlow.confirm)
    data = await state.get_data()
    count = len(get_recipients(data["audience"]))

    kb = InlineKeyboardBuilder()
    kb.button(text=f"✅ Отправить ({count})", callback_data="bc_send")
    kb.button(text="❌ Отмена", callback_data="bc_cancel")
    kb.adjust(1)
    await message.answer(
        "Так увидят получатели:\n\n" + build_broadcast_text(data["time"], place),
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(BroadcastFlow.confirm, F.data == "bc_send")
async def cb_bc_send(call: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_manager(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)
    data = await state.get_data()
    await state.clear()
    await call.answer()
    await call.message.answer("Отправляю...")

    text = build_broadcast_text(data["time"], data["place"])
    ok, failed = 0, 0
    for uid in get_recipients(data["audience"]):
        try:
            await bot.send_message(uid, text, parse_mode="HTML")
            ok += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)  # чтобы не упереться в лимиты Telegram

    await call.message.answer(f"✅ Готово. Доставлено: {ok}, не доставлено: {failed}")


@router.callback_query(F.data == "bc_cancel")
async def cb_bc_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.answer("Рассылка отменена.")
    await call.answer()


# --- управление товарами ---
@router.message(Command("add"))
async def cmd_add(message: Message):
    if not is_manager(message.from_user.id):
        return

    parts = (message.text or "").split(maxsplit=1)
    body = parts[1] if len(parts) > 1 else ""
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]

    if not lines:
        return await message.answer(
            "Отправь списком, каждый товар с новой строки (команда /add обязательна):\n\n"
            "/add\n"
            "Вишня - 14 - 2\n"
            "Манго - 15 - 3\n\n"
            "Формат строки: Название цена кол-во\n"
            "Через пробел\n\n"
            "Вкус из нескольких слов пиши через точку, это одно название:\n"
            "Cherry.Blackberry 14 3"
        )

    added, errors = [], []
    with db() as c:
        for ln in lines:
            tokens = ln.replace("|", " ").replace(" - ", " ").split()
            if len(tokens) < 3 or not tokens[-1].isdigit() or not tokens[-2].isdigit():
                errors.append(ln)
                continue
            name = " ".join(tokens[:-2]).replace(".", DOT_JOINER).strip()
            if not name:
                errors.append(ln)
                continue
            price, stock = int(tokens[-2]), int(tokens[-1])
            cur = c.execute(
                "INSERT INTO products (name, price, stock) VALUES (?, ?, ?)",
                (name, price, stock),
            )
            added.append(f"ID {cur.lastrowid} {name} — {price}€, остаток {stock}")

    text = ""
    if added:
        text += "✅ Добавлено:\n" + "\n".join(added)
    if errors:
        text += "\n\n⚠️ Не понял строки:\n" + "\n".join(errors)
    await message.answer(text.strip())


@router.message(Command("stock"))
async def cmd_stock(message: Message):
    if not is_manager(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        return await message.answer("Формат: /stock ID кол-во")
    with db() as c:
        cur = c.execute(
            "UPDATE products SET stock=? WHERE id=?", (int(parts[2]), int(parts[1]))
        )
    await message.answer("Обновлено ✅" if cur.rowcount else "Товар не найден")


@router.message(Command("del"))
async def cmd_del(message: Message):
    if not is_manager(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        return await message.answer("Формат: /del ID")
    pid = int(parts[1])
    with db() as c:
        cur = c.execute("DELETE FROM products WHERE id=?", (pid,))
        if cur.rowcount:
            # заказы удалённого товара больше не привязаны ни к какому номеру
            c.execute("UPDATE orders SET product_id=0 WHERE product_id=?", (pid,))
            renumber_products(c)
    await message.answer(
        "Удалено ✅ Нумерация обновлена." if cur.rowcount else "Товар не найден"
    )


# ---------- Запуск ----------
async def main():
    init_db()
    bot = Bot(BOT_TOKEN)
    me = await bot.get_me()
    print(f"✅ Бот запущен: @{me.username}")
    print("Остановить: Ctrl+C")
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())