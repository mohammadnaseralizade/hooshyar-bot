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
# ⚙️ تنظیمات اصلی (متغیرهای محیطی)
# ==========================================
TOKEN = os.environ.get("RUBIKA_BOT_TOKEN")
KEY = os.environ.get("WEBHOOK_KEY", "")
AI_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = os.environ.get("AI_MODEL", "claude-sonnet-5-5")

# مسیر فعلی هاست شما
BASE_URL = "https://naservicebot.pb3.ir/hooshyar"
WEBHOOK_URL = f"{BASE_URL}/webhook"
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.db")

# محدودیت‌های استفاده از هوش مصنوعی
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
        if len(_rl) > 5000:
            _rl.clear()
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
        if v is not None:
            return v
    return None


def get_chat_id(event):
    return g(event, "chat_id", "object_guid")


def get_sender_id(event):
    return g(event, "sender_id", "sender_guid", "user_id")


def get_text(event):
    return g(event, "text", "message_text") or ""


def get_msg_id(event):
    return g(event, "message_id", "msg_id")


def is_group(chat_id):
    return str(chat_id).startswith("g0")


def is_private(chat_id):
    return str(chat_id).startswith("b0")


# ==========================================
# 🗄️ بخش دیتابیس و سیستم اشتراک ۳ روزه
# ==========================================
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS settings("
        "chat_id TEXT PRIMARY KEY, antilink INTEGER DEFAULT 0)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS groups_sub("
        "chat_id TEXT PRIMARY KEY, join_date REAL, is_paid INTEGER DEFAULT 0)"
    )
    return conn


def check_subscription(chat_id):
    """بررسی وضعیت اشتراک گروه. اگر گروه جدید باشد، ۳ روز رایگان فعال می‌کند."""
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
        if is_paid:
            return True, "💎 اشتراک ویژه فعال است."
        if time.time() - join_date < 3 * 86400:
            return True, "🎁 در دوره رایگان هستید."
        else:
            return False, "⚠️ دوره رایگان ۳ روزه به پایان رسیده است. برای ادامه، اشتراک تهیه کنید."


# ==========================================
# 🤖 بخش هوش مصنوعی
# ==========================================
def ask_ai(question):
    if not AI_KEY:
        return "کلید هوش مصنوعی تنظیم نشده است."
    
    # آدرس استاندارد GapGPT
    url = "https://api.gapgpt.app/v1/chat/completions"
    
    r = requests.post(
        url, 
        headers={
            "Authorization": f"Bearer {AI_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": "gpt-6.2-sol", # نام مدلی که انتخاب کردید
            "messages": [
                {"role": "system", "content": "تو هوش‌یار هستی، دستیار هوشمند گروه‌ها. کوتاه، مفید، صمیمی و به فارسی روان پاسخ بده."},
                {"role": "user", "content": question}
            ],
            "max_tokens": 500,
            "temperature": 0.7
        },
        timeout=25,
    )
    data = r.json()
    try:
        return data["choices"][0]["message"]["content"]
    except Exception as e:
        print(f"AI Error: {e} - {data}") # برای دیدن خطا در لاگ‌ها
        return "پاسخی دریافت نشد. (مشکل در ارتباط با هوش مصنوعی)"


async def ai_reply(event, chat_id, question):
    allowed, msg = check_subscription(chat_id)
    if not allowed:
        await event.reply(msg)
        return

    if not ai_allowed(chat_id):
        await event.reply("⏳ سقف استفاده‌ی هوشمند پر شده؛ کمی بعد دوباره امتحان کن.")
        return
    try:
        answer = await asyncio.to_thread(ask_ai, question)
        await event.reply(answer)
    except Exception:
        traceback.print_exc()
        await event.reply("❌ خطا در دریافت پاسخ.")


# ==========================================
# 🎛️ بخش هندلرهای اصلی و منوی پایین
# ==========================================
@bot.on_command("start")
async def start_handler(bot, event):
    chat_id = get_chat_id(event)
    is_grp = is_group(chat_id)
    
    # ✅ ساختار صحیح chat_keypad طبق مستندات maxrubika
    menu_keypad = {
        "rows": [
            {
                "buttons": [
                    {"id": "btn_help", "type": "Simple", "button_text": "📚 راهنما"},
                    {"id": "btn_ai", "type": "Simple", "button_text": "🤖 هوش مصنوعی"}
                ]
            },
            {
                "buttons": [
                    {"id": "btn_sub", "type": "Simple", "button_text": "💎 خرید اشتراک"}
                ]
            }
        ]
    }

    if is_grp:
        allowed, sub_msg = check_subscription(chat_id)
        text = f"سلام! من هوش‌یار هستم؛ دستیار هوشمند گروه شما.\n\nوضعیت: {sub_msg}\nبرای دسترسی سریع از منوی پایین استفاده کنید. 👇"
    else:
        text = (
            "👋 سلام! من هوش‌یار هستم؛ دستیار هوشمند گروه و کانال تو.\n\n"
            "🤖 می‌تونم گروهت رو مدیریت کنم، نظرسنجی بسازم و مثل یک عضو باهوش توی چت پاسخ بدم.\n\n"
            "🎁 ۳ روز اول کاملاً رایگانه! برای شروع من رو به گروهت اضافه کن.\n"
            "برای دسترسی سریع از منوی پایین استفاده کن. 👇"
        )
    
    try:
        await bot.send_message(
            chat_id=chat_id, 
            text=text, 
            chat_keypad=menu_keypad,
            resize_keyboard=True,
            one_time_keyboard=False
        )
    except Exception as e:
        print(f"Keypad send error: {e}")
        await event.reply(text)


