import os
import logging
import functools
import re
import time
import asyncio
import hmac
import inspect
import sqlite3
import threading
import traceback
import concurrent.futures

import requests
from flask import Flask, request, jsonify, abort
from maxrubika import Bot

app = Flask(__name__)

# ========== تنظیمات ==========
TOKEN = os.environ.get("RUBIKA_BOT_TOKEN")
KEY = os.environ.get("WEBHOOK_KEY", "mysecretkey123")  # حتما عوضش کنید
AI_KEY = os.environ.get("AI_KEY", "")
AI_MODEL = os.environ.get("AI_MODEL", "gpt-6.2-sol")
BASE_URL = "https://hooshyar-bot.subatlas.site"
WEBHOOK_URL = f"{BASE_URL}/webhook"
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db")
BOT_USERNAME = "@HooshyarSmart_bot"
OWNER = os.environ.get("OWNER_CHAT_ID", "")  # آیدی پیوی سازنده (با /myid)

bot = Bot(TOKEN)
LINK_RE = re.compile(r"(https?://|www\.|rubika\.ir/|t\.me/|\b[\w-]+\.(com|ir|net|org|me|io)\b)", re.I)

# ========== ثبت خطا (در /debug/کلید دیده می‌شود) ==========
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "debug.log")

def note(text):
    for secret in (TOKEN, AI_KEY, KEY):
        if secret:
            text = text.replace(secret, "***")
    try:
        big = os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 200_000
        with open(LOG_PATH, "w" if big else "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {text}\n")
    except Exception:
        pass

class NoteHandler(logging.Handler):
    def emit(self, record):
        note(self.format(record))

_handler = NoteHandler(logging.WARNING)
logging.getLogger().addHandler(_handler)

def logged(func):
    @functools.wraps(func)
    async def wrapper(*args):
        note(f"RUN {func.__name__}")
        try:
            return await func(*args)
        except Exception:
            note(traceback.format_exc())
    return wrapper

# ========== دکمه‌ها ==========
B_AI, B_HELP, B_SUB = "🤖 هوش مصنوعی", "📚 راهنما", "💎 خرید اشتراک"
B_MANAGE, B_POLL, B_CONTENT, B_CHAT = "🛡 مدیریت گروه", "🗳 نظرسنجی", "📝 محتوای خودکار", "💬 گفتگوی گروهی"
B_BACK = "🔙 بازگشت"
B_CONTACT, B_STATS = "🎫 تیکت پشتیبانی", "📈 آمار ربات"
B_LINK_ON, B_LINK_OFF = "🔗 روشن کردن ضدلینک", "🔓 خاموش کردن ضدلینک"
B_WARN, B_WARNS, B_RESET = "⚠️ اخطار", "📊 تعداد اخطار", "♻️ پاک کردن اخطار"
B_BAN, B_UNBAN = "⛔️ مسدود کردن", "✅ رفع مسدودی"
B_NEWPOLL = "➕ ساخت نظرسنجی"
B_TOPIC, B_AUTO_ON, B_AUTO_OFF = "📌 تنظیم موضوع", "▶️ شروع ارسال خودکار", "⏹ توقف ارسال خودکار"
B_NOW, B_STATUS = "⚡️ ارسال همین حالا", "ℹ️ وضعیت"
B_TALK_ON, B_TALK_OFF = "🗣 فعال کردن گفتگو", "🤐 غیرفعال کردن گفتگو"

MAIN = [[B_AI, B_HELP], [B_MANAGE, B_POLL], [B_CONTENT, B_CHAT], [B_SUB, B_CONTACT]]
MENUS = {
    B_MANAGE: [[B_LINK_ON, B_LINK_OFF], [B_WARN, B_WARNS], [B_RESET], [B_BAN, B_UNBAN], [B_BACK]],
    B_POLL: [[B_NEWPOLL], [B_BACK]],
    B_CONTENT: [[B_TOPIC], [B_AUTO_ON, B_AUTO_OFF], [B_NOW, B_STATUS], [B_BACK]],
    B_CHAT: [[B_TALK_ON, B_TALK_OFF], [B_BACK]],
}
ALL_BUTTONS = {b for m in [MAIN, *MENUS.values()] for row in m for b in row} | {B_STATS}
GROUP_ONLY = {B_MANAGE, B_CONTENT, B_CHAT} | {b for k in (B_MANAGE, B_CONTENT, B_CHAT) for row in MENUS[k] for b in row} - {B_BACK}
ADMIN_ONLY = GROUP_ONLY
PREMIUM = (GROUP_ONLY | {B_NEWPOLL}) - {B_MANAGE, B_CONTENT, B_CHAT, B_LINK_OFF, B_AUTO_OFF, B_TALK_OFF, B_UNBAN}

def keypad(rows):
    return {"rows": [{"buttons": [{"id": b, "type": "Simple", "button_text": b} for b in r]} for r in rows]}

# ========== ابزارها ==========
_loop = None
_loop_lock = threading.Lock()
_rl = {}
_rl_lock = threading.Lock()
_history = {}
_last_talk = {}

def get_loop():
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True).start()
        return _loop

def g(obj, *names):
    for n in names:
        v = obj.get(n) if isinstance(obj, dict) else getattr(obj, n, None)
        if v is not None:
            return v
    return None

def get_chat_id(e): return str(g(e, "chat_id", "object_guid"))
def get_sender_id(e): return str(g(e, "sender_id", "sender_guid", "user_id"))
def get_text(e): return g(e, "text", "message_text") or ""
def get_msg_id(e): return g(e, "message_id", "msg_id")
def is_group(c): return c.startswith("g0")
def is_private(c): return c.startswith("b0")

async def call(result):
    if inspect.isawaitable(result):
        return await result
    return result

# ========== دیتابیس ==========
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS chats(chat_id TEXT PRIMARY KEY, first_seen REAL, last_seen REAL)",
    "CREATE TABLE IF NOT EXISTS members(user_id TEXT PRIMARY KEY)",
    "CREATE TABLE IF NOT EXISTS support(msg_id TEXT PRIMARY KEY, chat_id TEXT)",
    "CREATE TABLE IF NOT EXISTS settings(chat_id TEXT PRIMARY KEY, antilink INTEGER DEFAULT 0, topic TEXT DEFAULT '', autopost INTEGER DEFAULT 0, last_post_time REAL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS groups_sub(chat_id TEXT PRIMARY KEY, join_date REAL, is_paid INTEGER DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS warnings(chat_id TEXT, user_id TEXT, warn_count INTEGER DEFAULT 0, PRIMARY KEY(chat_id, user_id))",
    "CREATE TABLE IF NOT EXISTS talk(chat_id TEXT PRIMARY KEY, enabled INTEGER)",
    "CREATE TABLE IF NOT EXISTS states(chat_id TEXT, user_id TEXT, state TEXT, at REAL, PRIMARY KEY(chat_id, user_id))",
    "CREATE TABLE IF NOT EXISTS msgs(chat_id TEXT, msg_id TEXT, user_id TEXT, at REAL, PRIMARY KEY(chat_id, msg_id))",
)

def sql(query, args=()):
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        with conn:
            cur = conn.execute(query, args)
            return cur.fetchall(), cur.rowcount
    finally:
        conn.close()

for q in SCHEMA:
    sql(q)
# گروه‌هایی که از قبل ثبت شده‌اند هم در آمار بیایند
sql("INSERT OR IGNORE INTO chats SELECT chat_id, join_date, join_date FROM groups_sub")

def one(query, args=()):
    rows = sql(query, args)[0]
    return rows[0] if rows else None

def set_setting(chat_id, column, value):
    # column فقط از داخل کد می‌آید، نه از کاربر
    sql(f"INSERT INTO settings(chat_id, {column}) VALUES(?, ?) ON CONFLICT(chat_id) DO UPDATE SET {column}=excluded.{column}", (chat_id, value))

def set_state(chat_id, user_id, state):
    if state:
        sql("REPLACE INTO states VALUES(?,?,?,?)", (chat_id, user_id, state, time.time()))
    else:
        sql("DELETE FROM states WHERE chat_id=? AND user_id=?", (chat_id, user_id))

def get_state(chat_id, user_id):
    row = one("SELECT state FROM states WHERE chat_id=? AND user_id=? AND at>?", (chat_id, user_id, time.time() - 300))
    return row[0] if row else None

def remember(chat_id, msg_id, user_id):
    if msg_id:
        sql("REPLACE INTO msgs VALUES(?,?,?,?)", (chat_id, str(msg_id), user_id, time.time()))
        sql("DELETE FROM msgs WHERE at<?", (time.time() - 7 * 86400,))

def author_of(chat_id, msg_id):
    row = one("SELECT user_id FROM msgs WHERE chat_id=? AND msg_id=?", (chat_id, str(msg_id)))
    return row[0] if row else None

def check_subscription(chat_id):
    sql("INSERT OR IGNORE INTO groups_sub(chat_id, join_date) VALUES(?,?)", (chat_id, time.time()))
    join_date, is_paid = one("SELECT join_date, is_paid FROM groups_sub WHERE chat_id=?", (chat_id,))
    if is_paid:
        return True, "💎 اشتراک ویژه فعال است."
    if time.time() - join_date < 3 * 86400:
        return True, "🎁 در دوره رایگان ۳ روزه هستید."
    return False, "⚠️ دوره رایگان ۳ روزه به پایان رسیده است."

async def send(chat_id, text, menu=None):
    kwargs = {"chat_keypad": keypad(menu)} if menu else {}
    try:
        res = await call(bot.send_message(chat_id=chat_id, text=text, **kwargs))
    except Exception:
        note(traceback.format_exc())
        if not menu:
            raise
        res = await call(bot.send_message(chat_id=chat_id, text=text))
    mid = g(res, "message_id") or g(g(res, "data") or {}, "message_id")
    remember(chat_id, mid, "BOT")
    return mid

async def is_admin(chat_id, user_id):
    try:
        return bool(await call(bot.member_is_admin(chat_id, user_id)))
    except Exception:
        note(traceback.format_exc())
        return False

# ========== هوش مصنوعی ==========
def ai_allowed(chat_id):
    now = time.time()
    with _rl_lock:
        day = [t for t in _rl.get("__global__", []) if now - t < 86400]
        hour = [t for t in _rl.get(chat_id, []) if now - t < 3600]
        ok = len(day) < 500 and len(hour) < 20
        if ok:
            day.append(now)
            hour.append(now)
        _rl["__global__"], _rl[chat_id] = day, hour
        return ok

