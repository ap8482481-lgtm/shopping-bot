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
ITEMS_PER_PAGE = 7

# --- ХЕЛПЕРЫ ДИЗАЙНА ---
def make_bar(current, total, length=8, fill="🟩", empty="⬜️"):
    if total <= 0:
        return empty * length
    ratio = max(0.0, min(1.0, current / total))
    filled = int(round(ratio * length))
    return (fill * filled) + (empty * (length - filled))

def fmt_money(amount):
    return f"{int(amount):,}".replace(",", " ")

def safe_edit(chat_id, message_id, text, markup=None):
    try:
        bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=markup,
            parse_mode="HTML"
        )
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
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        types.KeyboardButton("🛍 Каталог"),
        types.KeyboardButton("🛒 Корзина")
    )
    markup.add(
        types.KeyboardButton("📊 Профиль"),
        types.KeyboardButton("🧾 История")
    )
    return markup

# --- ПРИВЕТСТВИЕ И МЕНЮ ---
@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    get_user(message.chat.id)
    text = (
        "✨ <b>Мой Чек-Лист</b> · <i>Умный помощник покупок</i>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "<blockquote>"
        "<b>Как добавлять товары:</b>\n"
        "📝 Текстом: <code>Молоко Магнит 80</code>\n"
        "📸 По фото: просто отправьте снимок чека — GigaChat сам разберёт позиции."
        "</blockquote>\n\n"
        "<b>Быстрые команды:</b>\n"
        "• <code>/budget 3000</code> — задать лимит на поход\n"
        "• <code>/calc М 85 180 30</code> — рассчитать норму ккал\n\n"
        "👇 <i>Выберите раздел в меню ниже</i>"
    )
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
    total_capital = user['deposit'] + user['deferred'] + user['savings']
    kcal_text = f"<b>{fmt_money(user['daily_kcal'])} ккал</b> / день" if user['daily_kcal'] > 0 else "<i>Не настроена</i>"

    text = (
        "📊 <b>Мой профиль</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        "<blockquote>"
        f"💰 <b>Общий капитал: {fmt_money(total_capital)} ₽</b>\n\n"
        f"📈 Вклад: <code>{fmt_money(user['deposit'])} ₽</code>\n"
        f"⏳ Отложенные: <code>{fmt_money(user['deferred'])} ₽</code>\n"
        f"💵 Свободные: <code>{fmt_money(user['savings'])} ₽</code>"
        "</blockquote>\n\n"
        "<blockquote>"
        "🔥 <b>Норма питания:</b>\n"
        f"{kcal_text}"
        "</blockquote>\n\n"
        "💡 <i>Задать бюджет:</i> <code>/budget 3000</code>\n"
        "💡 <i>Пересчитать ккал:</i> <code>/calc М/Ж вес рост возраст</code>"
    )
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
        empty_text = (
            "📭 <b>Каталог пока пуст</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Отправьте товары текстом:\n"
            "<code>Хлеб Пятерочка 45</code>\n\n"
            "Или просто пришлите фото чека 📸"
        )
        return empty_text, None

    trip_items_set = {(item['name'], item['shop']) for item in trip_items}
    selected_count = len(trip_items)

    text = (
        f"🛍 <b>Каталог товаров</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"В корзине сейчас: <b>{selected_count} шт.</b> · Всего в базе: <b>{total_items}</b>\n\n"
        f"<i>Нажимайте на позиции, чтобы добавить или убрать их из корзины:</i>"
    )
    markup = types.InlineKeyboardMarkup(row_width=1)

    for cat_item in catalog_items:
        is_selected = (cat_item['name'], cat_item['shop']) in trip_items_set
        icon = "✅" if is_selected else "➕"
        btn_text = f"{icon} {cat_item['name']} · {fmt_money(cat_item['price'])} ₽  [{cat_item['shop']}]"
        markup.add(types.InlineKeyboardButton(text=btn_text, callback_data=f"cat_{cat_item['id']}_{trip_id}_{page}"))

    # Навигация по страницам с индикатором в центре
    if total_pages > 1:
        nav_buttons = []
        if page > 1:
            nav_buttons.append(types.InlineKeyboardButton(text="⬅️", callback_data=f"page_{page-1}"))
        nav_buttons.append(types.InlineKeyboardButton(text=f"📄 {page} / {total_pages}", callback_data="noop"))
        if page < total_pages:
            nav_buttons.append(types.InlineKeyboardButton(text="➡️", callback_data=f"page_{page+1}"))
        markup.row(*nav_buttons)

    markup.add(types.InlineKeyboardButton(text=f"🛒 Открыть корзину ({selected_count})", callback_data="go_to_cart"))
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

