#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Исправленный Telegram-магазин на python-telegram-bot + SQLite
# Включает полноценное админ-меню, генерацию промокодов и выдачу баланса

import os
import logging
import sqlite3
from contextlib import closing
from typing import List, Optional
import random
import asyncio
from datetime import datetime
import time
import requests


from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ---------------------- Конфигурация ----------------------
BOT_TOKEN = os.getenv('BOT_TOKEN', '8324947551:AAEyYH7oitFnUXAunU21yTxPAdUYPGH65l0')
ADMIN_IDS = [1333156031]

PAYMENT_DETAILS_DEFAULT = (
    "Реквизиты для пополнения:\n"
    "Сбербанк: 4276 1234 5678 9010\n"
    "ИНН: 1234567890\n"
    "Владелец: Иванова И.И.\n"
    "Комментарий: укажите ваш Telegram ID для зачисления"
)
SUPPORT_USERNAME_DEFAULT = 'supBocka'
DB_PATH = 'ptb_store.db'
ORDER_OFFSET = 6836
REQUEST_OFFSET = 11746
FEE = 168

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Кеш курса BTC в RUB
_LAST_BTC_RATE: Optional[float] = None
_LAST_BTC_RATE_TS: float = 0.0
_BTC_RATE_TTL: int = 300  # секунды (5 минут)