def ask_ai(question):
    """در صورت خطا exception می‌دهد تا متن خطا در گروه پست نشود."""
    if not AI_KEY:
        raise RuntimeError("AI_KEY تنظیم نشده")
    r = requests.post(
        "https://api.gapgpt.app/v1/chat/completions",
        headers={"Authorization": f"Bearer {AI_KEY}"},
        json={"model": AI_MODEL, "max_tokens": 500, "temperature": 0.7, "messages": [
            {"role": "system", "content": "تو هوش‌یار هستی، دستیار هوشمند گروه‌ها. کوتاه، مفید، صمیمی و به فارسی روان پاسخ بده."},
            {"role": "user", "content": question}]},
        timeout=25,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"]

async def ai_reply(chat_id, question):
    allowed, msg = check_subscription(chat_id)
    if not allowed:
        return await send(chat_id, msg)
    if not ai_allowed(chat_id):
        return await send(chat_id, "⏳ سقف استفاده پر شده؛ کمی بعد دوباره امتحان کن.")
    try:
        await send(chat_id, await asyncio.to_thread(ask_ai, question))
    except Exception:
        note(traceback.format_exc())
        await send(chat_id, "❌ خطا در دریافت پاسخ.")

# ========== محتوای خودکار ==========
async def publish(chat_id, topic):
    prompt = f"یک پست کوتاه، جذاب و آموزنده با ایموجی به فارسی درباره «{topic}» بنویس."
    await send(chat_id, await asyncio.to_thread(ask_ai, prompt))

def run_autopost():
    now = time.time()
    rows = sql("SELECT chat_id, topic, last_post_time FROM settings WHERE autopost=1 AND topic!='' AND last_post_time<?", (now - 43200,))[0]
    for chat_id, topic, last in rows:
        if not check_subscription(chat_id)[0]:
            continue
        # رزرو نوبت تا پست تکراری ارسال نشود
        if not sql("UPDATE settings SET last_post_time=? WHERE chat_id=? AND last_post_time=?", (now, chat_id, last))[1]:
            continue
        try:
            asyncio.run_coroutine_threadsafe(publish(chat_id, topic), get_loop()).result(timeout=40)
        except Exception:
            note(traceback.format_exc())
            sql("UPDATE settings SET last_post_time=? WHERE chat_id=?", (last, chat_id))

def autopost_worker():
    while True:
        try:
            run_autopost()
        except Exception:
            note(traceback.format_exc())
        time.sleep(600)

# threading.Thread(target=autopost_worker, daemon=True).start()

# ========== عملیات مدیریتی روی کاربر ==========
ACTIONS = {"warn": B_WARN, "warns": B_WARNS, "reset": B_RESET, "ban": B_BAN, "unban": B_UNBAN}

async def user_action(chat_id, action, target):
    if action in ("warn", "ban") and await is_admin(chat_id, target):
        return await send(chat_id, "⛔️ روی ادمین‌ها اعمال نمی‌شود.")
    row = one("SELECT warn_count FROM warnings WHERE chat_id=? AND user_id=?", (chat_id, target))
    count = row[0] if row else 0
    try:
        if action == "warns":
            return await send(chat_id, f"📊 این کاربر {count} اخطار دارد.")
        if action == "warn" and count + 1 < 3:
            sql("REPLACE INTO warnings VALUES(?,?,?)", (chat_id, target, count + 1))
            return await send(chat_id, f"⚠️ اخطار {count + 1}/3 ثبت شد.")
        if action in ("warn", "ban"):
            await call(bot.ban_member(chat_id, target))
        if action == "unban":
            await call(bot.unban_member(chat_id, target))
        sql("DELETE FROM warnings WHERE chat_id=? AND user_id=?", (chat_id, target))
        done = {"warn": "⛔️ کاربر با ۳ اخطار اخراج شد.", "ban": "⛔️ کاربر مسدود شد.",
                "unban": "✅ کاربر آزاد شد.", "reset": "✅ اخطارها پاک شد."}
        await send(chat_id, done[action])
    except Exception:
        note(traceback.format_exc())
        await send(chat_id, "❌ انجام نشد. مطمئن شوید ربات ادمین است.")

# ========== پشتیبانی و آمار ==========
def track(event):
    chat_id, user_id, now = get_chat_id(event), get_sender_id(event), time.time()
    if not chat_id.startswith(("b0", "g0", "c0")):
        return
    sql("INSERT INTO chats VALUES(?,?,?) ON CONFLICT(chat_id) DO UPDATE SET last_seen=excluded.last_seen", (chat_id, now, now))
    if user_id.startswith("u0"):
        sql("INSERT OR IGNORE INTO members VALUES(?)", (user_id,))

async def contact_owner(chat_id, user_id, text):
    if not OWNER:
        return await send(chat_id, "ارتباط با سازنده هنوز فعال نشده است.")
    name = ""
    try:
        res = await call(bot.get_chat(chat_id))
        info = g(res, "chat") or g(g(res, "data") or {}, "chat") or res
        name = " ".join(filter(None, [g(info, "first_name"), g(info, "last_name")]))
        if g(info, "username"):
            name += f" (@{g(info, 'username')})"
    except Exception:
        note(traceback.format_exc())
    try:
        mid = await send(OWNER, f"📨 پیام جدید\n👤 {name or 'نامشخص'}\nآیدی کاربر: {user_id}\nآیدی چت: {chat_id}\n\n{text[:2000]}\n\nبرای پاسخ ریپلای کنید، یا:\n/reply {chat_id} متن پاسخ")
    except Exception:
        note(traceback.format_exc())
        return await send(chat_id, "❌ ارسال نشد؛ بعدا دوباره امتحان کنید.")
    if mid:
        sql("REPLACE INTO support VALUES(?,?)", (str(mid), chat_id))
    await send(chat_id, "✅ پیام شما برای سازنده ارسال شد.")

async def owner_reply(target, text):
    try:
        await send(target, f"📩 پاسخ سازنده:\n\n{text}")
        await send(OWNER, "✅ پاسخ ارسال شد.")
    except Exception:
        note(traceback.format_exc())
        await send(OWNER, "❌ پاسخ ارسال نشد.")

def stats_text():
    week = time.time() - 7 * 86400
    def count(prefix):
        return one("SELECT COUNT(*), COALESCE(SUM(last_seen>?),0) FROM chats WHERE chat_id LIKE ?", (week, prefix + "%"))
    users, groups, channels = count("b0"), count("g0"), count("c0")
    members = one("SELECT COUNT(*) FROM members")[0]
    paid = one("SELECT COUNT(*) FROM groups_sub WHERE is_paid=1 AND chat_id LIKE 'g0%'")[0]
    return (f"📈 آمار ربات (کل / فعال در ۷ روز)\n\n👤 کاربران پیوی: {users[0]} / {users[1]}\n"
            f"👥 گروه‌ها: {groups[0]} / {groups[1]}\n📢 کانال‌ها: {channels[0]} / {channels[1]}\n\n"
            f"🙋 اعضای پیام‌داده: {members}\n💎 گروه‌های دارای اشتراک: {paid}")

# ========== دکمه‌ها ==========
HELP = (
    "📖 راهنما\n\n"
    "🛡 مدیریت گروه: ضدلینک، اخطار، مسدودسازی\n"
    "🗳 نظرسنجی: ساخت مرحله‌ای\n"
    "📝 محتوای خودکار: هر ۱۲ ساعت یک پست\n"
    "💬 گفتگوی گروهی: پاسخ به سوال‌های اعضا\n"
    "🤖 هوش مصنوعی: /ask سوال\n\n"
    "منو: /menu"
)

def menu_for(chat_id):
    return MAIN + [[B_STATS]] if chat_id == OWNER else MAIN

async def press(chat_id, user_id, button):
    set_state(chat_id, user_id, None)
    if button in GROUP_ONLY and not is_group(chat_id):
        return await send(chat_id, "این بخش مخصوص گروه است. ربات را به گروه اضافه و ادمین کنید، سپس در گروه /menu بزنید.")
    if button in ADMIN_ONLY and not await is_admin(chat_id, user_id):
        return await send(chat_id, "⛔️ فقط ادمین‌ها.")
    if button in PREMIUM:
        allowed, msg = check_subscription(chat_id)
        if not allowed:
            return await send(chat_id, msg, MAIN)

    if button in MENUS:
        names = "\n".join(b for row in MENUS[button] for b in row)
        return await send(chat_id, f"{button}\n\nیکی را انتخاب کنید (یا نامش را بنویسید):\n{names}", MENUS[button])
    if button == B_BACK:
        return await send(chat_id, "منوی اصلی 👇", menu_for(chat_id))
    if button == B_HELP:
        return await send(chat_id, HELP, MAIN)
    if button == B_SUB:
        return await send(chat_id, "به زودی لینک درگاه پرداخت اینجا قرار می‌گیرد.")
    if button == B_CONTACT:
        if not is_private(chat_id):
            return await send(chat_id, "برای ارتباط با سازنده، به پیوی ربات پیام بدهید.")
        set_state(chat_id, user_id, "contact")
        return await send(chat_id, "پیام متنی خود را بنویسید (آیدی شما هم برای سازنده ارسال می‌شود):")
    if button == B_STATS:
        if chat_id != OWNER:
            return await send(chat_id, "⛔️ فقط سازنده ربات.")
        return await send(chat_id, stats_text())
    if button == B_AI:
        set_state(chat_id, user_id, "ai")
        return await send(chat_id, "سوالت را بنویس:")

    if button in (B_LINK_ON, B_LINK_OFF):
        set_setting(chat_id, "antilink", int(button == B_LINK_ON))
        return await send(chat_id, "✅ ضدلینک روشن شد." if button == B_LINK_ON else "✅ ضدلینک خاموش شد.")
    for action, label in ACTIONS.items():
        if button == label:
            set_state(chat_id, user_id, action)
            return await send(chat_id, "روی پیام کاربر ریپلای کنید و هر چیزی بنویسید.")

    if button == B_NEWPOLL:
        set_state(chat_id, user_id, "poll")
        return await send(chat_id, "سوال و گزینه‌ها را این‌طور بفرستید:\nسوال | گزینه ۱ | گزینه ۲")
    if button == B_TOPIC:
        set_state(chat_id, user_id, "topic")
        return await send(chat_id, "موضوع گروه را بنویسید:")

    row = one("SELECT topic, autopost FROM settings WHERE chat_id=?", (chat_id,))
    topic, auto = row if row else ("", 0)
    if button == B_STATUS:
        return await send(chat_id, f"📌 موضوع: {topic or 'تنظیم نشده'}\nارسال خودکار: {'روشن ✅' if auto else 'خاموش ❌'}")
    if button in (B_AUTO_ON, B_NOW) and not topic:
        return await send(chat_id, "اول «📌 تنظیم موضوع» را بزنید.")
    if button in (B_AUTO_ON, B_AUTO_OFF):
        set_setting(chat_id, "autopost", int(button == B_AUTO_ON))
        return await send(chat_id, "✅ ارسال خودکار روشن شد." if button == B_AUTO_ON else "⏹ ارسال خودکار خاموش شد.")
    if button == B_NOW:
        if not ai_allowed(chat_id):
            return await send(chat_id, "⏳ سقف استفاده پر شده.")
        try:
            return await publish(chat_id, topic)
        except Exception:
            note(traceback.format_exc())
            return await send(chat_id, "❌ ساخت پست ناموفق بود.")
    if button in (B_TALK_ON, B_TALK_OFF):
        sql("REPLACE INTO talk VALUES(?,?)", (chat_id, int(button == B_TALK_ON)))
        return await send(chat_id, "🗣 گفتگو فعال شد." if button == B_TALK_ON else "🤐 گفتگو غیرفعال شد.")

async def handle_state(chat_id, user_id, state, text, reply_to):
    """True یعنی پیام مصرف شد."""
    if state in ACTIONS:
        if not reply_to:
            return False
        set_state(chat_id, user_id, None)
        target = author_of(chat_id, reply_to)
        if not await is_admin(chat_id, user_id):
            return True
        if not target or target == "BOT":
            await send(chat_id, "این پیام را نمی‌شناسم؛ روی یک پیام جدیدتر کاربر ریپلای کنید.")
        else:
            await user_action(chat_id, state, target)
        return True

    set_state(chat_id, user_id, None)
    if state == "ai":
        await ai_reply(chat_id, text)
    elif state == "topic":
        set_setting(chat_id, "topic", text[:200])
        await send(chat_id, f"✅ موضوع تنظیم شد: {text[:200]}")
    elif state == "contact":
        if ai_allowed("contact:" + chat_id):
            await contact_owner(chat_id, user_id, text)
        else:
            await send(chat_id, "⏳ تعداد پیام‌ها زیاد است؛ بعدا امتحان کنید.")
    elif state == "poll":
        await make_poll(chat_id, text)
    return True

async def make_poll(chat_id, body):
    parts = [p.strip() for p in body.split("|") if p.strip()]
    if len(parts) < 3:
        return await send(chat_id, "⚠️ حداقل ۱ سوال و ۲ گزینه لازم است:\nسوال | گزینه ۱ | گزینه ۲")
    try:
        await call(bot.send_poll(chat_id, parts[0], parts[1:]))
    except Exception:
        note(traceback.format_exc())
        await send(chat_id, "❌ ساخت نظرسنجی انجام نشد.")

# ========== دستورات ==========
@bot.on_command("start")
@logged
async def start_handler(bot_, event):
    chat_id = get_chat_id(event)
    text = "👋 سلام! من هوش‌یار هستم. از منوی زیر انتخاب کن 👇"
    if is_group(chat_id):
        text += f"\n\n{check_subscription(chat_id)[1]}"
    await send(chat_id, text, menu_for(chat_id))

COMMANDS = {"menu": B_BACK, "help": B_HELP, "settings": B_MANAGE, "warn": B_WARN,
            "warns": B_WARNS, "resetwarn": B_RESET, "ban": B_BAN, "unban": B_UNBAN, "stats": B_STATS}

async def command_handler(bot_, event):
    chat_id, user_id = get_chat_id(event), get_sender_id(event)
    head, _, arg = get_text(event).strip().partition(" ")
    cmd, arg = head.lstrip("/").split("@")[0].lower(), arg.strip()

    if cmd == "myid":
        return await send(chat_id, f"آیدی چت: {chat_id}\nآیدی کاربر: {user_id}")
    if cmd == "reply":
        target, _, body = arg.partition(" ")
        if chat_id != OWNER:
            return
        if not target or not body.strip():
            return await send(chat_id, "استفاده: /reply آیدی_چت متن")
        return await owner_reply(target, body.strip())
    if cmd == "ask":
        return await (ai_reply(chat_id, arg) if arg else press(chat_id, user_id, B_AI))
    if cmd == "poll":
        if not arg:
            return await press(chat_id, user_id, B_NEWPOLL)
        allowed, msg = check_subscription(chat_id)
        return await (make_poll(chat_id, arg) if allowed else send(chat_id, msg))
    if cmd == "settopic":
        await press(chat_id, user_id, B_TOPIC)
        if arg and get_state(chat_id, user_id) == "topic":
            await handle_state(chat_id, user_id, "topic", arg, None)
        return
    if cmd in ("autopost", "antilink"):
        on, off = (B_AUTO_ON, B_AUTO_OFF) if cmd == "autopost" else (B_LINK_ON, B_LINK_OFF)
        if arg.lower() in ("on", "off"):
            return await press(chat_id, user_id, on if arg.lower() == "on" else off)
        return await send(chat_id, f"استفاده: /{cmd} on یا off")

    await press(chat_id, user_id, COMMANDS.get(cmd, B_BACK))
    # دستور ریپلای‌شده، مثل /warn روی پیام کاربر
    state = get_state(chat_id, user_id)
    reply_to = g(event, "reply_to_message_id")
    if state in ACTIONS and reply_to:
        await handle_state(chat_id, user_id, state, "", reply_to)

for _cmd in list(COMMANDS) + ["myid", "reply", "ask", "poll", "settopic", "autopost", "antilink"]:
    bot.on_command(_cmd)(logged(command_handler))

# ========== پیام‌ها ==========
@bot.on_message()
@logged
async def message_handler(bot_, event):
    text = get_text(event).strip()
    if not text or text.startswith("/"):
        return
    chat_id, user_id = get_chat_id(event), get_sender_id(event)
    reply_to = g(event, "reply_to_message_id")
    remember(chat_id, get_msg_id(event), user_id)

    if chat_id == OWNER and reply_to:
        row = one("SELECT chat_id FROM support WHERE msg_id=?", (str(reply_to),))
        if row:
            return await owner_reply(row[0], text)

    # اول ضدلینک، تا هیچ مسیری آن را دور نزند
    row = one("SELECT antilink FROM settings WHERE chat_id=?", (chat_id,))
    if is_group(chat_id) and row and row[0] and LINK_RE.search(text) and check_subscription(chat_id)[0]:
        if not await is_admin(chat_id, user_id):
            try:
                await call(bot.delete_message(chat_id, get_msg_id(event)))
            except Exception:
                note(traceback.format_exc())
            return

    clean = text.replace(BOT_USERNAME, "").strip()
    if clean in ALL_BUTTONS:
        return await press(chat_id, user_id, clean)

    state = get_state(chat_id, user_id)
    if state and await handle_state(chat_id, user_id, state, text, reply_to):
        return

    if is_private(chat_id):
        return await ai_reply(chat_id, text)
    if not is_group(chat_id):
        return

    history = _history.setdefault(chat_id, [])
    history.append(text[:200])
    del history[:-8]

    direct = BOT_USERNAME in text or bool(reply_to and author_of(chat_id, reply_to) == "BOT")
    row = one("SELECT enabled FROM talk WHERE chat_id=?", (chat_id,))
    casual = bool(row and row[0]) and ("هوش‌یار" in text or "هوش یار" in text or text.endswith(("؟", "?"))) \
        and time.time() - _last_talk.get(chat_id, 0) > 60
    if casual and not check_subscription(chat_id)[0]:
        casual = False
    if (direct or casual) and clean:
        _last_talk[chat_id] = time.time()
        context = "\n".join(history[:-1])
        await ai_reply(chat_id, f"پیام‌های اخیر گروه:\n{context}\n\nمثل یک عضو گروه به این پیام پاسخ بده:\n{clean}")

# ========== وب‌سرور ==========
@app.route("/webhook", methods=["POST", "GET"])
def webhook():
    if request.method == "GET":
        return "ok", 200
    try:
        data = request.get_json(force=True, silent=True) or {}
        event = None
        if "inline_message" in data:
            raw = data["inline_message"]
            raw["type"] = "InlineMessage"
            event = bot._parse_raw_update(raw)
        elif "update" in data:
            event = bot._parse_raw_update(data["update"])
        note(f"EVENT {type(event).__name__}")
        if event is not None:
            try:
                track(event)
            except Exception:
                note(traceback.format_exc())
            asyncio.run_coroutine_threadsafe(bot._safe_feed(event), get_loop()).result(timeout=5)
    except Exception:
        note(traceback.format_exc())
    return jsonify({"status": "ok"}), 200

@app.route("/", methods=["GET"])
def index():
    return "Hooshyar Bot is Running! 🤖", 200

def key_ok(key):
    return bool(KEY) and hmac.compare_digest(str(key).encode(), KEY.encode())

@app.route("/debug/<key>")
def debug(key):
    if not key_ok(key):
        abort(404)
    try:
        with open(LOG_PATH, encoding="utf-8") as f:
            body = f.read()[-6000:]
    except OSError:
        body = "empty"
    return body, 200, {"Content-Type": "text/plain; charset=utf-8"}

@app.route("/cron/<key>")
def cron(key):
    if not key_ok(key):
        abort(404)
    run_autopost()
    return "ok", 200

@app.route("/set-webhook/<key>")
def set_webhook(key):
    if not key_ok(key):
        abort(404)
    api = f"https://botapi.rubika.ir/v3/{TOKEN}/updateBotEndpoints"
    try:
        out = []
        for t in ("ReceiveUpdate", "ReceiveInlineMessage"):
            r = requests.post(api, json={"url": WEBHOOK_URL, "type": t}, timeout=20)
            out.append(f"{t}: {r.text}")
        return "\n".join(out), 200
    except Exception:
        note(traceback.format_exc())
        return "ERROR", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)

