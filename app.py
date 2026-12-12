import os
import re
import time
import asyncio
import hmac
import inspect
import sqlite3
import threading
import traceback

import requests
from flask import Flask, request, jsonify, abort
from maxrubika import Bot

app = Flask(__name__)

# ==========================================
# ⚙️ تنظیمات اصلی
# ==========================================
TOKEN = os.environ.get("RUBIKA_BOT_TOKEN")
KEY = os.environ.get("WEBHOOK_KEY", "")
AI_KEY = os.environ.get("AI_KEY", "") 
AI_MODEL = os.environ.get("AI_MODEL", "gpt-6.2-sol")

BASE_URL = "https://naservicebot.pb3.ir/hooshyar"
WEBHOOK_URL = f"{BASE_URL}/webhook"
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db")

AI_PER_CHAT_HOUR = 20
AI_GLOBAL_DAY = 500

bot = Bot(TOKEN)

LINK_RE = re.compile(
    r"(https?://|www\.|rubika\.ir/|t\.me/|\b[\w-]+\.(com|ir|net|org|me|io)\b)",
    re.I,
)

_loop = None
_loop_lock = threading.Lock()
_rl = {}
_rl_lock = threading.Lock()

def get_loop():
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True).start()
        return _loop

def key_ok(key):
    return bool(KEY) and hmac.compare_digest(str(key), KEY)

def ai_allowed(chat_id):
    now = time.time()
    cid = str(chat_id)
    with _rl_lock:
        if len(_rl) > 5000: _rl.clear()
        day = [t for t in _rl.get("__global__", []) if now - t < 86400]
        hour = [t for t in _rl.get(cid, []) if now - t < 3600]
        ok = len(day) < AI_GLOBAL_DAY and len(hour) < AI_PER_CHAT_HOUR
        if ok:
            day.append(now)
            hour.append(now)
        _rl["__global__"] = day
        _rl[cid] = hour
        return ok

def g(event, *names):
    for n in names:
        v = getattr(event, n, None)
        if v is not None: return v
    return None

def get_chat_id(event): return g(event, "chat_id", "object_guid")
def get_sender_id(event): return g(event, "sender_id", "sender_guid", "user_id")
def get_text(event): return g(event, "text", "message_text") or ""
def get_msg_id(event): return g(event, "message_id", "msg_id")
def is_group(chat_id): return str(chat_id).startswith("g0")
def is_private(chat_id): return str(chat_id).startswith("b0")

def get_reply_user_id(event):
    reply = getattr(event, "reply_to_message", None)
    if reply: return g(reply, "sender_id", "sender_guid", "user_id")
    return None

# ==========================================
# 🗄️ دیتابیس (اضافه شدن تنظیمات موضوع و ارسال خودکار)
# ==========================================
def db():
    conn = sqlite3.connect(DB_PATH)
    # ساخت جدول با فیلدهای جدید
    conn.execute(
        "CREATE TABLE IF NOT EXISTS settings("
        "chat_id TEXT PRIMARY KEY, "
        "antilink INTEGER DEFAULT 0, "
        "topic TEXT DEFAULT '', "
        "autopost INTEGER DEFAULT 0, "
        "last_post_time REAL DEFAULT 0)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS groups_sub(chat_id TEXT PRIMARY KEY, join_date REAL, is_paid INTEGER DEFAULT 0)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS warnings("
        "chat_id TEXT, user_id TEXT, warn_count INTEGER DEFAULT 0, "
        "PRIMARY KEY (chat_id, user_id))"
    )
    return conn

def check_subscription(chat_id):
    conn = db()
    row = conn.execute("SELECT join_date, is_paid FROM groups_sub WHERE chat_id=?", (str(chat_id),)).fetchone()
    if not row:
        now = time.time()
        conn.execute("INSERT INTO groups_sub(chat_id, join_date, is_paid) VALUES(?, ?, 0)", (str(chat_id), now))
        conn.commit()
        conn.close()
        return True, "🎁 ۳ روز رایگان شما فعال شد!"
    else:
        join_date, is_paid = row
        conn.close()
        if is_paid: return True, "💎 اشتراک ویژه فعال است."
        if time.time() - join_date < 3 * 86400: return True, "🎁 در دوره رایگان هستید."
        return False, "⚠️ دوره رایگان ۳ روزه به پایان رسیده است."

