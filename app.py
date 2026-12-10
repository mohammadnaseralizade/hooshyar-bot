import os
import requests
from flask import Flask, request, jsonify
from maxrubika import Bot

app = Flask(__name__)
TOKEN = os.environ.get("RUBIKA_BOT_TOKEN")
bot = Bot(TOKEN)

@bot.on_command("start")
async def start_handler(bot, event):
    welcome_text = "👋 سلام! من هوش‌یار هستم؛ دستیار هوشمند گروه و کانال تو.\n\n🎁 ۳ روز اول کاملاً رایگانه! برای شروع من رو به گروهت اضافه کن."
    await event.reply(welcome_text)

@app.route(f"/webhook/{TOKEN}", methods=["POST"])
def webhook():
    try:
        update = request.get_json(force=True)
        bot.process_update(update)
        return jsonify({"status": "ok"}), 200
    except Exception as e:
        return jsonify({"status": "error"}), 500

@app.route("/", methods=["GET"])
def index():
    return "Hooshyar Bot is Running! 🤖", 200

@app.route("/set-webhook", methods=["GET"])
def set_webhook():
    try:
        WEBHOOK_URL = f"https://naservicebot.pb3.ir/hooshyar_bot/webhook/{TOKEN}"
        url = f"https://botapi.rubika.ir/v3/{TOKEN}/updateBotEndpoints"
        payload = {"url": WEBHOOK_URL, "type": "ReceiveUpdate"}
        response = requests.post(url, json=payload)
        return f"Natije: {response.text}", 200
    except Exception as e:
        return f"Error: {str(e)}", 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)