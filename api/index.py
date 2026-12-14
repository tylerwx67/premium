import asyncio
import html
import json
import os
import time
from datetime import datetime

import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, Request, Response
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ==========================================
# CONFIGURATION
# ==========================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or ""

DEFAULT_SETTINGS = {
    "payment_info": (
        "💳 <b>ငွေလွှဲရန် အကောင့်များ</b>\n\n"
        "• KBZPay: <code>0946496449</code> (Name)\n"
        "• WavePay: <code>0977685554</code> (Name)\n\n"
        "ငွေလွှဲပြီးပါက ပြေစာ Screenshot ကို ပို့ပေးပါ။"
    ),
    "support_contact": "@YourAdminUsername",
    "shop_emoji_id": "",
    "shop_fallback": "🛍",
}

app = FastAPI()


# ==========================================
# POSTGRESQL DATABASE (Neon / Supabase)
# ==========================================
class PostgresDB:
    def __init__(self):
        self._initialized = False

    def _conn(self):
        if not DATABASE_URL:
            raise RuntimeError("DATABASE_URL environment variable မထည့်ရသေးပါ။")
        return psycopg2.connect(DATABASE_URL)

    def ensure_init(self):
        if self._initialized:
            return
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    joined_at TEXT
                );
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS products (
                    id TEXT PRIMARY KEY,
                    name TEXT,
                    price INTEGER,
                    description TEXT,
                    emoji_id TEXT,
                    fallback TEXT,
                    stock JSONB DEFAULT '[]'::jsonb,
                    created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    user_id BIGINT,
                    username TEXT,
                    product_id TEXT,
                    product_name TEXT,
                    price INTEGER,
                    status TEXT,
                    delivered_item TEXT,
                    created_at TEXT
                );
                CREATE TABLE IF NOT EXISTS user_states (
                    user_id BIGINT PRIMARY KEY,
                    state TEXT,
                    data JSONB DEFAULT '{}'::jsonb
                );
            """)
            for k, v in DEFAULT_SETTINGS.items():
                cur.execute(
                    "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO NOTHING",
                    (k, v),
                )
        self._initialized = True

    # --- User States (Serverless Conversation Replacement) ---
    def set_state(self, user_id: int, state: str, data: dict | None = None):
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_states (user_id, state, data)
                VALUES (%s, %s, %s::jsonb)
                ON CONFLICT (user_id) DO UPDATE SET state = EXCLUDED.state, data = EXCLUDED.data
                """,
                (user_id, state, json.dumps(data or {}, ensure_ascii=False)),
            )

    def get_state(self, user_id: int) -> tuple[str | None, dict]:
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT state, data FROM user_states WHERE user_id = %s", (user_id,))
            row = cur.fetchone()
            if not row:
                return None, {}
            return row[0], (row[1] if isinstance(row[1], dict) else json.loads(row[1] or "{}"))

    def clear_state(self, user_id: int):
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM user_states WHERE user_id = %s", (user_id,))

    # --- Users ---
    def register_user(self, user):
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (user_id, username, first_name, joined_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE
                SET username = EXCLUDED.username, first_name = EXCLUDED.first_name
                """,
                (
                    str(user.id),
                    user.username or "",
                    user.first_name or "",
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )

    def get_users(self) -> dict:
        self.ensure_init()
        with self._conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM users")
            return {r["user_id"]: dict(r) for r in cur.fetchall()}

    # --- Settings ---
    def get_settings(self) -> dict:
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT key, value FROM settings")
            res = dict(DEFAULT_SETTINGS)
            res.update(dict(cur.fetchall()))
            return res

    def update_setting(self, key: str, value: str):
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO settings (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """,
                (key, value),
            )

    # --- Products ---
    def _row_to_product(self, r: dict) -> dict:
        stock = r["stock"] if isinstance(r["stock"], list) else json.loads(r["stock"] or "[]")
        return {
            "id": r["id"],
            "name": r["name"],
            "price": r["price"],
            "desc": r["description"],
            "emoji_id": r["emoji_id"],
            "fallback": r["fallback"],
            "stock": stock,
            "created_at": r["created_at"],
        }

    def get_products(self) -> dict:
        self.ensure_init()
        with self._conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM products ORDER BY created_at ASC")
            return {r["id"]: self._row_to_product(r) for r in cur.fetchall()}

    def get_product(self, pid: str) -> dict | None:
        self.ensure_init()
        with self._conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM products WHERE id = %s", (pid,))
            row = cur.fetchone()
            return self._row_to_product(row) if row else None

    def add_product(self, name: str, price: int, desc: str, emoji_id: str, fallback: str) -> str:
        self.ensure_init()
        pid = f"p{int(time.time() * 1000)}"
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO products (id, name, price, description, emoji_id, fallback, stock, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, '[]'::jsonb, %s)
                """,
                (pid, name, price, desc, emoji_id, fallback, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )
        return pid

    def update_product(self, pid: str, **kwargs) -> bool:
        self.ensure_init()
        col_map = {
            "name": "name",
            "price": "price",
            "desc": "description",
            "emoji_id": "emoji_id",
            "fallback": "fallback",
        }
        sets, vals = [], []
        for k, v in kwargs.items():
            if k in col_map:
                sets.append(f"{col_map[k]} = %s")
                vals.append(v)
        if not sets:
            return False
        vals.append(pid)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE products SET {', '.join(sets)} WHERE id = %s", vals)
            return cur.rowcount > 0

    def delete_product(self, pid: str) -> bool:
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM products WHERE id = %s", (pid,))
            return cur.rowcount > 0

    def add_stock(self, pid: str, items: list[str]) -> int:
        self.ensure_init()
        clean_items = [i.strip() for i in items if i.strip()]
        if not clean_items:
            return 0
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT stock FROM products WHERE id = %s FOR UPDATE", (pid,))
            row = cur.fetchone()
            if not row:
                return 0
            stock = row[0] if isinstance(row[0], list) else json.loads(row[0] or "[]")
            stock.extend(clean_items)
            cur.execute(
                "UPDATE products SET stock = %s::jsonb WHERE id = %s",
                (json.dumps(stock, ensure_ascii=False), pid),
            )
        return len(clean_items)

    def clear_stock(self, pid: str) -> int:
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT stock FROM products WHERE id = %s FOR UPDATE", (pid,))
            row = cur.fetchone()
            if not row:
                return 0
            stock = row[0] if isinstance(row[0], list) else json.loads(row[0] or "[]")
            count = len(stock)
            cur.execute("UPDATE products SET stock = '[]'::jsonb WHERE id = %s", (pid,))
            return count

    def pop_stock(self, pid: str):
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT stock FROM products WHERE id = %s FOR UPDATE", (pid,))
            row = cur.fetchone()
            if not row:
                return None, 0
            stock = row[0] if isinstance(row[0], list) else json.loads(row[0] or "[]")
            if not stock:
                return None, 0
            item = stock.pop(0)
            remaining = len(stock)
            cur.execute(
                "UPDATE products SET stock = %s::jsonb WHERE id = %s",
                (json.dumps(stock, ensure_ascii=False), pid),
            )
            return item, remaining

    # --- Orders ---
    def create_order(self, user_id: int, username: str, product: dict) -> str:
        self.ensure_init()
        oid = f"ORD{int(time.time())}"
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO orders (order_id, user_id, username, product_id, product_name, price, status, delivered_item, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, 'pending', '', %s)
                """,
                (
                    oid,
                    user_id,
                    username or "",
                    product["id"],
                    product["name"],
                    product["price"],
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
        return oid

    def get_orders(self) -> dict:
        self.ensure_init()
        with self._conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM orders ORDER BY created_at ASC")
            return {r["order_id"]: dict(r) for r in cur.fetchall()}

    def get_order(self, oid: str) -> dict | None:
        self.ensure_init()
        with self._conn() as conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM orders WHERE order_id = %s", (oid,))
            row = cur.fetchone()
            return dict(row) if row else None

    def update_order(self, oid: str, status: str, delivered_item: str = ""):
        self.ensure_init()
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE orders SET status = %s, delivered_item = %s WHERE order_id = %s",
                (status, delivered_item, oid),
            )