def get_warn_count(chat_id, user_id):
    conn = db()
    row = conn.execute("SELECT warn_count FROM warnings WHERE chat_id=? AND user_id=?", (str(chat_id), str(user_id))).fetchone()
    conn.close()
    return row[0] if row else 0

def add_warn(chat_id, user_id):
    count = get_warn_count(chat_id, user_id) + 1
    conn = db()
    conn.execute(
        "INSERT INTO warnings(chat_id, user_id, warn_count) VALUES(?, ?, ?) "
        "ON CONFLICT(chat_id, user_id) DO UPDATE SET warn_count=excluded.warn_count",
        (str(chat_id), str(user_id), count),
    )
    conn.commit()
    conn.close()
    return count

def reset_warn(chat_id, user_id):
    conn = db()
    conn.execute("DELETE FROM warnings WHERE chat_id=? AND user_id=?", (str(chat_id), str(user_id)))
    conn.commit()
    conn.close()

# ==========================================
# 🤖 هوش مصنوعی
# ==========================================
def ask_ai(question):
    if not AI_KEY: return "کلید هوش مصنوعی تنظیم نشده است."
    r = requests.post(
        "https://api.gapgpt.app/v1/chat/completions",
        headers={"Authorization": f"Bearer {AI_KEY}", "Content-Type": "application/json"},
        json={
            "model": AI_MODEL,
            "messages": [
                {"role": "system", "content": "تو هوش‌یار هستی، دستیار هوشمند گروه‌ها. کوتاه، مفید، صمیمی و به فارسی روان پاسخ بده."},
                {"role": "user", "content": question}
            ],
            "max_tokens": 500, "temperature": 0.7
        }, timeout=25,
    )
    try: return r.json()["choices"][0]["message"]["content"]
    except: return "پاسخی دریافت نشد."

async def ai_reply(event, chat_id, question):
    allowed, msg = check_subscription(chat_id)
    if not allowed: return await event.reply(msg)
    if not ai_allowed(chat_id): return await event.reply("⏳ سقف استفاده‌ی هوشمند پر شده؛ کمی بعد دوباره امتحان کن.")
    try:
        answer = await asyncio.to_thread(ask_ai, question)
        await event.reply(answer)
    except Exception:
        await event.reply("❌ خطا در دریافت پاسخ.")

# ==========================================
# 🛡️ توابع کمکی مدیریت
# ==========================================
async def call(result):
    if inspect.isawaitable(result): return await result
    return result

async def is_admin(chat_id, user_id):
    try: return bool(await call(bot.member_is_admin(chat_id, user_id)))
    except: return False

def antilink_on(chat_id):
    conn = db()
    row = conn.execute("SELECT antilink FROM settings WHERE chat_id=?", (str(chat_id),)).fetchone()
    conn.close()
    return bool(row and row[0])

def set_antilink(chat_id, value):
    conn = db()
    conn.execute(
        "INSERT INTO settings(chat_id, antilink) VALUES(?, ?) ON CONFLICT(chat_id) DO UPDATE SET antilink=excluded.antilink",
        (str(chat_id), 1 if value else 0),
    )
    conn.commit()
    conn.close()

# ==========================================
# 🎛️ منو و راهنما
# ==========================================
@bot.on_command("start")
async def start_handler(bot, event):
    chat_id = get_chat_id(event)
    menu_keypad = {
        "rows": [
            {"buttons": [
                {"id": "btn_help", "type": "Simple", "button_text": "📚 راهنما"},
                {"id": "btn_ai", "type": "Simple", "button_text": "🤖 هوش مصنوعی"}
            ]},
            {"buttons": [{"id": "btn_sub", "type": "Simple", "button_text": "💎 خرید اشتراک"}]}
        ]
    }
    if is_group(chat_id):
        allowed, sub_msg = check_subscription(chat_id)
        text = f"سلام! من هوش‌یار هستم؛ دستیار هوشمند گروه شما.\n\nوضعیت: {sub_msg}"
    else:
        text = "👋 سلام! من هوش‌یار هستم؛ دستیار هوشمند گروه و کانال تو.\nبرای دسترسی سریع از منوی پایین استفاده کن. 👇"
    try: await bot.send_message(chat_id=chat_id, text=text, chat_keypad=menu_keypad)
    except: await event.reply(text)

