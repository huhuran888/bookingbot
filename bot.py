import asyncio
import calendar
import logging
import sqlite3
from datetime import datetime, timedelta
from aiogram import Bot, Dispatcher, F, types
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from config import ADMIN_IDS, BOT_TOKEN, DB_PATH, WORK_END, WORK_START, now_local

# Рабочий день: каждый час с WORK_START по WORK_END включительно
SLOT_STEP = 60
DAYS_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
REMINDER_MIN = timedelta(hours=1, minutes=50)
REMINDER_MAX = timedelta(hours=2, minutes=10)
# =============================================

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

async def notify_admins(text, reply_markup=None, parse_mode=None, skip_id=None):
    for admin_id in ADMIN_IDS:
        if admin_id == skip_id:
            continue
        try:
            await bot.send_message(admin_id, text, reply_markup=reply_markup, parse_mode=parse_mode)
        except Exception:
            logging.exception("Не удалось отправить сообщение админу %s", admin_id)

def parse_hm(value):
    return datetime.strptime(value, "%H:%M")

def format_hm(value):
    return value.strftime("%H:%M")

def all_start_slots():
    current = parse_hm(WORK_START)
    end = parse_hm(WORK_END)
    slots = []
    while current <= end:
        slots.append(format_hm(current))
        current += timedelta(minutes=SLOT_STEP)
    return slots

def booking_bounds(time_str, duration, end_time=None):
    start = parse_hm(time_str)
    if end_time:
        end = parse_hm(end_time)
    else:
        end = start + timedelta(minutes=duration or 60)
    return start, end

def intervals_overlap(start_a, end_a, start_b, end_b):
    return start_a < end_b and start_b < end_a

def is_day_blocked(cur, date_str):
    cur.execute(
        """
        SELECT 1 FROM blocked_slots
        WHERE date = ? AND (time IS NULL OR TRIM(time) = '' OR UPPER(time) = 'ALL')
        """,
        (date_str,)
    )
    return cur.fetchone() is not None

def blocked_slot_times(cur, date_str):
    cur.execute("SELECT time FROM blocked_slots WHERE date = ?", (date_str,))
    times = set()
    for (time_str,) in cur.fetchall():
        if not time_str or time_str.strip().upper() == "ALL":
            continue
        times.add(time_str.strip())
    return times

def slot_fits(cur, date_str, time_str, duration, service_name=None):
    if is_day_blocked(cur, date_str):
        return False
    start, end = booking_bounds(time_str, duration)
    for blocked in blocked_slot_times(cur, date_str):
        blocked_start = parse_hm(blocked)
        blocked_end = blocked_start + timedelta(minutes=SLOT_STEP)
        if intervals_overlap(start, end, blocked_start, blocked_end):
            return False
    cur.execute(
        "SELECT time, duration, end_time, service_name FROM bookings WHERE date = ?",
        (date_str,)
    )
    for booked_time, booked_duration, booked_end, booked_service in cur.fetchall():
        if service_name and booked_service != service_name:
            continue
        booked_start, booked_finish = booking_bounds(booked_time, booked_duration, booked_end)
        if intervals_overlap(start, end, booked_start, booked_finish):
            return False
    return True

def slot_already_passed(date_str, time_str, now=None):
    now = now or now_local()
    return booking_start(date_str, time_str) <= now

def free_start_slots(cur, date_str, duration, now=None, service_name=None):
    now = now or now_local()
    return [
        slot for slot in all_start_slots()
        if not slot_already_passed(date_str, slot, now)
        and slot_fits(cur, date_str, slot, duration, service_name)
    ]

def closable_slots(cur, date_str):
    if is_day_blocked(cur, date_str):
        return []
    blocked = blocked_slot_times(cur, date_str)
    cur.execute("SELECT time, duration, end_time FROM bookings WHERE date = ?", (date_str,))
    occupied = [booking_bounds(time_str, duration, end_time) for time_str, duration, end_time in cur.fetchall()]
    slots = []
    now = now_local()
    for slot in all_start_slots():
        if slot_already_passed(date_str, slot, now) or slot in blocked:
            continue
        start = parse_hm(slot)
        end = start + timedelta(minutes=SLOT_STEP)
        if any(intervals_overlap(start, end, booked_start, booked_end) for booked_start, booked_end in occupied):
            continue
        slots.append(slot)
    return slots

def booking_start(date_str, time_str):
    return datetime.strptime(f"{date_str} {time_str}", "%d.%m.%Y %H:%M")

def booking_finish(date_str, time_str, end_time, duration):
    start = booking_start(date_str, time_str)
    if end_time:
        clock = parse_hm(end_time)
        finish = start.replace(hour=clock.hour, minute=clock.minute, second=0, microsecond=0)
        if finish <= start:
            finish += timedelta(days=1)
        return finish
    return start + timedelta(minutes=duration or 60)

def reminder_is_due(date_str, time_str, now):
    visit = datetime.strptime(f"{date_str} {time_str}", "%d.%m.%Y %H:%M")
    delta = visit - now
    # Нижняя граница не отсекает запись, созданную уже ближе чем за 1 ч 50 мин.
    return timedelta(0) < delta <= REMINDER_MAX

def reminder_24h_is_due(date_str, time_str, now):
    visit = datetime.strptime(f"{date_str} {time_str}", "%d.%m.%Y %H:%M")
    # Весь предыдущий день, а не один час. Иначе запись днём на утро легко пропускает окно.
    if visit <= now:
        return False
    return visit.date() == now.date() + timedelta(days=1)

def parse_service_input(text, default_duration=60):
    text = (text or "").strip()
    parts = [part.strip() for part in text.rsplit("-", 2)]
    if len(parts) == 3 and parts[0] and parts[1] and parts[2].isdigit() and int(parts[2]) > 0:
        return parts[0], parts[1], int(parts[2])
    tail = [part.strip() for part in text.rsplit("-", 1)]
    if len(tail) == 2 and tail[0] and tail[1].isdigit() and int(tail[1]) > 0:
        return tail[0], "", int(tail[1])
    return text, "", default_duration

def service_caption(name, price):
    if price:
        return f"{name} — {price}"
    return name

def clip_button(text, limit=60):
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"

def with_back(kb, callback_data, *sizes):
    if sizes:
        kb.adjust(*sizes)
    kb.row(types.InlineKeyboardButton(text="◀️ Назад", callback_data=callback_data))
    return kb.as_markup()

def back_only(callback_data):
    return with_back(InlineKeyboardBuilder(), callback_data)

def bot_write_button(user_id):
    return types.InlineKeyboardButton(text="✉️ Написать через бота", callback_data=f"wuser_{user_id}")