db = PostgresDB()


# ==========================================
# HELPER FUNCTIONS (Premium Emoji & Buttons)
# ==========================================
def render_emoji(emoji_id: str, fallback: str = "✨") -> str:
    fb = html.escape(fallback or "✨")
    if emoji_id:
        return f'<tg-emoji emoji-id="{emoji_id}">{fb}</tg-emoji>'
    return fb


def make_btn(
    text: str,
    callback_data: str,
    emoji_id: str = "",
    fallback: str = "",
    style: str | None = None,
) -> InlineKeyboardButton:
    kwargs = {"callback_data": callback_data}
    if style:
        kwargs["style"] = style

    if emoji_id:
        kwargs["icon_custom_emoji_id"] = str(emoji_id)
        label = text
    else:
        label = f"{fallback} {text}".strip() if fallback else text

    return InlineKeyboardButton(text=label, **kwargs)


def extract_emoji_from_message(msg) -> tuple[str, str]:
    emoji_id = ""
    fallback = "✨"
    if msg.entities:
        for e in msg.entities:
            if e.type == "custom_emoji" and e.custom_emoji_id:
                emoji_id = e.custom_emoji_id
                fallback = msg.text[e.offset : e.offset + e.length]
                return emoji_id, fallback
    if msg.text:
        fallback = msg.text.strip()[:2]
    return emoji_id, fallback


def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