@bot.on_command("help")
async def help_handler(bot, event):
    await event.reply(
        "📖 راهنما\n\n"
        "👮‍♂️ دستورات مدیریتی (فقط ادمین):\n"
        "/settings ← پنل مدیریت\n"
        "/settopic [موضوع] ← تنظیم موضوع برای ارسال خودکار\n"
        "/autopost on/off ← روشن/خاموش کردن ارسال خودکار\n"
        "/warn (ریپلای) ← اخطار به کاربر\n"
        "/antilink on/off ← حذف لینک\n"
        "/ban و /unban ← مسدود کردن\n\n"
        "🗳 دستورات عمومی:\n"
        "/poll سوال | گزینه۱ | گزینه۲\n"
        "/ask سوال ← پاسخ هوشمند"
    )

# ==========================================
# ⚙️ پنل مدیریت (دکمه‌های شیشه‌ای)
# ==========================================
@bot.on_command("settings")
async def settings_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not is_group(chat_id): return await event.reply("این دستور فقط در گروه‌ها کار می‌کند.")
    if not await is_admin(chat_id, sender): return await event.reply("⛔️ فقط ادمین‌ها دسترسی دارند.")
    
    status = "روشن ✅" if antilink_on(chat_id) else "خاموش ❌"
    
    inline_keypad = {
        "rows": [
            {"buttons": [{"id": "btn_toggle_link", "type": "Callback", "button_text": f"ضد لینک: {status}", "callback_data": "toggle_antilink"}]},
            {"buttons": [{"id": "btn_close", "type": "Callback", "button_text": "بستن پنل 🗑", "callback_data": "close_panel"}]}
        ]
    }
    await bot.send_message(chat_id=chat_id, text="⚙️ **پنل مدیریت هوش‌یار**\nتنظیمات گروه:", chat_keypad=inline_keypad)

@bot.on_callback_query()
async def callback_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    data = getattr(event, "data", "")
    
    if data == "close_panel":
        try: await call(bot.delete_message(chat_id, get_msg_id(event)))
        except: pass
        return

    if data == "toggle_antilink":
        if not await is_admin(chat_id, sender):
            return await event.answer("⛔️ فقط ادمین‌ها می‌توانند تغییر دهند.", show_alert=True)
        
        new_state = not antilink_on(chat_id)
        set_antilink(chat_id, new_state)
        status = "روشن ✅" if new_state else "خاموش ❌"
        
        inline_keypad = {
            "rows": [
                {"buttons": [{"id": "btn_toggle_link", "type": "Callback", "button_text": f"ضد لینک: {status}", "callback_data": "toggle_antilink"}]},
                {"buttons": [{"id": "btn_close", "type": "Callback", "button_text": "بستن پنل 🗑", "callback_data": "close_panel"}]}
            ]
        }
        try: await call(bot.edit_message_text(chat_id=chat_id, message_id=get_msg_id(event), text="⚙️ **پنل مدیریت هوش‌یار**\nتنظیمات گروه:", chat_keypad=inline_keypad))
        except: pass
        await event.answer(f"ضد لینک {status} شد.")

# ==========================================
# 🚨 سیستم اخطار
# ==========================================
@bot.on_command("warn")
async def warn_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    
    target_id = get_reply_user_id(event)
    if not target_id: return await event.reply("⚠️ لطفاً روی پیام کاربر مورد نظر ریپلای کنید و سپس /warn را بزنید.")

    count = add_warn(chat_id, target_id)
    if count >= 3:
        try:
            await call(bot.ban_member(chat_id, target_id))
            reset_warn(chat_id, target_id)
            await event.reply(f"⛔️ کاربر به دلیل دریافت ۳ اخطار از گروه اخراج شد.")
        except: await event.reply("❌ تلاش برای اخراج کاربر ناموفق بود (ربات را ادمین کنید).")
    else: await event.reply(f"⚠️ اخطار {count}/3 به کاربر داده شد.")

@bot.on_command("warns")
async def warns_handler(bot, event):
    chat_id = get_chat_id(event)
    target_id = get_reply_user_id(event)
    if not target_id: return await event.reply("⚠️ روی پیام کاربر ریپلای کنید.")
    count = get_warn_count(chat_id, target_id)
    await event.reply(f"📊 این کاربر {count} اخطار دارد.")

@bot.on_command("resetwarn")
async def resetwarn_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    target_id = get_reply_user_id(event)
    if not target_id: return await event.reply("⚠️ روی پیام کاربر ریپلای کنید.")
    reset_warn(chat_id, target_id)
    await event.reply("✅ اخطارهای کاربر پاک شد.")