# ===== نظرسنجی مرحله‌ای =====
import json

P_ANON, P_MULTI, P_QUIZ = "🕶 ناشناس", "☑️ چندگزینه‌ای", "🎓 حالت آزمون"
P_SEND, P_CANCEL = "✅ ایجاد نظرسنجی", "❌ لغو"
FLAGS = {P_ANON: "anon", P_MULTI: "multi", P_QUIZ: "quiz"}
_old_handle_state = handle_state

async def show_draft(chat_id, user_id, d):
    set_state(chat_id, user_id, "draft:" + json.dumps(d, ensure_ascii=False))
    labels = {name: f"{name}: {'روشن' if d[key] else 'خاموش'}" for name, key in FLAGS.items()}
    text = f"📊 {d['q']}\n" + "\n".join(f"{i}. {o}" for i, o in enumerate(d["o"], 1))
    if d["quiz"]:
        text += f"\n\nپاسخ درست: {d['right'] or 'شماره‌اش را بفرستید'}"
    await send(chat_id, text, [[labels[P_ANON]], [labels[P_MULTI]], [labels[P_QUIZ]], [P_SEND, P_CANCEL]])

def post_poll(chat_id, d):
    data = {"chat_id": chat_id, "question": d["q"], "options": d["o"], "is_anonymous": d["anon"],
            "type": "Quiz" if d["quiz"] else "Regular"}
    if d["quiz"]:
        data["correct_option_index"] = d["right"] - 1
    else:
        data["allows_multiple_answers"] = d["multi"]
    r = requests.post(f"https://botapi.rubika.ir/v3/{TOKEN}/sendPoll", json=data, timeout=15)
    note(f"POLL {r.text[:300]}")
    return r.json().get("status") == "OK"

async def handle_state(chat_id, user_id, state, text, reply_to):
    if state == "poll":
        parts = [p.strip() for p in text.replace("|", "\n").split("\n") if p.strip()]
        if not 3 <= len(parts) <= 11:
            await send(chat_id, "خط اول سؤال و بعد ۲ تا ۱۰ گزینه، هر کدام در یک خط.")
            return True
        await show_draft(chat_id, user_id, {"q": parts[0], "o": parts[1:], "anon": True,
                                            "multi": False, "quiz": False, "right": 0})
        return True
    if not state.startswith("draft:"):
        return await _old_handle_state(chat_id, user_id, state, text, reply_to)
    d = json.loads(state[6:])
    name = text.replace(BOT_USERNAME, "").split(":")[0].strip()
    if name in FLAGS:
        d[FLAGS[name]] = not d[FLAGS[name]]
        if name == P_QUIZ and d["quiz"]:
            d["multi"] = False
        if name == P_MULTI and d["multi"]:
            d["quiz"] = False
    elif name == P_CANCEL:
        set_state(chat_id, user_id, None)
        await send(chat_id, "لغو شد.", menu_for(chat_id))
        return True
    elif name == P_SEND:
        if d["quiz"] and not d["right"]:
            await send(chat_id, "اول شماره‌ی پاسخ درست را بفرستید.")
            return True
        try:
            ok = await asyncio.to_thread(post_poll, chat_id, d)
        except Exception:
            note(traceback.format_exc())
            ok = False
        if ok:
            set_state(chat_id, user_id, None)
        await send(chat_id, "✅ ساخته شد." if ok else "❌ ساخت نظرسنجی انجام نشد.", menu_for(chat_id))
        return True
    elif d["quiz"] and text.isdecimal() and 1 <= int(text) <= len(d["o"]):
        d["right"] = int(text)
    else:
        return False
    await show_draft(chat_id, user_id, d)
    return True

# ===== منوی گروه و مدیریت کانال =====
import json, secrets, socket, ipaddress
import xml.etree.ElementTree as ET
from urllib.parse import urlparse

B_CH = "📢 مدیریت کانال"
C_LINK, C_FEED, C_CLEAR = "🔗 اتصال کانال", "🌐 افزودن منبع", "🗑 حذف منابع"
C_ON, C_OFF, C_NOW = "▶️ فعال کردن کانال", "⏹ توقف کانال", "🚀 پست کانال الان"
CH_MENU = [[C_LINK], [C_FEED, C_CLEAR], [C_ON, C_OFF], [C_NOW], [B_BACK]]
if [B_CH] not in MAIN:
    MAIN.append([B_CH])
ALL_BUTTONS.update({B_CH, C_LINK, C_FEED, C_CLEAR, C_ON, C_OFF, C_NOW})
for q in ("CREATE TABLE IF NOT EXISTS channels(channel_id TEXT PRIMARY KEY, owner TEXT, feeds TEXT, active INTEGER, last REAL)",
          "CREATE TABLE IF NOT EXISTS codes(code TEXT PRIMARY KEY, owner TEXT, at REAL)",
          "CREATE TABLE IF NOT EXISTS chposts(channel_id TEXT, text TEXT, at REAL)",
          "CREATE TABLE IF NOT EXISTS sent(channel_id TEXT, link TEXT, PRIMARY KEY(channel_id, link))"):
    sql(q)

# --- منوی شیشه‌ای در گروه (کیبورد پایین در گروه دیده نمی‌شود) ---
_old_send, _old_press, _old_state, _old_autopost = send, press, handle_state, run_autopost

async def send(chat_id, text, menu=None):
    if not (menu and is_group(chat_id)):
        return await _old_send(chat_id, text, menu)
    r = await asyncio.to_thread(requests.post, f"https://botapi.rubika.ir/v3/{TOKEN}/sendMessage",
                                json={"chat_id": chat_id, "text": text, "inline_keypad": keypad(menu)}, timeout=15)
    res = r.json()
    if res.get("status") != "OK":
        note(f"INLINE {r.text[:300]}")
        return await _old_send(chat_id, text)
    mid = (res.get("data") or {}).get("message_id")
    remember(chat_id, mid, "BOT")
    return mid

# --- منابع (RSS) ---
from html.parser import HTMLParser
from urllib.parse import urljoin

def safe_get(url, limit=1_500_000):
    for _ in range(4):
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname or u.port not in (None, 80, 443):
            raise ValueError("آدرس مجاز نیست")
        port = u.port or (443 if u.scheme == "https" else 80)
        if not all(ipaddress.ip_address(a[4][0]).is_global for a in socket.getaddrinfo(u.hostname, port)):
            raise ValueError("آدرس مجاز نیست")
        with requests.get(url, timeout=10, stream=True, allow_redirects=False,
                          headers={"User-Agent": "Mozilla/5.0 (compatible; HooshyarBot)",
                                   "Accept-Language": "fa,en;q=0.8"}) as r:
            if r.is_redirect and r.headers.get("Location"):
                url = urljoin(url, r.headers["Location"])
                continue
            r.raise_for_status()
            return url, r.raw.read(limit, decode_content=True)
    raise ValueError("ریدایرکت زیاد")

