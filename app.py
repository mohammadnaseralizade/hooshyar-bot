import os
import requests
from flask import Flask, request, jsonify
from maxrubika import Bot

app = Flask(__name__)
TOKEN = os.environ.get("RUBIKA_BOT_TOKEN")
bot = Bot(TOKEN)


@bot.on_command("start")
async def start_handler(bot, event):
    welcome_text = (
        "👋 سلام! من هوش‌یار هستم؛ دستیار هوشمند گروه و کانال تو.\n\n"
        "🤖 می‌تونم گروهت رو مدیریت کنم، نظرسنجی بسازم و مثل یک عضو باهوش توی چت پاسخ بدم.\n\n"
        "🎁 ۳ روز اول کاملاً رایگانه! برای شروع من رو به گروه یا کانالت اضافه کن."
    )
    await event.reply(welcome_text)


@app.route("/webhook", methods=["POST", "GET"])
def webhook():
    if request.method == "GET":
        return "ok", 200
    try:
        update = request.get_json(force=True, silent=True) or {}
        if update:
            bot.process_update(update)
    except Exception as e:
        print(f"Error processing update: {e}")
    return jsonify({"status": "ok"}), 200


@app.route("/", methods=["GET"])
def index():
    return "Hooshyar Bot is Running! 🤖", 200


@app.route("/set-webhook", methods=["GET"])
def set_webhook():
    candidates = [
        "https://example.com/webhook",
        "https://naservicebot.pb3.ir/hooshyar_bot/webhook",
        "https://naservicebot.pb3.ir/",
        "https://naservicebot.pb3.ir/hooshyar/webhook",
    ]
    api = f"https://botapi.rubika.ir/v3/{TOKEN}/updateBotEndpoints"
    out = ["VERSION 2"]
    for u in candidates:
        try:
            r = requests.post(
                api,
                json={"url": u, "type": "ReceiveUpdate"},
                timeout=20,
            )
            out.append(f"{u} -> {r.text}")
        except Exception as e:
            out.append(f"{u} -> ERROR {e}")
    return "<br>".join(out), 200