def profile_button(user_id, username):
    nick = (username or "").strip().lstrip("@")
    if nick:
        return types.InlineKeyboardButton(text="👤 Написать в профиль", url=f"https://t.me/{nick}")
    if user_id:
        return types.InlineKeyboardButton(text="👤 Открыть профиль", url=f"tg://user?id={user_id}")
    return None

def add_client_contact_buttons(kb, user_id, username):
    if user_id:
        kb.row(bot_write_button(user_id))
    profile = profile_button(user_id, username)
    if profile:
        kb.row(profile)

def client_reply_markup():
    kb = InlineKeyboardBuilder()
    kb.button(text="↩️ Ответить", callback_data="reply_master")
    return kb.as_markup()

def mark_reply_wait(user_id):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS reply_wait (user_id INTEGER PRIMARY KEY)"
    )
    conn.execute("INSERT OR REPLACE INTO reply_wait (user_id) VALUES (?)", (user_id,))
    conn.commit()
    conn.close()

def clear_reply_wait(user_id):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS reply_wait (user_id INTEGER PRIMARY KEY)"
    )
    conn.execute("DELETE FROM reply_wait WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()

def take_reply_wait(user_id):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS reply_wait (user_id INTEGER PRIMARY KEY)"
    )
    row = conn.execute("SELECT 1 FROM reply_wait WHERE user_id = ?", (user_id,)).fetchone()
    if row:
        conn.execute("DELETE FROM reply_wait WHERE user_id = ?", (user_id,))
        conn.commit()
    conn.close()
    return row is not None

def booking_actions(booking_id, user_id, username):
    kb = InlineKeyboardBuilder()
    add_client_contact_buttons(kb, user_id, username)
    kb.row(types.InlineKeyboardButton(text="❌ Отменить запись", callback_data=f"cancel_{booking_id}"))
    return kb.as_markup()

def ensure_column(cur, table, column, definition):
    cur.execute(f"PRAGMA table_info({table})")
    columns = {row[1] for row in cur.fetchall()}
    if column not in columns:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