@bot.on_command("help")
async def help_handler(bot, event):
    await event.reply(
        "📖 راهنما\n\n"
        "/ask سوال ← پاسخ هوشمند\n"
        "/poll سوال | گزینه۱ | گزینه۲ ← نظرسنجی\n"
        "/antilink on یا off ← حذف لینک (ادمین)\n"
        "/ban شناسه و /unban شناسه ← (ادمین)\n\n"
        "💡 در گروه‌ها، کافیست روی پیام ربات ریپلای کنید یا ربات را منشن کنید تا پاسخ هوشمند بگیرید."
    )


# ==========================================
# 🛡️ بخش مدیریت گروه
# ==========================================
async def is_admin(chat_id, user_id):
    try:
        return bool(await call(bot.member_is_admin(chat_id, user_id)))
    except Exception:
        return False

async def call(result):
    if inspect.isawaitable(result):
        return await result
    return result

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

@bot.on_command("antilink")
async def antilink_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    parts = get_text(event).split()
    if len(parts) < 2 or parts[1].lower() not in ("on", "off"):
        await event.reply("استفاده: /antilink on یا /antilink off")
        return
    on = parts[1].lower() == "on"
    set_antilink(chat_id, on)
    await event.reply("✅ ضدلینک روشن شد." if on else "✅ ضدلینک خاموش شد.")

@bot.on_command("ban")
async def ban_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    parts = get_text(event).split()
    if len(parts) < 2: return await event.reply("استفاده: /ban شناسه")
    try:
        await call(bot.ban_member(chat_id, parts[1]))
        await event.reply("✅ کاربر بن شد.")
    except Exception:
        await event.reply("❌ بن انجام نشد.")

@bot.on_command("unban")
async def unban_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender): return
    parts = get_text(event).split()
    if len(parts) < 2: return await event.reply("استفاده: /unban شناسه")
    try:
        await call(bot.unban_member(chat_id, parts[1]))
        await event.reply("✅ کاربر آزاد شد.")
    except Exception:
        await event.reply("❌ انجام نشد.")

@bot.on_command("poll")
async def poll_handler(bot, event):
    chat_id = get_chat_id(event)
    body = get_text(event).partition(" ")[2]
    parts = [p.strip() for p in body.split("|") if p.strip()]
    if len(parts) < 3:
        return await event.reply("استفاده: /poll سوال | گزینه۱ | گزینه۲")
    try:
        await call(bot.send_poll(chat_id, parts[0], parts[1:]))
    except Exception:
        await event.reply("❌ ساخت نظرسنجی انجام نشد.")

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

    # ۱. بررسی کلیک روی منوی پایین
    if text == "📚 راهنما":
        await help_handler(bot, event)
        return
    elif text == "🤖 هوش مصنوعی":
        await event.reply("سوال خود را بنویسید تا با هوش مصنوعی پاسخ دهم:")
        return
    elif text == "💎 خرید اشتراک":
        await event.reply("به زودی لینک درگاه پرداخت اینجا قرار می‌گیرد.")
        return

    # ۲. مدیریت ضد لینک
    if is_group(chat_id) and antilink_on(chat_id) and LINK_RE.search(text):
        if not await is_admin(chat_id, sender):
            try:
                await call(bot.delete_message(chat_id, get_msg_id(event)))
            except Exception:
                pass
            return

    # ۳. پاسخ هوشمند در چت خصوصی
    if is_private(chat_id):
        await ai_reply(event, chat_id, text)
        return

    # ۴. پاسخ هوشمند در گروه (با منشن یا ریپلای)
    if is_group(chat_id):
        bot_username = "@HooshyarSmart_bot" # نام کاربری ربات خود
        is_mentioned = bot_username in text
        reply_to = getattr(event, "reply_to_message_id", None) or getattr(event, "reply_to", None)
        
        if is_mentioned:
            clean_text = text.replace(bot_username, "").strip()
            if clean_text:
                await ai_reply(event, chat_id, clean_text)
        elif reply_to:
            await ai_reply(event, chat_id, text)


# ==========================================
# 🌐 بخش Flask و وب‌سرور
# ==========================================
@app.route("/webhook", methods=["POST", "GET"])
def webhook():
    if request.method == "GET": return "ok", 200
    try:
        data = request.get_json(force=True, silent=True) or {}
        event = None
        if "inline_message" in data:
            raw = data["inline_message"]
            raw["type"] = "InlineMessage"
            event = bot._parse_raw_update(raw)
        elif "update" in data:
            event = bot._parse_raw_update(data["update"])
        if event is not None:
            fut = asyncio.run_coroutine_threadsafe(bot._safe_feed(event), get_loop())
            fut.result(timeout=40)
    except Exception:
        traceback.print_exc()
    return jsonify({"status": "ok"}), 200

@app.route("/", methods=["GET"])
def index():
    return "Hooshyar Bot is Running! 🤖", 200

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
    except Exception as e:
        return f"ERROR {e}", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)