def decode_html(body):
    enc = "windows-1256" if b"windows-1256" in body[:3000].lower() else "utf-8"
    try:
        return body.decode(enc)
    except UnicodeDecodeError:
        return body.decode("utf-8", "replace")

class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.alts, self.meta, self.paras = [], [], {}, []
        self.title, self._a, self._t, self._skip = "", None, None, 0
        self._buf = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag in ("script", "style", "noscript"):
            self._skip += 1
        elif tag == "a":
            self._a = [a.get("href") or "", []]
        elif tag == "link" and "alternate" in (a.get("rel") or "").lower() \
                and any(x in (a.get("type") or "").lower() for x in ("rss", "atom")) and a.get("href"):
            self.alts.append(a["href"])
        elif tag == "meta":
            k = (a.get("property") or a.get("name") or "").lower()
            if k and a.get("content"):
                self.meta.setdefault(k, a["content"].strip())
        elif tag in ("title", "p"):
            self._t, self._buf = tag, []
    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self._skip = max(0, self._skip - 1)
        elif tag == "a" and self._a:
            self.links.append((self._a[0], " ".join(" ".join(self._a[1]).split())))
            self._a = None
        elif tag == self._t:
            text = " ".join(" ".join(self._buf).split())
            if tag == "title" and not self.title:
                self.title = text
            elif tag == "p" and text:
                self.paras.append(text)
            self._t = None
    def handle_data(self, data):
        if self._skip:
            return
        if self._a:
            self._a[1].append(data)
        if self._t:
            self._buf.append(data)

SKIP_RE = re.compile(r"(\.(jpe?g|png|gif|webp|svg|pdf|zip|mp4|mp3|css|js)(\?|$))|/(tags?|category|cat|author|page|login|register|cart|search|feed|wp-json|wp-admin|contact|about)(/|$)", re.I)

def article_links(base, links):
    host = urlparse(base).hostname
    out, seen = [], set()
    for href, txt in links:
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full = urljoin(base, href).split("#")[0]
        p = urlparse(full)
        if p.hostname != host or p.scheme not in ("http", "https"):
            continue
        if len(p.path.rstrip("/")) < 8 or full.rstrip("/") == base.rstrip("/") or SKIP_RE.search(full):
            continue
        if len(txt) < 10 or full in seen:
            continue
        seen.add(full)
        out.append((full, txt))
    return out[:20]

def parse_xml(body):
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise ValueError("فایل مجاز نیست")
    items = []
    for el in ET.fromstring(body).iter():
        if el.tag.split("}")[-1] in ("item", "entry"):
            d = {c.tag.split("}")[-1]: (c.text or c.get("href") or "").strip() for c in el}
            if d.get("link"):
                items.append((d["link"], d.get("title", ""), (d.get("description") or d.get("summary", ""))[:1500]))
    return items

def read_feed(url, _depth=0):
    """آدرس RSS یا آدرس خود سایت؛ خروجی: لیست (لینک، عنوان، متن)"""
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    final, body = safe_get(url)
    if body.lstrip()[:200].lower().startswith((b"<?xml", b"<rss", b"<feed", b"<rdf")):
        return parse_xml(body)
    page = _Page()
    page.feed(decode_html(body))
    if _depth == 0:
        for alt in page.alts[:2]:
            try:
                items = read_feed(urljoin(final, alt), 1)
                if items:
                    return items
            except Exception:
                note(traceback.format_exc())
    return [(l, t, "") for l, t in article_links(final, page.links)]

def fetch_article(link):
    final, body = safe_get(link)
    page = _Page()
    page.feed(decode_html(body))
    title = page.meta.get("og:title") or page.title
    desc = page.meta.get("og:description") or page.meta.get("description") or ""
    text = " ".join(p for p in page.paras if len(p) > 40)
    return title.strip(), (desc + "\n" + text)[:3000].strip()

async def pick_item(cid, feeds):
    """اولین مطلب تازه (که قبلا ارسال نشده) را با متن کامل برمی‌گرداند"""
    fetched = 0
    for url in feeds:
        try:
            items = await asyncio.to_thread(read_feed, url)
        except Exception:
            note(traceback.format_exc())
            continue
        for it in items:
            if one("SELECT 1 FROM sent WHERE channel_id=? AND link=?", (cid, it[0])):
                continue
            if it[2]:
                return it
            if fetched >= 3:
                return None
            fetched += 1
            try:
                title, text = await asyncio.to_thread(fetch_article, it[0])
            except Exception:
                note(traceback.format_exc())
                text = ""
            if len(text) < 80:
                sql("INSERT OR IGNORE INTO sent VALUES(?,?)", (cid, it[0]))
                continue
            return (it[0], title or it[1], text)
    return None

async def publish_channel(cid):
    feeds = json.loads(one("SELECT feeds FROM channels WHERE channel_id=?", (cid,))[0])
    recent = "\n---\n".join(r[0][:300] for r in sql("SELECT text FROM chposts WHERE channel_id=? ORDER BY at DESC LIMIT 10", (cid,))[0])
    item = await pick_item(cid, feeds) if feeds else None
    if feeds and not item:
        return "مطلب تازه‌ای در منابع نبود."
    if not feeds and not recent:
        return "اول یک منبع اضافه کنید یا چند پست در کانال بفرستید."
    base = f"فقط بر اساس این خبر بنویس:\n{item[1]}\n{item[2]}" if item else "یک مطلب تازه و آموزنده هم‌موضوع با کانال بنویس."
    post = await asyncio.to_thread(ask_ai, f"پست‌های قبلی کانال (تکرار نکن، فقط لحن و موضوع را ببین):\n{recent}\n\n{base}\nخروجی فقط متن پست فارسی باشد.")
    if item:
        post += f"\n\nمنبع: {item[0]}"
    await _old_send(cid, post)
    if item:
        sql("INSERT OR IGNORE INTO sent VALUES(?,?)", (cid, item[0]))
    sql("INSERT INTO chposts VALUES(?,?,?)", (cid, post, time.time()))
    sql("UPDATE channels SET last=? WHERE channel_id=?", (time.time(), cid))
    return "✅ پست ارسال شد."

async def press(chat_id, user_id, button):
    if button not in (B_CH, C_LINK, C_FEED, C_CLEAR, C_ON, C_OFF, C_NOW):
        return await _old_press(chat_id, user_id, button)
    set_state(chat_id, user_id, None)
    if not is_private(chat_id):
        return await send(chat_id, "مدیریت کانال از پیوی ربات انجام می‌شود.")
    if button == B_CH:
        return await send(chat_id, "📢 مدیریت کانال\nربات باید ادمین کانال باشد.", CH_MENU)
    if button == C_LINK:
        code = "link-" + secrets.token_hex(4)
        sql("INSERT INTO codes VALUES(?,?,?)", (code, chat_id, time.time()))
        return await send(chat_id, f"ربات را ادمین کانال کنید و این کد را تا یک ساعت در کانال بفرستید:\n{code}")
    row = one("SELECT channel_id FROM channels WHERE owner=?", (chat_id,))
    if not row:
        return await send(chat_id, "اول «🔗 اتصال کانال» را انجام دهید.")
    cid = row[0]
    if button in (C_FEED, C_ON, C_NOW):
        allowed, msg = check_subscription(cid)
        if not allowed:
            return await send(chat_id, msg)
    if button == C_FEED:
        set_state(chat_id, user_id, "feed")
        return await send(chat_id, "آدرس سایت (یا RSS آن) را بفرستید، مثلا https://example.com")
    if button == C_CLEAR:
        sql("UPDATE channels SET feeds='[]' WHERE channel_id=?", (cid,))
        return await send(chat_id, "منابع حذف شدند.")
    if button in (C_ON, C_OFF):
        sql("UPDATE channels SET active=? WHERE channel_id=?", (int(button == C_ON), cid))
        return await send(chat_id, "✅ هر ۱۲ ساعت یک پست ارسال می‌شود." if button == C_ON else "⏹ متوقف شد.")
    if not ai_allowed(cid):
        return await send(chat_id, "⏳ سقف استفاده پر شده.")
    try:
        result = await publish_channel(cid)
    except Exception:
        note(traceback.format_exc())
        result = "❌ ارسال ناموفق بود."
    await send(chat_id, result)

async def handle_state(chat_id, user_id, state, text, reply_to):
    if state != "feed":
        return await _old_state(chat_id, user_id, state, text, reply_to)
    set_state(chat_id, user_id, None)
    row = one("SELECT channel_id, feeds FROM channels WHERE owner=?", (chat_id,))
    try:
        if not row or not await asyncio.to_thread(read_feed, text.strip()):
            raise ValueError("خالی")
        feeds = list(dict.fromkeys(json.loads(row[1]) + [text.strip()]))[-5:]
        sql("UPDATE channels SET feeds=? WHERE channel_id=?", (json.dumps(feeds), row[0]))
        await send(chat_id, "✅ منبع اضافه شد.")
    except Exception:
        note(traceback.format_exc())
        await send(chat_id, "❌ از این آدرس مطلبی پیدا نشد. آدرس سایت یا RSS را درست بفرستید.")
    return True

def run_autopost():
    _old_autopost()
    now = time.time()
    for cid, last in sql("SELECT channel_id, last FROM channels WHERE active=1 AND last<?", (now - 43200,))[0]:
        if not check_subscription(cid)[0]:
            continue
        sql("UPDATE channels SET last=? WHERE channel_id=?", (now, cid))
        try:
            asyncio.run_coroutine_threadsafe(publish_channel(cid), get_loop()).result(timeout=50)
        except Exception:
            note(traceback.format_exc())

# --- دریافت دکمه‌ی شیشه‌ای و پست کانال ---
async def channel_post(cid, text):
    note(f"CHPOST {cid} {text[:20]!r}")
    for code, owner in sql("SELECT code, owner FROM codes WHERE at>?", (time.time() - 3600,))[0]:
        if code in text:
            sql("DELETE FROM channels WHERE owner=? OR channel_id=?", (owner, cid))
            sql("INSERT INTO channels VALUES(?,?,'[]',0,0)", (cid, owner))
            sql("DELETE FROM codes WHERE code=?", (code,))
            return await send(owner, "✅ کانال متصل شد.", CH_MENU)
    if text:
        sql("INSERT INTO chposts VALUES(?,?,?)", (cid, text[:1000], time.time()))
        sql("DELETE FROM chposts WHERE channel_id=? AND at<?", (cid, time.time() - 30 * 86400))

async def inline_press(chat_id, user_id, button):
    if button in ALL_BUTTONS:
        return await press(chat_id, user_id, button)
    state = get_state(chat_id, user_id)
    if state:
        await handle_state(chat_id, user_id, state, button, None)

_old_webhook = app.view_functions["webhook"]

def webhook_ext():
    data = request.get_json(force=True, silent=True) or {}
    inline, update = data.get("inline_message"), data.get("update") or {}
    cid = str(update.get("chat_id", ""))
    if inline:
        track(inline)
        button = (inline.get("aux_data") or {}).get("button_id") or inline.get("text", "")
        job = inline_press(str(inline.get("chat_id")), str(inline.get("sender_id")), button)
    elif cid.startswith("c0"):
        note("CHANNEL " + str(update.get("type")))
        track(update)
        job = channel_post(cid, (update.get("new_message") or {}).get("text") or "")
    else:
        return _old_webhook()
    try:
        asyncio.run_coroutine_threadsafe(job, get_loop()).result(timeout=8)
    except concurrent.futures.TimeoutError:
        pass
    except Exception:
        note(traceback.format_exc())
    return jsonify({"status": "ok"}), 200

app.view_functions["webhook"] = webhook_ext

# ===== منوی شماره‌دار گروه =====
_prev_send, _prev_webhook = send, app.view_functions["webhook"]

async def send(chat_id, text, menu=None):
    if menu and is_group(chat_id):
        items = [b for row in menu for b in row]
        set_state(chat_id, "MENU", json.dumps(items, ensure_ascii=False))
        if "یکی را انتخاب" in text:
            text = text.split("\n\n")[0]
        text += "\n\n" + "\n".join(f"{i} - {b}" for i, b in enumerate(items, 1))
        text += "\n\nعدد را با اسلش ارسال کنید (مثلاً /1)"
        menu = None
    return await _prev_send(chat_id, text, menu)