# ==========================================
# 🗳 نظرسنجی و ارسال خودکار محتوا
# ==========================================
@bot.on_command("poll")
async def poll_handler(bot, event):
    chat_id = get_chat_id(event)
    body = get_text(event).partition(" ")[2].strip()
    
    if not body:
        return await event.reply("🗳 **راهنمای ساخت نظرسنجی:**\n\nفرمت ارسال:\n`/poll سوال | گزینه ۱ | گزینه ۲ | گزینه ۳`\n\nمثال:\n`/poll بهترین زبان برنامه‌نویسی؟ | پایتون | جاوا | سی‌شارپ`")
    
    parts = [p.strip() for p in body.split("|") if p.strip()]
    if len(parts) < 3:
        return await event.reply("⚠️ شما باید حداقل ۱ سوال و ۲ گزینه وارد کنید.\nمثال: `/poll سوال | گزینه ۱ | گزینه ۲`")
    
    try:
        await call(bot.send_poll(chat_id, parts[0], parts[1:]))
    except Exception as e:
        await event.reply("❌ ساخت نظرسنجی انجام نشد. (ممکن است ربات ادمین نباشد).")

@bot.on_command("settopic")
async def settopic_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    
    topic = get_text(event).partition(" ")[2].strip()
    if not topic:
        return await event.reply("استفاده: `/settopic موضوع گروه` (مثلاً: برنامه‌نویسی پایتون)")
    
    conn = db()
    conn.execute(
        "INSERT INTO settings(chat_id, topic) VALUES(?, ?) ON CONFLICT(chat_id) DO UPDATE SET topic=excluded.topic",
        (str(chat_id), topic)
    )
    conn.commit()
    conn.close()
    await event.reply(f"✅ موضوع گروه روی «{topic}» تنظیم شد.\nحالا با دستور `/autopost on` ارسال خودکار را روشن کنید.")

@bot.on_command("autopost")
async def autopost_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    
    parts = get_text(event).split()
    if len(parts) < 2 or parts[1].lower() not in ("on", "off"):
        return await event.reply("استفاده: `/autopost on` یا `/autopost off`")
    
    on = 1 if parts[1].lower() == "on" else 0
    conn = db()
    conn.execute(
        "INSERT INTO settings(chat_id, autopost) VALUES(?, ?) ON CONFLICT(chat_id) DO UPDATE SET autopost=excluded.autopost",
        (str(chat_id), on)
    )
    conn.commit()
    conn.close()
    await event.reply("✅ ارسال خودکار روشن شد. (هر ۱۲ ساعت یک پست مرتبط ارسال می‌شود)" if on else "❌ ارسال خودکار خاموش شد.")

# ==========================================
# 🧠 موتور ارسال خودکار (در پس‌زمینه اجرا می‌شود)
# ==========================================
def autopost_worker():
    while True:
        try:
            conn = db()
            # گروه‌هایی که ارسال خودکار دارند و از آخرین پستشان بیش از ۱۲ ساعت گذشته
            now = time.time()
            rows = conn.execute("SELECT chat_id, topic FROM settings WHERE autopost=1 AND (last_post_time=0 OR last_post_time < ?)", (now - 43200,)).fetchall()
            conn.close()

            for chat_id, topic in rows:
                if topic:
                    prompt = f"یک پست کوتاه، جذاب، آموزنده و با ایموجی به زبان فارسی درباره موضوع «{topic}» بنویس. این پست قرار است در یک گروه یا کانال ارسال شود."
                    post_text = ask_ai(prompt)
                    
                    if post_text and "پاسخی دریافت نشد" not in post_text:
                        try:
                            # ارسال به گروه
                            asyncio.run_coroutine_threadsafe(
                                bot.send_message(chat_id, post_text), get_loop()
                            ).result(timeout=10)
                            
                            # آپدیت زمان آخرین پست
                            conn = db()
                            conn.execute("UPDATE settings SET last_post_time=? WHERE chat_id=?", (time.time(), chat_id))
                            conn.commit()
                            conn.close()
                        except Exception as e:
                            print(f"Autopost Error for {chat_id}: {e}")
        except Exception as e:
            print(f"Worker Error: {e}")
        
        # هر ۱ ساعت یک بار چک می‌کند که آیا ۱۲ ساعت گذشته یا نه
        time.sleep(3600)