def main_menu_keyboard(user_id: int) -> InlineKeyboardMarkup:
    settings = db.get_settings()
    buttons = [
        [
            make_btn(
                "Premium Apps များကြည့်မည်",
                callback_data="shop",
                emoji_id=settings.get("shop_emoji_id", ""),
                fallback=settings.get("shop_fallback", "🛍"),
                style="primary",
            )
        ],
        [
            InlineKeyboardButton("📦 ကျွန်ုပ်၏ Order များ", callback_data="my_orders"),
            InlineKeyboardButton("💳 ငွေလွှဲအကောင့်", callback_data="payment_info"),
        ],
        [InlineKeyboardButton("📞 Admin ဆက်သွယ်ရန်", callback_data="support_info")],
    ]
    if is_admin(user_id):
        buttons.append([InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel")])
    return InlineKeyboardMarkup(buttons)


# ==========================================
# CUSTOMER HANDLERS
# ==========================================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    db.clear_state(user.id)
    db.register_user(user)
    settings = db.get_settings()
    shop_emoji = render_emoji(settings.get("shop_emoji_id", ""), settings.get("shop_fallback", "🛍"))

    text = (
        f"{shop_emoji} <b>Premium App Shop မှ ကြိုဆိုပါတယ်!</b>\n\n"
        f"မင်္ဂလာပါ <b>{html.escape(user.first_name)}</b> ခင်ဗျာ။\n"
        "အောက်ပါခလုတ်များမှတစ်ဆင့် လိုချင်သော Premium Application များကို ရွေးချယ်ဝယ်ယူနိုင်ပါသည်။"
    )
    if update.message:
        await update.message.reply_text(
            text, reply_markup=main_menu_keyboard(user.id), parse_mode=ParseMode.HTML
        )
    elif update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(
            text, reply_markup=main_menu_keyboard(user.id), parse_mode=ParseMode.HTML
        )


async def myid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        f"သင့် Telegram User ID: <code>{update.effective_user.id}</code>",
        parse_mode=ParseMode.HTML,
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    db.clear_state(update.effective_user.id)
    await update.message.reply_text(
        "ပယ်ဖျက်လိုက်ပါပြီ။",
        reply_markup=main_menu_keyboard(update.effective_user.id),
    )


async def show_shop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    products = db.get_products()
    if not products:
        await query.edit_message_text(
            "လက်ရှိတွင် Product များ မရှိသေးပါ။ မကြာမီ ထပ်မံဖြည့်သွင်းပေးပါမည်။",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 ပင်မစာမျက်နှာ", callback_data="home")]]),
        )
        return

    lines = ["<b>🛍 ရရှိနိုင်သော Premium Apps များ</b>\n"]
    buttons = []

    for pid, p in products.items():
        stock_count = len(p.get("stock", []))
        emoji_id = p.get("emoji_id", "")
        fallback = p.get("fallback", "✨")
        emoji_html = render_emoji(emoji_id, fallback)
        status = f"Instock: <b>{stock_count}</b>" if stock_count > 0 else "❌ <i>Out of Stock</i>"
        lines.append(
            f"{emoji_html} <b>{html.escape(p['name'])}</b> — {p['price']:,} Ks ({status})"
        )
        buttons.append([
            make_btn(
                f"{p['name']} ({p['price']:,} Ks)",
                callback_data=f"view_{pid}",
                emoji_id=emoji_id,
                fallback=fallback,
            )
        ])

    buttons.append([InlineKeyboardButton("🔙 ပင်မစာမျက်နှာ", callback_data="home")])
    await query.edit_message_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode=ParseMode.HTML,
    )


async def view_product(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    pid = query.data.replace("view_", "")
    p = db.get_product(pid)
    if not p:
        await query.edit_message_text("Product ရှာမတွေ့ပါ။")
        return

    stock_count = len(p.get("stock", []))
    emoji_id = p.get("emoji_id", "")
    fallback = p.get("fallback", "✨")
    emoji_html = render_emoji(emoji_id, fallback)

    text = (
        f"{emoji_html} <b>{html.escape(p['name'])}</b>\n\n"
        f"💰 <b>ဈေးနှုန်း:</b> {p['price']:,} Ks\n"
        f"📦 <b>လက်ကျန် Stock:</b> {stock_count} ခု\n\n"
        f"📝 <b>အသေးစိတ်:</b>\n{html.escape(p['desc'])}"
    )

    buttons = []
    if stock_count > 0:
        buttons.append([
            make_btn(
                f"ဝယ်ယူမည် ({p['price']:,} Ks)",
                callback_data=f"buy_{pid}",
                emoji_id=emoji_id,
                fallback="🛒",
                style="success",
            )
        ])
    else:
        buttons.append([InlineKeyboardButton("❌ Stock ကုန်နေပါသည်", callback_data="noop", style="danger")])
    buttons.append([InlineKeyboardButton("🔙 Apps စာရင်းသို့", callback_data="shop")])

    await query.edit_message_text(
        text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML
    )


async def start_buy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    pid = query.data.replace("buy_", "")
    p = db.get_product(pid)
    if not p or len(p.get("stock", [])) == 0:
        await query.edit_message_text(
            "ဝမ်းနည်းပါသည်၊ ဤ Product သည် Stock ကုန်သွားပါပြီ။",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Apps စာရင်းသို့", callback_data="shop")]]),
        )
        return

    db.set_state(query.from_user.id, "WAIT_SLIP", {"buying_pid": pid})
    settings = db.get_settings()
    emoji_html = render_emoji(p.get("emoji_id", ""), p.get("fallback", "✨"))

    text = (
        f"🛒 <b>ဝယ်ယူမည့် Product:</b> {emoji_html} {html.escape(p['name'])}\n"
        f"💰 <b>ကျသင့်ငွေ:</b> {p['price']:,} Ks\n\n"
        f"{settings.get('payment_info', '')}\n\n"
        "📸 <i>ငွေလွှဲပြေစာ Screenshot (ဓာတ်ပုံ) ကို ယခုပေးပို့ပါ။ (ပယ်ဖျက်လိုပါက /cancel နှိပ်ပါ)</i>"
    )
    await query.edit_message_text(text, parse_mode=ParseMode.HTML)


async def receive_slip(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    pid = data.get("buying_pid")
    p = db.get_product(pid) if pid else None
    db.clear_state(update.effective_user.id)

    if not p:
        await update.message.reply_text("Order အချက်အလက် ပျောက်ဆုံးသွားပါသည်။ ပြန်လည်ဝယ်ယူပေးပါ။")
        return

    user = update.effective_user
    oid = db.create_order(user.id, user.username, p)
    emoji_html = render_emoji(p.get("emoji_id", ""), p.get("fallback", "✨"))

    await update.message.reply_text(
        f"✅ <b>Order တင်ပြီးပါပြီ!</b>\n\n"
        f"🧾 Order ID: <code>{oid}</code>\n"
        f"📦 Product: {emoji_html} {html.escape(p['name'])}\n"
        f"💰 ဈေးနှုန်း: {p['price']:,} Ks\n\n"
        "Admin မှ ငွေလွှဲစစ်ဆေးပြီးသည်နှင့် Account/Key ကို အလိုအလျောက် ပို့ပေးပါမည်။",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(user.id),
    )

    if ADMIN_ID:
        photo_id = update.message.photo[-1].file_id
        uname = f"@{user.username}" if user.username else f"ID: {user.id}"
        caption = (
            f"🔔 <b>Order အသစ်ဝင်လာပါပြီ!</b>\n\n"
            f"🧾 Order ID: <code>{oid}</code>\n"
            f"👤 ဝယ်သူ: {html.escape(user.first_name)} ({html.escape(uname)})\n"
            f"📦 Product: {emoji_html} {html.escape(p['name'])}\n"
            f"💰 ဈေးနှုန်း: {p['price']:,} Ks\n"
            f"📊 လက်ကျန် Stock: {len(p.get('stock', []))} ခု"
        )
        admin_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Approve & Auto ပို့မည်", callback_data=f"approve_{oid}", style="success"),
                InlineKeyboardButton("❌ Reject", callback_data=f"reject_{oid}", style="danger"),
            ]
        ])
        await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=photo_id,
            caption=caption,
            reply_markup=admin_kb,
            parse_mode=ParseMode.HTML,
        )