# ---------------------- SQL для инициализации ----------------------
CREATE_TABLES = [
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        balance INTEGER DEFAULT 0,
        city_id INTEGER,
        district_id INTEGER
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS admins (
        user_id INTEGER PRIMARY KEY
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS cities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS districts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        city_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        FOREIGN KEY(city_id) REFERENCES cities(id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS products (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        district_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        description TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS product_weights (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER NOT NULL,
        weight TEXT NOT NULL,
        price INTEGER NOT NULL,
        FOREIGN KEY(product_id) REFERENCES products(id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        text TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        product_weight_id INTEGER NOT NULL,
        amount INTEGER NOT NULL,
        status TEXT NOT NULL,
        comment TEXT,
        created_at TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS promos (
        code TEXT PRIMARY KEY,
        amount INTEGER NOT NULL,
        admin_id INTEGER,
        created_at TEXT,
        used_by INTEGER,
        used_at TEXT
    );
    """,
]

# ---------------------- Работа с БД ----------------------

def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_column(cur: sqlite3.Cursor, table: str, column: str, col_def: str):
    cur.execute(f"PRAGMA table_info({table})")
    cols = [r['name'] for r in cur.fetchall()]
    if column not in cols:
        logger.info(f"Добавляем колонку {column} в таблицу {table}")
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


def migrate_db(conn: sqlite3.Connection):
    cur = conn.cursor()
    ensure_column(cur, 'users', 'balance', 'INTEGER DEFAULT 0')
    ensure_column(cur, 'users', 'city_id', 'INTEGER')
    ensure_column(cur, 'users', 'district_id', 'INTEGER')
    ensure_column(cur, 'users', 'username', 'TEXT')
    ensure_column(cur, 'product_weights', 'price', 'INTEGER DEFAULT 0')
    ensure_column(cur, 'payments', 'comment', 'TEXT')
    ensure_column(cur, 'payments', 'created_at', 'TEXT')
    ensure_column(cur, 'payments', 'status', 'TEXT DEFAULT "created"')

    cur.execute("SELECT value FROM settings WHERE key = ?", ("payment_details",))
    if cur.fetchone() is None:
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", ("payment_details", PAYMENT_DETAILS_DEFAULT))
    cur.execute("SELECT value FROM settings WHERE key = ?", ("support_username",))
    if cur.fetchone() is None:
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", ("support_username", SUPPORT_USERNAME_DEFAULT))
    conn.commit()


def init_db():
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        for sql in CREATE_TABLES:
            cur.execute(sql)
        conn.commit()
        migrate_db(conn)
        cur.execute("SELECT COUNT(*) as c FROM cities")
        if cur.fetchone()['c'] == 0:
            cities = ["Севастополь", "Симферополь", "Ялта", "Алушта", "Джанкой"]
            for city in cities:
                cur.execute("INSERT INTO cities (name) VALUES (?)", (city,))
            conn.commit()
            cur.execute("SELECT id, name FROM cities")
            city_map = {r['name']: r['id'] for r in cur.fetchall()}
            districts = {
                'Севастополь': ['Ленинский район', 'Гагаринский район', 'Нахимовский район', 'Балаклавский район'],
                'Симферополь': ['Киевский район', 'Железнодорожный район', 'Киевский микрорайон', 'Медведевка'],
                'Ялта': ['Виноградное', 'Гаспра', 'Алупка', 'Массандра'],
                'Алушта': ['Алуштинский городской округ', 'Верхняя Кутузовка', 'Нижняя Кутузовка', 'Приморский'],
                'Джанкой': ['Центральный район', 'Пригородный район', 'Северный район', 'Южный район']
            }
            for city, dlist in districts.items():
                city_id = city_map[city]
                for d in dlist:
                    cur.execute("INSERT INTO districts (city_id, name) VALUES (?, ?)", (city_id, d))
            conn.commit()
            cur.execute("SELECT id FROM districts")
            district_ids = [r['id'] for r in cur.fetchall()]
            for did in district_ids:
                for i in range(1, 5):
                    pname = f"1 {i}"
                    cur.execute("INSERT INTO products (district_id, name, description) VALUES (?, ?, ?)",
                                (did, pname, f"Описание {pname}"))
                    pid = cur.lastrowid
                    cur.execute("INSERT INTO product_weights (product_id, weight, price) VALUES (?, ?, ?)", (pid, '0.5г', 0))
                    cur.execute("INSERT INTO product_weights (product_id, weight, price) VALUES (?, ?, ?)", (pid, '1г', 0))
                    cur.execute("INSERT INTO product_weights (product_id, weight, price) VALUES (?, ?, ?)", (pid, '1.5г', 0))
            conn.commit()
        for aid in ADMIN_IDS:
            cur.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (aid,))
        conn.commit()

# ---------------------- Утилиты для работы с данными ----------------------

def ensure_user(user_id: int, username: Optional[str] = None):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        if username:
            cur.execute("UPDATE users SET username = ? WHERE user_id = ?", (username.lstrip('@'), user_id))
        conn.commit()


def get_balance(user_id: int) -> int:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        r = cur.fetchone()
        return int(r['balance']) if r else 0


def add_balance(user_id: int, amount: int):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, 0)", (user_id,))
        cur.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
        conn.commit()


def deduct_balance(user_id: int, amount: int) -> bool:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        r = cur.fetchone()
        if not r or r['balance'] < amount:
            return False
        cur.execute("UPDATE users SET balance = balance - ? WHERE user_id = ?", (amount, user_id))
        conn.commit()
        return True


def get_payment_details() -> str:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = ?", ("payment_details",))
        r = cur.fetchone()
        return r['value'] if r else PAYMENT_DETAILS_DEFAULT


def set_payment_details(text: str):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", ("payment_details", text))
        conn.commit()


def get_support_username() -> str:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = ?", ("support_username",))
        r = cur.fetchone()
        if not r:
            return SUPPORT_USERNAME_DEFAULT
        return (r['value'] or '').lstrip('@')


def set_support_username(text: str):
    username = text.strip().lstrip('@')
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", ("support_username", username))
        conn.commit()

 # Инициализация кеша (определите эти переменные в модуле)
_LAST_BTC_RATE: Optional[float] = None
_LAST_BTC_RATE_TS: float = 0.0
_BTC_RATE_TTL: float = 60  # TTL в секундах — настройте по нуждам

def get_btc_rate_sync() -> Optional[float]:
    """Синхронный запрос курса BTC->RUB (CoinGecko). Кешируется на _BTC_RATE_TTL секунд.
    Возвращает float или None при ошибке.
    """
    global _LAST_BTC_RATE, _LAST_BTC_RATE_TS
    now = time.time()
    if _LAST_BTC_RATE is not None and (now - _LAST_BTC_RATE_TS) < _BTC_RATE_TTL:
        return _LAST_BTC_RATE

    try:
        resp = requests.get(
            "https://api.coingecko.com/api/v3/simple/price",
            params={"ids": "bitcoin", "vs_currencies": "rub"},
            timeout=5
        )
        resp.raise_for_status()
        data = resp.json()
        rate = float(data["bitcoin"]["rub"])
        _LAST_BTC_RATE = rate
        _LAST_BTC_RATE_TS = now
        return rate
    except Exception as e:
        logger.exception("Ошибка получения курса BTC: %s", e)
        return None


def rub_to_btc(rub_amount: float, rub_per_btc: Optional[float]) -> Optional[float]:
    if rub_per_btc is None or rub_per_btc == 0:
        return None
    return rub_amount / rub_per_btc


def fmt_btc(btc_amount: Optional[float]) -> str:
    if btc_amount is None:
        return "— BTC"
    return f"{btc_amount:.8f} BTC"


def fmt_rub_btc(rub_amount: int, rub_per_btc: Optional[float]) -> str:
    btc = rub_to_btc(rub_amount, rub_per_btc)
    if btc is None:
        return f"{rub_amount} ₽"
    return f"{rub_amount} ₽ ({fmt_btc(btc)})"


# --- CRUD и чтение каталога ---

def get_cities() -> List[sqlite3.Row]:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, name FROM cities ORDER BY name")
        return cur.fetchall()


def get_districts_by_city(city_id: int) -> List[sqlite3.Row]:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, name FROM districts WHERE city_id = ? ORDER BY name", (city_id,))
        return cur.fetchall()


def get_products_by_district(district_id: int) -> List[sqlite3.Row]:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, name, description FROM products WHERE district_id = ? ORDER BY name", (district_id,))
        return cur.fetchall()


def get_weights_by_product(product_id: int) -> List[sqlite3.Row]:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, weight, price, product_id FROM product_weights WHERE product_id = ? ORDER BY id", (product_id,))
        return cur.fetchall()


def get_product(product_id: int) -> Optional[sqlite3.Row]:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM products WHERE id = ?", (product_id,))
        return cur.fetchone()


def get_weight(weight_id: int) -> Optional[sqlite3.Row]:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM product_weights WHERE id = ?", (weight_id,))
        return cur.fetchone()


def get_user_by_username(username: str) -> Optional[int]:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT user_id FROM users WHERE username = ?", (username.lstrip('@'),))
        r = cur.fetchone()
        return int(r['user_id']) if r else None
# ---------------------- Статистика / список пользователей ----------------------

def count_users() -> int:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) as c FROM users")
        r = cur.fetchone()
        return int(r['c']) if r else 0

def list_users(limit: int = 20, offset: int = 0):
    """
    Возвращает список sqlite3.Row: user_id, username, balance, city_id, district_id
    """
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT user_id, username, balance, city_id, district_id FROM users ORDER BY user_id DESC LIMIT ? OFFSET ?",
            (limit, offset)
        )
        return cur.fetchall()

# CRUD helpers

def add_city(name: str):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO cities (name) VALUES (?)", (name,))
        conn.commit()


def update_city(city_id: int, new_name: str):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("UPDATE cities SET name = ? WHERE id = ?", (new_name, city_id))
        conn.commit()


def delete_city(city_id: int):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM districts WHERE city_id = ?", (city_id,))
        d_ids = [r['id'] for r in cur.fetchall()]
        for did in d_ids:
            delete_district(did)
        cur.execute("DELETE FROM cities WHERE id = ?", (city_id,))
        conn.commit()


def add_district(city_id: int, name: str):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO districts (city_id, name) VALUES (?, ?)", (city_id, name))
        conn.commit()


def update_district(district_id: int, new_name: str):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("UPDATE districts SET name = ? WHERE id = ?", (new_name, district_id))
        conn.commit()


def delete_district(district_id: int):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT id FROM products WHERE district_id = ?", (district_id,))
        p_ids = [r['id'] for r in cur.fetchall()]
        for pid in p_ids:
            delete_product(pid)
        cur.execute("DELETE FROM districts WHERE id = ?", (district_id,))
        conn.commit()


def add_product(district_id: int, name: str, description: str = ''):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO products (district_id, name, description) VALUES (?, ?, ?)", (district_id, name, description))
        conn.commit()


def update_product(product_id: int, new_name: str):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("UPDATE products SET name = ? WHERE id = ?", (new_name, product_id))
        conn.commit()


def delete_product(product_id: int):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM product_weights WHERE product_id = ?", (product_id,))
        cur.execute("DELETE FROM products WHERE id = ?", (product_id,))
        conn.commit()


def add_weight(product_id: int, weight: str, price: int):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO product_weights (product_id, weight, price) VALUES (?, ?, ?)", (product_id, weight, price))
        conn.commit()


def update_weight(weight_id: int, weight: str, price: int):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("UPDATE product_weights SET weight = ?, price = ? WHERE id = ?", (weight, price, weight_id))
        conn.commit()


def delete_weight(weight_id: int):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM product_weights WHERE id = ?", (weight_id,))
        conn.commit()

# --- Отзывы и платежи ---

def save_review(user_id: int, text: str):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("INSERT INTO reviews (user_id, text) VALUES (?, ?)", (user_id, text))
        conn.commit()


def record_payment(user_id: int, product_weight_id: int, amount: int, status: str, comment: Optional[str] = None):
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO payments (user_id, product_weight_id, amount, status, comment, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, product_weight_id, amount, status, comment, datetime.utcnow().isoformat())
        )
        conn.commit()


def create_payment_record(user_id: int, product_weight_id: int, amount: int, status: str, comment: Optional[str] = None) -> int:
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO payments (user_id, product_weight_id, amount, status, comment, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, product_weight_id, amount, status, comment, datetime.utcnow().isoformat())
        )
        pid = cur.lastrowid
        conn.commit()
        return pid

# ---------------------- Промокоды ----------------------

def _generate_code(length: int = 8) -> str:
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789'
    return ''.join(random.choice(alphabet) for _ in range(length))


def create_promo(amount: int, admin_id: int) -> str:
    code = _generate_code(8)
    created_at = datetime.utcnow().isoformat()
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        while True:
            try:
                cur.execute("INSERT INTO promos (code, amount, admin_id, created_at) VALUES (?, ?, ?, ?)",
                            (code, amount, admin_id, created_at))
                conn.commit()
                break
            except sqlite3.IntegrityError:
                code = _generate_code(8)
    return code


def redeem_promo(code: str, user_id: int) -> (bool, str):
    code = code.strip().upper()
    with closing(get_conn()) as conn:
        cur = conn.cursor()
        cur.execute("SELECT code, amount, used_by FROM promos WHERE code = ?", (code,))
        r = cur.fetchone()
        if not r:
            return False, 'Промокод не найден'
        if r['used_by'] is not None:
            return False, 'Промокод уже использован'
        amount = int(r['amount'])
        cur.execute("UPDATE promos SET used_by = ?, used_at = ? WHERE code = ?", (user_id, datetime.utcnow().isoformat(), code))
        cur.execute("INSERT OR IGNORE INTO users (user_id, balance) VALUES (?, 0)", (user_id,))
        cur.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
        conn.commit()
        return True, f'{amount}'

# ---------------------- Клавиатуры ----------------------

def pair_rows_from_buttons(buttons: List[InlineKeyboardButton]) -> List[List[InlineKeyboardButton]]:
    rows: List[List[InlineKeyboardButton]] = []
    i = 0
    while i < len(buttons):
        if i + 1 < len(buttons):
            rows.append([buttons[i], buttons[i + 1]])
            i += 2
        else:
            rows.append([buttons[i]])
            i += 1
    return rows


def kb_main(user_id: int) -> InlineKeyboardMarkup:
    support_username = get_support_username()
    support_btn = InlineKeyboardButton("💬 Поддержка", url=f"https://t.me/{support_username}")
    btns = [
        InlineKeyboardButton("🏙️ Выбор города", callback_data='choose_city'),
        support_btn,
        InlineKeyboardButton("👤 Профиль", callback_data=f'profile:{user_id}'),
        InlineKeyboardButton("✍️ Оставить отзыв", callback_data='leave_review'),
        InlineKeyboardButton("🎟️ Промокод", callback_data='promo')
    ]
    if user_id in ADMIN_IDS:
        btns.append(InlineKeyboardButton("🔧 Админ меню", callback_data='admin_menu'))
    return InlineKeyboardMarkup(pair_rows_from_buttons(btns))


def kb_cities() -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(f"🌆 {c['name']}", callback_data=f'city:{c["id"]}') for c in get_cities()]
    rows = pair_rows_from_buttons(btns)
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data='menu')])
    return InlineKeyboardMarkup(rows)


def kb_districts(city_id: int) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(f"🏘️ {d['name']}", callback_data=f'district:{d["id"]}') for d in get_districts_by_city(city_id)]
    rows = pair_rows_from_buttons(btns)
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data='choose_city')])
    return InlineKeyboardMarkup(rows)


def kb_products(district_id: int) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(f"📦 {p['name']}", callback_data=f'product:{p["id"]}') for p in get_products_by_district(district_id)]
    rows = pair_rows_from_buttons(btns)
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=f'city_of_district:{district_id}')])
    return InlineKeyboardMarkup(rows)


def kb_weights(product_id: int) -> InlineKeyboardMarkup:
    btns = [InlineKeyboardButton(f"⚖️ {w['weight']} — {w['price']}р", callback_data=f'weight:{w["id"]}') for w in get_weights_by_product(product_id)]
    rows = pair_rows_from_buttons(btns)
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data=f'district_of_product:{product_id}')])
    return InlineKeyboardMarkup(rows)


def kb_payment(product_id: int, weight_id: int, price: int) -> InlineKeyboardMarkup:
    """
    Клавиатура на странице оплаты/покупки.
    Добавлена кнопка '💳 Пополнить баланс' с переходом по ссылке.
    """
    rows = [
        [
            InlineKeyboardButton("🛒 Купить с баланса", callback_data=f'buy:{weight_id}:{product_id}'),
            InlineKeyboardButton("✅ Я оплатил", callback_data=f'paid:{weight_id}:{product_id}')
        ],
        [
            InlineKeyboardButton("💳 Пополнить баланс", url="https://t.me/send?start=IVZhLiTb5j9l")
        ],
        [
            InlineKeyboardButton("⬅️ Назад", callback_data=f'product:{product_id}')
        ]
    ]
    return InlineKeyboardMarkup(rows)

# ---------------------- Меню внизу ----------------------
async def send_menu_bottom(context: ContextTypes.DEFAULT_TYPE, user_id: int) -> None:
    ud = context.user_data
    menu_msg_id = ud.get('menu_msg_id')
    if menu_msg_id:
        try:
            await context.bot.delete_message(chat_id=user_id, message_id=menu_msg_id)
        except Exception:
            pass
        finally:
            ud.pop('menu_msg_id', None)

    try:
        msg = await context.bot.send_message(chat_id=user_id, text="👇 Выберите нужный раздел из меню ниже 👇", reply_markup=kb_main(user_id))
        ud['menu_msg_id'] = msg.message_id
    except Exception as e:
        logger.exception(f"Не удалось отправить меню: {e}")

# ---------------------- Хендлеры ----------------------

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ensure_user(user.id, user.username)
    if update.message:
        await update.message.reply_text("🌿Привет! Добро пожаловать в наш магазин трав и порошков! 🍵✨Здесь вы найдете натуральные травы для крутого отдыха 🌺🥄 Если нужен совет или помощь — пишите, мы с радостью поможем! 😊🌱")
        await send_menu_bottom(context, user.id)
    else:
        if update.callback_query:
            await update.callback_query.answer()
            try:
                await update.callback_query.edit_message_text("🌿Привет! Добро пожаловать в наш магазин трав и порошков! 🍵✨Здесь вы найдете натуральные травы для крутого отдыха 🌺🥄 Если нужен совет или помощь — пишите, мы с радостью поможем! 😊🌱")
            except Exception:
                await context.bot.send_message(user.id, "🌿Привет! Добро пожаловать в наш магазин трав и порошков! 🍵✨Здесь вы найдете натуральные травы для крутого отдыха 🌺🥄 Если нужен совет или помощь — пишите, мы с радостью поможем! 😊🌱")
            await send_menu_bottom(context, user.id)


async def callback_query_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ''
    user = query.from_user

    if data in ('start', 'menu'):
        try:
            await query.edit_message_text("👇 Выберите нужный раздел из меню ниже 👇", reply_markup=kb_main(user.id))
        except Exception:
            await send_menu_bottom(context, user.id)
        return

    if data == 'promo':
        context.user_data['awaiting_promo'] = True
        await context.bot.send_message(user.id, 'Введите промокод:')
        await send_menu_bottom(context, user.id)
        return

    if data == 'support':
        support_username = get_support_username()
        await context.bot.send_message(user.id, f"Поддержка: https://t.me/{support_username} (@{support_username})")
        await send_menu_bottom(context, user.id)
        return

    if data == 'choose_city':
        try:
            await query.edit_message_text("Выберите город:", reply_markup=kb_cities())
        except Exception:
            await context.bot.send_message(user.id, "Выберите город:", reply_markup=kb_cities())
        return

    if data.startswith('city:'):
        city_id = int(data.split(':', 1)[1])
        try:
            await query.edit_message_text("Выберите район:", reply_markup=kb_districts(city_id))
        except Exception:
            await context.bot.send_message(user.id, "Выберите район:", reply_markup=kb_districts(city_id))
        return

    if data.startswith('district:'):
        district_id = int(data.split(':', 1)[1])
        try:
            await query.edit_message_text("Выберите товар:", reply_markup=kb_products(district_id))
        except Exception:
            await context.bot.send_message(user.id, "Выберите товар:", reply_markup=kb_products(district_id))
        return

    if data.startswith('city_of_district:'):
        district_id = int(data.split(':', 1)[1])
        with closing(get_conn()) as conn:
            cur = conn.cursor()
            cur.execute("SELECT city_id FROM districts WHERE id = ?", (district_id,))
            r = cur.fetchone()
            if r:
                try:
                    await query.edit_message_text("Выберите район:", reply_markup=kb_districts(r['city_id']))
                except Exception:
                    await context.bot.send_message(user.id, "Выберите район:", reply_markup=kb_districts(r['city_id']))
        return

    if data.startswith('product:'):
        product_id = int(data.split(':', 1)[1])
        prod = get_product(product_id)
        text = f"{prod['name']}" if prod else 'Товар'
        try:
            await query.edit_message_text(text, reply_markup=kb_weights(product_id))
        except Exception:
            await context.bot.send_message(user.id, text, reply_markup=kb_weights(product_id))
        return

    if data.startswith('district_of_product:'):
        product_id = int(data.split(':', 1)[1])
        with closing(get_conn()) as conn:
            cur = conn.cursor()
            cur.execute("SELECT district_id FROM products WHERE id = ?", (product_id,))
            r = cur.fetchone()
            if r:
                try:
                    await query.edit_message_text("Выберите товар:", reply_markup=kb_products(r['district_id']))
                except Exception:
                    await context.bot.send_message(user.id, "Выберите товар:", reply_markup=kb_products(r['district_id']))
        return
    # ------ Статистика / Список пользователей / Рассылка ------
    if data == 'admin:stats':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        total = count_users()
        # суммарный баланс (небольшой выбор для защиты памяти)
        users_sample = list_users(limit=10000, offset=0)
        total_balance = sum((u['balance'] or 0) for u in users_sample)
        text = f"Всего пользователей: {total}\nСумма балансов (первые {len(users_sample)}): {total_balance}р"
        try:
            await query.edit_message_text(text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data='admin_menu')]]))
        except Exception:
            await context.bot.send_message(user.id, text, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data='admin_menu')]]))
        return

    if data.startswith('admin:list_users:'):
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        parts = data.split(':')
        page = int(parts[2]) if len(parts) > 2 else 1
        per = 20
        offset = (page - 1) * per
        users = list_users(limit=per, offset=offset)
        total = count_users()
        if not users:
            await query.answer('Нет пользователей на этой странице', show_alert=True)
            return
        lines = []
        kb = []
        for u in users:
            uname = (u['username'] or '')[:32]
            lines.append(f"{u['user_id']} @{uname} — {u['balance'] or 0}р")
            kb.append([InlineKeyboardButton(f"👤 {u['user_id']}", callback_data=f"admin:show_profile:{u['user_id']}")])
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton('⬅️ Назад', callback_data=f'admin:list_users:{page-1}'))
        if offset + per < total:
            nav.append(InlineKeyboardButton('Вперёд ➡️', callback_data=f'admin:list_users:{page+1}'))
        nav.append(InlineKeyboardButton('⬅️ Меню', callback_data='admin_menu'))
        try:
            await query.edit_message_text("Пользователи (страница %d):\n\n%s" % (page, "\n".join(lines)), reply_markup=InlineKeyboardMarkup(kb + [nav]))
        except Exception:
            await context.bot.send_message(user.id, "Пользователи (страница %d):\n\n%s" % (page, "\n".join(lines)), reply_markup=InlineKeyboardMarkup(kb + [nav]))
        return

    if data.startswith('admin:show_profile:'):
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        target_id = int(data.split(':')[-1])
        with closing(get_conn()) as conn:
            cur = conn.cursor()
            cur.execute("SELECT user_id, username, balance, city_id, district_id FROM users WHERE user_id = ?", (target_id,))
            r = cur.fetchone()
        if not r:
            await query.answer('Пользователь не найден', show_alert=True)
            return
        txt = f"ID: {r['user_id']}\nUsername: @{(r['username'] or '')}\nБаланс: {r['balance'] or 0}р\nГород id: {r['city_id']}\nРайон id: {r['district_id']}"
        try:
            await query.edit_message_text(txt, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data='admin:list_users:1')]]))
        except Exception:
            await context.bot.send_message(user.id, txt, reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Назад", callback_data='admin:list_users:1')]]))
        return

    if data == 'admin:broadcast':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        # используем context.user_data для состояния рассылки
        context.user_data['admin_broadcast'] = {'stage': 'waiting_media', 'payload': None}
        try:
            await query.edit_message_text("Режим рассылки.\nОтправьте текст (сообщение) или фото (с подписью). После отправки — вы увидите превью и сможете подтвердить.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Отменить", callback_data='admin:broadcast_cancel')]]))
        except Exception:
            await context.bot.send_message(user.id, "Режим рассылки.\nОтправьте текст (сообщение) или фото (с подписью). После отправки — вы увидите превью и сможете подтвердить.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Отменить", callback_data='admin:broadcast_cancel')]]))
        return

    if data == 'admin:broadcast_send':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        st = context.user_data.get('admin_broadcast')
        if not st or not st.get('payload'):
            await query.answer('Нет подготовленного сообщения', show_alert=True)
            return
        payload = st['payload']
        await query.answer('Запускаю рассылку в фоне...')
        # отправляем асинхронно
        asyncio.create_task(_broadcast_send(context, payload, user.id))
        # очищаем состояние
        context.user_data.pop('admin_broadcast', None)
        try:
            await query.edit_message_text("Рассылка запущена. Вы получите уведомление по завершении.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ В меню", callback_data='admin_menu')]]))
        except Exception:
            await context.bot.send_message(user.id, "Рассылка запущена. Вы получите уведомление по завершении.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ В меню", callback_data='admin_menu')]]))
        return

    if data == 'admin:broadcast_cancel':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        context.user_data.pop('admin_broadcast', None)
        await query.answer('Рассылка отменена', show_alert=True)
        try:
            await query.edit_message_text("Рассылка отменена.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ В меню", callback_data='admin_menu')]]))
        except Exception:
            await context.bot.send_message(user.id, "Рассылка отменена.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ В меню", callback_data='admin_menu')]]))
        return

    if data.startswith('weight:'):
        weight_id = int(data.split(':', 1)[1])
        w = get_weight(weight_id)
        if not w:
            try:
                await query.edit_message_text("Ошибка: вес не найден")
            except Exception:
                await context.bot.send_message(user.id, "Ошибка: вес не найден")
            return
        prod = get_product(w['product_id'])
        with closing(get_conn()) as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT d.id as district_id, d.name as district_name, c.id as city_id, c.name as city_name "
                "FROM districts d JOIN cities c ON d.city_id = c.id "
                "JOIN products p ON p.district_id = d.id WHERE p.id = ?", (prod['id'],)
            )
            rr = cur.fetchone()
            if rr:
                district_name = rr['district_name']
                city_name = rr['city_name']
            else:
                district_name = 'Район'
                city_name = 'Город'

        msg = await context.bot.send_message(chat_id=user.id, text="♻️ 1 минуту, создаём заказ...")
        await asyncio.sleep(5)
        try:
            await msg.edit_text("Ожидание получения реквизитов..")
        except Exception:
            msg = await context.bot.send_message(chat_id=user.id, text="Ожидание получения реквизитов..")

        price = int(w['price'])
        user_id = user.id
        payment_db_id = create_payment_record(user_id=user_id, product_weight_id=weight_id, amount=price, status='created')
        order_number = ORDER_OFFSET + payment_db_id
        request_number = REQUEST_OFFSET + payment_db_id
        txid = f"np5-{random.randint(100,999)}-{random.randint(100000,999999)}"
        amount_with_fee = price + FEE
        btc_rate = await asyncio.to_thread(get_btc_rate_sync)
        price_str = fmt_rub_btc(price, btc_rate)
        final_str = fmt_rub_btc(amount_with_fee, btc_rate)
        user_bal_rub = get_balance(user_id)
        user_bal_str = fmt_rub_btc(user_bal_rub, btc_rate)

        summary_text = (
           f"Оплата заказа #{order_number}\n\n"
           f"Витрина: 🏡 {city_name} , {district_name}\n\n"
           f"Товар: {prod['name']}\n"
           f"Кол-во: 1\n"
           f"Стоимость: {price_str} — {w['weight']}\n\n"
           f"Промокод: Нет\n"
           f"Скидка: 0.0 ₽\n\n"
           f"Финальная сумма: {final_str}\n\n"
           f"Ваш баланс: {user_bal_str}"
        )
        await context.bot.send_message(chat_id=user.id, text=summary_text)

        pay_text = (
           f"TxID: {txid}\n\n"
           f"💵 Оплатите: {final_str}\n"
           f"💳 Реквизиты для оплаты: Пока что нет свободных дропов. Пополнение только через Crypto bot , Нажмите кнопку 💳 Пополнить баланс \n"
           f"{get_payment_details()}\n\n"

        )

        kb = kb_payment(prod['id'], weight_id, price)
        await context.bot.send_message(chat_id=user.id, text=pay_text, reply_markup=kb)
        await send_menu_bottom(context, user.id)
        return

    if data.startswith('buy:'):
        _, weight_id_s, product_id_s = data.split(':')
        weight_id = int(weight_id_s)
        product_id = int(product_id_s)
        w = get_weight(weight_id)
        if not w:
            try:
                await query.edit_message_text("Ошибка: вес не найден")
            except Exception:
                await context.bot.send_message(user.id, "Ошибка: вес не найден")
            return
        price = int(w['price'])
        uid = user.id
        if price <= 0:
            record_payment(uid, weight_id, price, 'paid_free')
            try:
                await query.edit_message_text("Покупка оформлена (цена 0). Спасибо!")
            except Exception:
                await context.bot.send_message(user.id, "Покупка оформлена (цена 0). Спасибо!")
            await send_menu_bottom(context, user.id)
            return
        if deduct_balance(uid, price):
            record_payment(uid, weight_id, price, 'paid')
            try:
                await query.edit_message_text(f"Оплата {price}р успешно списана с вашего баланса. Покупка оформлена.")
            except Exception:
                await context.bot.send_message(user.id, f"Оплата {price}р успешно списана с вашего баланса. Покупка оформлена.")
            await send_menu_bottom(context, user.id)
        else:
            try:
                await query.edit_message_text("Недостаточно средств на балансе. Пополните баланс и повторите попытку.")
            except Exception:
                await context.bot.send_message(user.id, "Недостаточно средств на балансе. Пополните баланс и повторите попытку.")
        return

    if data.startswith('paid:'):
        _, weight_id_s, product_id_s = data.split(':')
        weight_id = int(weight_id_s)
        product_id = int(product_id_s)
        w = get_weight(weight_id)
        prod = get_product(product_id)
        uid = user.id
        record_payment(uid, weight_id, int(w['price']), 'pending_manual')
        pay_details = get_payment_details()
        btc_rate = await asyncio.to_thread(get_btc_rate_sync)
        price_str = fmt_rub_btc(int(w['price']), btc_rate)
        note = (f"Пользователь @{user.username or user.full_name} (id={uid}) сообщил об оплате.\n"
                f"Товар: {prod['name']}\nВес: {w['weight']}\nСумма: {price_str}\n\nРеквизиты:\n{pay_details}")
        for aid in ADMIN_IDS:
            try:
                await context.bot.send_message(aid, note)
            except Exception as e:
                logger.exception(f"Не удалось уведомить админа {aid}: {e}")
        try:
            await query.edit_message_text("Мы уведомили администратора. Ожидайте подтверждения.")
        except Exception:
            await context.bot.send_message(user.id, "Мы уведомили администратора. Ожидайте подтверждения.")
        await send_menu_bottom(context, user.id)
        return

    if data.startswith('pay_check:'):
        parts = data.split(':')
        if len(parts) != 2:
            await query.answer('Ошибка проверки', show_alert=True)
            return
        pay_id = int(parts[1])
        with closing(get_conn()) as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM payments WHERE id = ?", (pay_id,))
            r = cur.fetchone()
            if not r:
                await context.bot.send_message(user.id, 'Заявка не найдена')
                await send_menu_bottom(context, user.id)
                return
            status = r['status']
            if status in ('paid', 'paid_free'):
                await context.bot.send_message(user.id, f'Заявка #{REQUEST_OFFSET + pay_id} оплачена. Спасибо!')
            else:
                await context.bot.send_message(user.id, f'Заявка #{REQUEST_OFFSET + pay_id} не оплаченa. Статус: {status}.\nАдмин проверит вручную.')
        await send_menu_bottom(context, user.id)
        return

    if data.startswith('pay_cancel:'):
        parts = data.split(':')
        if len(parts) != 2:
            await query.answer('Ошибка отмены', show_alert=True)
            return
        pay_id = int(parts[1])
        with closing(get_conn()) as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM payments WHERE id = ?", (pay_id,))
            r = cur.fetchone()
            if not r:
                await context.bot.send_message(user.id, 'Заявка не найдена')
                await send_menu_bottom(context, user.id)
                return
            cur.execute("UPDATE payments SET status = ? WHERE id = ?", ('cancelled', pay_id))
            conn.commit()
        await context.bot.send_message(user.id, f'Заявка #{REQUEST_OFFSET + pay_id} отменена.')
        for aid in ADMIN_IDS:
            try:
                await context.bot.send_message(aid, f"Пользователь {user.id} отменил заявку #{REQUEST_OFFSET + pay_id}")
            except Exception:
                pass
        await send_menu_bottom(context, user.id)
        return

    if data.startswith('profile:'):
        uid = int(data.split(':', 1)[1])
        bal = get_balance(uid)
        btc_rate = await asyncio.to_thread(get_btc_rate_sync)
        bal_str = fmt_rub_btc(bal, btc_rate)
        payment_text = get_payment_details()
        text = f"Баланс: {bal_str}\nID: {uid}\n\nЧто нужно знать:\n{payment_text}"
        kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💳 Пополнить баланс", url="https://t.me/send?start=IVZhLiTb5j9l")],
        [InlineKeyboardButton("⬅️ Назад", callback_data='menu')]
    ])
        try:
            await query.edit_message_text(text, reply_markup=kb)
        except Exception:
            await context.bot.send_message(uid, text, reply_markup=kb)
        return

    if data == 'leave_review':
        context.user_data['awaiting_review'] = True
        await context.bot.send_message(user.id, 'Пожалуйста, отправьте ваш отзыв. Он будет переслан администрации.')
        await send_menu_bottom(context, user.id)
        return

    # ---------------- Админское меню и CRUD ----------------
    if data == 'admin_menu':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        btns = [
            InlineKeyboardButton('📊 Статистика', callback_data='admin:stats'),
            InlineKeyboardButton('📣 Рассылка', callback_data='admin:broadcast'),
            InlineKeyboardButton('👥 Список пользователей', callback_data='admin:list_users:1'),
            InlineKeyboardButton('🏙️ Города', callback_data='admin:cities'),
            InlineKeyboardButton('🏘️ Районы', callback_data='admin:districts'),
            InlineKeyboardButton('📦 Товары', callback_data='admin:products'),
            InlineKeyboardButton('⚖️ Веса/Цены', callback_data='admin:weights'),
            InlineKeyboardButton('💳 Реквизиты оплаты', callback_data='admin:payment'),
            InlineKeyboardButton('💬 Контакт поддержки', callback_data='admin:support'),
            InlineKeyboardButton('🎫 Выдать промокод', callback_data='admin:give_promo'),
            InlineKeyboardButton('💰 Выдать баланс пользователю', callback_data='admin:give_balance'),
            InlineKeyboardButton('⬅️ Назад', callback_data='menu')
        ]
        rows = pair_rows_from_buttons(btns)
        try:
            await query.edit_message_text('Админ-меню:', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Админ-меню:', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data == 'admin:give_promo':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        context.user_data['admin_action'] = ('promo', 'create', None)
        await context.bot.send_message(user.id, 'Введите сумму (в рублях) для генерации промокода:')
        return

    if data == 'admin:give_balance':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        context.user_data['admin_action'] = ('give_balance', 'amount', None)
        await context.bot.send_message(user.id, 'Введите сумму для выдачи пользователю:')
        return

    if data == 'admin:cities':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        btns = []
        for c in get_cities():
            btns.append(InlineKeyboardButton(c['name'], callback_data=f'admin:city:edit:{c["id"]}'))
            btns.append(InlineKeyboardButton('🗑️', callback_data=f'admin:city:del:{c["id"]}'))
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('➕ Добавить город', callback_data='admin:city:add')])
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='admin_menu')])
        try:
            await query.edit_message_text('Города (нажмите имя для редактирования):', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Города (нажмите имя для редактирования):', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:city:'):
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        parts = data.split(':')
        action = parts[2] if len(parts) > 2 else None
        if action == 'add':
            context.user_data['admin_action'] = ('add', 'city', None)
            await context.bot.send_message(user.id, 'Введите название города:')
            return
        if action == 'edit' and len(parts) == 4:
            cid = int(parts[3])
            context.user_data['admin_action'] = ('edit', 'city', cid)
            await context.bot.send_message(user.id, 'Введите новое название города:')
            return
        if action == 'del' and len(parts) == 4:
            cid = int(parts[3])
            delete_city(cid)
            await context.bot.send_message(user.id, 'Город удалён.')
            return

    if data == 'admin:districts':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        btns = [InlineKeyboardButton(c['name'], callback_data=f'admin:districts:city:{c["id"]}') for c in get_cities()]
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='admin_menu')])
        try:
            await query.edit_message_text('Выберите город для управления районами:', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Выберите город для управления районами:', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:districts:city:'):
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        city_id = int(data.split(':')[-1])
        btns = []
        for d in get_districts_by_city(city_id):
            btns.append(InlineKeyboardButton(d['name'], callback_data=f'admin:district:edit:{d["id"]}'))
            btns.append(InlineKeyboardButton('🗑️', callback_data=f'admin:district:del:{d["id"]}'))
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('➕ Добавить район', callback_data=f'admin:district:add:{city_id}')])
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='admin:districts')])
        try:
            await query.edit_message_text('Районы (нажмите имя для редактирования):', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Районы (нажмите имя для редактирования):', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:district:') or data.startswith('admin:district:add:'):
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        parts = data.split(':')
        if len(parts) == 4 and parts[2] == 'add':
            city_id = int(parts[3])
            context.user_data['admin_action'] = ('add', 'district', city_id)
            await context.bot.send_message(user.id, 'Введите название нового района:')
            return
        if len(parts) == 4 and parts[2] in ('edit', 'del'):
            action = parts[2]
            did = int(parts[3])
            if action == 'edit':
                context.user_data['admin_action'] = ('edit', 'district', did)
                await context.bot.send_message(user.id, 'Введите новое название района:')
                return
            else:
                delete_district(did)
                await context.bot.send_message(user.id, 'Район удалён.')
                return

    if data == 'admin:products':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        btns = [InlineKeyboardButton(c['name'], callback_data=f'admin:products:city:{c["id"]}') for c in get_cities()]
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='admin_menu')])
        try:
            await query.edit_message_text('Выберите город для управления товарами (через районы):', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Выберите город для управления товарами (через районы):', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:products:city:'):
        city_id = int(data.split(':')[-1])
        btns = [InlineKeyboardButton(d['name'], callback_data=f'admin:products:district:{d["id"]}') for d in get_districts_by_city(city_id)]
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='admin:products')])
        try:
            await query.edit_message_text('Выберите район:', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Выберите район:', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:products:district:'):
        district_id = int(data.split(':')[-1])
        btns = []
        for p in get_products_by_district(district_id):
            btns.append(InlineKeyboardButton(p['name'], callback_data=f'admin:product:edit:{p["id"]}'))
            btns.append(InlineKeyboardButton('🗑️', callback_data=f'admin:product:del:{p["id"]}'))
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('➕ Добавить товар', callback_data=f'admin:product:add:{district_id}')])
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='admin:products')])
        try:
            await query.edit_message_text('Товары (нажмите имя для редактирования):', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Товары (нажмите имя для редактирования):', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:product:'):
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        parts = data.split(':')
        action = parts[2]
        if action == 'add' and len(parts) == 4:
            district_id = int(parts[3])
            context.user_data['admin_action'] = ('add', 'product', district_id)
            await context.bot.send_message(user.id, 'Введите название товара (можно указать описание через |, например: Название|Описание):')
            return
        if action == 'edit' and len(parts) == 4:
            pid = int(parts[3])
            context.user_data['admin_action'] = ('edit', 'product', pid)
            await context.bot.send_message(user.id, 'Введите новое название товара:')
            return
        if action == 'del' and len(parts) == 4:
            pid = int(parts[3])
            delete_product(pid)
            await context.bot.send_message(user.id, 'Товар удалён.')
            return

    if data == 'admin:weights':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        btns = [InlineKeyboardButton(c['name'], callback_data=f'admin:weights:city:{c["id"]}') for c in get_cities()]
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='admin_menu')])
        try:
            await query.edit_message_text('Выберите город -> район -> товар для управления весами:', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Выберите город -> район -> товар для управления весами:', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:weights:city:'):
        city_id = int(data.split(':')[-1])
        btns = [InlineKeyboardButton(d['name'], callback_data=f'admin:weights:district:{d["id"]}') for d in get_districts_by_city(city_id)]
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='admin:weights')])
        try:
            await query.edit_message_text('Выберите район:', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Выберите район:', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:weights:district:'):
        district_id = int(data.split(':')[-1])
        btns = [InlineKeyboardButton(p['name'], callback_data=f'admin:weights:product:{p["id"]}') for p in get_products_by_district(district_id)]
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data=f'admin:weights')])
        try:
            await query.edit_message_text('Выберите товар:', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Выберите товар:', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:weights:product:'):
        product_id = int(data.split(':')[-1])
        btns = []
        for w in get_weights_by_product(product_id):
            btns.append(InlineKeyboardButton(f"{w['weight']} — {w['price']}р", callback_data=f'admin:weight:edit:{w["id"]}'))
            btns.append(InlineKeyboardButton('🗑️', callback_data=f'admin:weight:del:{w["id"]}'))
        rows = pair_rows_from_buttons(btns)
        rows.append([InlineKeyboardButton('➕ Добавить вес', callback_data=f'admin:weight:add:{product_id}')])
        rows.append([InlineKeyboardButton('⬅️ Назад', callback_data='admin:weights')])
        try:
            await query.edit_message_text('Веса и цены (нажмите для редактирования):', reply_markup=InlineKeyboardMarkup(rows))
        except Exception:
            await context.bot.send_message(user.id, 'Веса и цены (нажмите для редактирования):', reply_markup=InlineKeyboardMarkup(rows))
        return

    if data.startswith('admin:weight:'):
        parts = data.split(':')
        action = parts[2]
        if action == 'add' and len(parts) == 4:
            product_id = int(parts[3])
            context.user_data['admin_action'] = ('add', 'weight', product_id)
            await context.bot.send_message(user.id, 'Введите вес и цену через точку с запятой: <вес>;<цена> (например: 0.5г;100)')
            return
        if action == 'edit' and len(parts) == 4:
            wid = int(parts[3])
            context.user_data['admin_action'] = ('edit', 'weight', wid)
            await context.bot.send_message(user.id, 'Введите новый вес и цену через точку с запятой: <вес>;<цена>')
            return
        if action == 'del' and len(parts) == 4:
            wid = int(parts[3])
            delete_weight(wid)
            await context.bot.send_message(user.id, 'Вес/цена удалены.')
            return

    if data == 'admin:payment':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        context.user_data['admin_action'] = ('edit', 'payment', None)
        await context.bot.send_message(user.id, 'Введите новые реквизиты для пополнения (полный текст):')
        return

    if data == 'admin:support':
        if user.id not in ADMIN_IDS:
            await query.answer('Доступ запрещён', show_alert=True)
            return
        context.user_data['admin_action'] = ('edit', 'support', None)
        await context.bot.send_message(user.id, 'Введите username поддержки (например: @support):')
        return

    await query.answer('Неизвестная операция', show_alert=True)


# ---------------- Обработчик текстовых сообщений ----------------
async def text_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message:
        return
    user = update.effective_user
    text = (update.message.text or '').strip()

    # --- Админ: рассылка — текст пришёл как media preview ---
    ab = context.user_data.get('admin_broadcast')
    if ab and ab.get('stage') == 'waiting_media' and user.id in ADMIN_IDS:
        # пришёл текст — подготовка превью
        context.user_data['admin_broadcast'] = {
            'stage': 'preview',
            'payload': {'media_type': None, 'text': text, 'file_id': None}
        }
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton('✅ Отправить', callback_data='admin:broadcast_send'),
            InlineKeyboardButton('❌ Отмена', callback_data='admin:broadcast_cancel')
        ]])
        await update.message.reply_text('Превью рассылки:\n\n' + (text or ''), reply_markup=kb)
        return

    # --- Ожидание ввода промокода ---
    if context.user_data.get('awaiting_promo'):
        context.user_data.pop('awaiting_promo', None)
        code = text.strip().upper()
        ok, res = redeem_promo(code, user.id)
        if ok:
            amount = int(res)
            await update.message.reply_text(f'Промокод принят. Вам начислено {amount}р.\nТекущий баланс: {get_balance(user.id)}р')
        else:
            await update.message.reply_text(f'Ошибка: {res}')
        await send_menu_bottom(context, user.id)
        return

    # --- Ожидание отзыва ---
    if context.user_data.get('awaiting_review'):
        context.user_data.pop('awaiting_review', None)
        save_review(user.id, text)
        for aid in ADMIN_IDS:
            try:
                await context.bot.send_message(aid, f"Новый отзыв от @{user.username or user.full_name} (id={user.id}):\n\n{text}")
            except Exception:
                logger.exception('Не удалось переслать отзыв админам')
        await update.message.reply_text('Спасибо! Ваш отзыв отправлен администрации.')
        await send_menu_bottom(context, user.id)
        return

    # --- Админские операции через context.user_data['admin_action'] ---
    admin_action = context.user_data.get('admin_action')
    if admin_action and user.id in ADMIN_IDS:
        op, kind, obj = admin_action
        try:
            # (копируем ваш обработчик здесь — как в оригинале, но в одном месте)
            if op == 'edit' and kind == 'city':
                update_city(int(obj), text)
                await update.message.reply_text('Название города обновлено.')
            elif op == 'add' and kind == 'city':
                add_city(text)
                await update.message.reply_text('Город добавлен.')
            elif op == 'edit' and kind == 'district':
                update_district(int(obj), text)
                await update.message.reply_text('Название района обновлено.')
            elif op == 'add' and kind == 'district':
                add_district(int(obj), text)
                await update.message.reply_text('Район добавлен.')
            elif op == 'edit' and kind == 'product':
                update_product(int(obj), text)
                await update.message.reply_text('Название товара обновлено.')
            elif op == 'add' and kind == 'product':
                if '|' in text:
                    name, desc = [s.strip() for s in text.split('|', 1)]
                else:
                    name, desc = text, ''
                add_product(int(obj), name, desc)
                await update.message.reply_text('Товар добавлен.')
            elif op == 'edit' and kind == 'weight':
                weight, price = [s.strip() for s in text.split(';', 1)]
                update_weight(int(obj), weight, int(price))
                await update.message.reply_text('Вес/цена обновлены.')
            elif op == 'add' and kind == 'weight':
                weight, price = [s.strip() for s in text.split(';', 1)]
                add_weight(int(obj), weight, int(price))
                await update.message.reply_text('Вес/цена добавлены.')
            elif op == 'edit' and kind == 'payment':
                set_payment_details(text)
                await update.message.reply_text('Реквизиты оплаты обновлены.')
            elif op == 'edit' and kind == 'support':
                set_support_username(text)
                await update.message.reply_text('Контакт поддержки обновлён.')
            elif op == 'promo' and kind == 'create':
                try:
                    amount = int(float(text.replace(',', '.')))
                    if amount <= 0:
                        raise ValueError()
                except Exception:
                    await update.message.reply_text('Неверная сумма. Введите целое число в рублях.')
                    return
                code = create_promo(amount, user.id)
                await update.message.reply_text(f'Промокод создан: {code}\nСумма: {amount}р')
            elif op == 'give_balance' and kind == 'amount':
                try:
                    amount = int(float(text.replace(',', '.')))
                except Exception:
                    await update.message.reply_text('Неверная сумма. Введите число (например: 100)')
                    return
                context.user_data['give_amount'] = amount
                context.user_data['admin_action'] = ('give_balance', 'username', None)
                await update.message.reply_text('Теперь введите @username получателя (например: @ivan):')
                return
            elif op == 'give_balance' and kind == 'username':
                amount = context.user_data.get('give_amount')
                username = text.strip().lstrip('@')
                target_id = get_user_by_username(username)
                if not target_id:
                    await update.message.reply_text('Пользователь с таким username не найден в базе. Он должен хотя бы один раз начать бота (/start).')
                    context.user_data.pop('admin_action', None)
                    context.user_data.pop('give_amount', None)
                    await send_menu_bottom(context, user.id)
                    return
                add_balance(target_id, amount)
                await update.message.reply_text(f'Пользователю @{username} выдано {amount}р')
                try:
                    await context.bot.send_message(target_id, f'Вам начислено {amount}р от администратора @{user.username or user.full_name}.')
                except Exception:
                    logger.exception('Не удалось уведомить пользователя')
            else:
                await update.message.reply_text('Неизвестная админ-операция.')
        except Exception as e:
            logger.exception(f"Ошибка при выполнении админ-операции: {e}")
            await update.message.reply_text('Произошла ошибка. Проверьте формат и повторите.')
        finally:
            context.user_data.pop('admin_action', None)
            context.user_data.pop('give_amount', None)
            await send_menu_bottom(context, user.id)
        return

    # --- Прямая админ-команда добавления баланса ---
    if text.startswith('/add_balance') and user.id in ADMIN_IDS:
        parts = text.split()
        if len(parts) != 3:
            await update.message.reply_text('Использование: /add_balance <user_id> <amount>')
            return
        try:
            uid = int(parts[1])
            amt = int(parts[2])
            add_balance(uid, amt)
            await update.message.reply_text(f'Баланс пользователя {uid} увеличен на {amt}р')
        except Exception:
            await update.message.reply_text('Неверные параметры')
        await send_menu_bottom(context, user.id)
        return

    # --- Фоллбек ---
    await update.message.reply_text('Сообщение принято. Если вы хотели оставить отзыв — нажмите "Оставить отзыв" в меню.')
    await send_menu_bottom(context, user.id)


# ---------------- Обработчик фото (только для рассылки/превью) ----------------
async def photo_message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message or not update.message.photo:
        return
    user = update.effective_user
    ab = context.user_data.get('admin_broadcast')
    if not (ab and ab.get('stage') == 'waiting_media' and user.id in ADMIN_IDS):
        return

    photo = update.message.photo[-1]
    file_id = photo.file_id
    caption = update.message.caption or ''
    context.user_data['admin_broadcast'] = {
        'stage': 'preview',
        'payload': {'media_type': 'photo', 'file_id': file_id, 'text': caption}
    }
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton('✅ Отправить', callback_data='admin:broadcast_send'),
        InlineKeyboardButton('❌ Отмена', callback_data='admin:broadcast_cancel')
    ]])
    await update.message.reply_text('Превью рассылки (фото). Подтвердите отправку.', reply_markup=kb)


    if context.user_data.get('awaiting_promo'):
        context.user_data.pop('awaiting_promo', None)
        ok, res = redeem_promo(text, user.id)
        if ok:
            amount = int(res)
            await update.message.reply_text(f'Промокод принят. Вам начислено {amount}р.\nТекущий баланс: {get_balance(user.id)}р')
        else:
            await update.message.reply_text(f'Ошибка: {res}')
        await send_menu_bottom(context, user.id)
        return

    if context.user_data.get('awaiting_review'):
        context.user_data.pop('awaiting_review', None)
        save_review(user.id, text)
        for aid in ADMIN_IDS:
            try:
                await context.bot.send_message(aid, f"Новый отзыв от @{user.username or user.full_name} (id={user.id}):\n\n{text}")
            except Exception:
                pass
        await update.message.reply_text('Спасибо! Ваш отзыв отправлен администрации.')
        await send_menu_bottom(context, user.id)
        return

    admin_action = context.user_data.get('admin_action')
    if admin_action and user.id in ADMIN_IDS:
        op, kind, obj = admin_action
        try:
            if op == 'edit' and kind == 'city':
                update_city(int(obj), text)
                await update.message.reply_text('Название города обновлено.')
            elif op == 'add' and kind == 'city':
                add_city(text)
                await update.message.reply_text('Город добавлен.')
            elif op == 'edit' and kind == 'district':
                update_district(int(obj), text)
                await update.message.reply_text('Название района обновлено.')
            elif op == 'add' and kind == 'district':
                add_district(int(obj), text)
                await update.message.reply_text('Район добавлен.')
            elif op == 'edit' and kind == 'product':
                update_product(int(obj), text)
                await update.message.reply_text('Название товара обновлено.')
            elif op == 'add' and kind == 'product':
                if '|' in text:
                    name, desc = [s.strip() for s in text.split('|', 1)]
                else:
                    name, desc = text, ''
                add_product(int(obj), name, desc)
                await update.message.reply_text('Товар добавлен.')
            elif op == 'edit' and kind == 'weight':
                weight, price = [s.strip() for s in text.split(';', 1)]
                update_weight(int(obj), weight, int(price))
                await update.message.reply_text('Вес/цена обновлены.')
            elif op == 'add' and kind == 'weight':
                weight, price = [s.strip() for s in text.split(';', 1)]
                add_weight(int(obj), weight, int(price))
                await update.message.reply_text('Вес/цена добавлены.')
            elif op == 'edit' and kind == 'payment':
                set_payment_details(text)
                await update.message.reply_text('Реквизиты оплаты обновлены.')
            elif op == 'edit' and kind == 'support':
                set_support_username(text)
                await update.message.reply_text('Контакт поддержки обновлён.')
            elif op == 'promo' and kind == 'create':
                try:
                    amount = int(float(text.replace(',', '.')))
                    if amount <= 0:
                        raise ValueError()
                except Exception:
                    await update.message.reply_text('Неверная сумма. Введите целое число в рублях.')
                    return
                code = create_promo(amount, user.id)
                await update.message.reply_text(f'Промокод создан: {code}\nСумма: {amount}р')
            elif op == 'give_balance' and kind == 'amount':
                try:
                    amount = int(float(text.replace(',', '.')))
                except Exception:
                    await update.message.reply_text('Неверная сумма. Введите число (например: 100)')
                    return
                context.user_data['give_amount'] = amount
                context.user_data['admin_action'] = ('give_balance', 'username', None)
                await update.message.reply_text('Теперь введите @username получателя (например: @ivan):')
                return
            elif op == 'give_balance' and kind == 'username':
                amount = context.user_data.get('give_amount')
                username = text.strip().lstrip('@')
                target_id = get_user_by_username(username)
                if not target_id:
                    await update.message.reply_text('Пользователь с таким username не найден в базе. Он должен хотя бы один раз начать бота (/start).')
                    context.user_data.pop('admin_action', None)
                    context.user_data.pop('give_amount', None)
                    await send_menu_bottom(context, user.id)
                    return
                add_balance(target_id, amount)
                await update.message.reply_text(f'Пользователю @{username} выдано {amount}р')
                try:
                    await context.bot.send_message(target_id, f'Вам начислено {amount}р от администратора @{user.username or user.full_name}.')
                except Exception:
                    pass
            else:
                await update.message.reply_text('Неизвестная админ-операция.')
        except Exception as e:
            logger.exception(f"Ошибка при выполнении админ-операции: {e}")
            await update.message.reply_text('Произошла ошибка. Проверьте формат и повторите.')
        finally:
            context.user_data.pop('admin_action', None)
            context.user_data.pop('give_amount', None)
            await send_menu_bottom(context, user.id)
        return

    if text.startswith('/add_balance') and user.id in ADMIN_IDS:
        parts = text.split()
        if len(parts) != 3:
            await update.message.reply_text('Использование: /add_balance <user_id> <amount>')
            return
        try:
            uid = int(parts[1])
            amt = int(parts[2])
            add_balance(uid, amt)
            await update.message.reply_text(f'Баланс пользователя {uid} увеличен на {amt}р')
        except Exception:
            await update.message.reply_text('Неверные параметры')
        await send_menu_bottom(context, user.id)
        return

    await update.message.reply_text('Сообщение принято. Если вы хотели оставить отзыв — нажмите "Оставить отзыв" в меню.')
    await send_menu_bottom(context, user.id)
async def _broadcast_send(context: ContextTypes.DEFAULT_TYPE, payload: dict, admin_id: int):
    """
    payload: {'media_type': None|'photo', 'file_id': Optional[str], 'text': Optional[str]}
    """
    users = list_users(limit=1000000, offset=0)
    user_ids = [u['user_id'] for u in users]
    total = len(user_ids)
    success = 0
    failed = 0
    for uid in user_ids:
        try:
            if payload.get('media_type') == 'photo' and payload.get('file_id'):
                await context.bot.send_photo(chat_id=uid, photo=payload['file_id'], caption=payload.get('text') or '')
            else:
                await context.bot.send_message(chat_id=uid, text=payload.get('text') or '')
            success += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)  # небольшой throttle
    # уведомление админа
    try:
        await context.bot.send_message(admin_id, f"Рассылка завершена. Всего: {total}, успешно: {success}, ошибок: {failed}")
    except Exception:
        pass

# ---------------------- Запуск приложения ----------------------

def main():
    init_db()
    logger.info('База данных инициализирована.')

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler('start', start_cmd))
    app.add_handler(CallbackQueryHandler(callback_query_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message_handler))
    app.add_handler(MessageHandler(filters.PHOTO, photo_message_handler))

    logger.info('Запуск бота...')
    app.run_polling()


if __name__ == '__main__':
    main()