# شروع ترد پس‌زمینه هنگام بالا آمدن برنامه
threading.Thread(target=autopost_worker, daemon=True).start()


# ==========================================
# 🛡️ مدیریت پایه (بن و ضدلینک)
# ==========================================
@bot.on_command("antilink")
async def antilink_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    parts = get_text(event).split()
    if len(parts) < 2 or parts[1].lower() not in ("on", "off"):
        return await event.reply("استفاده: /antilink on یا /antilink off")
    on = parts[1].lower() == "on"
    set_antilink(chat_id, on)
    await event.reply("✅ ضدلینک روشن شد." if on else "✅ ضدلینک خاموش شد.")

@bot.on_command("ban")
async def ban_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    target_id = get_reply_user_id(event)
    parts = get_text(event).split()
    if not target_id and len(parts) > 1: target_id = parts[1]
    if not target_id: return await event.reply("استفاده: روی پیام ریپلای کنید یا /ban شناسه")
    try:
        await call(bot.ban_member(chat_id, target_id))
        await event.reply("✅ کاربر بن شد.")
    except: await event.reply("❌ بن انجام نشد.")

@bot.on_command("unban")
async def unban_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    parts = get_text(event).split()
    if len(parts) < 2: return await event.reply("استفاده: /unban شناسه")
    try:
        await call(bot.unban_member(chat_id, parts[1]))
        await event.reply("✅ کاربر آزاد شد.")
    except: await event.reply("❌ انجام نشد.")

@bot.on_command("ask")
async def ask_handler(bot, event):
    q = get_text(event).partition(" ")[2].strip()
    if not q: return await event.reply("استفاده: /ask سوال شما")
    await ai_reply(event, get_chat_id(event), q)

# ==========================================
# 📩 هندلر پیام‌ها
# ==========================================
@bot.on_message()
async def message_handler(bot, event):
    text = get_text(event)
    if not text or text.startswith("/"): return
    chat_id, sender = get_chat_id(event), get_sender_id(event)

    if text == "📚 راهنما": return await help_handler(bot, event)
    elif text == "🤖 هوش مصنوعی": return await event.reply("سوال خود را بنویسید تا با هوش مصنوعی پاسخ دهم:")
    elif text == "💎 خرید اشتراک": return await event.reply("به زودی لینک درگاه پرداخت اینجا قرار می‌گیرد.")

    if is_group(chat_id) and antilink_on(chat_id) and LINK_RE.search(text):
        if not await is_admin(chat_id, sender):
            try: await call(bot.delete_message(chat_id, get_msg_id(event)))
            except: pass
            return

    if is_private(chat_id): return await ai_reply(event, chat_id, text)

    if is_group(chat_id):
        bot_username = "@HooshyarSmart_bot"
        is_mentioned = bot_username in text
        reply_to = getattr(event, "reply_to_message_id", None)
        if is_mentioned:
            clean_text = text.replace(bot_username, "").strip()
            if clean_text: await ai_reply(event, chat_id, clean_text)
        elif reply_to:
            await ai_reply(event, chat_id, text)

# ==========================================
# 🌐 وب‌سرور
# ==========================================
@app.route("/webhook", methods=["POST", "GET"])
def webhook():
    if request.method == "GET": return "ok", 200
    try:
        data = request.get_json(force=True, silent=True) or {}
        event = None
        if "inline_message" in data:
            raw = data["inline_message"]; raw["type"] = "InlineMessage"
            event = bot._parse_raw_update(raw)
        elif "update" in data:
            event = bot._parse_raw_update(data["update"])
        if event is not None:
            fut = asyncio.run_coroutine_threadsafe(bot._safe_feed(event), get_loop())
            fut.result(timeout=40)
    except Exception: traceback.print_exc()
    return jsonify({"status": "ok"}), 200

@app.route("/", methods=["GET"])
def index(): return "Hooshyar Bot is Running! 🤖", 200

@app.route("/set-webhook/<key>", methods=["GET"])
def set_webhook(key):
    if not key_ok(key): abort(404)
    api = f"https://botapi.rubika.ir/v3/{TOKEN}/updateBotEndpoints"
    out = []
    try:
        for t in ("ReceiveUpdate", "ReceiveInlineMessage"):
            r = requests.post(api, json={"url": WEBHOOK_URL, "type": t}, timeout=20)
            out.append(f"{t}: {r.text}")
        return "\n".join(out), 200
    except Exception as e: return f"ERROR {e}", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)