async def show_my_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    uid = query.from_user.id
    orders = db.get_orders()
    my_orders = [o for o in orders.values() if o["user_id"] == uid][-10:]

    if not my_orders:
        text = "သင့်တွင် ဝယ်ယူထားသော Order များ မရှိသေးပါ။"
    else:
        lines = ["<b>📦 သင့် Order မှတ်တမ်း (နောက်ဆုံး ၁၀ ခု)</b>\n"]
        status_map = {"pending": "⏳ စစ်ဆေးနေဆဲ", "approved": "✅ အောင်မြင်", "rejected": "❌ ပယ်ဖျက်"}
        for o in reversed(my_orders):
            st = status_map.get(o["status"], o["status"])
            lines.append(
                f"• <code>{o['order_id']}</code> | {html.escape(o['product_name'])} — {o['price']:,} Ks ({st})"
            )
            if o["status"] == "approved" and o.get("delivered_item"):
                lines.append(f"   🔑 <code>{html.escape(o['delivered_item'])}</code>")
        text = "\n".join(lines)

    await query.edit_message_text(
        text,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 ပင်မစာမျက်နှာ", callback_data="home")]]),
        parse_mode=ParseMode.HTML,
    )


async def show_payment_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    settings = db.get_settings()
    await query.edit_message_text(
        settings.get("payment_info", ""),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 ပင်မစာမျက်နှာ", callback_data="home")]]),
        parse_mode=ParseMode.HTML,
    )


async def show_support_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    settings = db.get_settings()
    contact = html.escape(settings.get("support_contact", "@Admin"))
    await query.edit_message_text(
        f"📞 <b>Admin ဆက်သွယ်ရန်</b>\n\nအကူအညီလိုအပ်ပါက {contact} သို့ တိုက်ရိုက်ဆက်သွယ်နိုင်ပါသည်။",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 ပင်မစာမျက်နှာ", callback_data="home")]]),
        parse_mode=ParseMode.HTML,
    )


# ==========================================
# ADMIN ORDER APPROVAL (AUTO-DELIVERY)
# ==========================================
async def handle_order_decision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(query.from_user.id):
        await query.answer("Admin သာ အသုံးပြုနိုင်ပါသည်။", show_alert=True)
        return

    action, oid = query.data.split("_", 1)
    order = db.get_order(oid)
    if not order:
        await query.answer("Order ရှာမတွေ့ပါ။", show_alert=True)
        return
    if order["status"] != "pending":
        await query.answer(f"ဤ Order ကို {order['status']} လုပ်ပြီးသားဖြစ်ပါသည်။", show_alert=True)
        return

    p = db.get_product(order["product_id"])
    emoji_html = render_emoji(p.get("emoji_id", ""), p.get("fallback", "✨")) if p else "✨"

    if action == "approve":
        item, remaining = db.pop_stock(order["product_id"])
        if not item:
            await query.answer("⚠️ Stock ကုန်နေပါသည်! /addstock ဖြင့် Stock အရင်ထည့်ပေးပါ။", show_alert=True)
            return

        db.update_order(oid, "approved", item)
        await query.answer("✅ Approve လုပ်ပြီး ဝယ်သူထံ Auto ပို့လိုက်ပါပြီ!")

        await context.bot.send_message(
            chat_id=order["user_id"],
            text=(
                f"🎉 <b>ဝယ်ယူမှု အောင်မြင်ပါသည်!</b>\n\n"
                f"🧾 Order ID: <code>{oid}</code>\n"
                f"📦 Product: {emoji_html} <b>{html.escape(order['product_name'])}</b>\n\n"
                f"🔑 <b>သင့် Account / Key:</b>\n<code>{html.escape(item)}</code>\n\n"
                "အားပေးမှုအတွက် အထူးကျေးဇူးတင်ပါသည်။"
            ),
            parse_mode=ParseMode.HTML,
        )
        await query.edit_message_caption(
            caption=f"{query.message.caption_html}\n\n✅ <b>APPROVED & DELIVERED</b>\n🔑 <code>{html.escape(item)}</code>",
            parse_mode=ParseMode.HTML,
        )

        if remaining == 0 and ADMIN_ID:
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"⚠️ <b>Stock ကုန်သွားပါပြီ!</b>\n\n"
                    f"Product: {emoji_html} <b>{html.escape(order['product_name'])}</b>\n"
                    "/addstock ကိုနှိပ်ပြီး Stock အသစ် ထပ်ဖြည့်ပေးပါ။"
                ),
                parse_mode=ParseMode.HTML,
            )

    elif action == "reject":
        db.update_order(oid, "rejected")
        await query.answer("❌ Order ကို ပယ်ဖျက်လိုက်ပါပြီ။")
        await context.bot.send_message(
            chat_id=order["user_id"],
            text=(
                f"❌ <b>Order ပယ်ဖျက်ခံရပါသည်</b>\n\n"
                f"🧾 Order ID: <code>{oid}</code>\n"
                "ငွေလွှဲပြေစာ မမှန်ကန်ခြင်း သို့မဟုတ် အချက်အလက် မပြည့်စုံခြင်းကြောင့် ဖြစ်နိုင်ပါသည်။"
            ),
            parse_mode=ParseMode.HTML,
        )
        await query.edit_message_caption(
            caption=f"{query.message.caption_html}\n\n❌ <b>REJECTED</b>",
            parse_mode=ParseMode.HTML,
        )


# ==========================================
# ADMIN PANEL & COMMANDS
# ==========================================
async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        if update.message:
            await update.message.reply_text("Admin သာ ဝင်ရောက်နိုင်ပါသည်။")
        return

    db.clear_state(update.effective_user.id)
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Product ထည့်", callback_data="adm_add_prod", style="primary"),
            InlineKeyboardButton("📦 Stock ထည့်", callback_data="adm_stock_menu", style="success"),
        ],
        [
            InlineKeyboardButton("👁 Stock စစ်မည်", callback_data="adm_viewstock_menu"),
            InlineKeyboardButton("✏️ Product ပြင်မည်", callback_data="adm_edit_menu"),
        ],
        [
            InlineKeyboardButton("🗑 Product ဖျက်မည်", callback_data="adm_del_menu", style="danger"),
            InlineKeyboardButton("📢 Broadcast ပို့မည်", callback_data="adm_broadcast"),
        ],
        [
            InlineKeyboardButton("💳 ငွေလွှဲအကောင့်", callback_data="adm_edit_pay"),
            InlineKeyboardButton("📞 Support ပြင်မည်", callback_data="adm_edit_sup"),
        ],
        [InlineKeyboardButton("📊 ဆိုင်အခြေအနေ (Stats)", callback_data="adm_stats")],
        [InlineKeyboardButton("🔙 ပင်မစာမျက်နှာ", callback_data="home")],
    ])
    text = "⚙️ <b>Admin Panel</b>\n☁️ Hosting: <code>Vercel + PostgreSQL</code>"
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