def generate_trip_content(trip_id):
    with get_db() as conn:
        trip = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
        items = conn.execute("SELECT * FROM trip_items WHERE trip_id = ? ORDER BY shop ASC, id DESC", (trip_id,)).fetchall()

    shop_totals = {}
    planned_total, spent_total, items_bought = 0, 0, 0

    for item in items:
        shop = item['shop']
        if shop not in shop_totals:
            shop_totals[shop] = {'items': [], 'sum': 0}

        shop_totals[shop]['items'].append(item)
        shop_totals[shop]['sum'] += item['price']
        planned_total += item['price']

        if item['status'] == 'bought':
            spent_total += item['price']
            items_bought += 1

    total_count = len(items)
    progress_bar = make_bar(items_bought, total_count, length=8, fill="🟩", empty="⬜️")
    pct = int(round((items_bought / total_count) * 100)) if total_count > 0 else 0

    body = (
        f"🛒 <b>Корзина покупок</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"{progress_bar}  <b>{pct}%</b> ({items_bought}/{total_count})\n\n"
    )

    if not items:
        body += "<i>Список пуст. Добавьте товары из каталога.</i>\n\n"
    else:
        for shop, data in shop_totals.items():
            body += f"🏪 <b>{html.escape(shop)}</b> · <i>{fmt_money(data['sum'])} ₽</i>\n<blockquote>"
            for item in data['items']:
                safe_name = html.escape(item['name'])
                icon = "🟢" if item['status'] == 'bought' else "⚪️"
                tag = f"<s>{safe_name}</s>" if item['status'] == 'bought' else safe_name
                body += f"{icon} {tag} — <code>{fmt_money(item['price'])} ₽</code>\n"
            body += "</blockquote>\n"

    # Блок финансов
    body += (
        "<blockquote>"
        f"📝 План: <b>{fmt_money(planned_total)} ₽</b>\n"
        f"💳 В тележке: <b>{fmt_money(spent_total)} ₽</b>"
    )

    if trip['budget'] > 0:
        b_fill = "🟥" if planned_total > trip['budget'] else "🟦"
        b_bar = make_bar(planned_total, trip['budget'], length=8, fill=b_fill, empty="⬜️")
        diff = trip['budget'] - planned_total
        body += f"\n\n{b_bar}\n"
        if diff < 0:
            body += f"⚠️ Превышение бюджета на <b>{fmt_money(abs(diff))} ₽</b>"
        else:
            body += f"💚 Остаток: <b>{fmt_money(diff)} ₽</b> из {fmt_money(trip['budget'])} ₽"
    body += "</blockquote>"

    markup = types.InlineKeyboardMarkup(row_width=1)

    for item in items:
        status_symbol = "🟢" if item['status'] == 'bought' else "⚪️"
        markup.add(types.InlineKeyboardButton(
            text=f"{status_symbol} {item['name']} · {fmt_money(item['price'])} ₽",
            callback_data=f"toggle_{item['id']}_{trip_id}"
        ))

    # Компактные ряды системных кнопок
    markup.row(
        types.InlineKeyboardButton(text="📝 Заметки", callback_data=f"export_{trip_id}"),
        types.InlineKeyboardButton(text="✅ Всё куплено", callback_data=f"checkall_{trip_id}")
    )
    markup.row(
        types.InlineKeyboardButton(text="🏁 Завершить", callback_data=f"finish_{trip_id}"),
        types.InlineKeyboardButton(text="🗑 Очистить", callback_data=f"clearcart_{trip_id}")
    )
    markup.add(types.InlineKeyboardButton(text="➕ Добавить из каталога", callback_data="back_to_catalog"))
    return body, markup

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
            cat_item = conn.execute("SELECT * FROM catalog WHERE id = ?", (int(cat_id),)).fetchone()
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
        _, item_id, trip_id = data.split("_")
        with get_db() as conn:
            item = conn.execute("SELECT * FROM trip_items WHERE id = ?", (int(item_id),)).fetchone()
            if item:
                next_status = 'bought' if item['status'] == 'need' else 'need'
                conn.execute("UPDATE trip_items SET status = ? WHERE id = ?", (next_status, int(item_id)))
                conn.commit()
        text, markup = generate_trip_content(int(trip_id))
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

    bot.reply_to(message, f"💳 <b>Бюджет установлен:</b> {fmt_money(val)} ₽", parse_mode="HTML")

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

        text = "🧾 <b>Последние покупки</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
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
