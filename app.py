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

TOKEN = os.environ.get("RUBIKA_BOT_TOKEN")
KEY = os.environ.get("WEBHOOK_KEY", "")
AI_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = os.environ.get("AI_MODEL", "claude-sonnet-5-5")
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


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS settings("
        "chat_id TEXT PRIMARY KEY, antilink INTEGER DEFAULT 0)"
    )
    return conn


def antilink_on(chat_id):
    conn = db()
    row = conn.execute(
        "SELECT antilink FROM settings WHERE chat_id=?", (str(chat_id),)
    ).fetchone()
    conn.close()
    return bool(row and row[0])


def set_antilink(chat_id, value):
    conn = db()
    conn.execute(
        "INSERT INTO settings(chat_id, antilink) VALUES(?, ?) "
        "ON CONFLICT(chat_id) DO UPDATE SET antilink=excluded.antilink",
        (str(chat_id), 1 if value else 0),
    )
    conn.commit()
    conn.close()


async def call(result):
    if inspect.isawaitable(result):
        return await result
    return result


async def is_admin(chat_id, user_id):
    try:
        return bool(await call(bot.member_is_admin(chat_id, user_id)))
    except Exception:
        traceback.print_exc()
        return False


def ask_ai(question):
    if not AI_KEY:
        return "کلید هوش مصنوعی تنظیم نشده است."
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": AI_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": AI_MODEL,
            "max_tokens": 500,
            "system": "تو هوش‌یار هستی، دستیار هوشمند گروه‌ها. کوتاه، مفید و به فارسی روان پاسخ بده.",
            "messages": [{"role": "user", "content": question}],
        },
        timeout=25,
    )
    data = r.json()
    try:
        return data["content"][0]["text"]
    except Exception:
        return "پاسخی دریافت نشد."


async def ai_reply(event, chat_id, question):
    if not ai_allowed(chat_id):
        await event.reply("⏳ سقف استفاده‌ی هوشمند پر شده؛ کمی بعد دوباره امتحان کن.")
        return
    try:
        answer = await asyncio.to_thread(ask_ai, question)
        await event.reply(answer)
    except Exception:
        traceback.print_exc()
        await event.reply("❌ خطا در دریافت پاسخ.")


@bot.on_command("start")
async def start_handler(bot, event):
    await event.reply(
        "👋 سلام! من هوش‌یار هستم؛ دستیار هوشمند گروه و کانال تو.\n\n"
        "🤖 می‌تونم گروهت رو مدیریت کنم، نظرسنجی بسازم و مثل یک عضو باهوش توی چت پاسخ بدم.\n\n"
        "🎁 ۳ روز اول کاملاً رایگانه! برای شروع من رو به گروه یا کانالت اضافه کن.\n\n"
        "دستورات: /help"
    )


@bot.on_command("help")
async def help_handler(bot, event):
    await event.reply(
        "📖 راهنما\n\n"
        "/ask سوال ← پاسخ هوشمند\n"
        "/poll سوال | گزینه۱ | گزینه۲ ← نظرسنجی\n"
        "/antilink on یا off ← حذف لینک (ادمین)\n"
        "/ban شناسه و /unban شناسه ← (ادمین)"
    )


@bot.on_command("debug")
async def debug_handler(bot, event):
    names = [n for n in dir(event) if not n.startswith("_")]
    await event.reply("event: " + ", ".join(names))


@bot.on_command("antilink")
async def antilink_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender):
        return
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
    if not await is_admin(chat_id, sender):
        return
    parts = get_text(event).split()
    if len(parts) < 2:
        await event.reply("استفاده: /ban شناسه‌ی کاربر")
        return
    try:
        await call(bot.ban_member(chat_id, parts[1]))
        await event.reply("✅ کاربر بن شد.")
    except Exception:
        traceback.print_exc()
        await event.reply("❌ بن انجام نشد.")


@bot.on_command("unban")
async def unban_handler(bot, event):
    chat_id, sender = get_chat_id(event), get_sender_id(event)
    if not await is_admin(chat_id, sender):
        return
    parts = get_text(event).split()
    if len(parts) < 2:
        await event.reply("استفاده: /unban شناسه‌ی کاربر")
        return
    try:
        await call(bot.unban_member(chat_id, parts[1]))
        await event.reply("✅ کاربر آزاد شد.")
    except Exception:
        traceback.print_exc()
        await event.reply("❌ انجام نشد.")


@bot.on_command("poll")
async def poll_handler(bot, event):
    chat_id = get_chat_id(event)
    body = get_text(event).partition(" ")[2]
    parts = [p.strip() for p in body.split("|") if p.strip()]
    if len(parts) < 3:
        await event.reply("استفاده: /poll سوال | گزینه۱ | گزینه۲ | ...")
        return
    try:
        await call(bot.send_poll(chat_id, parts[0], parts[1:]))
    except Exception:
        traceback.print_exc()
        await event.reply("❌ ساخت نظرسنجی انجام نشد.")


@bot.on_command("ask")
async def ask_handler(bot, event):
    q = get_text(event).partition(" ")[2].strip()
    if not q:
        await event.reply("استفاده: /ask سوال شما")
        return
    await ai_reply(event, get_chat_id(event), q)


@bot.on_message()
async def message_handler(bot, event):
    text = get_text(event)
    if not text or text.startswith("/"):
        return
    chat_id, sender = get_chat_id(event), get_sender_id(event)

    if is_group(chat_id) and antilink_on(chat_id) and LINK_RE.search(text):
        if not await is_admin(chat_id, sender):
            try:
                await call(bot.delete_message(chat_id, get_msg_id(event)))
            except Exception:
                traceback.print_exc()
            return

    if is_private(chat_id):
        await ai_reply(event, chat_id, text)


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
        if event is not None:
            fut = asyncio.run_coroutine_threadsafe(
                bot._safe_feed(event), get_loop()
            )
            fut.result(timeout=40)
    except Exception:
        print("Error processing update:")
        traceback.print_exc()
    return jsonify({"status": "ok"}), 200


@app.route("/", methods=["GET"])
def index():
    return "Hooshyar Bot is Running! 🤖", 200


@app.route("/set-webhook/<key>", methods=["GET"])
def set_webhook(key):
    if not key_ok(key):
        abort(404)
    api = f"https://botapi.rubika.ir/v3/{TOKEN}/updateBotEndpoints"
    out = []
    try:
        for t in ("ReceiveUpdate", "ReceiveInlineMessage"):
            r = requests.post(
                api, json={"url": WEBHOOK_URL, "type": t}, timeout=20
            )
            out.append(f"{t}: {r.text}")
        return "\n".join(out), 200
    except Exception as e:
        return f"ERROR {e}", 500


# مسیر موقت برای تست کلید؛ بعد از تست حذفش کنید
@app.route("/keycheck", methods=["GET"])
def keycheck():
    return f"KEY set={bool(KEY)} len={len(KEY)}", 200


# مسیر موقت برای تست آدرس؛ بعد از تست حذفش کنید
@app.route("/urltest/<key>", methods=["GET"])
def urltest(key):
    if not key_ok(key):
        abort(404)
    api = f"https://botapi.rubika.ir/v3/{TOKEN}/updateBotEndpoints"
    out = []
    for u in (
        "https://example.com/hook",
        "https://naservicebot.pb3.ir/hooshyar/webhook",
    ):
        r = requests.post(api, json={"url": u, "type": "ReceiveUpdate"}, timeout=20)
        out.append(f"{u} -> {r.text}")
    return "\n".join(out), 200