# --- 1. /addproduct FLOW ---
async def cmd_addproduct(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    db.set_state(update.effective_user.id, "ADD_NAME", {})
    text = (
        "➕ <b>Product အသစ်ထည့်ခြင်း (အဆင့် ၁/၄)</b>\n\n"
        "Product နာမည်ကို ရိုက်ပို့ပါ (ဥပမာ - <code>CapCut Pro 1 Month</code>)\n"
        "<i>ပယ်ဖျက်လိုပါက /cancel</i>"
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def addproduct_name(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    data["name"] = update.message.text.strip()
    db.set_state(update.effective_user.id, "ADD_EMOJI", data)
    await update.message.reply_text(
        "✨ <b>(အဆင့် ၂/၄)</b> ဒီ Product အတွက် သုံးချင်တဲ့ <b>Premium Emoji တစ်ခု</b> ကို တိုက်ရိုက်ပို့ပေးပါ။\n"
        "(Button တွေပေါ်မှာရော စာသားတွေမှာပါ ဒီ Premium Emoji ပေါ်ပါမယ်)",
        parse_mode=ParseMode.HTML,
    )


async def addproduct_emoji(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    emoji_id, fallback = extract_emoji_from_message(update.message)
    data["emoji_id"] = emoji_id
    data["fallback"] = fallback
    db.set_state(update.effective_user.id, "ADD_PRICE", data)
    emoji_html = render_emoji(emoji_id, fallback)

    await update.message.reply_text(
        f"{emoji_html} Emoji ရွေးပြီးပါပြီ!\n\n"
        "💰 <b>(အဆင့် ၃/၄)</b> ဈေးနှုန်းကို ဂဏန်းသီးသန့် ရိုက်ပို့ပါ (ဥပမာ - <code>5000</code>)",
        parse_mode=ParseMode.HTML,
    )


async def addproduct_price(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    try:
        price = int(update.message.text.replace(",", "").strip())
    except ValueError:
        await update.message.reply_text("ဂဏန်းသီးသန့်သာ ရိုက်ထည့်ပါ (ဥပမာ - 5000)")
        return

    data["price"] = price
    db.set_state(update.effective_user.id, "ADD_DESC", data)
    await update.message.reply_text(
        "📝 <b>(အဆင့် ၄/၄)</b> Product အသေးစိတ် (Description) ကို ရိုက်ပို့ပါ\n"
        "(ဥပမာ - <code>Private Account / 1 Month Full Warranty</code>)",
        parse_mode=ParseMode.HTML,
    )


async def addproduct_desc(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    db.clear_state(update.effective_user.id)
    desc = update.message.text.strip()
    pid = db.add_product(data["name"], data["price"], desc, data["emoji_id"], data["fallback"])
    emoji_html = render_emoji(data["emoji_id"], data["fallback"])

    await update.message.reply_text(
        f"✅ <b>Product အသစ်ထည့်ပြီးပါပြီ!</b>\n\n"
        f"{emoji_html} <b>{html.escape(data['name'])}</b>\n"
        f"💰 ဈေးနှုန်း: {data['price']:,} Ks\n"
        f"📝 အသေးစိတ်: {html.escape(desc)}\n\n"
        "ယခု <code>/addstock</code> ရိုက်ပြီး ဒီ Product ထဲကို Instock Account များ ထည့်သွင်းနိုင်ပါပြီ။",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [make_btn("ယခု Stock ထည့်မည်", f"stock_{pid}", data["emoji_id"], "📦", style="success")],
            [InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel")],
        ]),
    )


# --- 2. /addstock FLOW ---
async def cmd_addstock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return

    products = db.get_products()
    if not products:
        msg = "Product မရှိသေးပါ။ /addproduct ဖြင့် Product အရင်ထည့်ပါ။"
        if update.callback_query:
            await update.callback_query.answer()
            await update.callback_query.edit_message_text(msg)
        else:
            await update.message.reply_text(msg)
        return

    lines = ["📦 <b>Stock ထည့်လိုသော Product ကို ရွေးချယ်ပါ:</b>\n"]
    buttons = []
    for pid, p in products.items():
        emoji_id = p.get("emoji_id", "")
        fallback = p.get("fallback", "✨")
        emoji_html = render_emoji(emoji_id, fallback)
        cnt = len(p.get("stock", []))
        lines.append(f"• {emoji_html} <b>{html.escape(p['name'])}</b> — လက်ကျန်: <b>{cnt}</b> ခု")
        buttons.append([
            make_btn(
                f"{p['name']} (Stock: {cnt})",
                callback_data=f"stock_{pid}",
                emoji_id=emoji_id,
                fallback=fallback,
            )
        ])
    buttons.append([InlineKeyboardButton("🔙 Admin Panel", callback_data="admin_panel")])

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(
            "\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML
        )
    else:
        await update.message.reply_text(
            "\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML
        )


async def addstock_select(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(query.from_user.id):
        return
    await query.answer()

    pid = query.data.replace("stock_", "")
    p = db.get_product(pid)
    if not p:
        await query.edit_message_text("Product ရှာမတွေ့ပါ။")
        return

    db.set_state(query.from_user.id, "ADD_STOCK_ITEMS", {"stock_pid": pid})
    emoji_html = render_emoji(p.get("emoji_id", ""), p.get("fallback", "✨"))
    await query.edit_message_text(
        f"📦 {emoji_html} <b>{html.escape(p['name'])}</b> ထဲသို့ Instock Account / Key များ ပို့ပေးပါ။\n\n"
        "<i>တစ်ကြောင်းလျှင် ၁ ခုနှုန်းဖြင့် အများကြီးတစ်ပြိုင်တည်း ပို့နိုင်ပါသည်:\n"
        "<code>email1@gmail.com:pass123\nemail2@gmail.com:pass456</code>\n\n"
        "ပယ်ဖျက်လိုပါက /cancel</i>",
        parse_mode=ParseMode.HTML,
    )


async def addstock_save(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    db.clear_state(update.effective_user.id)
    pid = data.get("stock_pid")
    if not pid:
        return

    items = update.message.text.splitlines()
    added = db.add_stock(pid, items)
    p = db.get_product(pid)
    emoji_id = p.get("emoji_id", "")
    fallback = p.get("fallback", "✨")
    emoji_html = render_emoji(emoji_id, fallback)

    await update.message.reply_text(
        f"✅ {emoji_html} <b>{html.escape(p['name'])}</b> ထဲသို့ Stock <b>{added} ခု</b> ထည့်ပြီးပါပြီ!\n"
        f"📊 စုစုပေါင်း လက်ကျန်: <b>{len(p['stock'])} ခု</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [make_btn("Stock ထပ်ထည့်မည်", f"stock_{pid}", emoji_id, "➕", style="success")],
            [InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel")],
        ]),
    )


# --- 3. /viewstock FLOW ---
async def cmd_viewstock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return

    products = db.get_products()
    buttons = [
        [
            make_btn(
                f"{p['name']} ({len(p.get('stock', []))} ခု)",
                callback_data=f"vstock_{pid}",
                emoji_id=p.get("emoji_id", ""),
                fallback=p.get("fallback", "✨"),
            )
        ]
        for pid, p in products.items()
    ]
    buttons.append([InlineKeyboardButton("🔙 Admin Panel", callback_data="admin_panel")])
    text = "👁 <b>Stock စစ်ဆေးလိုသော Product ကို ရွေးပါ:</b>"

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)


async def viewstock_detail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(query.from_user.id):
        return
    await query.answer()

    pid = query.data.replace("vstock_", "")
    p = db.get_product(pid)
    if not p:
        return

    stock = p.get("stock", [])
    emoji_html = render_emoji(p.get("emoji_id", ""), p.get("fallback", "✨"))
    if not stock:
        body = "<i>Stock မရှိပါ (0 ခု)</i>"
    else:
        preview = "\n".join(f"{i+1}. <code>{html.escape(item)}</code>" for i, item in enumerate(stock[:30]))
        more = f"\n<i>... နှင့် နောက်ထပ် {len(stock) - 30} ခု</i>" if len(stock) > 30 else ""
        body = preview + more

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➕ Stock ထည့်မည်", callback_data=f"stock_{pid}", style="success"),
            InlineKeyboardButton("🧹 Stock အကုန်ရှင်းမည်", callback_data=f"cstock_{pid}", style="danger"),
        ],
        [InlineKeyboardButton("🔙 နောက်သို့", callback_data="adm_viewstock_menu")],
    ])
    await query.edit_message_text(
        f"👁 {emoji_html} <b>{html.escape(p['name'])}</b> — လက်ကျန် ({len(stock)} ခု)\n\n{body}",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


async def clearstock_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(query.from_user.id):
        return
    pid = query.data.replace("cstock_", "")
    cleared = db.clear_stock(pid)
    await query.answer(f"🧹 Stock {cleared} ခုကို ရှင်းထုတ်လိုက်ပါပြီ။", show_alert=True)
    await cmd_viewstock(update, context)


# --- 4. /editproduct FLOW ---
async def cmd_editproduct(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return

    products = db.get_products()
    buttons = [
        [
            make_btn(
                p["name"],
                callback_data=f"editp_{pid}",
                emoji_id=p.get("emoji_id", ""),
                fallback=p.get("fallback", "✏️"),
            )
        ]
        for pid, p in products.items()
    ]
    buttons.append([InlineKeyboardButton("🔙 Admin Panel", callback_data="admin_panel")])
    text = "✏️ <b>ပြင်ဆင်လိုသော Product ကို ရွေးပါ:</b>"

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)


async def editproduct_options(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(query.from_user.id):
        return
    await query.answer()

    pid = query.data.replace("editp_", "")
    p = db.get_product(pid)
    if not p:
        return

    emoji_html = render_emoji(p.get("emoji_id", ""), p.get("fallback", "✨"))
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📝 နာမည်ပြင်မည်", callback_data=f"ef_name_{pid}"),
            InlineKeyboardButton("✨ Emoji ပြင်မည်", callback_data=f"ef_emoji_{pid}"),
        ],
        [
            InlineKeyboardButton("💰 ဈေးနှုန်းပြင်မည်", callback_data=f"ef_price_{pid}"),
            InlineKeyboardButton("📄 အသေးစိတ်ပြင်မည်", callback_data=f"ef_desc_{pid}"),
        ],
        [InlineKeyboardButton("🔙 နောက်သို့", callback_data="adm_edit_menu")],
    ])
    await query.edit_message_text(
        f"✏️ {emoji_html} <b>{html.escape(p['name'])}</b>\nဘယ်အပိုင်းကို ပြင်ဆင်လိုပါသလဲ?",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


async def editproduct_ask_value(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(query.from_user.id):
        return
    await query.answer()

    _, field, pid = query.data.split("_", 2)
    db.set_state(query.from_user.id, "EDIT_FIELD_VALUE", {"pid": pid, "field": field})

    prompts = {
        "name": "📝 Product နာမည်အသစ်ကို ရိုက်ပို့ပါ:",
        "emoji": "✨ သုံးချင်တဲ့ Premium Emoji အသစ်ကို တိုက်ရိုက်ပို့ပေးပါ:",
        "price": "💰 ဈေးနှုန်းအသစ် (ဂဏန်းသီးသန့်) ရိုက်ပို့ပါ:",
        "desc": "📄 အသေးစိတ် (Description) အသစ်ကို ရိုက်ပို့ပါ:",
    }
    await query.edit_message_text(f"{prompts[field]}\n<i>ပယ်ဖျက်ရန် /cancel</i>", parse_mode=ParseMode.HTML)


async def editproduct_save_value(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    pid, field = data.get("pid"), data.get("field")
    if not pid:
        db.clear_state(update.effective_user.id)
        return

    if field == "price":
        try:
            val = int(update.message.text.replace(",", "").strip())
            db.update_product(pid, price=val)
        except ValueError:
            await update.message.reply_text("ဂဏန်းသီးသန့်သာ ရိုက်ထည့်ပါ။")
            return
    elif field == "emoji":
        emoji_id, fallback = extract_emoji_from_message(update.message)
        db.update_product(pid, emoji_id=emoji_id, fallback=fallback)
    else:
        db.update_product(pid, **{field: update.message.text.strip()})

    db.clear_state(update.effective_user.id)
    p = db.get_product(pid)
    emoji_html = render_emoji(p.get("emoji_id", ""), p.get("fallback", "✨"))
    await update.message.reply_text(
        f"✅ {emoji_html} <b>{html.escape(p['name'])}</b> ကို ပြင်ဆင်ပြီးပါပြီ!",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel")]]),
    )


# --- 5. DELETE PRODUCT ---
async def adm_del_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    products = db.get_products()
    buttons = [
        [
            make_btn(
                p["name"],
                callback_data=f"delprod_{pid}",
                emoji_id=p.get("emoji_id", ""),
                fallback="🗑",
                style="danger",
            )
        ]
        for pid, p in products.items()
    ]
    buttons.append([InlineKeyboardButton("🔙 Admin Panel", callback_data="admin_panel")])
    text = "🗑 <b>ဖျက်လိုသော Product ကို နှိပ်ပါ:</b>"

    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)


async def adm_del_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not is_admin(query.from_user.id):
        return
    pid = query.data.replace("delprod_", "")
    db.delete_product(pid)
    await query.answer("🗑 ဖျက်ပြီးပါပြီ။")
    await adm_del_menu(update, context)


# --- 6. PAYMENT & SUPPORT SETTINGS ---
async def adm_edit_pay_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    db.set_state(update.effective_user.id, "EDIT_PAYMENT", {})
    text = "💳 <b>ငွေလွှဲရန် အကောင့်အသစ် (KBZPay / WavePay စသည်) ကို ရိုက်ပို့ပါ။</b>\n<i>ပယ်ဖျက်ရန် /cancel</i>"
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def adm_edit_pay_save(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    db.clear_state(update.effective_user.id)
    db.update_setting("payment_info", html.escape(update.message.text.strip()))
    await update.message.reply_text(
        "✅ ငွေလွှဲအကောင့် အချက်အလက်ကို ပြင်ဆင်ပြီးပါပြီ။",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel")]]),
    )


async def adm_edit_sup_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    db.set_state(update.effective_user.id, "EDIT_SUPPORT", {})
    text = "📞 <b>Support Admin Username သို့မဟုတ် ဖုန်းနံပါတ် ရိုက်ပို့ပါ (ဥပမာ - @MyShopAdmin):</b>\n<i>ပယ်ဖျက်ရန် /cancel</i>"
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def adm_edit_sup_save(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    db.clear_state(update.effective_user.id)
    db.update_setting("support_contact", update.message.text.strip())
    await update.message.reply_text(
        "✅ Support ဆက်သွယ်ရန် အချက်အလက်ကို ပြင်ဆင်ပြီးပါပြီ။",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel")]]),
    )


# --- 7. BROADCAST ---
async def adm_broadcast_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return
    db.set_state(update.effective_user.id, "BROADCAST_MSG", {})
    text = (
        "📢 <b>User အားလုံးထံ ပို့လိုသော ကြေညာစာ (သို့) ပုံကို ပို့ပေးပါ။</b>\n"
        "(Premium Emoji များ ထည့်ရေးနိုင်ပါသည်)\n<i>ပယ်ဖျက်ရန် /cancel</i>"
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def adm_broadcast_send(update: Update, context: ContextTypes.DEFAULT_TYPE, data: dict) -> None:
    db.clear_state(update.effective_user.id)
    users = db.get_users()
    sent, failed = 0, 0
    msg = update.message

    status_msg = await msg.reply_text(f"📢 User {len(users)} ဦးထံ ပို့နေပါသည်...")
    for uid in users.keys():
        try:
            await context.bot.copy_message(
                chat_id=int(uid), from_chat_id=msg.chat_id, message_id=msg.message_id
            )
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)

    await status_msg.edit_text(
        f"✅ <b>Broadcast ပြီးဆုံးပါပြီ!</b>\n\n• အောင်မြင်: <b>{sent}</b> ဦး\n• မအောင်မြင်: <b>{failed}</b> ဦး",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Admin Panel", callback_data="admin_panel")]]),
    )


# --- 8. STATS ---
async def adm_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update.effective_user.id):
        return

    users = db.get_users()
    products = db.get_products()
    orders = db.get_orders()
    total_stock = sum(len(p.get("stock", [])) for p in products.values())
    approved = [o for o in orders.values() if o["status"] == "approved"]
    pending = [o for o in orders.values() if o["status"] == "pending"]
    revenue = sum(o["price"] for o in approved)

    text = (
        "📊 <b>ဆိုင်အခြေအနေ (Statistics)</b>\n\n"
        f"👥 စုစုပေါင်း Users: <b>{len(users)}</b>\n"
        f"🛍 စုစုပေါင်း Products: <b>{len(products)}</b>\n"
        f"📦 လက်ကျန် Stock စုစုပေါင်း: <b>{total_stock} ခု</b>\n"
        f"⏳ စစ်ဆေးရန်ကျန် Order: <b>{len(pending)}</b>\n"
        f"✅ ရောင်းချပြီး Order: <b>{len(approved)}</b>\n"
        f"💰 စုစုပေါင်း ရောင်းရငွေ: <b>{revenue:,} Ks</b>\n"
        "☁️ Storage: <code>PostgreSQL (Vercel)</code>"
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Admin Panel", callback_data="admin_panel")]])
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def noop_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer("Stock ကုန်နေပါသည်။", show_alert=True)


# ==========================================
# STATE ROUTER (For Serverless Multi-step Flows)
# ==========================================
async def handle_state_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return

    state, data = db.get_state(update.effective_user.id)
    if not state:
        return

    if state == "WAIT_SLIP":
        if update.message.photo:
            await receive_slip(update, context, data)
        else:
            await update.message.reply_text("📸 ငွေလွှဲပြေစာ Screenshot (ဓာတ်ပုံ) ပို့ပေးပါ။ (ပယ်ဖျက်ရန် /cancel)")
        return

    if state == "BROADCAST_MSG":
        await adm_broadcast_send(update, context, data)
        return

    if not update.message.text:
        return

    text_handlers = {
        "ADD_NAME": addproduct_name,
        "ADD_EMOJI": addproduct_emoji,
        "ADD_PRICE": addproduct_price,
        "ADD_DESC": addproduct_desc,
        "ADD_STOCK_ITEMS": addstock_save,
        "EDIT_FIELD_VALUE": editproduct_save_value,
        "EDIT_PAYMENT": adm_edit_pay_save,
        "EDIT_SUPPORT": adm_edit_sup_save,
    }
    handler = text_handlers.get(state)
    if handler:
        await handler(update, context, data)


# ==========================================
# BUILD PTB APPLICATION & VERCEL WEBHOOK
# ==========================================
def build_ptb_app():
    ptb_app = ApplicationBuilder().token(BOT_TOKEN).build()

    # Commands
    ptb_app.add_handler(CommandHandler("start", start_cmd))
    ptb_app.add_handler(CommandHandler("cancel", cancel_cmd))
    ptb_app.add_handler(CommandHandler("admin", admin_panel))
    ptb_app.add_handler(CommandHandler("addproduct", cmd_addproduct))
    ptb_app.add_handler(CommandHandler("addstock", cmd_addstock))
    ptb_app.add_handler(CommandHandler("viewstock", cmd_viewstock))
    ptb_app.add_handler(CommandHandler("editproduct", cmd_editproduct))
    ptb_app.add_handler(CommandHandler("delproduct", adm_del_menu))
    ptb_app.add_handler(CommandHandler("setpayment", adm_edit_pay_start))
    ptb_app.add_handler(CommandHandler("setsupport", adm_edit_sup_start))
    ptb_app.add_handler(CommandHandler("broadcast", adm_broadcast_start))
    ptb_app.add_handler(CommandHandler("stats", adm_stats))
    ptb_app.add_handler(CommandHandler("myid", myid_cmd))

    # Callbacks
    ptb_app.add_handler(CallbackQueryHandler(start_cmd, pattern=r"^home$"))
    ptb_app.add_handler(CallbackQueryHandler(show_shop, pattern=r"^shop$"))
    ptb_app.add_handler(CallbackQueryHandler(view_product, pattern=r"^view_"))
    ptb_app.add_handler(CallbackQueryHandler(start_buy, pattern=r"^buy_"))
    ptb_app.add_handler(CallbackQueryHandler(show_my_orders, pattern=r"^my_orders$"))
    ptb_app.add_handler(CallbackQueryHandler(show_payment_info, pattern=r"^payment_info$"))
    ptb_app.add_handler(CallbackQueryHandler(show_support_info, pattern=r"^support_info$"))
    ptb_app.add_handler(CallbackQueryHandler(handle_order_decision, pattern=r"^(approve|reject)_"))

    ptb_app.add_handler(CallbackQueryHandler(admin_panel, pattern=r"^admin_panel$"))
    ptb_app.add_handler(CallbackQueryHandler(cmd_addproduct, pattern=r"^adm_add_prod$"))
    ptb_app.add_handler(CallbackQueryHandler(cmd_addstock, pattern=r"^adm_stock_menu$"))
    ptb_app.add_handler(CallbackQueryHandler(addstock_select, pattern=r"^stock_"))
    ptb_app.add_handler(CallbackQueryHandler(cmd_viewstock, pattern=r"^adm_viewstock_menu$"))
    ptb_app.add_handler(CallbackQueryHandler(viewstock_detail, pattern=r"^vstock_"))
    ptb_app.add_handler(CallbackQueryHandler(clearstock_confirm, pattern=r"^cstock_"))
    ptb_app.add_handler(CallbackQueryHandler(cmd_editproduct, pattern=r"^adm_edit_menu$"))
    ptb_app.add_handler(CallbackQueryHandler(editproduct_options, pattern=r"^editp_"))
    ptb_app.add_handler(CallbackQueryHandler(editproduct_ask_value, pattern=r"^ef_"))
    ptb_app.add_handler(CallbackQueryHandler(adm_del_menu, pattern=r"^adm_del_menu$"))
    ptb_app.add_handler(CallbackQueryHandler(adm_del_confirm, pattern=r"^delprod_"))
    ptb_app.add_handler(CallbackQueryHandler(adm_edit_pay_start, pattern=r"^adm_edit_pay$"))
    ptb_app.add_handler(CallbackQueryHandler(adm_edit_sup_start, pattern=r"^adm_edit_sup$"))
    ptb_app.add_handler(CallbackQueryHandler(adm_broadcast_start, pattern=r"^adm_broadcast$"))
    ptb_app.add_handler(CallbackQueryHandler(adm_stats, pattern=r"^adm_stats$"))
    ptb_app.add_handler(CallbackQueryHandler(noop_handler, pattern=r"^noop$"))

    # State-based messages (photos, text, broadcast media)
    ptb_app.add_handler(MessageHandler(~filters.COMMAND, handle_state_message))

    return ptb_app


@app.post("/webhook")
@app.post("/api/index")
@app.post("/api/index.py")
@app.post("/")
async def telegram_webhook(request: Request):
    if not BOT_TOKEN:
        return Response(content="BOT_TOKEN missing", status_code=500)
    data = await request.json()
    ptb_app = build_ptb_app()
    async with ptb_app:
        update = Update.de_json(data, ptb_app.bot)
        await ptb_app.process_update(update)
    return Response(content="OK", status_code=200)


@app.get("/")
@app.get("/api/index")
@app.get("/api/index.py")
async def health_check():
    return {"status": "Premium Shop Bot is running on Vercel!"}
