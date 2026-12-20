import telebot
from telebot import types
import sqlite3
import re
import os
import html
import threading
import math
from http.server import HTTPServer, BaseHTTPRequestHandler
from datetime import datetime
from gigachat import GigaChat
from gigachat.models import ChatCompletionRequest, ChatMessage

# --- Фоновый веб-сервер ---
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running!")
    def log_message(self, format, *args):
        pass

def run_health_server():
    port = int(os.getenv("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
    server.serve_forever()

threading.Thread(target=run_health_server, daemon=True).start()
# --------------------------

TOKEN = os.getenv("BOT_TOKEN")
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS")

if not TOKEN:
    raise ValueError("Переменная окружения BOT_TOKEN не задана или пуста!")

bot = telebot.TeleBot(TOKEN)
DB_FILE = "shopping.db"
ITEMS_PER_PAGE = 6

# --- Оформление ---
LINE = "━━━━━━━━━━"

def heading(icon, title, subtitle=""):
    result = f"{icon} <b>{title}</b>"
    if subtitle:
        result += f"\n<i>{subtitle}</i>"
    return result + f"\n{LINE}"

def fmt_money(amount):
    return f"{int(amount):,}".replace(",", " ")

def money(amount):
    return f"{fmt_money(amount)} ₽"

def make_bar(current, total, length=10):
    """Текстовый индикатор одинаковой ширины для разных тем Telegram."""
    ratio = max(0.0, min(1.0, current / total)) if total > 0 else 0
    filled = round(ratio * length)
    return "▰" * filled + "▱" * (length - filled)

def button(label, data):
    return types.InlineKeyboardButton(text=label, callback_data=data)

def short_label(value, limit=30):
    value = str(value)
    return value if len(value) <= limit else value[:limit - 1] + "…"

def safe_edit(chat_id, message_id, text, markup=None):
    try:
        bot.edit_message_text(chat_id=chat_id, message_id=message_id,
                              text=text, reply_markup=markup, parse_mode="HTML")
    except telebot.apihelper.ApiTelegramException as e:
        if "message is not modified" not in str(e).lower():
            bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")

# --- БАЗА ДАННЫХ ---
def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db() as conn:
        conn.execute('''
            CREATE TABLE IF NOT EXISTS users (
                chat_id INTEGER PRIMARY KEY,
                savings INTEGER DEFAULT 0,
                deposit INTEGER DEFAULT 0,
                deferred INTEGER DEFAULT 0,
                daily_kcal INTEGER DEFAULT 0
            )
        ''')
        try:
            conn.execute("ALTER TABLE users ADD COLUMN deposit INTEGER DEFAULT 0")
            conn.execute("ALTER TABLE users ADD COLUMN deferred INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass

        conn.execute('''
            CREATE TABLE IF NOT EXISTS catalog (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                name TEXT,
                shop TEXT,
                price INTEGER,
                calories INTEGER DEFAULT 0
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS trips (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                date TEXT,
                status TEXT,
                budget INTEGER DEFAULT 0,
                calorie_goal INTEGER DEFAULT 0
            )
        ''')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS trip_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trip_id INTEGER,
                name TEXT,
                shop TEXT,
                price INTEGER,
                calories INTEGER DEFAULT 0,
                status TEXT DEFAULT 'need'
            )
        ''')
        conn.commit()

init_db()

def get_user(chat_id):
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
        if not user:
            conn.execute("INSERT INTO users (chat_id) VALUES (?)", (chat_id,))
            conn.commit()
            return {"chat_id": chat_id, "savings": 0, "deposit": 0, "deferred": 0, "daily_kcal": 0}
        return user

def get_main_menu():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2,
                                       input_field_placeholder="Напишите товар или выберите раздел")
    markup.row(types.KeyboardButton("🛍 Каталог"), types.KeyboardButton("🛒 Корзина"))
    markup.row(types.KeyboardButton("📊 Профиль"), types.KeyboardButton("🧾 История"))
    return markup

# --- ПРИВЕТСТВИЕ И МЕНЮ ---
@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    get_user(message.chat.id)
    text = (heading("🛍", "Мой Чек-Лист", "Личный помощник покупок") + "\n\n"
            "<b>Как начать</b>\n"
            "① Отправьте товар текстом или фото чека.\n"
            "② Выберите товары в каталоге.\n"
            "③ Отмечайте покупки в корзине.\n\n"
            "<b>Пример сообщения</b>\n<code>Молоко Магнит 80</code>\n\n"
            "<b>Полезные команды</b>\n"
            "💳 <code>/budget 3000</code> — бюджет закупки\n"
            "🔥 <code>/calc М 85 180 30</code> — норма ккал\n\n"
            "👇 <i>Выберите раздел в меню ниже</i>")
    bot.send_message(message.chat.id, text, parse_mode="HTML", reply_markup=get_main_menu())

@bot.message_handler(func=lambda message: message.text in ["🛍 Каталог", "🛒 Корзина", "🧾 История", "📊 Профиль"])
def handle_menu(message):
    if message.text == "🛍 Каталог":
        show_catalog(message)
    elif message.text == "🛒 Корзина":
        start_shopping(message)
    elif message.text == "🧾 История":
        show_history(message)
    elif message.text == "📊 Профиль":
        show_profile(message)

# --- ПРОФИЛЬ И ФИНАНСЫ ---
def show_profile(message):
    user = get_user(message.chat.id)
    total = user['deposit'] + user['deferred'] + user['savings']
    kcal = f"{fmt_money(user['daily_kcal'])} ккал / день" if user['daily_kcal'] > 0 else "Не настроена"
    text = (heading("📊", "Мой профиль", "Баланс и настройки") + "\n\n"
            f"💰 <b>Общий капитал · {money(total)}</b>\n\n"
            "<blockquote>"
            f"📈 Вклад · <b>{money(user['deposit'])}</b>\n"
            f"⏳ Отложено · <b>{money(user['deferred'])}</b>\n"
            f"💵 Свободно · <b>{money(user['savings'])}</b>"
            "</blockquote>\n\n"
            f"🔥 <b>Норма питания</b>\n{kcal}\n\n"
            "<i>Настроить:</i> <code>/calc М 85 180 30</code>\n"
            "<i>Бюджет закупки:</i> <code>/budget 3000</code>")
    bot.send_message(message.chat.id, text, parse_mode="HTML")

@bot.message_handler(commands=['calc'])
def calculate_calories(message):
    chat_id = message.chat.id
    parts = message.text.split()
    try:
        gender = parts[1].upper()
        weight = float(parts[2])
        height = float(parts[3])
        age = int(parts[4])

        bmr = (10 * weight) + (6.25 * height) - (5 * age) + (5 if gender == 'М' else -161)
        daily_kcal = int(bmr * 1.2)

        with get_db() as conn:
            conn.execute("UPDATE users SET daily_kcal = ? WHERE chat_id = ?", (daily_kcal, chat_id))
            conn.commit()

        bot.reply_to(
            message,
            f"✅ <b>Норма обновлена!</b>\nВаша суточная потребность: <b>{fmt_money(daily_kcal)} ккал</b>.",
            parse_mode="HTML"
        )
    except Exception:
        bot.reply_to(
            message,
            "⚠️ Неверный формат.\nПример: <code>/calc М 85 180 30</code>",
            parse_mode="HTML"
        )

# --- КАТАЛОГ С СОРТИРОВКОЙ ПО МАГАЗИНАМ ---
def generate_catalog_content(chat_id, page=1):
    with get_db() as conn:
        trip = conn.execute("SELECT * FROM trips WHERE chat_id = ? AND status = 'active'", (chat_id,)).fetchone()
        if not trip:
            user = get_user(chat_id)
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO trips (chat_id, date, status, budget, calorie_goal) VALUES (?, ?, 'active', 0, ?)",
                (chat_id, datetime.now().strftime("%d.%m.%Y %H:%M"), user['daily_kcal'])
            )
            trip_id = cursor.lastrowid
            conn.commit()
        else:
            trip_id = trip['id']

        total_items = conn.execute("SELECT count(*) as c FROM catalog WHERE chat_id = ?", (chat_id,)).fetchone()['c']
        total_pages = max(1, math.ceil(total_items / ITEMS_PER_PAGE))
        page = max(1, min(page, total_pages))
        offset = (page - 1) * ITEMS_PER_PAGE

        catalog_items = conn.execute(
            "SELECT * FROM catalog WHERE chat_id = ? ORDER BY shop ASC, id DESC LIMIT ? OFFSET ?",
            (chat_id, ITEMS_PER_PAGE, offset)
        ).fetchall()
        trip_items = conn.execute("SELECT name, shop FROM trip_items WHERE trip_id = ?", (trip_id,)).fetchall()

    if not catalog_items:
        return (heading("🛍", "Каталог", "Пока нет товаров") + "\n\n"
                "Отправьте товар одним сообщением:\n<code>Хлеб Пятерочка 45</code>\n\n"
                "Или пришлите фото чека 📸", None)

    selected = {(item['name'], item['shop']) for item in trip_items}
    text = (heading("🛍", "Каталог", "Выберите товары для корзины") + "\n\n"
            f"📦 В каталоге · <b>{total_items}</b>\n"
            f"🛒 В корзине · <b>{len(trip_items)}</b>\n\n"
            "<i>Нажмите на товар, чтобы добавить или убрать его.</i>")
    markup = types.InlineKeyboardMarkup(row_width=1)
    for item in catalog_items:
        icon = "✅" if (item['name'], item['shop']) in selected else "＋"
        label = f"{icon} {short_label(item['name'], 22)} · {money(item['price'])} · {short_label(item['shop'], 12)}"
        markup.add(button(label, f"cat_{item['id']}_{trip_id}_{page}"))
    if total_pages > 1:
        nav = []
        if page > 1:
            nav.append(button("‹", f"page_{page-1}"))
        nav.append(button(f"{page} / {total_pages}", "noop"))
        if page < total_pages:
            nav.append(button("›", f"page_{page+1}"))
        markup.row(*nav)
    markup.add(button(f"🛒 Корзина · {len(trip_items)}", "go_to_cart"))
    return text, markup

def show_catalog(message, page=1):
    text, markup = generate_catalog_content(message.chat.id, page)
    bot.send_message(message.chat.id, text, reply_markup=markup, parse_mode="HTML")

# --- КОРЗИНА И ОФФЛАЙН РЕЖИМ ---
def start_shopping(message):
    chat_id = message.chat.id
    with get_db() as conn:
        trip = conn.execute("SELECT * FROM trips WHERE chat_id = ? AND status = 'active'", (chat_id,)).fetchone()
        if not trip:
            bot.send_message(
                chat_id,
                "🛒 <b>Корзина пуста</b>\n\nОткройте «🛍 Каталог», чтобы собрать список покупок.",
                parse_mode="HTML"
            )
            return
    send_trip_message(chat_id, trip['id'])

CART_PAGE_SIZE = 6

def generate_trip_content(trip_id, page=1):
    with get_db() as conn:
        trip = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        items = conn.execute(
            "SELECT * FROM trip_items WHERE trip_id = ? ORDER BY shop ASC, id DESC",
            (trip_id,)
        ).fetchall()
    if trip is None:
        return "⚠️ <b>Закупка не найдена.</b>", None

    planned = sum(item["price"] for item in items)
    bought = [item for item in items if item["status"] == "bought"]
    spent = sum(item["price"] for item in bought)
    pct = round(100 * len(bought) / len(items)) if items else 0
    pages = max(1, math.ceil(len(items) / CART_PAGE_SIZE))
    page = max(1, min(page, pages))
    visible = items[(page - 1) * CART_PAGE_SIZE:page * CART_PAGE_SIZE]

    lines = [
        heading("🛒", "Корзина", "Текущая закупка"),
        "",
        f"✅ <b>Куплено · {len(bought)} из {len(items)}</b>",
        f"{make_bar(len(bought), len(items))}  <b>{pct}%</b>",
        "",
        "<b>💳 Бюджет</b>",
        f"План · <b>{money(planned)}</b>",
        f"Куплено на · <b>{money(spent)}</b>",
    ]
    budget = trip["budget"]
    if budget > 0:
        remaining = budget - planned
        lines.append(f"Лимит · {money(budget)}")
        used_pct = round(100 * planned / budget)
        lines.append(f"{make_bar(planned, budget, 8)}  <b>{used_pct}%</b>")
        if remaining < 0:
            lines.append(f"⚠️ <b>Сверх лимита · {money(-remaining)}</b>")
        else:
            lines.append(f"💚 <b>Свободно · {money(remaining)}</b>")
    else:
        lines.append("<i>Лимит не задан · /budget 3000</i>")

    lines.extend(["", f"<b>📋 Товары</b> · <i>{page}/{pages}</i>"])
    if not visible:
        lines.append("<i>Добавьте товары из каталога.</i>")
    previous_shop = None
    for item in visible:
        shop = item["shop"] or "Прочее"
        if shop != previous_shop:
            lines.append(f"🏪 <b>{html.escape(short_label(shop, 35))}</b>")
            previous_shop = shop
        name = html.escape(short_label(item["name"], 45))
        if item["status"] == "bought":
            lines.append(f"✅ <s>{name}</s> · {money(item['price'])}")
        else:
            lines.append(f"▫️ {name} · <b>{money(item['price'])}</b>")
    if visible:
        lines.extend(["", "<i>Нажмите на товар, чтобы отметить покупку.</i>"])

    markup = types.InlineKeyboardMarkup(row_width=1)
    for item in visible:
        icon = "✅" if item["status"] == "bought" else "▫️"
        label = f"{icon} {short_label(item['name'], 25)} · {money(item['price'])}"
        markup.add(button(label, f"toggle_{item['id']}_{trip_id}_{page}"))
    if pages > 1:
        nav = []
        if page > 1:
            nav.append(button("‹ Назад", f"cartpage_{trip_id}_{page-1}"))
        nav.append(button(f"{page} / {pages}", "noop"))
        if page < pages:
            nav.append(button("Вперёд ›", f"cartpage_{trip_id}_{page+1}"))
        markup.row(*nav)
    markup.add(button("＋ Добавить из каталога", "back_to_catalog"))
    markup.row(button("📝 Список", f"export_{trip_id}"),
               button("✅ Всё куплено", f"checkall_{trip_id}"))
    markup.row(button("🏁 Завершить", f"finish_{trip_id}"),
               button("🗑 Очистить", f"clearask_{trip_id}"))
    return "\n".join(lines), markup

def send_trip_message(chat_id, trip_id):
    text, markup = generate_trip_content(trip_id)
    bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")

# --- КОЛБЕКИ ---
@bot.callback_query_handler(func=lambda call: True)
def callback_handler(call):
    data = call.data
    chat_id = call.message.chat.id

    if data == "noop":
        bot.answer_callback_query(call.id)
        return

    # Старые кнопки не должны менять завершённую или чужую закупку.
    parts = data.split("_")
    trip_position = {
        "cat": 2, "toggle": 2, "cartpage": 1, "clearask": 1,
        "clearcart": 1, "checkall": 1, "export": 1, "finish": 1,
    }.get(parts[0])
    if trip_position is not None:
        try:
            trip_id = int(parts[trip_position])
        except (ValueError, IndexError):
            bot.answer_callback_query(call.id, "Кнопка устарела")
            return
        with get_db() as conn:
            active = conn.execute(
                "SELECT id FROM trips WHERE id = ? AND chat_id = ? AND status = 'active'",
                (trip_id, chat_id)
            ).fetchone()
        if not active:
            bot.answer_callback_query(call.id, "Эта закупка уже завершена")
            return

    if data.startswith("cartpage_"):
        _, trip_id, page = data.split("_")
        with get_db() as conn:
            trip = conn.execute("SELECT id FROM trips WHERE id = ? AND chat_id = ? AND status = 'active'",
                                (int(trip_id), chat_id)).fetchone()
        if not trip:
            bot.answer_callback_query(call.id, "Закупка уже завершена")
            return
        text, markup = generate_trip_content(int(trip_id), int(page))
        safe_edit(chat_id, call.message.message_id, text, markup)
        bot.answer_callback_query(call.id)
        return

    if data.startswith("clearask_"):
        _, trip_id = data.split("_")
        markup = types.InlineKeyboardMarkup()
        markup.row(button("🗑 Да, очистить", f"clearcart_{trip_id}"),
                   button("‹ Назад", f"cartpage_{trip_id}_1"))
        safe_edit(chat_id, call.message.message_id,
                  "🗑 <b>Очистить корзину?</b>\n\nВсе товары будут удалены из текущей закупки.", markup)
        bot.answer_callback_query(call.id)
        return


    if data.startswith("page_"):
        page = int(data.split("_")[1])
        text, markup = generate_catalog_content(chat_id, page)
        safe_edit(chat_id, call.message.message_id, text, markup)
        bot.answer_callback_query(call.id)

    elif data == "back_to_catalog":
        text, markup = generate_catalog_content(chat_id, 1)
        safe_edit(chat_id, call.message.message_id, text, markup)
        bot.answer_callback_query(call.id)

    elif data.startswith("cat_"):
        _, cat_id, trip_id, page = data.split("_")
        with get_db() as conn:
            cat_item = conn.execute("SELECT * FROM catalog WHERE id = ? AND chat_id = ?",
                                    (int(cat_id), chat_id)).fetchone()
            if not cat_item:
                bot.answer_callback_query(call.id, "Товар не найден")
                return
            trip_item = conn.execute(
                "SELECT id FROM trip_items WHERE trip_id = ? AND name = ? AND shop = ?",
                (int(trip_id), cat_item['name'], cat_item['shop'])
            ).fetchone()
            if trip_item:
                conn.execute("DELETE FROM trip_items WHERE id = ?", (trip_item['id'],))
                toast = "Убрано из корзины"
            else:
                conn.execute(
                    "INSERT INTO trip_items (trip_id, name, shop, price, calories, status) VALUES (?, ?, ?, ?, ?, 'need')",
                    (int(trip_id), cat_item['name'], cat_item['shop'], cat_item['price'], cat_item['calories'])
                )
                toast = "Добавлено в корзину"
            conn.commit()
        text, markup = generate_catalog_content(chat_id, int(page))
        safe_edit(chat_id, call.message.message_id, text, markup)
        bot.answer_callback_query(call.id, toast)

    elif data == "go_to_cart":
        try:
            bot.delete_message(chat_id, call.message.message_id)
        except Exception:
            pass
        start_shopping(call.message)
        bot.answer_callback_query(call.id)

    elif data.startswith("toggle_"):
        parts = data.split("_")
        _, item_id, trip_id = parts[:3]
        page = int(parts[3]) if len(parts) > 3 else 1
        with get_db() as conn:
            item = conn.execute("SELECT * FROM trip_items WHERE id = ? AND trip_id = ?",
                                (int(item_id), int(trip_id))).fetchone()
            if item:
                next_status = 'bought' if item['status'] == 'need' else 'need'
                conn.execute("UPDATE trip_items SET status = ? WHERE id = ?", (next_status, int(item_id)))
                conn.commit()
        text, markup = generate_trip_content(int(trip_id), page)
        safe_edit(chat_id, call.message.message_id, text, markup)
        bot.answer_callback_query(call.id)

    elif data.startswith("checkall_"):
        _, trip_id = data.split("_")
        with get_db() as conn:
            conn.execute("UPDATE trip_items SET status = 'bought' WHERE trip_id = ?", (int(trip_id),))
            conn.commit()
        text, markup = generate_trip_content(int(trip_id))
        safe_edit(chat_id, call.message.message_id, text, markup)
        bot.answer_callback_query(call.id, "✅ Все товары отмечены!")

    elif data.startswith("export_"):
        _, trip_id = data.split("_")
        with get_db() as conn:
            items = conn.execute("SELECT * FROM trip_items WHERE trip_id = ? ORDER BY shop ASC, id DESC", (int(trip_id),)).fetchall()

        if not items:
            bot.answer_callback_query(call.id, "Корзина пуста!")
            return

        shop_dict = {}
        for item in items:
            shop_dict.setdefault(item['shop'], []).append(item)

        raw_list = ""
        for shop, shop_items in shop_dict.items():
            raw_list += f"{shop}:\n"
            for item in shop_items:
                raw_list += f"- [ ] {item['name']} — {item['price']} ₽\n"
            raw_list += "\n"

        export_text = (
            "📝 <b>Список для оффлайн-заметок</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Нажмите на текст ниже, чтобы скопировать в 1 касание:\n\n"
            f"<code>{html.escape(raw_list.strip())}</code>\n\n"
            "💡 <i>После магазина нажмите «✅ Всё куплено» в корзине.</i>"
        )
        bot.send_message(chat_id, export_text, parse_mode="HTML")
        bot.answer_callback_query(call.id, "Список отправлен!")

    elif data.startswith("clearcart_"):
        _, trip_id = data.split("_")
        with get_db() as conn:
            conn.execute("DELETE FROM trip_items WHERE trip_id = ?", (int(trip_id),))
            conn.commit()
        text, markup = generate_trip_content(int(trip_id))
        safe_edit(chat_id, call.message.message_id, text, markup)
        bot.answer_callback_query(call.id, "Корзина очищена")

    elif data.startswith("finish_"):
        _, trip_id = data.split("_")
        with get_db() as conn:
            trip = conn.execute("SELECT budget FROM trips WHERE id = ?", (int(trip_id),)).fetchone()
            items = conn.execute("SELECT price FROM trip_items WHERE trip_id = ? AND status = 'bought'", (int(trip_id),)).fetchall()

            spent = sum(i['price'] for i in items)
            saved = max(0, trip['budget'] - spent) if trip['budget'] > 0 else 0

            conn.execute("UPDATE trips SET status = 'completed' WHERE id = ?", (int(trip_id),))
            if saved > 0:
                conn.execute("UPDATE users SET savings = savings + ? WHERE chat_id = ?", (saved, chat_id))
            conn.commit()

        if saved > 0:
            markup = types.InlineKeyboardMarkup()
            markup.row(
                types.InlineKeyboardButton(text="📈 На Вклад", callback_data=f"invest_deposit_{saved}"),
                types.InlineKeyboardButton(text="⏳ В Отложенные", callback_data=f"invest_deferred_{saved}")
            )
            text = (
                "🎉 <b>Закупка завершена!</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n\n"
                f"Потрачено: <b>{fmt_money(spent)} ₽</b>\n"
                f"Сэкономлено: <b>{fmt_money(saved)} ₽</b>\n\n"
                "Куда направим экономию?"
            )
            safe_edit(chat_id, call.message.message_id, text, markup)
        else:
            text = (
                "🎉 <b>Закупка завершена!</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n\n"
                f"Потрачено: <b>{fmt_money(spent)} ₽</b>\n"
                "Чек сохранён в «🧾 История»."
            )
            safe_edit(chat_id, call.message.message_id, text)
        bot.answer_callback_query(call.id)

    elif data.startswith("invest_"):
        _, action, amount_str = data.split("_")
        amount = int(amount_str)

        with get_db() as conn:
            if action == "deposit":
                conn.execute("UPDATE users SET deposit = deposit + ?, savings = savings - ? WHERE chat_id = ?", (amount, amount, chat_id))
                target = "Вклад"
            else:
                conn.execute("UPDATE users SET deferred = deferred + ?, savings = savings - ? WHERE chat_id = ?", (amount, amount, chat_id))
                target = "Отложенные платежи"
            conn.commit()

        safe_edit(
            chat_id,
            call.message.message_id,
            f"✅ <b>Готово!</b>\nПереведено <b>{fmt_money(amount)} ₽</b> → <b>{target}</b>.\n\nПосмотреть баланс можно в «📊 Профиль»."
        )
        bot.answer_callback_query(call.id)

# --- ПАРСЕР И GIGACHAT ---
def process_items_text(chat_id, text):
    lines = text.strip().split("\n")
    added = 0
    with get_db() as conn:
        cursor = conn.cursor()
        for line in lines:
            line = line.strip()
            if not line:
                continue
            price, calories = 0, 0
            shop, name_parts = "Прочее", []

            for word in line.split():
                word_clean = re.sub(r'[^\w\.]', '', word).lower()
                if re.match(r'^\d+$', word_clean) and price == 0:
                    price = int(word_clean)
                elif "ккал" in word_clean or "кал" in word_clean:
                    num = re.search(r'\d+', word_clean)
                    if num:
                        calories = int(num.group())
                elif word_clean.capitalize() in ["Чижик", "Магнит", "Пятерочка", "Ашан", "Перекресток"]:
                    shop = word_clean.capitalize()
                elif not re.match(r'^\d+$', word_clean):
                    name_parts.append(re.sub(r'[\(\)]+', '', word))

            if price == 0:
                continue

            name = " ".join(name_parts)
            name = re.sub(r'\s+г$', '', name, flags=re.IGNORECASE)
            name = name.strip() if name.strip() else "Товар"

            cursor.execute(
                "INSERT INTO catalog (chat_id, name, shop, price, calories) VALUES (?, ?, ?, ?, ?)",
                (chat_id, name, shop, price, calories)
            )
            added += 1
        conn.commit()
    return added

@bot.message_handler(content_types=['photo'])
def handle_receipt_photo(message):
    chat_id = message.chat.id
    if not GIGACHAT_CREDENTIALS:
        bot.send_message(chat_id, "⚠️ Добавьте переменную <code>GIGACHAT_CREDENTIALS</code> в настройках сервера.", parse_mode="HTML")
        return

    msg = bot.reply_to(message, "📸 Чек получен. Подготавливаю фото...")
    photo_path = f"receipt_{chat_id}.jpg"
    try:
        file_info = bot.get_file(message.photo[-1].file_id)
        with open(photo_path, 'wb') as new_file:
            new_file.write(bot.download_file(file_info.file_path))

        safe_edit(chat_id, msg.message_id, "🧠 <b>GigaChat</b> распознаёт позиции на чеке...")

        with GigaChat(credentials=GIGACHAT_CREDENTIALS, verify_ssl_certs=False, timeout=30.0) as giga:
            with open(photo_path, 'rb') as f:
                uploaded = giga.upload_file(f, purpose="general")
            req = ChatCompletionRequest(
                model="GigaChat-Max",
                messages=[ChatMessage(
                    role="user",
                    content="Распознай чек. Напиши каждый товар с новой строки: Название Цена. Если виден магазин (например Чижик или Магнит), добавь его в начало строки.",
                    attachments=[uploaded.id]
                )]
            )
            result_text = str(giga.chat.create(req).messages[0].content)

        added = process_items_text(chat_id, result_text)
        safe_edit(
            chat_id,
            msg.message_id,
            f"✅ <b>Чек распознан!</b>\nДобавлено позиций: <b>{added}</b>\n\nОткройте «🛍 Каталог», чтобы выбрать их в корзину."
        )
    except Exception as e:
        bot.send_message(chat_id, f"❌ Ошибка распознавания: <code>{html.escape(str(e))}</code>", parse_mode="HTML")
    finally:
        if os.path.exists(photo_path):
            os.remove(photo_path)

@bot.message_handler(commands=['budget'])
def set_budget(message):
    chat_id = message.chat.id
    parts = message.text.split()
    if len(parts) < 2:
        bot.reply_to(message, "⚠️ Укажите сумму. Пример: <code>/budget 2000</code>", parse_mode="HTML")
        return

    clean_val = re.sub(r'\D', '', parts[1])
    if not clean_val:
        bot.reply_to(message, "⚠️ Укажите сумму числом. Пример: <code>/budget 2000</code>", parse_mode="HTML")
        return

    val = int(clean_val)
    with get_db() as conn:
        trip = conn.execute("SELECT id FROM trips WHERE chat_id = ? AND status = 'active'", (chat_id,)).fetchone()
        if not trip:
            user = get_user(chat_id)
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO trips (chat_id, date, status, budget, calorie_goal) VALUES (?, ?, 'active', ?, ?)",
                (chat_id, datetime.now().strftime("%d.%m.%Y %H:%M"), val, user['daily_kcal'])
            )
            conn.commit()
        else:
            conn.execute("UPDATE trips SET budget = ? WHERE chat_id = ? AND status = 'active'", (val, chat_id))
            conn.commit()

    bot.reply_to(message, heading("💳", "Бюджет закупки") + f"\n\n✅ Установлен · <b>{money(val)}</b>", parse_mode="HTML")

@bot.message_handler(commands=['history'])
def show_history(message):
    with get_db() as conn:
        trips = conn.execute(
            "SELECT * FROM trips WHERE chat_id = ? AND status = 'completed' ORDER BY id DESC LIMIT 3",
            (message.chat.id,)
        ).fetchall()

        if not trips:
            bot.send_message(message.chat.id, "📭 <b>История пока пуста</b>\n\nЗавершите первую покупку в корзине.", parse_mode="HTML")
            return

        text = heading("🧾", "История покупок", "Последние 3 закупки") + "\n\n"
        for trip in trips:
            items = conn.execute(
                "SELECT * FROM trip_items WHERE trip_id = ? AND status = 'bought'",
                (trip['id'],)
            ).fetchall()
            total = sum(i['price'] for i in items)
            text += f"📅 <b>{trip['date']}</b>\n<blockquote>"
            for item in items:
                text += f"• {html.escape(item['name'])} — <code>{fmt_money(item['price'])} ₽</code>\n"
            text += f"</blockquote>💰 Итог: <b>{fmt_money(total)} ₽</b>\n\n"

    bot.send_message(message.chat.id, text, parse_mode="HTML")

@bot.message_handler(func=lambda message: True)
def parse_smart_items(message):
    if message.text.startswith('/'):
        return
    added = process_items_text(message.chat.id, message.text)
    if added > 0:
        bot.reply_to(message, f"✅ Добавлено в каталог: <b>{added} шт.</b>", parse_mode="HTML")
    else:
        bot.reply_to(
            message,
            "⚠️ Не найдены цены.\nПример формата: <code>Молоко Магнит 80</code>",
            parse_mode="HTML"
        )

if __name__ == "__main__":
    bot.infinity_polling()
