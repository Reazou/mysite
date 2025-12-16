import os
import json
import uuid
import logging
import asyncio
from threading import Thread
from pathlib import Path
from typing import Optional, Dict
from dotenv import load_dotenv
from flask import Flask # نیاز به نصب دارد: pip install flask

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ChatMember
)
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    CommandHandler,
    MessageHandler,
    filters,
    CallbackQueryHandler
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden

# --- Setup Paths ---
BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DB_FILE = BASE_DIR / "media_store.json"
LOG_FILE = BASE_DIR / "bot_activity.log"

load_dotenv(dotenv_path=ENV_PATH, override=True)

# --- Configuration ---
def get_clean_env(key, required=False):
    val = os.getenv(key)
    if val:
        return val.strip().strip("'").strip('"')
    if required:
        # برای جلوگیری از کرش کردن در لوکال اگر ست نشده بود
        return "" 
    return None

BOT_TOKEN = get_clean_env("BOT_TOKEN", required=True)
# ادمین و کانال‌ها را اگر در محیط ست نشده‌اند دستی وارد کنید یا ارور هندل کنید
ADMIN_ID_STR = get_clean_env("ADMIN_ID", required=False)
ADMIN_ID = int(ADMIN_ID_STR) if ADMIN_ID_STR else 0

CHANNELS = [
    {"id": get_clean_env("CHANNEL_1_ID"), "link": get_clean_env("CHANNEL_1_LINK")},
    {"id": get_clean_env("CHANNEL_2_ID"), "link": get_clean_env("CHANNEL_2_LINK")},
]

DELETE_TIMEOUT = 15

# --- Logging ---
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger(__name__)

# --- WEB SERVER FOR KEEP ALIVE (این بخش جدید است) ---
app = Flask('')

@app.route('/')
def home():
    return "I am alive!"

def run_http_server():
    # پورت 8080 معمولا برای رندر و سرویس‌های ابری باز است
    app.run(host='0.0.0.0', port=8080)

def keep_alive():
    t = Thread(target=run_http_server)
    t.start()

# --- Database Manager (کد قبلی) ---
class MediaManager:
    def __init__(self, filepath: Path):
        self.filepath = filepath
        self._ensure_file_exists()

    def _ensure_file_exists(self):
        if not self.filepath.exists():
            with open(self.filepath, 'w') as f:
                json.dump({}, f)

    def save_media(self, file_id: str, media_type: str, caption: Optional[str] = None) -> str:
        unique_id = str(uuid.uuid4())[:8]
        data = self._read_data()
        data[unique_id] = {"type": media_type, "file_id": file_id, "caption": caption}
        self._write_data(data)
        return unique_id

    def get_media(self, unique_id: str) -> Optional[Dict]:
        data = self._read_data()
        item = data.get(unique_id)
        if isinstance(item, str): return {"file_id": item, "type": "video", "caption": None}
        return item

    def _read_data(self) -> Dict:
        try:
            with open(self.filepath, 'r') as f: return json.load(f)
        except: return {}

    def _write_data(self, data: Dict):
        with open(self.filepath, 'w') as f: json.dump(data, f, indent=4)

db = MediaManager(DB_FILE)

# --- Logic Handlers (کد قبلی) ---
async def check_membership(user_id: int, context: ContextTypes.DEFAULT_TYPE) -> bool:
    for channel in CHANNELS:
        if not channel["id"]: continue
        try:
            chat_member = await context.bot.get_chat_member(chat_id=channel["id"], user_id=user_id)
            if chat_member.status in [ChatMember.LEFT, ChatMember.BANNED]: return False
        except BadRequest: return False
    return True

async def delete_message_job(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    try: await context.bot.delete_message(chat_id=job.chat_id, message_id=job.data)
    except: pass

async def send_temp_media(chat_id: int, context: ContextTypes.DEFAULT_TYPE, media_data: Dict):
    full_caption = (media_data.get("caption") or "") + f"\n\n⏳ <b>حذف در {DELETE_TIMEOUT} ثانیه.</b>"
    try:
        if media_data.get("type") == "photo":
            msg = await context.bot.send_photo(chat_id, media_data["file_id"], caption=full_caption, parse_mode=ParseMode.HTML)
        else:
            msg = await context.bot.send_video(chat_id, media_data["file_id"], caption=full_caption, parse_mode=ParseMode.HTML)
        if msg: context.job_queue.run_once(delete_message_job, DELETE_TIMEOUT, chat_id=chat_id, data=msg.message_id)
    except: await context.bot.send_message(chat_id, "❌ خطا در ارسال.")

async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    args = context.args
    if not args:
        await update.message.reply_text("ربات آنلاین است.")
        return
    
    media_data = db.get_media(args[0])
    if not media_data:
        await update.message.reply_text("❌ یافت نشد.")
        return

    if not await check_membership(update.effective_user.id, context):
        keyboard = [[InlineKeyboardButton("عضو شدم", callback_data=f"check_{args[0]}")]]
        await update.message.reply_text("🔒 ابتدا عضو کانال شوید.", reply_markup=InlineKeyboardMarkup(keyboard))
        return

    await send_temp_media(update.effective_chat.id, context, media_data)

async def button_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not query.data.startswith("check_"): return
    if await check_membership(query.from_user.id, context):
        try: await query.delete_message()
        except: pass
        media_data = db.get_media(query.data.split("_")[1])
        if media_data: await send_temp_media(query.message.chat_id, context, media_data)
    else: await query.answer("عضو نشدید!", show_alert=True)

async def admin_upload_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    f_id, m_type = (msg.photo[-1].file_id, "photo") if msg.photo else (msg.video.file_id, "video") if msg.video else (None, None)
    if f_id:
        uuid_ref = db.save_media(f_id, m_type, msg.caption)
        await msg.reply_text(f"لینک: https://t.me/{context.bot.username}?start={uuid_ref}")

if __name__ == '__main__':
    # 1. اجرای وب سرور در یک ترد جداگانه
    keep_alive()
    
    # 2. اجرای ربات
    if not BOT_TOKEN:
        print("Error: BOT_TOKEN is missing.")
    else:
        app_bot = ApplicationBuilder().token(BOT_TOKEN).build()
        app_bot.add_handler(CommandHandler("start", start_handler))
        app_bot.add_handler(CallbackQueryHandler(button_callback_handler))
        app_bot.add_handler(MessageHandler(filters.User(ADMIN_ID) & filters.ChatType.PRIVATE & (filters.PHOTO | filters.VIDEO), admin_upload_handler))
        print("Bot is running...")
        app_bot.run_polling()