# --- БАЗА ДАННЫХ (SQLite) ---
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            price TEXT NOT NULL,
            duration INTEGER NOT NULL DEFAULT 60
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            user_name TEXT,
            phone TEXT,
            service_name TEXT,
            date TEXT,
            time TEXT,
            duration INTEGER NOT NULL DEFAULT 60,
            end_time TEXT,
            reminded INTEGER NOT NULL DEFAULT 0,
            reminded_24h INTEGER DEFAULT 0
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS reply_wait (
            user_id INTEGER PRIMARY KEY
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS blocked_slots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            time TEXT
        )
    """)
    ensure_column(cur, "services", "duration", "INTEGER NOT NULL DEFAULT 60")
    ensure_column(cur, "bookings", "duration", "INTEGER NOT NULL DEFAULT 60")
    ensure_column(cur, "bookings", "end_time", "TEXT")
    ensure_column(cur, "bookings", "reminded", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(cur, "bookings", "reminded_24h", "INTEGER DEFAULT 0")
    ensure_column(cur, "bookings", "username", "TEXT")
    cur.execute("UPDATE services SET duration = 60 WHERE duration IS NULL OR duration <= 0")
    cur.execute(
        "UPDATE services SET duration = 60 WHERE name = ? AND duration = 90",
        ("Комплекс (маникюр + покрытие)",)
    )
    cur.execute("SELECT id, time, duration, end_time FROM bookings WHERE end_time IS NULL OR end_time = ''")
    for booking_id, time_str, duration, end_time in cur.fetchall():
        if not time_str:
            continue
        minutes = duration if duration and duration > 0 else 60
        end = format_hm(parse_hm(time_str) + timedelta(minutes=minutes))
        cur.execute(
            "UPDATE bookings SET duration = ?, end_time = ? WHERE id = ?",
            (minutes, end, booking_id)
        )
    # Добавляем стартовые услуги, если база пустая
    cur.execute("SELECT COUNT(*) FROM services")
    if cur.fetchone()[0] == 0:
        cur.executemany(
            "INSERT INTO services (name, price, duration) VALUES (?, ?, ?)",
            [
                ("Комплекс (маникюр + покрытие)", "1800 ₽", 60),
                ("Оформление и окрашивание бровей", "1200 ₽", 60),
                ("Мужская стрижка / Барбер", "1500 ₽", 60),
                ("Классический массаж (60 мин)", "2500 ₽", 60)
            ]
        )
    conn.commit()
    conn.close()

# --- СОСТОЯНИЯ (FSM) ---
class BookingState(StatesGroup):
    choosing_service = State()
    choosing_date = State()
    choosing_time = State()
    entering_contact = State()

class AdminState(StatesGroup):
    adding_service = State()
    editing_service = State()
    mailing_text = State()
    writing_client = State()

class ClientState(StatesGroup):
    reply_to_master = State()

# --- ГЛАВНОЕ МЕНЮ ---
def main_menu(is_admin=False):
    kb = ReplyKeyboardBuilder()
    kb.button(text="📅 Записаться")
    kb.button(text="📋 Мои записи")
    if is_admin:
        kb.button(text="🛠 Админка")
    kb.adjust(2)
    return kb.as_markup(resize_keyboard=True)

@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await state.clear()
    clear_reply_wait(message.from_user.id)
    is_admin = (message.from_user.id in ADMIN_IDS)
    await message.answer(
        "Привет! Выберите действие в меню ниже 👇",
        reply_markup=main_menu(is_admin)
    )

# --- ПРОЦЕСС ЗАПИСИ ---
def services_markup():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, name, price, duration FROM services")
    services = cur.fetchall()
    conn.close()
    if not services:
        return None
    kb = InlineKeyboardBuilder()
    for s_id, name, price, _duration in services:
        kb.button(text=clip_button(service_caption(name, price)), callback_data=f"srv_{s_id}")
    return with_back(kb, "back_menu", 1)

def dates_markup(duration, full_month=False, service_name=None):
    kb = InlineKeyboardBuilder()
    today = now_local()
    if full_month:
        last_day = calendar.monthrange(today.year, today.month)[1]
        month_end = today.replace(day=last_day, hour=0, minute=0, second=0, microsecond=0)
        days = []
        day = today.replace(hour=0, minute=0, second=0, microsecond=0)
        while day <= month_end:
            days.append(day)
            day += timedelta(days=1)
    else:
        days = [today + timedelta(days=i) for i in range(7)]
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    shown_dates = 0
    for day in days:
        date_str = day.strftime("%d.%m.%Y")
        if is_day_blocked(cur, date_str) or not free_start_slots(cur, date_str, duration, today, service_name):
            continue
        kb.button(
            text=f"{day.strftime('%d.%m')} ({DAYS_RU[day.weekday()]})",
            callback_data=f"date_{date_str}"
        )
        shown_dates += 1
    conn.close()
    if shown_dates == 0:
        return None
    kb.adjust(4 if full_month else 2)
    if full_month:
        kb.row(types.InlineKeyboardButton(text="📅 Ближайшие 7 дней", callback_data="week_dates"))
    else:
        kb.row(types.InlineKeyboardButton(text="📅 Весь месяц", callback_data="month_all"))
    kb.row(types.InlineKeyboardButton(text="◀️ Назад", callback_data="back_services"))
    return kb.as_markup()

def times_markup(date_str, duration, service_name=None):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    free_times = free_start_slots(cur, date_str, duration, service_name=service_name)
    conn.close()
    if not free_times:
        return None
    kb = InlineKeyboardBuilder()
    for slot in free_times:
        kb.button(text=slot, callback_data=f"time_{slot}")
    return with_back(kb, "back_dates", 4)

@dp.message(F.text == "📅 Записаться")
async def start_booking(message: types.Message, state: FSMContext):
    clear_reply_wait(message.from_user.id)
    markup = services_markup()
    if markup is None:
        return await message.answer("Список услуг пока пуст.")
    await state.set_state(BookingState.choosing_service)
    await message.answer("Выберите услугу:", reply_markup=markup)

@dp.callback_query(F.data == "back_menu")
async def back_menu(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Выберите действие в меню ниже 👇")
    await callback.answer()

@dp.callback_query(F.data == "back_services")
async def back_services(callback: types.CallbackQuery, state: FSMContext):
    markup = services_markup()
    if markup is None:
        await state.clear()
        await callback.message.edit_text("Список услуг пока пуст.")
        return await callback.answer()
    await state.set_state(BookingState.choosing_service)
    await callback.message.edit_text("Выберите услугу:", reply_markup=markup)
    await callback.answer()

@dp.callback_query(F.data == "back_dates")
async def back_dates(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    duration = data.get("duration")
    if not duration:
        return await back_services(callback, state)
    markup = dates_markup(duration, service_name=data.get("service_name"))
    if markup is None:
        await callback.message.edit_text(
            "На ближайшие 7 дней свободных часов нет.",
            reply_markup=back_only("back_services")
        )
        return await callback.answer()
    await state.set_state(BookingState.choosing_date)
    await callback.message.edit_text("Выберите удобную дату:", reply_markup=markup)
    await callback.answer()

@dp.callback_query(F.data == "back_times")
async def back_times(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("date") or not data.get("duration"):
        return await back_dates(callback, state)
    markup = times_markup(data["date"], data["duration"], data.get("service_name"))
    if markup is None:
        await state.set_state(BookingState.choosing_date)
        await callback.message.edit_text(
            "На эту дату свободных часов уже нет.",
            reply_markup=back_only("back_dates")
        )
        return await callback.answer()
    await state.set_state(BookingState.choosing_time)
    await callback.message.edit_text(
        f"Дата: <b>{data['date']}</b>\nВыберите время с {WORK_START} до {WORK_END}:",
        parse_mode="HTML",
        reply_markup=markup
    )
    await callback.answer()

@dp.callback_query(BookingState.choosing_service, F.data.startswith("srv_"))
async def process_service(callback: types.CallbackQuery, state: FSMContext):
    srv_id = int(callback.data.split("_")[1])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT name, price, duration FROM services WHERE id = ?", (srv_id,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return await callback.answer("Услуга уже удалена.", show_alert=True)

    await state.update_data(
        service_name=service_caption(row[0], row[1]),
        duration=row[2]
    )
    markup = dates_markup(row[2], service_name=service_caption(row[0], row[1]))
    if markup is None:
        await callback.message.edit_text(
            "На ближайшие 7 дней свободных часов нет.",
            reply_markup=back_only("back_services")
        )
        return await callback.answer()

    await state.set_state(BookingState.choosing_date)
    await callback.message.edit_text("Выберите удобную дату:", reply_markup=markup)
    await callback.answer()

@dp.callback_query(BookingState.choosing_date, F.data == "month_all")
async def show_month_dates(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    duration = data.get("duration")
    if not duration:
        return await back_services(callback, state)
    markup = dates_markup(duration, full_month=True, service_name=data.get("service_name"))
    if markup is None:
        await callback.message.edit_text(
            "До конца месяца свободных дней нет.",
            reply_markup=back_only("back_services")
        )
        return await callback.answer()
    await callback.message.edit_text("Выберите день до конца месяца:", reply_markup=markup)
    await callback.answer()

@dp.callback_query(BookingState.choosing_date, F.data == "week_dates")
async def show_week_dates(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    duration = data.get("duration")
    if not duration:
        return await back_services(callback, state)
    markup = dates_markup(duration, service_name=data.get("service_name"))
    if markup is None:
        await callback.message.edit_text(
            "На ближайшие 7 дней свободных часов нет.",
            reply_markup=back_only("back_services")
        )
        return await callback.answer()
    await callback.message.edit_text("Выберите удобную дату:", reply_markup=markup)
    await callback.answer()

@dp.callback_query(BookingState.choosing_date, F.data.startswith("date_"))
async def process_date(callback: types.CallbackQuery, state: FSMContext):
    chosen_date = callback.data.split("_", 1)[1]
    data = await state.get_data()
    duration = data["duration"]
    await state.update_data(date=chosen_date)
    markup = times_markup(chosen_date, duration, data.get("service_name"))
    if markup is None:
        await callback.message.edit_text(
            "На эту дату свободных часов уже нет.",
            reply_markup=back_only("back_dates")
        )
        return await callback.answer()

    await state.set_state(BookingState.choosing_time)
    await callback.message.edit_text(
        f"Дата: <b>{chosen_date}</b>\nВыберите время с {WORK_START} до {WORK_END}:",
        parse_mode="HTML",
        reply_markup=markup
    )
    await callback.answer()

@dp.callback_query(BookingState.choosing_time, F.data.startswith("time_"))
async def process_time(callback: types.CallbackQuery, state: FSMContext):
    chosen_time = callback.data.split("_", 1)[1]
    await state.update_data(time=chosen_time)
    await state.set_state(BookingState.entering_contact)
    await callback.message.edit_text(
        "Напишите ваше <b>Имя и номер телефона</b> одним сообщением (например: <i>Анна, +79991234567</i>):",
        parse_mode="HTML",
        reply_markup=back_only("back_times")
    )
    await callback.answer()

@dp.message(BookingState.entering_contact)
async def process_contact(message: types.Message, state: FSMContext):
    data = await state.get_data()
    contact_info = message.text.strip()
    duration = data["duration"]
    end_time = format_hm(parse_hm(data["time"]) + timedelta(minutes=duration))

    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    # Повторная проверка: окно могло занять пересекающаяся запись
    if not slot_fits(cur, data["date"], data["time"], duration, data.get("service_name")):
        conn.close()
        await state.clear()
        return await message.answer("Упс! Это время только что заняли. Попробуйте выбрать другое окно.")

    cur.execute(
        "INSERT INTO bookings (user_id, user_name, username, phone, service_name, date, time, duration, end_time) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (message.from_user.id, message.from_user.full_name, message.from_user.username, contact_info, data["service_name"], data["date"], data["time"], duration, end_time)
    )
    booking_id = cur.lastrowid
    conn.commit()
    conn.close()

    await state.clear()
    is_admin = (message.from_user.id in ADMIN_IDS)

    # Ответ клиенту
    await message.answer(
        f"✅ <b>Вы успешно записаны!</b>\n\n"
        f"🔹 Услуга: {data['service_name']}\n"
        f"📅 Дата: {data['date']}\n"
        f"⏰ Время: {data['time']}–{end_time} ({duration} мин)\n"
        f"📞 Контакт: {contact_info}",
        parse_mode="HTML",
        reply_markup=main_menu(is_admin)
    )

    await notify_admins(
        f"🔔 <b>Новая запись #{booking_id}!</b>\n\n"
        f"🔹 Услуга: {data['service_name']}\n"
        f"📅 Дата: {data['date']} в {data['time']}–{end_time} ({duration} мин)\n"
        f"👤 Клиент: {contact_info} (@{message.from_user.username or 'без_ника'})",
        parse_mode="HTML",
        reply_markup=booking_actions(booking_id, message.from_user.id, message.from_user.username),
    )

    await send_reminders()

# --- МОИ ЗАПИСИ И ОТМЕНА ---
@dp.message(F.text == "📋 Мои записи")
async def my_bookings(message: types.Message):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, service_name, date, time, duration, end_time FROM bookings WHERE user_id = ?", (message.from_user.id,))
    rows = cur.fetchall()
    conn.close()

    if not rows:
        return await message.answer("У вас пока нет активных записей.")

    for b_id, srv, date, time, duration, end_time in rows:
        kb = InlineKeyboardBuilder()
        kb.button(text="❌ Отменить запись", callback_data=f"cancel_{b_id}")
        finish = end_time or format_hm(parse_hm(time) + timedelta(minutes=duration or 60))
        await message.answer(
            f"🔹 <b>{srv}</b>\n📅 {date} в {time}–{finish} ({duration or 60} мин)",
            parse_mode="HTML",
            reply_markup=kb.as_markup()
        )

@dp.callback_query(F.data.startswith("cancel_"))
async def cancel_booking(callback: types.CallbackQuery):
    b_id = int(callback.data.split("_")[1])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT user_id, service_name, date, time, phone, username FROM bookings WHERE id = ?", (b_id,))
    row = cur.fetchone()

    if not row:
        conn.close()
        return await callback.answer("Запись уже удалена.", show_alert=True)

    cur.execute("DELETE FROM bookings WHERE id = ?", (b_id,))
    conn.commit()
    conn.close()

    await callback.message.edit_text(f"❌ Запись отменена ({row[1]} — {row[2]} в {row[3]}).")
    await callback.answer()

    # Если отменил клиент — сообщаем мастерам, и наоборот
    if callback.from_user.id not in ADMIN_IDS:
        kb = InlineKeyboardBuilder()
        add_client_contact_buttons(kb, row[0], row[5] if len(row) > 5 else None)
        await notify_admins(
            f"⚠️ Клиент ({row[4]}) отменил запись на {row[2]} в {row[3]} ({row[1]}).",
            reply_markup=kb.as_markup(),
        )
    else:
        try:
            await bot.send_message(row[0], f"⚠️ Мастер отменил вашу запись на {row[2]} в {row[3]} ({row[1]}).")
        except Exception:
            pass
        await notify_admins(
            f"⚠️ Запись отменена: {row[1]}, {row[2]} в {row[3]} ({row[4]}).",
            skip_id=callback.from_user.id,
        )

# --- АДМИНКА МАСТЕРА ---
def admin_markup():
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Актуальные записи", callback_data="adm_list")
    kb.button(text="🗂 Прошлые записи", callback_data="adm_past")
    kb.button(text="➕ Добавить услугу", callback_data="adm_add_srv")
    kb.button(text="✏️ Изменить услугу", callback_data="adm_edit_srv")
    kb.button(text="🗑 Удалить услугу", callback_data="adm_del_srv")
    kb.button(text="🚫 Закрыть день / окно", callback_data="adm_block")
    kb.button(text="🔓 Открыть закрытое", callback_data="adm_unblock")
    kb.button(text="📣 Рассылка", callback_data="adm_mail")
    kb.adjust(1)
    return kb.as_markup()

@dp.message(F.text == "🛠 Админка")
async def admin_panel(message: types.Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    await message.answer("Панель управления мастера:", reply_markup=admin_markup())

@dp.callback_query(F.data == "back_admin")
async def back_admin(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("Недостаточно прав.", show_alert=True)
    await state.clear()
    await callback.message.edit_text("Панель управления мастера:", reply_markup=admin_markup())
    await callback.answer()

def split_bookings(rows, now=None):
    now = now or now_local()
    actual, past = [], []
    for row in rows:
        _, date_str, time_str, end_time, duration = row[:5]
        finish = booking_finish(date_str, time_str, end_time, duration)
        if finish <= now:
            past.append(row)
        else:
            actual.append(row)
    actual.sort(key=lambda row: booking_start(row[1], row[2]))
    past.sort(key=lambda row: booking_start(row[1], row[2]), reverse=True)
    return actual, past

def booking_card(row):
    _, date_str, time_str, end_time, duration, service, phone = row[:7]
    username = row[8] if len(row) > 8 else None
    finish = end_time or format_hm(parse_hm(time_str) + timedelta(minutes=duration or 60))
    nick = f" (@{username})" if username else ""
    return (
        f"🔹 <b>{service}</b>\n"
        f"📅 {date_str} в {time_str}–{finish} ({duration or 60} мин)\n"
        f"👤 {phone}{nick}"
    )

def load_bookings():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT id, date, time, end_time, duration, service_name, phone, user_id, username FROM bookings"
    )
    rows = cur.fetchall()
    conn.close()
    return rows

@dp.callback_query(F.data == "adm_list")
async def adm_list_bookings(callback: types.CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("Недостаточно прав.", show_alert=True)
    actual, _past = split_bookings(load_bookings())
    if not actual:
        await callback.message.edit_text("Актуальных записей нет.", reply_markup=back_only("back_admin"))
        return await callback.answer()
    await callback.message.edit_text(
        f"📅 <b>Актуальные записи:</b> {len(actual)}",
        parse_mode="HTML",
        reply_markup=back_only("back_admin")
    )
    for row in actual:
        await callback.message.answer(
            booking_card(row),
            parse_mode="HTML",
            reply_markup=booking_actions(row[0], row[7], row[8]),
        )
    await callback.answer()

@dp.callback_query(F.data == "adm_past")
async def adm_past_bookings(callback: types.CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("Недостаточно прав.", show_alert=True)
    _actual, past = split_bookings(load_bookings())
    if not past:
        await callback.message.edit_text("Прошлых записей пока нет.", reply_markup=back_only("back_admin"))
        return await callback.answer()
    text = f"🗂 <b>Прошлые записи:</b> {len(past)}\n\n"
    lines = [booking_card(row) for row in past]
    body = text + "\n\n".join(lines)
    if len(body) <= 4000:
        await callback.message.edit_text(body, parse_mode="HTML", reply_markup=back_only("back_admin"))
    else:
        await callback.message.edit_text(
            text + "\n\n".join(lines[:15]) + "\n\n… показаны 15 последних.",
            parse_mode="HTML",
            reply_markup=back_only("back_admin")
        )
    await callback.answer()

@dp.callback_query(F.data == "adm_add_srv")
async def adm_add_srv_start(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(AdminState.adding_service)
    await callback.message.edit_text(
        "Напишите услугу как угодно, одним сообщением.\n"
        "Это может быть просто название, описание или цена — без жёсткого шаблона.\n\n"
        "Длительность по умолчанию 60 минут. Если нужно другое время, допишите его в конце:\n"
        "<i>Маникюр с покрытием, 1800 ₽ - 90</i>",
        parse_mode="HTML",
        reply_markup=back_only("back_admin")
    )

@dp.message(AdminState.adding_service)
async def adm_add_srv_save(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip():
        return await message.answer("Напишите текст услуги.")
    name, price, duration = parse_service_input(message.text)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("INSERT INTO services (name, price, duration) VALUES (?, ?, ?)", (name, price, duration))
    conn.commit()
    conn.close()
    await state.clear()
    await message.answer(
        f"✅ Услуга добавлена: {service_caption(name, price)} ({duration} мин)",
        reply_markup=main_menu(True)
    )

@dp.callback_query(F.data == "adm_edit_srv")
async def adm_edit_srv_list(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("Недостаточно прав.", show_alert=True)
    await state.clear()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, name, price FROM services")
    rows = cur.fetchall()
    conn.close()
    if not rows:
        await callback.message.edit_text("Список услуг пуст.", reply_markup=back_only("back_admin"))
        return await callback.answer()
    kb = InlineKeyboardBuilder()
    for s_id, name, price in rows:
        kb.button(text=clip_button(service_caption(name, price)), callback_data=f"editsrv_{s_id}")
    await callback.message.edit_text(
        "Выберите услугу, которую нужно изменить:",
        reply_markup=with_back(kb, "back_admin", 1)
    )
    await callback.answer()

@dp.callback_query(F.data.startswith("editsrv_"))
async def adm_edit_srv_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("Недостаточно прав.", show_alert=True)
    service_id = int(callback.data.split("_", 1)[1])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT name, price, duration FROM services WHERE id = ?", (service_id,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return await callback.answer("Услуга уже удалена.", show_alert=True)
    await state.set_state(AdminState.editing_service)
    await state.update_data(service_id=service_id, duration=row[2] or 60)
    await callback.message.edit_text(
        f"Сейчас: <b>{service_caption(row[0], row[1])}</b>\n\n"
        "Пришлите новый текст как угодно — название, описание или цену.\n"
        "Длительность по умолчанию 60 минут. Если нужно другое время, допишите минуты в конце:\n"
        "<i>Новый текст услуги - 120</i>",
        parse_mode="HTML",
        reply_markup=back_only("adm_edit_srv")
    )
    await callback.answer()

@dp.message(AdminState.editing_service)
async def adm_edit_srv_save(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    if not message.text or not message.text.strip():
        return await message.answer("Напишите новый текст услуги.")
    data = await state.get_data()
    text = message.text.strip()
    name, price, duration = parse_service_input(text)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "UPDATE services SET name = ?, price = ?, duration = ? WHERE id = ?",
        (name, price, duration, data["service_id"])
    )
    conn.commit()
    conn.close()
    await state.clear()
    await message.answer(
        f"✅ Услуга обновлена: {service_caption(name, price)} ({duration} мин)",
        reply_markup=main_menu(True)
    )

@dp.callback_query(F.data == "adm_del_srv")
async def adm_del_srv_list(callback: types.CallbackQuery):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, name, price, duration FROM services")
    rows = cur.fetchall()
    conn.close()

    kb = InlineKeyboardBuilder()
    for s_id, name, price, duration in rows:
        kb.button(text=clip_button(f"❌ {service_caption(name, price)}"), callback_data=f"delsrv_{s_id}")
    await callback.message.edit_text(
        "Нажмите на услугу, чтобы удалить её:",
        reply_markup=with_back(kb, "back_admin", 1) if rows else back_only("back_admin")
    )

@dp.callback_query(F.data.startswith("delsrv_"))
async def adm_del_srv_confirm(callback: types.CallbackQuery):
    s_id = int(callback.data.split("_")[1])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM services WHERE id = ?", (s_id,))
    conn.commit()
    conn.close()
    await callback.message.edit_text("🗑 Услуга удалена.", reply_markup=back_only("back_admin"))

def admin_only(callback: types.CallbackQuery):
    return callback.from_user.id in ADMIN_IDS

def is_whole_day(time_str):
    return not time_str or time_str.strip().upper() == "ALL"

def blocked_label(date_str, time_str):
    if is_whole_day(time_str):
        return f"📅 {date_str} — выбрать время"
    return f"🔓 {date_str} {time_str.strip()}"

def unblock_keyboard(rows):
    kb = InlineKeyboardBuilder()
    for slot_id, date_str, time_str in rows:
        if is_whole_day(time_str):
            kb.button(text=blocked_label(date_str, time_str), callback_data=f"openday_{slot_id}")
        else:
            kb.button(text=blocked_label(date_str, time_str), callback_data=f"unblk_{slot_id}")
    return with_back(kb, "back_admin", 1)

def open_day_keyboard(slot_id):
    kb = InlineKeyboardBuilder()
    for slot in all_start_slots():
        kb.button(text=slot, callback_data=f"openh_{slot_id}_{slot}")
    kb.adjust(3)
    kb.row(types.InlineKeyboardButton(text="🔓 Открыть весь день", callback_data=f"unblk_{slot_id}"))
    return with_back(kb, "adm_unblock")

def block_date_keyboard(date_str, slots):
    kb = InlineKeyboardBuilder()
    kb.button(text="🚫 Закрыть весь день", callback_data=f"blkall_{date_str}")
    for slot in slots:
        kb.button(text=slot, callback_data=f"blkt_{date_str}_{slot}")
    return with_back(kb, "adm_block", 1, 3)

# --- ЗАКРЫТИЕ ДНЕЙ И ОКОН ---
@dp.callback_query(F.data == "adm_block")
async def adm_block(callback: types.CallbackQuery):
    if not admin_only(callback):
        return await callback.answer("Недостаточно прав.", show_alert=True)
    kb = InlineKeyboardBuilder()
    today = now_local()
    for i in range(14):
        day = today + timedelta(days=i)
        date_str = day.strftime("%d.%m.%Y")
        kb.button(
            text=f"{day.strftime('%d.%m')} ({DAYS_RU[day.weekday()]})",
            callback_data=f"blkd_{date_str}"
        )
    await callback.message.edit_text(
        "Выберите дату, которую нужно закрыть:",
        reply_markup=with_back(kb, "back_admin", 2)
    )
    await callback.answer()

@dp.callback_query(F.data.startswith("blkd_"))
async def adm_block_date(callback: types.CallbackQuery):
    if not admin_only(callback):
        return await callback.answer("Недостаточно прав.", show_alert=True)
    date_str = callback.data.split("_", 1)[1]
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if is_day_blocked(cur, date_str):
        conn.close()
        await callback.answer()
        return await callback.message.edit_text(
            f"{date_str} уже закрыт целиком.",
            reply_markup=back_only("adm_block")
        )
    slots = closable_slots(cur, date_str)
    conn.close()
    text = f"Дата: <b>{date_str}</b>\nЗакройте весь день или выберите свободное окно."
    if not slots:
        text += "\nСвободных окон нет — можно закрыть только весь день."
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=block_date_keyboard(date_str, slots))
    await callback.answer()

@dp.callback_query(F.data.startswith("blkall_"))
async def adm_block_day(callback: types.CallbackQuery):
    if not admin_only(callback):
        return await callback.answer("Недостаточно прав.", show_alert=True)
    date_str = callback.data.split("_", 1)[1]
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM blocked_slots WHERE date = ?", (date_str,))
    cur.execute("INSERT INTO blocked_slots (date, time) VALUES (?, 'ALL')", (date_str,))
    conn.commit()
    conn.close()
    await callback.message.edit_text(
        f"🚫 {date_str} закрыт целиком. Новые записи на этот день недоступны.",
        reply_markup=back_only("adm_block")
    )
    await callback.answer("День закрыт")

@dp.callback_query(F.data.startswith("blkt_"))
async def adm_block_slot(callback: types.CallbackQuery):
    if not admin_only(callback):
        return await callback.answer("Недостаточно прав.", show_alert=True)
    _, date_str, time_str = callback.data.split("_", 2)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    if is_day_blocked(cur, date_str):
        conn.close()
        await callback.answer("Этот день уже закрыт целиком.", show_alert=True)
        return
    cur.execute(
        "SELECT 1 FROM blocked_slots WHERE date = ? AND time = ?",
        (date_str, time_str)
    )
    if not cur.fetchone():
        cur.execute(
            "INSERT INTO blocked_slots (date, time) VALUES (?, ?)",
            (date_str, time_str)
        )
        conn.commit()
    slots = closable_slots(cur, date_str)
    conn.close()
    text = f"Дата: <b>{date_str}</b>\nОкно {time_str} закрыто. Можно закрыть ещё или весь день."
    if not slots:
        text = f"Дата: <b>{date_str}</b>\nОкно {time_str} закрыто. Свободных окон больше нет."
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=block_date_keyboard(date_str, slots))
    await callback.answer("Окно закрыто")

@dp.callback_query(F.data == "adm_unblock")
async def adm_unblock(callback: types.CallbackQuery):
    if not admin_only(callback):
        return await callback.answer("Недостаточно прав.", show_alert=True)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, date, time FROM blocked_slots ORDER BY date, time")
    rows = cur.fetchall()
    conn.close()
    if not rows:
        await callback.message.edit_text("Закрытых дней и окон нет.", reply_markup=back_only("back_admin"))
        return await callback.answer()
    await callback.message.edit_text(
        "Закрытый день откройте по одному времени. Отдельное окно открывается сразу.",
        reply_markup=unblock_keyboard(rows)
    )
    await callback.answer()

@dp.callback_query(F.data.startswith("openday_"))
async def adm_open_day_pick(callback: types.CallbackQuery):
    if not admin_only(callback):
        return await callback.answer("Недостаточно прав.", show_alert=True)
    slot_id = int(callback.data.split("_", 1)[1])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT date, time FROM blocked_slots WHERE id = ?", (slot_id,))
    row = cur.fetchone()
    conn.close()
    if not row or not is_whole_day(row[1]):
        await callback.answer("Этот день уже открыт по часам.", show_alert=True)
        return
    await callback.message.edit_text(
        f"<b>{row[0]}</b> закрыт целиком.\nВыберите время, которое нужно открыть.",
        parse_mode="HTML",
        reply_markup=open_day_keyboard(slot_id)
    )
    await callback.answer()

@dp.callback_query(F.data.startswith("openh_"))
async def adm_open_one_hour(callback: types.CallbackQuery):
    if not admin_only(callback):
        return await callback.answer("Недостаточно прав.", show_alert=True)
    _, slot_id_text, time_str = callback.data.split("_", 2)
    slot_id = int(slot_id_text)
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT date, time FROM blocked_slots WHERE id = ?", (slot_id,))
    row = cur.fetchone()
    if not row or not is_whole_day(row[1]):
        conn.close()
        await callback.answer("Сначала выберите день заново.", show_alert=True)
        return
    date_str = row[0]
    cur.execute("DELETE FROM blocked_slots WHERE date = ?", (date_str,))
    for slot in all_start_slots():
        if slot != time_str:
            cur.execute("INSERT INTO blocked_slots (date, time) VALUES (?, ?)", (date_str, slot))
    conn.commit()
    cur.execute("SELECT id, date, time FROM blocked_slots ORDER BY date, time")
    rows = cur.fetchall()
    conn.close()
    await callback.message.edit_text(
        f"🔓 {date_str} в {time_str} снова открыто для записи.\nОстальные часы этого дня закрыты.",
        reply_markup=unblock_keyboard(rows)
    )
    await callback.answer("Окно открыто")

@dp.callback_query(F.data.startswith("unblk_"))
async def adm_unblock_one(callback: types.CallbackQuery):
    if not admin_only(callback):
        return await callback.answer("Недостаточно прав.", show_alert=True)
    slot_id = int(callback.data.split("_", 1)[1])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("DELETE FROM blocked_slots WHERE id = ?", (slot_id,))
    conn.commit()
    cur.execute("SELECT id, date, time FROM blocked_slots ORDER BY date, time")
    rows = cur.fetchall()
    conn.close()
    if not rows:
        await callback.message.edit_text(
            "Всё закрытое снова открыто для записи.",
            reply_markup=back_only("back_admin")
        )
        return await callback.answer("Открыто")
    await callback.message.edit_text(
        "Нажмите, чтобы снова открыть запись:",
        reply_markup=unblock_keyboard(rows)
    )
    await callback.answer("Открыто")

def broadcast_user_ids(mode):
    now = now_local()
    chosen = []
    seen = set()
    for row in load_bookings():
        user_id = row[7]
        if not user_id or user_id in seen:
            continue
        if mode == "future":
            _, date_str, time_str, end_time, duration = row[:5]
            finish = booking_finish(date_str, time_str, end_time, duration)
            if finish <= now:
                continue
        seen.add(user_id)
        chosen.append(user_id)
    return chosen

@dp.callback_query(F.data == "adm_mail")
async def adm_mail(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("Недостаточно прав.", show_alert=True)
    await state.clear()
    future_count = len(broadcast_user_ids("future"))
    all_count = len(broadcast_user_ids("all"))
    kb = InlineKeyboardBuilder()
    kb.button(text=f"📅 На будущее ({future_count})", callback_data="mail_future")
    kb.button(text=f"👥 Все клиенты ({all_count})", callback_data="mail_all")
    kb.adjust(1)
    await callback.message.edit_text(
        "Кому отправить сообщение?\n\n"
        "«На будущее» — только те, у кого визит ещё не закончился.\n"
        "«Все клиенты» — все, кто когда-либо записывался.",
        reply_markup=with_back(kb, "back_admin")
    )
    await callback.answer()

@dp.callback_query(F.data.startswith("wuser_"))
async def adm_write_client_start(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("Недостаточно прав.", show_alert=True)
    user_id = int(callback.data.split("_", 1)[1])
    await state.set_state(AdminState.writing_client)
    await state.update_data(client_id=user_id)
    await callback.message.answer(
        "Напишите текст одним сообщением. Бот сам отправит его клиенту.",
        reply_markup=back_only("back_admin"),
    )
    await callback.answer()

@dp.message(AdminState.writing_client)
async def adm_write_client_send(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    if not message.text or not message.text.strip():
        return await message.answer("Пришлите текст сообщения.")
    data = await state.get_data()
    client_id = data.get("client_id")
    await state.clear()
    if not client_id:
        return await message.answer("Клиент не выбран.", reply_markup=admin_markup())
    try:
        await bot.send_message(
            client_id,
            f"{message.text.strip()}\n\n"
            "Можно ответить кнопкой ниже или просто следующим сообщением.",
            reply_markup=client_reply_markup(),
        )
        mark_reply_wait(client_id)
    except Exception:
        logging.exception("Не удалось написать клиенту %s", client_id)
        return await message.answer(
            "Бот не смог отправить сообщение. Клиент ещё не нажимал Start или заблокировал бота.",
            reply_markup=admin_markup(),
        )
    await message.answer("Бот отправил сообщение клиенту.", reply_markup=admin_markup())

@dp.callback_query(F.data.in_({"mail_future", "mail_all"}))
async def adm_mail_choose(callback: types.CallbackQuery, state: FSMContext):
    if callback.from_user.id not in ADMIN_IDS:
        return await callback.answer("Недостаточно прав.", show_alert=True)
    mode = "future" if callback.data == "mail_future" else "all"
    user_ids = broadcast_user_ids(mode)
    if not user_ids:
        await callback.answer("В этом списке никого нет.", show_alert=True)
        return
    title = "записанным на будущее" if mode == "future" else "всем клиентам"
    await state.set_state(AdminState.mailing_text)
    await state.update_data(mail_ids=user_ids, mail_title=title)
    await callback.message.edit_text(
        f"Рассылка {title}: {len(user_ids)} чел.\n\n"
        "Напишите текст одним сообщением. Его получат только эти люди.",
        reply_markup=back_only("back_admin")
    )
    await callback.answer()

@dp.message(AdminState.mailing_text)
async def adm_mail_send(message: types.Message, state: FSMContext):
    if message.from_user.id not in ADMIN_IDS:
        return
    if not message.text or not message.text.strip():
        return await message.answer("Пришлите текст сообщения.")
    data = await state.get_data()
    user_ids = data.get("mail_ids") or []
    title = data.get("mail_title") or "клиентам"
    await state.clear()
    if not user_ids:
        return await message.answer("Список получателей пуст.", reply_markup=main_menu(True))
    await message.answer(f"Отправляю {title}: {len(user_ids)} чел.")
    sent = 0
    failed = 0
    for user_id in user_ids:
        try:
            await bot.send_message(user_id, message.text.strip())
            sent += 1
        except Exception:
            logging.exception("Не удалось отправить рассылку пользователю %s", user_id)
            failed += 1
        await asyncio.sleep(0.05)
    await message.answer(
        f"Рассылка готова.\nДоставлено: {sent}\nНе дошло: {failed}",
        reply_markup=admin_markup()
    )

# --- НАПОМИНАНИЯ ---
@dp.callback_query(F.data.startswith("confirm_"))
async def confirm_visit(callback: types.CallbackQuery):
    booking_id = int(callback.data.split("_", 1)[1])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT user_id, service_name, date, time, phone, user_name, username FROM bookings WHERE id = ?",
        (booking_id,)
    )
    row = cur.fetchone()
    conn.close()
    if not row:
        return await callback.answer("Запись уже удалена.", show_alert=True)
    user_id, service, date_str, time_str, phone, user_name, username = row
    if callback.from_user.id != user_id:
        return await callback.answer("Подтвердить визит может только клиент.", show_alert=True)

    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отменить запись", callback_data=f"cancel_{booking_id}")
    await callback.message.edit_text(
        f"✅ Вы подтвердили визит: {service}, {date_str} в {time_str}.",
        reply_markup=kb.as_markup()
    )
    await notify_admins(
        f"✅ Клиент подтвердил визит.\n\n"
        f"🔹 {service}\n"
        f"📅 {date_str} в {time_str}\n"
        f"👤 {user_name or 'клиент'} ({phone})",
        reply_markup=booking_actions(booking_id, user_id, username),
    )
    await callback.answer("Мастер получил подтверждение")

@dp.callback_query(F.data.startswith("yes24_"))
async def confirm_visit_24h(callback: types.CallbackQuery):
    booking_id = int(callback.data.split("_", 1)[1])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT user_id, service_name, date, time, phone, user_name, username FROM bookings WHERE id = ?",
        (booking_id,)
    )
    row = cur.fetchone()
    conn.close()
    if not row:
        return await callback.answer("Запись уже удалена.", show_alert=True)
    user_id, service, date_str, time_str, phone, user_name, username = row
    if callback.from_user.id != user_id:
        return await callback.answer("Подтвердить визит может только клиент.", show_alert=True)

    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отменить запись", callback_data=f"cancel_{booking_id}")
    await callback.message.edit_text("Отлично, ждём вас завтра!", reply_markup=kb.as_markup())
    await notify_admins(
        f"✅ Клиент подтвердил завтрашнюю запись.\n\n"
        f"🔹 {service}\n"
        f"📅 {date_str} в {time_str}\n"
        f"👤 {user_name or 'клиент'} ({phone})",
        reply_markup=booking_actions(booking_id, user_id, username),
    )
    await callback.answer("Мастер получил подтверждение")

async def send_reminders_24h():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "SELECT id, user_id, service_name, date, time FROM bookings WHERE reminded_24h = 0 OR reminded_24h IS NULL"
    )
    rows = cur.fetchall()
    conn.close()

    now = now_local()
    for booking_id, user_id, service, date_str, time_str in rows:
        try:
            if not reminder_24h_is_due(date_str, time_str, now):
                continue
        except ValueError:
            continue
        kb = InlineKeyboardBuilder()
        kb.button(text="✅ Подтверждаю", callback_data=f"yes24_{booking_id}")
        kb.button(text="❌ Отменить запись", callback_data=f"cancel_{booking_id}")
        kb.adjust(2)
        try:
            await asyncio.wait_for(
                bot.send_message(
                    user_id,
                    f"⏰ Напоминаем! Завтра в {time_str} у вас запись на {service}. Подтвердите, пожалуйста, визит!",
                    reply_markup=kb.as_markup()
                ),
                timeout=20,
            )
        except Exception:
            logging.exception("Не удалось отправить суточное напоминание по записи %s", booking_id)
            continue
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE bookings SET reminded_24h = 1 WHERE id = ?", (booking_id,))
        conn.commit()
        conn.close()

async def send_reminders():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, user_id, service_name, date, time FROM bookings WHERE reminded = 0")
    rows = cur.fetchall()
    conn.close()

    now = now_local()
    for booking_id, user_id, service, date_str, time_str in rows:
        try:
            if not reminder_is_due(date_str, time_str, now):
                continue
        except ValueError:
            continue
        kb = InlineKeyboardBuilder()
        kb.button(text="✅ Буду", callback_data=f"confirm_{booking_id}")
        kb.button(text="❌ Отменить запись", callback_data=f"cancel_{booking_id}")
        kb.adjust(2)
        try:
            await asyncio.wait_for(
                bot.send_message(
                    user_id,
                    f"⏰ Напоминаем! Вы записаны сегодня на {service} в {time_str}. Ждём вас!",
                    reply_markup=kb.as_markup()
                ),
                timeout=20,
            )
            logging.info("Напоминание отправлено: запись %s на %s %s", booking_id, date_str, time_str)
        except Exception:
            logging.exception("Не удалось отправить напоминание по записи %s", booking_id)
            continue
        conn = sqlite3.connect(DB_PATH)
        conn.execute("UPDATE bookings SET reminded = 1 WHERE id = ?", (booking_id,))
        conn.commit()
        conn.close()

async def deliver_client_reply(message: types.Message, state: FSMContext):
    await state.clear()
    clear_reply_wait(message.from_user.id)
    name = message.from_user.full_name or "клиент"
    nick = f" (@{message.from_user.username})" if message.from_user.username else ""
    kb = InlineKeyboardBuilder()
    add_client_contact_buttons(kb, message.from_user.id, message.from_user.username)
    await notify_admins(
        f"💬 Ответ клиента {name}{nick}:\n\n{message.text.strip()}",
        reply_markup=kb.as_markup(),
    )
    await message.answer("Ответ отправлен.")

@dp.callback_query(F.data == "reply_master")
async def client_reply_start(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(ClientState.reply_to_master)
    mark_reply_wait(callback.from_user.id)
    await callback.answer()
    await bot.send_message(callback.from_user.id, "Напишите ответ одним сообщением.")

@dp.message(ClientState.reply_to_master)
async def client_reply_send(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip():
        return await message.answer("Напишите ответ текстом.")
    await deliver_client_reply(message, state)

@dp.message(F.reply_to_message.text.contains("Можно ответить кнопкой ниже"), F.text)
async def client_reply_on_message(message: types.Message, state: FSMContext):
    await deliver_client_reply(message, state)

@dp.message(F.text)
async def client_reply_from_wait(message: types.Message, state: FSMContext):
    if not message.text or not message.text.strip():
        raise SkipHandler()
    if not take_reply_wait(message.from_user.id):
        raise SkipHandler()
    await deliver_client_reply(message, state)

@dp.callback_query()
async def stale_callback(callback: types.CallbackQuery):
    await callback.answer(
        "Это меню уже неактивно. Нажмите /start или «📅 Записаться».",
        show_alert=True
    )

@dp.message()
async def fallback_message(message: types.Message):
    is_admin = message.from_user.id in ADMIN_IDS
    await message.answer(
        "Нажмите /start или выберите действие в меню ниже.",
        reply_markup=main_menu(is_admin)
    )

# --- ЗАПУСК ---
async def reminder_loop():
    while True:
        try:
            await send_reminders()
            await send_reminders_24h()
        except Exception:
            logging.exception("Ошибка проверки напоминаний")
        await asyncio.sleep(60)

async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("В .env не задан BOT_TOKEN")
    init_db()
    loop_task = asyncio.create_task(reminder_loop())
    print("Бот запущен!")
    try:
        await dp.start_polling(bot)
    finally:
        loop_task.cancel()

if __name__ == "__main__":
    asyncio.run(main())