def webhook_menu():
    update = (request.get_json(force=True, silent=True) or {}).get("update") or {}
    chat_id = str(update.get("chat_id", ""))
    msg = update.get("new_message") or {}
    text = (msg.get("text") or "").strip()
    st = get_state(chat_id, str(msg.get("sender_id"))) or ""
    if is_group(chat_id) and text.isdecimal() and (not st or st.startswith("draft:") and not ('"quiz": true' in st and '"right": 0' in st)):
        row = one("SELECT state FROM states WHERE chat_id=? AND user_id='MENU' AND at>?", (chat_id, time.time() - 300))
        items = json.loads(row[0]) if row else []
        n = int(text)
        if 1 <= n <= len(items):
            job = inline_press(chat_id, str(msg.get("sender_id")), items[n - 1])
            try:
                asyncio.run_coroutine_threadsafe(job, get_loop()).result(timeout=8)
            except concurrent.futures.TimeoutError:
                pass
            except Exception:
                note(traceback.format_exc())
            return jsonify({"status": "ok"}), 200
    return _prev_webhook()

app.view_functions["webhook"] = webhook_menu

# ===== شماره‌ی لمس‌شدنی و گفتگو با هوش یار =====
_menu_press, _menu_webhook = press, app.view_functions["webhook"]

_old_ai, B_AI = B_AI, "🤖 گفتگو با هوش یار"
for _row in MAIN:
    _row[:] = [B_AI if b == _old_ai else b for b in _row]
ALL_BUTTONS.add(B_AI)

async def press(chat_id, user_id, button):
    if button != B_AI:
        return await _menu_press(chat_id, user_id, button)
    set_state(chat_id, user_id, "ai")
    await send(chat_id, "🤖 گفتگو با هوش یار\nسؤالت را بنویس، یا بفرست:\n/ask سؤال تو")

async def send(chat_id, text, menu=None):
    if menu and is_group(chat_id):
        items = [b for row in menu for b in row]
        set_state(chat_id, "MENU", json.dumps(items, ensure_ascii=False))
        if "یکی را انتخاب" in text:
            text = text.split("\n\n")[0]
        text += "\n\n" + "\n".join(f"/{i}  {b}" for i, b in enumerate(items, 1))
        text += "\n\nعدد را با اسلش ارسال کنید (مثلاً /1)"
        menu = None
    return await _prev_send(chat_id, text, menu)

def webhook_number():
    update = (request.get_json(force=True, silent=True) or {}).get("update") or {}
    chat_id = str(update.get("chat_id", ""))
    msg = update.get("new_message") or {}
    text = (msg.get("text") or "").strip().split("@")[0].strip()
    if is_group(chat_id):
        note(f"GROUP {text[:4]!r}")
        _t = text.lstrip("/").translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        if _t.isdecimal() and len(_t) <= 2:
            row = one("SELECT state FROM states WHERE chat_id=? AND user_id='MENU'", (chat_id,))
            items = json.loads(row[0]) if row else []
            if 1 <= int(_t) <= len(items):
                job = inline_press(chat_id, str(msg.get("sender_id")), items[int(_t) - 1])
                try:
                    asyncio.run_coroutine_threadsafe(job, get_loop()).result(timeout=8)
                except concurrent.futures.TimeoutError:
                    pass
                except Exception:
                    note(traceback.format_exc())
                return jsonify({"status": "ok"}), 200
    return _menu_webhook()

app.view_functions["webhook"] = webhook_number

# ===== خرید اشتراک =====
B_BUY = "💎 خرید اشتراک"
PLANS = {
    "1️⃣ یک ماهه - 170,000 تومان":  "",
    "2️⃣ سه ماهه - 470,000 تومان":  "",
}
for _b in PLANS:
    ALL_BUTTONS.add(_b)
_buy_press = press

async def press(chat_id, user_id, button):
    if "خرید اشتراک" in button:
        return await send(chat_id, "💎 خرید اشتراک\nدوره را انتخاب کنید 👇",
                          [[b] for b in PLANS])
    if button in PLANS:
        link = PLANS[button]
        if not link:
            return await send(chat_id, "این گزینه به‌زودی فعال می‌شود.")
        return await send(chat_id, f"{button}\n\nلینک پرداخت:\n{link}\n\nبعد از پرداخت، اشتراک شما فعال می‌شود.")
    return await _buy_press(chat_id, user_id, button)

# ===== ثبت ساختار پیام‌ها برای ساخت قفل‌ها =====
_spy_webhook = app.view_functions["webhook"]

def webhook_spy():
    try:
        d = request.get_json(force=True, silent=True) or {}
        m = (d.get("update") or {}).get("new_message") or {}
        if m and not (m.get("text") or "").strip():
            note("MSGKEYS " + json.dumps({k: (v if not isinstance(v, (dict, list)) else v) for k, v in m.items()}, ensure_ascii=False)[:600])
        elif m and m.get("forwarded_from"):
            note("FWDKEYS " + json.dumps(m, ensure_ascii=False)[:600])
    except Exception:
        pass
    return _spy_webhook()

app.view_functions["webhook"] = webhook_spy


# ===== منبع سایت برای گروه =====
G_SRC, G_CLR = "🌐 افزودن منبع سایت", "🗑 حذف منابع سایت"
sql("CREATE TABLE IF NOT EXISTS gsrc(chat_id TEXT PRIMARY KEY, feeds TEXT)")
if [G_SRC, G_CLR] not in MENUS[B_CONTENT]:
    MENUS[B_CONTENT].insert(len(MENUS[B_CONTENT]) - 1, [G_SRC, G_CLR])
ALL_BUTTONS.update({G_SRC, G_CLR})

def group_feeds(chat_id):
    row = one("SELECT feeds FROM gsrc WHERE chat_id=?", (chat_id,))
    return json.loads(row[0]) if row else []

async def group_post(chat_id, topic):
    item = await pick_item(chat_id, group_feeds(chat_id))
    if not item:
        return False
    post = await asyncio.to_thread(ask_ai, f"فقط بر اساس این خبر یک پست کوتاه، جذاب و آموزنده به فارسی با ایموجی بنویس:\n{item[1]}\n{item[2]}\nخروجی فقط متن پست باشد.")
    await send(chat_id, f"{post}\n\nمنبع: {item[0]}")
    sql("INSERT OR IGNORE INTO sent VALUES(?,?)", (chat_id, item[0]))
    return True

_pub_topic = publish

async def publish(chat_id, topic):
    if not group_feeds(chat_id):
        return await _pub_topic(chat_id, topic)
    if not await group_post(chat_id, topic):
        note(f"NONEWS {chat_id}")

_g_press, _g_state = press, handle_state

async def press(chat_id, user_id, button):
    if button not in (G_SRC, G_CLR) and not (button == B_NOW and group_feeds(chat_id)):
        return await _g_press(chat_id, user_id, button)
    set_state(chat_id, user_id, None)
    if not is_group(chat_id):
        return await send(chat_id, "این بخش مخصوص گروه است.")
    if not await is_admin(chat_id, user_id):
        return await send(chat_id, "⛔️ فقط ادمین‌ها.")
    allowed, msg = check_subscription(chat_id)
    if not allowed:
        return await send(chat_id, msg)
    if button == G_SRC:
        set_state(chat_id, user_id, "gfeed")
        return await send(chat_id, "آدرس سایت (یا RSS آن) را بفرستید، مثلا https://example.com")
    if button == G_CLR:
        sql("DELETE FROM gsrc WHERE chat_id=?", (chat_id,))
        return await send(chat_id, "منابع سایت گروه حذف شد.")
    if not ai_allowed(chat_id):
        return await send(chat_id, "⏳ سقف استفاده پر شده.")
    try:
        if not await group_post(chat_id, ""):
            await send(chat_id, "مطلب تازه‌ای در منابع نبود.")
    except Exception:
        note(traceback.format_exc())
        await send(chat_id, "❌ ساخت پست ناموفق بود.")

async def handle_state(chat_id, user_id, state, text, reply_to):
    if state != "gfeed":
        return await _g_state(chat_id, user_id, state, text, reply_to)
    set_state(chat_id, user_id, None)
    url = text.strip().split()[0] if text.strip() else ""
    try:
        if not url or not await asyncio.to_thread(read_feed, url):
            raise ValueError("خالی")
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        feeds = list(dict.fromkeys(group_feeds(chat_id) + [url]))[-5:]
        sql("REPLACE INTO gsrc VALUES(?,?)", (chat_id, json.dumps(feeds)))
        if not one("SELECT topic FROM settings WHERE chat_id=? AND topic!=''", (chat_id,)):
            set_setting(chat_id, "topic", urlparse(url).hostname or "سایت")
        await send(chat_id, "✅ منبع اضافه شد. حالا «▶️ شروع ارسال خودکار» یا «⚡️ ارسال همین حالا» را بزنید.")
    except Exception:
        note(traceback.format_exc())
        await send(chat_id, "❌ از این آدرس مطلبی پیدا نشد. آدرس سایت یا RSS را درست بفرستید.")
    return True


# ===== اشتراک دستی، تیکت پشتیبانی و پنل سازنده =====
CARD_NUMBER, CARD_OWNER = "6219 8619 2275 3669", "محمدناصر علیزاده"
TRIAL = 24 * 3600
PLAN_INFO = {1: ("یک‌ماهه", "170,000", 30), 3: ("سه‌ماهه", "470,000", 90)}
B_FREE, B_RECEIPT, B_PLANS_BACK = "🎁 پلن رایگان (۲۴ ساعت)", "📤 ارسال رسید", "↩️ بازگشت به پلن‌ها"
P1, P3 = "1️⃣ یک ماهه - 170,000 تومان", "2️⃣ سه ماهه - 470,000 تومان"
B_ADMIN, A_TICKETS, A_LIST = "🛠 پنل سازنده", "🎫 تیکت‌های باز", "📋 گروه‌ها و کانال‌ها"
ADMIN_MENU = [[A_TICKETS, B_STATS], [A_LIST], [B_BACK]]
ALL_BUTTONS.update({B_FREE, B_RECEIPT, B_PLANS_BACK, P1, P3, B_ADMIN, A_TICKETS, A_LIST})
ADMIN_HELP = ("🛠 پنل سازنده\n\n🎫 تیکت‌ها:\n/tickets — لیست تیکت‌های باز\n/ticket شماره — مشاهده\n"
              "/answer شماره متن — پاسخ (یا روی پیام تیکت ریپلای کنید)\n\n💎 اشتراک:\n"
              "/active آیدی 1 — فعال‌سازی یک‌ماهه\n/active آیدی 3 — فعال‌سازی سه‌ماهه\n/revoke آیدی — لغو اشتراک")

for _q in ("CREATE TABLE IF NOT EXISTS tickets(id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT, name TEXT, text TEXT, status TEXT, answer TEXT, at REAL)",
           "CREATE TABLE IF NOT EXISTS orders(chat_id TEXT PRIMARY KEY, plan INTEGER, at REAL)",
           "CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT)"):
    sql(_q)
try:
    sql("ALTER TABLE groups_sub ADD COLUMN paid_until REAL DEFAULT 0")
except sqlite3.OperationalError:
    pass
if not OWNER:
    _r = one("SELECT v FROM kv WHERE k='owner'")
    if _r:
        OWNER = _r[0]

def g2j(gy, gm, gd):
    gdm = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = 355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400 + gd + gdm[gm - 1]
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        return jy, 1 + days // 31, 1 + days % 31
    return jy, 7 + (days - 186) // 30, 1 + (days - 186) % 30

def jdate(ts):
    t = time.localtime(ts)
    return "%d/%02d/%02d" % g2j(t.tm_year, t.tm_mon, t.tm_mday)

def check_subscription(chat_id, create=True):
    now = time.time()
    row = one("SELECT join_date, is_paid, COALESCE(paid_until,0) FROM groups_sub WHERE chat_id=?", (chat_id,))
    if not row:
        if not create:
            return True, "🎁 پلن رایگان ۲۴ ساعته هنوز شروع نشده؛ با اولین استفاده از امکانات شروع می‌شود."
        sql("INSERT OR IGNORE INTO groups_sub(chat_id, join_date) VALUES(?,?)", (chat_id, now))
        row = (now, 0, 0)
    join_date, is_paid, until = row
    if is_paid and (not until or until > now):
        return True, "💎 اشتراک ویژه فعال است" + (f" تا {jdate(until)}." if until else ".")
    if now - join_date < TRIAL:
        h = max(1, int((TRIAL - (now - join_date)) // 3600))
        return True, f"🎁 پلن رایگان ۲۴ ساعته فعال است ({h} ساعت باقی‌مانده)."
    return False, "🔒 دوره‌ی رایگان ۲۴ ساعته یا اشتراک شما به پایان رسیده است.\nبرای استفاده از امکانات ربات باید اشتراک تهیه کنید: «💎 خرید اشتراک»."

def menu_for(chat_id):
    return MAIN + [[B_ADMIN]] if OWNER and chat_id == OWNER else MAIN

async def user_label(chat_id):
    try:
        res = await call(bot.get_chat(chat_id))
        info = g(res, "chat") or g(g(res, "data") or {}, "chat") or res
        name = " ".join(filter(None, [g(info, "first_name"), g(info, "last_name")]))
        if g(info, "username"):
            name += f" (@{g(info, 'username')})"
        return name or "نامشخص"
    except Exception:
        note(traceback.format_exc())
        return "نامشخص"

# --- تیکت پشتیبانی ---
async def contact_owner(chat_id, user_id, text):
    if not OWNER:
        return await send(chat_id, "ثبت تیکت هنوز فعال نشده است.", menu_for(chat_id))
    name = await user_label(chat_id)
    sql("INSERT INTO tickets(chat_id, name, text, status, at) VALUES(?,?,?,'open',?)", (chat_id, name, text[:2000], time.time()))
    tid = one("SELECT MAX(id) FROM tickets WHERE chat_id=?", (chat_id,))[0]
    try:
        mid = await send(OWNER, f"🎫 تیکت جدید #{tid}\n👤 {name}\nآیدی چت: {chat_id}\n\n{text[:2000]}\n\nپاسخ: روی همین پیام ریپلای کنید، یا:\n/answer {tid} متن پاسخ")
    except Exception:
        note(traceback.format_exc())
        sql("DELETE FROM tickets WHERE id=?", (tid,))
        return await send(chat_id, "❌ ثبت تیکت انجام نشد؛ بعدا دوباره امتحان کنید.", menu_for(chat_id))
    if mid:
        sql("REPLACE INTO support VALUES(?,?)", (str(mid), chat_id))
    await send(chat_id, f"✅ تیکت شماره {tid} ثبت شد. پاسخ از همین ربات برای شما ارسال می‌شود.", menu_for(chat_id))

async def owner_reply(target, text):
    try:
        await send(target, f"📩 پاسخ پشتیبانی:\n\n{text}", menu_for(target) if is_private(target) else None)
        sql("UPDATE tickets SET status='closed', answer=? WHERE chat_id=? AND status='open'", (text[:2000], target))
        await send(OWNER, "✅ پاسخ ارسال شد و تیکت بسته شد.")
    except Exception:
        note(traceback.format_exc())
        await send(OWNER, "❌ پاسخ ارسال نشد.")

def tickets_text():
    rows = sql("SELECT id, chat_id, text FROM tickets WHERE status='open' ORDER BY id DESC LIMIT 10")[0]
    if not rows:
        return "🎫 تیکت بازی وجود ندارد."
    body = "\n\n".join(f"#{i} | {c}\n{t[:80]}" for i, c, t in rows)
    return f"🎫 تیکت‌های باز:\n\n{body}\n\nمشاهده: /ticket شماره\nپاسخ: /answer شماره متن"

def stats_text():
    now = time.time()
    week = now - 7 * 86400
    def count(prefix):
        return one("SELECT COUNT(*), COALESCE(SUM(last_seen>?),0) FROM chats WHERE chat_id LIKE ?", (week, prefix + "%"))
    users, groups, channels = count("b0"), count("g0"), count("c0")
    members = one("SELECT COUNT(*) FROM members")[0]
    paid = one("SELECT COUNT(*) FROM groups_sub WHERE is_paid=1 AND (COALESCE(paid_until,0)=0 OR paid_until>?)", (now,))[0]
    trial = one("SELECT COUNT(*) FROM groups_sub WHERE is_paid=0 AND join_date>?", (now - TRIAL,))[0]
    tk = one("SELECT COUNT(*) FROM tickets WHERE status='open'")[0]
    return (f"📈 آمار ربات (کل / فعال در ۷ روز)\n\n👤 کاربران پیوی: {users[0]} / {users[1]}\n"
            f"👥 گروه‌ها: {groups[0]} / {groups[1]}\n📢 کانال‌ها: {channels[0]} / {channels[1]}\n\n"
            f"🙋 اعضای پیام‌داده: {members}\n💎 اشتراک فعال: {paid}\n🎁 در دوره‌ی رایگان: {trial}\n🎫 تیکت باز: {tk}")

def chats_text():
    now = time.time()
    rows = sql("SELECT c.chat_id, COALESCE(g.is_paid,0), COALESCE(g.paid_until,0), COALESCE(g.join_date,0) "
               "FROM chats c LEFT JOIN groups_sub g ON g.chat_id=c.chat_id "
               "WHERE c.chat_id LIKE 'g0%' OR c.chat_id LIKE 'c0%' ORDER BY c.last_seen DESC LIMIT 30")[0]
    if not rows:
        return "هنوز گروه یا کانالی ثبت نشده است."
    def st(paid, until, join):
        if paid and (not until or until > now):
            return "💎"
        return "🎁" if join and now - join < TRIAL else "🔒"
    lines = [f"{'👥' if c.startswith('g') else '📢'} {c} {st(p, u, j)}" for c, p, u, j in rows]
    return "📋 آخرین گروه‌ها و کانال‌ها (💎 اشتراک، 🎁 رایگان، 🔒 قفل)\n\n" + "\n".join(lines)

# --- خرید اشتراک ---
async def show_plans(chat_id):
    status = check_subscription(chat_id, create=False)[1]
    text = (f"💎 خرید اشتراک\n\nوضعیت فعلی: {status}\n\n🎁 پلن رایگان: ۲۴ ساعت تست کامل امکانات\n"
            f"1️⃣ یک‌ماهه: {PLAN_INFO[1][1]} تومان\n2️⃣ سه‌ماهه: {PLAN_INFO[3][1]} تومان\n\n"
            "پلن را انتخاب کنید 👇")
    await send(chat_id, text, [[B_FREE], [P1], [P3], [B_BACK]])

async def receipt_received(chat_id, user_id, m):
    set_state(chat_id, user_id, None)
    if not OWNER:
        return await send(chat_id, "ثبت رسید هنوز فعال نشده است.", menu_for(chat_id))
    row = one("SELECT plan FROM orders WHERE chat_id=?", (chat_id,))
    plan = PLAN_INFO[row[0]][0] if row else "نامشخص"
    ch = one("SELECT channel_id FROM channels WHERE owner=?", (chat_id,))
    name = await user_label(chat_id)
    fwd_ok = False
    try:
        r = await asyncio.to_thread(requests.post, f"https://botapi.rubika.ir/v3/{TOKEN}/forwardMessage",
                                    json={"from_chat_id": chat_id, "message_id": str(m.get("message_id")), "to_chat_id": OWNER}, timeout=15)
        note(f"FWD {r.text[:200]}")
        fwd_ok = r.json().get("status") == "OK"
    except Exception:
        note(traceback.format_exc())
    cmds = f"/active {chat_id} 1\n/active {chat_id} 3"
    if ch:
        cmds += f"\n\nکانال متصل:\n/active {ch[0]} 1\n/active {ch[0]} 3"
    warn = "" if fwd_ok else "\n⚠️ فوروارد رسید انجام نشد؛ اگر عکس رسید نرسید از کاربر بخواهید مستقیم بفرستد."
    await send(OWNER, f"💳 رسید پرداخت جدید\n👤 {name}\nآیدی چت: {chat_id}\nپلن انتخابی: {plan}\n"
                      f"توضیح کاربر: {(m.get('text') or '—')[:500]}{warn}\n\nفعال‌سازی (1 = یک‌ماهه، 3 = سه‌ماهه):\n{cmds}")
    await send(chat_id, "✅ رسید شما ثبت شد و برای بررسی ارسال شد. بعد از تأیید، اشتراک فعال می‌شود و همین‌جا اطلاع می‌دهیم.", menu_for(chat_id))

_p_press = press

async def press(chat_id, user_id, button):
    if button == B_CONTACT:
        set_state(chat_id, user_id, None)
        if not is_private(chat_id):
            return await send(chat_id, "برای ثبت تیکت پشتیبانی، به پیوی ربات پیام بدهید.")
        set_state(chat_id, user_id, "contact")
        return await send(chat_id, "🎫 تیکت پشتیبانی\n\nمشکل یا پیشنهاد خود را در یک پیام بنویسید:", [[B_BACK]])
    if "خرید اشتراک" in button or button == B_PLANS_BACK:
        set_state(chat_id, user_id, None)
        return await show_plans(chat_id)
    if button == B_FREE:
        set_state(chat_id, user_id, None)
        status = check_subscription(chat_id, create=False)[1]
        return await send(chat_id, f"🎁 پلن رایگان\n\n۲۴ ساعت تست کامل امکانات، از اولین استفاده.\nوضعیت: {status}\n\n"
                                   "بعد از پایان تست، امکانات قفل می‌شود و باید اشتراک تهیه کنید.", [[P1], [P3], [B_BACK]])
    if "یک ماهه" in button or "سه ماهه" in button:
        set_state(chat_id, user_id, None)
        plan = 1 if "یک ماهه" in button else 3
        sql("REPLACE INTO orders VALUES(?,?,?)", (chat_id, plan, time.time()))
        name, price, _ = PLAN_INFO[plan]
        text = (f"💳 پرداخت کارت‌به‌کارت\n\nپلن: {name}\nمبلغ: {price} تومان\n\nشماره کارت:\n{CARD_NUMBER}\nبه نام: {CARD_OWNER}\n\n")
        if is_private(chat_id):
            text += "بعد از واریز، دکمه «📤 ارسال رسید» را بزنید و عکس رسید یا شماره پیگیری را بفرستید. پس از بررسی، اشتراک فعال می‌شود."
            return await send(chat_id, text, [[B_RECEIPT], [B_PLANS_BACK], [B_BACK]])
        text += f"بعد از واریز، به پیوی ربات بروید، «💎 خرید اشتراک» ← «📤 ارسال رسید» را بزنید و رسید را همراه آیدی این گروه بفرستید:\n{chat_id}"
        return await send(chat_id, text, [[B_PLANS_BACK], [B_BACK]])
    if button == B_RECEIPT:
        set_state(chat_id, user_id, None)
        if not is_private(chat_id):
            return await send(chat_id, "ارسال رسید از پیوی ربات انجام می‌شود.")
        set_state(chat_id, user_id, "receipt")
        return await send(chat_id, "عکس رسید پرداخت یا شماره پیگیری را همین‌جا بفرستید.\nاگر برای گروه یا کانال خرید می‌کنید، آیدی آن را هم بنویسید (آیدی گروه را با /myid در گروه می‌گیرید).", [[B_BACK]])
    if button in (B_ADMIN, A_TICKETS, A_LIST):
        set_state(chat_id, user_id, None)
        if not OWNER or chat_id != OWNER:
            return await send(chat_id, "⛔️ فقط سازنده ربات.")
        if button == B_ADMIN:
            return await send(chat_id, ADMIN_HELP, ADMIN_MENU)
        return await send(chat_id, tickets_text() if button == A_TICKETS else chats_text(), ADMIN_MENU)
    return await _p_press(chat_id, user_id, button)

# --- دستورات سازنده ---
async def owner_cmd(bot_, event):
    global OWNER
    chat_id = get_chat_id(event)
    head, _, arg = get_text(event).strip().partition(" ")
    cmd, arg = head.lstrip("/").split("@")[0].lower(), arg.strip()
    if cmd == "owner":
        if OWNER:
            return await send(chat_id, "✅ شما سازنده هستید.") if chat_id == OWNER else None
        if is_private(chat_id) and arg == KEY:
            OWNER = chat_id
            sql("REPLACE INTO kv VALUES('owner',?)", (chat_id,))
            return await send(chat_id, "✅ شما به‌عنوان سازنده ثبت شدید.", menu_for(chat_id))
        return
    if not OWNER or chat_id != OWNER:
        return
    if cmd == "tickets":
        return await send(chat_id, tickets_text())
    if cmd in ("ticket", "answer"):
        n, _, body = arg.partition(" ")
        row = one("SELECT id, chat_id, name, text, status FROM tickets WHERE id=?", (int(n),)) if n.isdecimal() else None
        if not row:
            return await send(chat_id, "تیکتی با این شماره نیست. نمونه: /ticket 5")
        if cmd == "ticket":
            return await send(chat_id, f"🎫 تیکت #{row[0]} ({'باز' if row[4] == 'open' else 'بسته'})\n👤 {row[2]}\nآیدی چت: {row[1]}\n\n{row[3]}")
        if not body.strip():
            return await send(chat_id, "استفاده: /answer شماره متن پاسخ")
        try:
            await send(row[1], f"📩 پاسخ پشتیبانی به تیکت #{row[0]}:\n\n{body.strip()}", menu_for(row[1]) if is_private(row[1]) else None)
            sql("UPDATE tickets SET status='closed', answer=? WHERE id=?", (body.strip()[:2000], row[0]))
            return await send(chat_id, "✅ پاسخ ارسال شد و تیکت بسته شد.")
        except Exception:
            note(traceback.format_exc())
            return await send(chat_id, "❌ پاسخ ارسال نشد.")
    if cmd == "active":
        parts = arg.split()
        if len(parts) != 2 or parts[1] not in ("1", "3"):
            return await send(chat_id, "استفاده: /active آیدی_چت 1  (یا 3 برای سه‌ماهه)")
        target, days = parts[0], PLAN_INFO[int(parts[1])][2]
        now = time.time()
        sql("INSERT OR IGNORE INTO groups_sub(chat_id, join_date) VALUES(?,?)", (target, now))
        cur = one("SELECT COALESCE(paid_until,0) FROM groups_sub WHERE chat_id=?", (target,))[0]
        until = max(now, cur) + days * 86400
        sql("UPDATE groups_sub SET is_paid=1, paid_until=? WHERE chat_id=?", (until, target))
        await send(chat_id, f"✅ اشتراک {target} تا {jdate(until)} فعال شد.")
        notify = target
        if target.startswith("c0"):
            row = one("SELECT owner FROM channels WHERE channel_id=?", (target,))
            notify = row[0] if row else None
        if notify:
            try:
                await send(notify, f"✅ اشتراک شما فعال شد تا {jdate(until)}. ممنون از اعتمادتان 💎")
            except Exception:
                note(traceback.format_exc())
        return
    if cmd == "revoke":
        if not arg:
            return await send(chat_id, "استفاده: /revoke آیدی_چت")
        sql("UPDATE groups_sub SET is_paid=0, paid_until=0 WHERE chat_id=?", (arg,))
        return await send(chat_id, f"✅ اشتراک {arg} لغو شد.")

for _c in ("owner", "tickets", "ticket", "answer", "active", "revoke"):
    bot.on_command(_c)(logged(owner_cmd))

# --- دریافت رسید (عکس یا متن) ---
_rc_webhook = app.view_functions["webhook"]

def webhook_receipt():
    try:
        up = (request.get_json(force=True, silent=True) or {}).get("update") or {}
        m = up.get("new_message") or {}
        chat_id, sender, text = str(up.get("chat_id", "")), str(m.get("sender_id")), (m.get("text") or "").strip()
        if m and is_private(chat_id) and text not in ALL_BUTTONS and not text.startswith("/") \
                and get_state(chat_id, sender) == "receipt":
            note("RECEIPT " + json.dumps(m, ensure_ascii=False)[:400])
            try:
                asyncio.run_coroutine_threadsafe(receipt_received(chat_id, sender, m), get_loop()).result(timeout=20)
            except concurrent.futures.TimeoutError:
                pass
            return jsonify({"status": "ok"}), 200
    except Exception:
        note(traceback.format_exc())
    return _rc_webhook()

app.view_functions["webhook"] = webhook_receipt

# ===== انتخاب زبان (فارسی / English) =====
B_LANG, L_FA, L_EN = "🌐 زبان | Language", "🇮🇷 فارسی", "🇬🇧 English"
LANG_PROMPT = "🌐 زبان خود را انتخاب کنید\nChoose your language"
WELCOME = "👋 سلام! من هوش‌یار هستم. از منوی زیر انتخاب کن 👇"
sql("CREATE TABLE IF NOT EXISTS lang(chat_id TEXT PRIMARY KEY, lang TEXT)")
if [B_LANG] not in MAIN:
    MAIN.append([B_LANG])
ALL_BUTTONS.update({B_LANG, L_FA, L_EN})

EN_PAIRS = [
    # --- دکمه‌ها ---
    ("🔙 بازگشت", "🔙 Back"),
    ("➕ ساخت نظرسنجی", "➕ Create poll"),
    ("📢 مدیریت کانال", "📢 Channel management"),
    ("💎 خرید اشتراک", "💎 Buy subscription"),
    ("🤖 هوش مصنوعی", "🤖 AI"),
    ("📚 راهنما", "📚 Help"),
    ("🛡 مدیریت گروه", "🛡 Group management"),
    ("🗳 نظرسنجی", "🗳 Polls"),
    ("📝 محتوای خودکار", "📝 Auto content"),
    ("💬 گفتگوی گروهی", "💬 Group chat"),
    ("🎫 تیکت پشتیبانی", "🎫 Support ticket"),
    ("📈 آمار ربات", "📈 Bot stats"),
    ("🔗 روشن کردن ضدلینک", "🔗 Turn on anti-link"),
    ("🔓 خاموش کردن ضدلینک", "🔓 Turn off anti-link"),
    ("⚠️ اخطار", "⚠️ Warn"),
    ("📊 تعداد اخطار", "📊 Warning count"),
    ("♻️ پاک کردن اخطار", "♻️ Clear warnings"),
    ("⛔️ مسدود کردن", "⛔️ Ban"),
    ("✅ رفع مسدودی", "✅ Unban"),
    ("📌 تنظیم موضوع", "📌 Set topic"),
    ("▶️ شروع ارسال خودکار", "▶️ Start auto-posting"),
    ("⏹ توقف ارسال خودکار", "⏹ Stop auto-posting"),
    ("⚡️ ارسال همین حالا", "⚡️ Post now"),
    ("ℹ️ وضعیت", "ℹ️ Status"),
    ("🗣 فعال کردن گفتگو", "🗣 Enable chat"),
    ("🤐 غیرفعال کردن گفتگو", "🤐 Disable chat"),
    ("🕶 ناشناس", "🕶 Anonymous"),
    ("☑️ چندگزینه‌ای", "☑️ Multiple choice"),
    ("🎓 حالت آزمون", "🎓 Quiz mode"),
    ("✅ ایجاد نظرسنجی", "✅ Publish poll"),
    ("❌ لغو", "❌ Cancel"),
    ("🔗 اتصال کانال", "🔗 Connect channel"),
    ("🌐 افزودن منبع", "🌐 Add source"),
    ("🗑 حذف منابع", "🗑 Remove sources"),
    ("▶️ فعال کردن کانال", "▶️ Activate channel"),
    ("⏹ توقف کانال", "⏹ Stop channel"),
    ("🚀 پست کانال الان", "🚀 Post to channel now"),
    ("🤖 گفتگو با هوش یار", "🤖 Chat with Hooshyar"),
    ("1️⃣ یک ماهه - 170,000 تومان", "1️⃣ 1 month - 170,000 Toman"),
    ("2️⃣ سه ماهه - 470,000 تومان", "2️⃣ 3 months - 470,000 Toman"),
    ("🌐 افزودن منبع سایت", "🌐 Add website source"),
    ("🗑 حذف منابع سایت", "🗑 Remove website sources"),
    ("🎁 پلن رایگان (۲۴ ساعت)", "🎁 Free plan (24 hours)"),
    ("📤 ارسال رسید", "📤 Send receipt"),
    ("↩️ بازگشت به پلن‌ها", "↩️ Back to plans"),
    ("🛠 پنل سازنده", "🛠 Owner panel"),
    ("🎫 تیکت‌های باز", "🎫 Open tickets"),
    ("📋 گروه‌ها و کانال‌ها", "📋 Groups & channels"),
    # --- متن‌ها ---
    ("👋 سلام! من هوش‌یار هستم. از منوی زیر انتخاب کن 👇", "👋 Hello! I am Hooshyar. Choose from the menu below 👇"),
    ("منوی اصلی 👇", "Main menu 👇"),
    ("\n\nیکی را انتخاب کنید (یا نامش را بنویسید):\n", "\n\nChoose one (or type its name):\n"),
    ("\n\nعدد را با اسلش ارسال کنید (مثلاً /1)", "\n\nSend the number with a slash (e.g. /1)"),
    ("🤖 گفتگو با هوش یار\nسؤالت را بنویس، یا بفرست:\n/ask سؤال تو", "🤖 Chat with Hooshyar\nWrite your question, or send:\n/ask your question"),
    ("📖 راهنما\n\n🛡 مدیریت گروه: ضدلینک، اخطار، مسدودسازی\n🗳 نظرسنجی: ساخت مرحله‌ای\n📝 محتوای خودکار: هر ۱۲ ساعت یک پست\n💬 گفتگوی گروهی: پاسخ به سوال‌های اعضا\n🤖 هوش مصنوعی: /ask سوال\n\nمنو: /menu",
     "📖 Help\n\n🛡 Group management: anti-link, warnings, bans\n🗳 Polls: step-by-step creation\n📝 Auto content: one post every 12 hours\n💬 Group chat: answers members' questions\n🤖 AI: /ask question\n\nMenu: /menu"),
    ("💎 اشتراک ویژه فعال است تا ", "💎 Premium subscription is active until "),
    ("💎 اشتراک ویژه فعال است", "💎 Premium subscription is active"),
    ("🎁 پلن رایگان ۲۴ ساعته فعال است (", "🎁 Free 24-hour plan is active ("),
    (" ساعت باقی‌مانده).", " hours left)."),
    ("🎁 پلن رایگان ۲۴ ساعته هنوز شروع نشده؛ با اولین استفاده از امکانات شروع می‌شود.", "🎁 The free 24-hour plan has not started yet; it starts with your first use of the features."),
    ("🔒 دوره‌ی رایگان ۲۴ ساعته یا اشتراک شما به پایان رسیده است.\nبرای استفاده از امکانات ربات باید اشتراک تهیه کنید: «💎 خرید اشتراک».",
     "🔒 Your free 24-hour period or subscription has ended.\nTo use the bot's features you need a subscription: “💎 Buy subscription”."),
    ("💎 خرید اشتراک\n\nوضعیت فعلی: ", "💎 Buy subscription\n\nCurrent status: "),
    ("\n\n🎁 پلن رایگان: ۲۴ ساعت تست کامل امکانات\n1️⃣ یک‌ماهه: ", "\n\n🎁 Free plan: 24 hours of full-feature trial\n1️⃣ 1 month: "),
    (" تومان\n2️⃣ سه‌ماهه: ", " Toman\n2️⃣ 3 months: "),
    (" تومان\n\nپلن را انتخاب کنید 👇", " Toman\n\nChoose a plan 👇"),
    ("🎁 پلن رایگان\n\n۲۴ ساعت تست کامل امکانات، از اولین استفاده.\nوضعیت: ", "🎁 Free plan\n\n24 hours of full-feature trial, starting from your first use.\nStatus: "),
    ("\n\nبعد از پایان تست، امکانات قفل می‌شود و باید اشتراک تهیه کنید.", "\n\nAfter the trial ends, the features lock and you need to buy a subscription."),
    ("💳 پرداخت کارت‌به‌کارت\n\nپلن: ", "💳 Card-to-card payment\n\nPlan: "),
    ("\nمبلغ: ", "\nAmount: "),
    (" تومان\n\nشماره کارت:\n", " Toman\n\nCard number:\n"),
    ("\nبه نام: ", "\nName: "),
    ("یک‌ماهه", "1 month"),
    ("سه‌ماهه", "3 months"),
    ("بعد از واریز، دکمه «📤 ارسال رسید» را بزنید و عکس رسید یا شماره پیگیری را بفرستید. پس از بررسی، اشتراک فعال می‌شود.",
     "After paying, tap “📤 Send receipt” and send the receipt photo or tracking number. Your subscription is activated after review."),
    ("بعد از واریز، به پیوی ربات بروید، «💎 خرید اشتراک» ← «📤 ارسال رسید» را بزنید و رسید را همراه آیدی این گروه بفرستید:\n",
     "After paying, go to the bot's private chat, tap “💎 Buy subscription” → “📤 Send receipt”, and send the receipt along with this group's ID:\n"),
    ("عکس رسید پرداخت یا شماره پیگیری را همین‌جا بفرستید.\nاگر برای گروه یا کانال خرید می‌کنید، آیدی آن را هم بنویسید (آیدی گروه را با /myid در گروه می‌گیرید).",
     "Send the payment receipt photo or tracking number here.\nIf you are buying for a group or channel, also write its ID (get a group's ID with /myid inside the group)."),
    ("✅ رسید شما ثبت شد و برای بررسی ارسال شد. بعد از تأیید، اشتراک فعال می‌شود و همین‌جا اطلاع می‌دهیم.",
     "✅ Your receipt was recorded and sent for review. After approval your subscription will be activated and we will notify you here."),
    ("ارسال رسید از پیوی ربات انجام می‌شود.", "Receipts are sent from the bot's private chat."),
    ("ثبت رسید هنوز فعال نشده است.", "Receipt submission is not active yet."),
    ("✅ اشتراک شما فعال شد تا ", "✅ Your subscription is active until "),
    (". ممنون از اعتمادتان 💎", ". Thank you for your trust 💎"),
    ("🎫 تیکت پشتیبانی\n\nمشکل یا پیشنهاد خود را در یک پیام بنویسید:", "🎫 Support ticket\n\nWrite your problem or suggestion in one message:"),
    ("برای ثبت تیکت پشتیبانی، به پیوی ربات پیام بدهید.", "To submit a support ticket, message the bot privately."),
    ("✅ تیکت شماره ", "✅ Ticket #"),
    (" ثبت شد. پاسخ از همین ربات برای شما ارسال می‌شود.", " has been submitted. The reply will be sent to you from this bot."),
    ("ثبت تیکت هنوز فعال نشده است.", "Tickets are not active yet."),
    ("❌ ثبت تیکت انجام نشد؛ بعدا دوباره امتحان کنید.", "❌ Could not submit the ticket; please try again later."),
    ("📩 پاسخ پشتیبانی:\n\n", "📩 Support reply:\n\n"),
    ("📩 پاسخ پشتیبانی به تیکت #", "📩 Support reply to ticket #"),
    ("⏳ تعداد پیام‌ها زیاد است؛ بعدا امتحان کنید.", "⏳ Too many messages; try again later."),
    ("⏳ سقف استفاده پر شده؛ کمی بعد دوباره امتحان کن.", "⏳ Usage limit reached; please try again in a bit."),
    ("⏳ سقف استفاده پر شده.", "⏳ Usage limit reached."),
    ("❌ خطا در دریافت پاسخ.", "❌ Error getting a reply."),
    ("سوالت را بنویس:", "Write your question:"),
    ("این بخش مخصوص گروه است. ربات را به گروه اضافه و ادمین کنید، سپس در گروه /menu بزنید.", "This section is for groups only. Add the bot to a group and make it an admin, then send /menu in the group."),
    ("این بخش مخصوص گروه است.", "This section is for groups only."),
    ("⛔️ فقط ادمین‌ها.", "⛔️ Admins only."),
    ("⛔️ فقط سازنده ربات.", "⛔️ Bot owner only."),
    ("⛔️ روی ادمین‌ها اعمال نمی‌شود.", "⛔️ This cannot be applied to admins."),
    ("⛔️ کاربر با ۳ اخطار اخراج شد.", "⛔️ The user was removed after 3 warnings."),
    ("⛔️ کاربر مسدود شد.", "⛔️ The user was banned."),
    ("✅ کاربر آزاد شد.", "✅ The user was unbanned."),
    ("✅ اخطارها پاک شد.", "✅ Warnings cleared."),
    ("❌ انجام نشد. مطمئن شوید ربات ادمین است.", "❌ Failed. Make sure the bot is an admin."),
    ("📊 این کاربر ", "📊 This user has "),
    (" اخطار دارد.", " warning(s)."),
    ("⚠️ اخطار ", "⚠️ Warning "),
    ("/3 ثبت شد.", "/3 recorded."),
    ("روی پیام کاربر ریپلای کنید و هر چیزی بنویسید.", "Reply to the user's message and write anything."),
    ("این پیام را نمی‌شناسم؛ روی یک پیام جدیدتر کاربر ریپلای کنید.", "I don't recognize this message; reply to a newer message from the user."),
    ("✅ ضدلینک روشن شد.", "✅ Anti-link is on."),
    ("✅ ضدلینک خاموش شد.", "✅ Anti-link is off."),
    ("سوال و گزینه‌ها را این‌طور بفرستید:\nسوال | گزینه ۱ | گزینه ۲", "Send the question and options like this:\nQuestion | Option 1 | Option 2"),
    ("⚠️ حداقل ۱ سوال و ۲ گزینه لازم است:\nسوال | گزینه ۱ | گزینه ۲", "⚠️ At least 1 question and 2 options are required:\nQuestion | Option 1 | Option 2"),
    ("خط اول سؤال و بعد ۲ تا ۱۰ گزینه، هر کدام در یک خط.", "First line the question, then 2 to 10 options, one per line."),
    ("\n\nپاسخ درست: ", "\n\nCorrect answer: "),
    ("شماره‌اش را بفرستید", "send its number"),
    (": روشن", ": On"),
    (": خاموش", ": Off"),
    ("لغو شد.", "Cancelled."),
    ("✅ ساخته شد.", "✅ Created."),
    ("❌ ساخت نظرسنجی انجام نشد.", "❌ Could not create the poll."),
    ("اول شماره‌ی پاسخ درست را بفرستید.", "First send the number of the correct answer."),
    ("موضوع گروه را بنویسید:", "Write the group topic:"),
    ("اول «📌 تنظیم موضوع» را بزنید.", "First tap “📌 Set topic”."),
    ("✅ موضوع تنظیم شد: ", "✅ Topic set: "),
    ("📌 موضوع: ", "📌 Topic: "),
    ("\nارسال خودکار: ", "\nAuto-posting: "),
    ("تنظیم نشده", "Not set"),
    ("روشن ✅", "On ✅"),
    ("خاموش ❌", "Off ❌"),
    ("✅ ارسال خودکار روشن شد.", "✅ Auto-posting is on."),
    ("⏹ ارسال خودکار خاموش شد.", "⏹ Auto-posting is off."),
    ("🗣 گفتگو فعال شد.", "🗣 Chat enabled."),
    ("🤐 گفتگو غیرفعال شد.", "🤐 Chat disabled."),
    ("❌ ساخت پست ناموفق بود.", "❌ Post creation failed."),
    ("✅ پست ارسال شد.", "✅ Post sent."),
    ("مدیریت کانال از پیوی ربات انجام می‌شود.", "Channel management is done from the bot's private chat."),
    ("📢 مدیریت کانال\nربات باید ادمین کانال باشد.", "📢 Channel management\nThe bot must be an admin of the channel."),
    ("اول «🔗 اتصال کانال» را انجام دهید.", "First do “🔗 Connect channel”."),
    ("ربات را ادمین کانال کنید و این کد را تا یک ساعت در کانال بفرستید:\n", "Make the bot an admin of your channel and send this code in the channel within one hour:\n"),
    ("آدرس سایت (یا RSS آن) را بفرستید، مثلا https://example.com", "Send the website address (or its RSS), e.g. https://example.com"),
    ("منابع حذف شدند.", "Sources removed."),
    ("✅ منبع اضافه شد. حالا «▶️ شروع ارسال خودکار» یا «⚡️ ارسال همین حالا» را بزنید.", "✅ Source added. Now tap “▶️ Start auto-posting” or “⚡️ Post now”."),
    ("✅ منبع اضافه شد.", "✅ Source added."),
    ("❌ از این آدرس مطلبی پیدا نشد. آدرس سایت یا RSS را درست بفرستید.", "❌ No content found at this address. Send a correct website or RSS address."),
    ("منابع سایت گروه حذف شد.", "The group's website sources were removed."),
    ("✅ کانال متصل شد.", "✅ Channel connected."),
    ("مطلب تازه‌ای در منابع نبود.", "No new content in the sources."),
    ("اول یک منبع اضافه کنید یا چند پست در کانال بفرستید.", "First add a source or send a few posts in the channel."),
    ("❌ ارسال ناموفق بود.", "❌ Sending failed."),
    ("\n\nمنبع: ", "\n\nSource: "),
    ("⏹ متوقف شد.", "⏹ Stopped."),
    ("✅ هر ۱۲ ساعت یک پست ارسال می‌شود.", "✅ One post will be sent every 12 hours."),
    ("این گزینه به‌زودی فعال می‌شود.", "This option will be available soon."),
]
_ZW = "\u200c"
def _zs(s):
    return s.replace(_ZW, "")
_EN = {_zs(k): v for k, v in EN_PAIRS}
_EN_KEYS = sorted(_EN, key=len, reverse=True)
_FA_RE = re.compile(r"[\u0600-\u06FF]")

def tr(text):
    t = _zs(text)
    for k in _EN_KEYS:
        if k in t:
            t = t.replace(k, _EN[k])
    return t

REV = {}
for _b in ALL_BUTTONS | {P_ANON, P_MULTI, P_QUIZ, P_SEND, P_CANCEL}:
    _e = tr(_b)
    if _e != _zs(_b) and not _FA_RE.search(_e):
        REV[_e] = _b

def fa_text(t):
    t = (t or "").strip()
    if t in REV:
        return REV[t]
    head, sep, rest = t.partition(":")
    if sep and head.strip() in REV:
        return REV[head.strip()] + sep + rest
    return t

def lang_of(chat_id):
    row = one("SELECT lang FROM lang WHERE chat_id=?", (chat_id,))
    return row[0] if row else None

# ترجمه‌ی خروجی (همه‌ی پیام‌ها و دکمه‌ها از این‌جا رد می‌شوند)
_tr_prev = _prev_send

async def _prev_send(chat_id, text, menu=None):
    if lang_of(chat_id) == "en":
        text = tr(text)
        if menu:
            menu = [[tr(b) for b in row] for row in menu]
    return await _tr_prev(chat_id, text, menu)

# اولین /start: اول زبان را بپرس
_lg_send = send

async def send(chat_id, text, menu=None):
    if text.startswith("👋 سلام! من هوش") and lang_of(chat_id) is None:
        return await _lg_send(chat_id, LANG_PROMPT, [[L_FA, L_EN]])
    return await _lg_send(chat_id, text, menu)

_lg_press = press

async def press(chat_id, user_id, button):
    if button in (B_LANG, L_FA, L_EN):
        set_state(chat_id, user_id, None)
        if is_group(chat_id) and not await is_admin(chat_id, user_id):
            return await send(chat_id, "⛔️ فقط ادمین‌ها.")
        if button == B_LANG:
            return await send(chat_id, LANG_PROMPT, [[L_FA, L_EN]])
        sql("REPLACE INTO lang VALUES(?,?)", (chat_id, "fa" if button == L_FA else "en"))
        return await send(chat_id, WELCOME, menu_for(chat_id))
    return await _lg_press(chat_id, user_id, button)

_lg_inline = inline_press

async def inline_press(chat_id, user_id, button):
    return await _lg_inline(chat_id, user_id, fa_text(button))

# پاسخ هوش مصنوعی به زبان چت
_lg_ai = ai_reply

async def ai_reply(chat_id, question):
    if lang_of(chat_id) == "en":
        question = "Answer in English.\n" + question
    return await _lg_ai(chat_id, question)

# پیام‌های ورودی: دکمه‌ی انگلیسی را به دکمه‌ی اصلی تبدیل کن (باید بیرونی‌ترین لایه باشد)
_ln_webhook = app.view_functions["webhook"]

def webhook_lang():
    try:
        d = request.get_json(force=True, silent=True) or {}
        m = (d.get("update") or {}).get("new_message")
        if m and m.get("text"):
            m["text"] = fa_text(m["text"])
        inl = d.get("inline_message")
        if inl:
            aux = inl.get("aux_data") or {}
            if aux.get("button_id"):
                aux["button_id"] = fa_text(aux["button_id"])
            if inl.get("text"):
                inl["text"] = fa_text(inl["text"])
    except Exception:
        note(traceback.format_exc())
    return _ln_webhook()

app.view_functions["webhook"] = webhook_lang
