import asyncio
import logging
import os
import re
import csv
import datetime
from collections import defaultdict
from typing import Optional

import aiosqlite
from telegram import Update, Message, Chat, User, InputFile
from telegram.constants import ChatType
from telegram.ext import (
    ApplicationBuilder,
    ContextTypes,
    CommandHandler,
    MessageHandler,
    filters,
)

# --------------------------- CONFIG ---------------------------
BOT_TOKEN = os.environ.get('TG_BOT_TOKEN') or '5640431928:AAE17MsgYcmaziKly9SDS3HugE5baTuu-m4'
DB_PATH = 'group_analytics.db'
ADMIN_USER_IDS = os.getenv("BOT_TOKEN")
LOG_FILE = 'bot.log'

# --------------------------- LOGGING ---------------------------
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# --------------------------- DATABASE ---------------------------
CREATE_TABLES_SQL = r'''
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    last_name TEXT
);
CREATE TABLE IF NOT EXISTS user_stats (
    user_id INTEGER PRIMARY KEY,
    messages_count INTEGER DEFAULT 0,
    positive_reactions INTEGER DEFAULT 0,
    files_shared INTEGER DEFAULT 0,
    active_days_count INTEGER DEFAULT 0,
    total_response_time_seconds REAL DEFAULT 0,
    response_events INTEGER DEFAULT 0,
    message_quality_score REAL DEFAULT 0,
    collaboration_score REAL DEFAULT 0,
    tasks_completed INTEGER DEFAULT 0,
    qualitative_notes TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS user_active_days (
    user_id INTEGER,
    date TEXT,
    PRIMARY KEY (user_id, date)
);
CREATE TABLE IF NOT EXISTS last_message_time (
    user_id INTEGER PRIMARY KEY,
    last_ts INTEGER
);
'''

async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(CREATE_TABLES_SQL)
        await db.commit()

# --------------------------- HELPERS ---------------------------
async def ensure_user(db, user: User):
    if not user:
        return
    await db.execute(
        "INSERT OR IGNORE INTO users(user_id, username, first_name, last_name) VALUES (?, ?, ?, ?)",
        (user.id, user.username or '', user.first_name or '', user.last_name or '')
    )
    await db.execute(
        "INSERT OR IGNORE INTO user_stats(user_id) VALUES (?)",
        (user.id,)
    )

def classify_message_quality(text: str, message: Message) -> float:
    score = 0.0
    text = (text or '').strip()
    if len(text) > 120:
        score += 1.0
    if re.search(r'https?://', text):
        score += 0.7
    if '```' in text or '`' in text:
        score += 0.8
    if message.photo or message.video or message.document or message.audio or message.voice:
        score += 0.6
    if len(text) < 20:
        score -= 0.3
    return score

def collaboration_increment(message: Message) -> float:
    score = 0.0
    if message.reply_to_message:
        score += 1.0
    if message.entities:
        for ent in message.entities:
            if ent.type in ('mention', 'text_mention'):
                score += 0.5
    text = (message.text or '').lower()
    if any(k in text for k in ('please review', 'assign', 'help', 'who can', 'anyone', 'pls review')):
        score += 0.8
    return score

async def update_active_days(db, user_id: int, today: str):
    await db.execute("INSERT OR IGNORE INTO user_active_days(user_id, date) VALUES (?, ?)", (user_id, today))
    await db.execute("UPDATE user_stats SET active_days_count = (SELECT COUNT(*) FROM user_active_days WHERE user_id = ?) WHERE user_id = ?", (user_id, user_id))

# --------------------------- COMMANDS ---------------------------
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("بوت تحليلات الجروب جاهز. استخدم /help لرؤية الأوامر.")

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "أوامر:\n"
        "/stats - عرض إحصائياتك\n"
        "/report - تحميل تقرير CSV لجميع الأعضاء\n"
        "/task_done - وسم مهمة كمكتملة (admins فقط)\n"
        "/note - إضافة ملاحظة نوعية (admins فقط)\n"
        "/react - تسجيل تفاعل إيجابي يدوي\n"
    )
    await update.message.reply_text(text)

async def message_collector(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message or message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await ensure_user(db, message.from_user)
            # الرسائل والملفات
            await db.execute("UPDATE user_stats SET messages_count = messages_count + 1 WHERE user_id = ?", (message.from_user.id,))
            if message.document or message.photo or message.video or message.audio:
                await db.execute("UPDATE user_stats SET files_shared = files_shared + 1 WHERE user_id = ?", (message.from_user.id,))
            # الأيام النشطة
            today = datetime.date.fromtimestamp(message.date.timestamp()).isoformat()
            await update_active_days(db, message.from_user.id, today)
            # زمن الرد
            cur = await db.execute("SELECT last_ts FROM last_message_time WHERE user_id = ?", (message.from_user.id,))
            row = await cur.fetchone()
            now_ts = int(message.date.timestamp())
            if row and row[0]:
                delta = max(0, now_ts - row[0])
                await db.execute("UPDATE user_stats SET total_response_time_seconds = total_response_time_seconds + ?, response_events = response_events + 1 WHERE user_id = ?", (delta, message.from_user.id))
            await db.execute("INSERT INTO last_message_time(user_id, last_ts) VALUES(?, ?) ON CONFLICT(user_id) DO UPDATE SET last_ts=excluded.last_ts", (message.from_user.id, now_ts))
            # جودة الرسائل والتعاون
            mq = classify_message_quality(message.text or '', message)
            coll = collaboration_increment(message)
            await db.execute("UPDATE user_stats SET message_quality_score = message_quality_score + ?, collaboration_score = collaboration_score + ? WHERE user_id = ?", (mq, coll, message.from_user.id))
            await db.commit()
    except Exception as e:
        logger.error(f"Error in message_collector: {e}")

async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute('''
        SELECT u.user_id, u.username, u.first_name, u.last_name,
               s.messages_count, s.files_shared, s.positive_reactions,
               s.active_days_count, s.total_response_time_seconds, s.response_events,
               s.message_quality_score, s.collaboration_score,
               s.tasks_completed, s.qualitative_notes
        FROM users u
        LEFT JOIN user_stats s ON u.user_id = s.user_id
        ''')
        rows = await cur.fetchall()
async def myid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Your user_id is: {update.message.from_user.id}")

    filename = f'report_{datetime.datetime.now().strftime("%Y%m%d_%H%M%S")}.csv'
    with open(filename, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(['UserID','Username','FirstName','LastName','Messages','Files','Reactions','ActiveDays','AvgResponseTime','MessageQuality','Collaboration','TasksDone','Notes'])
        for r in rows:
            avg_response = r[8]/r[9] if r[9] else 0
            writer.writerow([
                r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7],
                round(avg_response,2),
                round(r[10]/r[4],2) if r[4] else 0,  # متوسط جودة الرسائل
                round(r[11]/r[4],2) if r[4] else 0,  # متوسط التعاون
                r[12], r[13]
            ])
    await update.message.reply_document(InputFile(filename))

async def react_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.message.from_user.id
    async with aiosqlite.connect(DB_PATH) as db:
        await ensure_user(db, update.message.from_user)
        await db.execute("UPDATE user_stats SET positive_reactions = positive_reactions + 1 WHERE user_id = ?", (user_id,))
        await db.commit()
    await update.message.reply_text("تم تسجيل تفاعل إيجابي لك ✅")

async def task_done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.from_user.id not in ADMIN_USER_IDS:
        await update.message.reply_text("أمر مخصص للمشرفين فقط.")
        return
    if len(context.args) < 1:
        await update.message.reply_text("يرجى تحديد user_id لإنهاء المهمة.")
        return
    user_id = int(context.args[0])
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE user_stats SET tasks_completed = tasks_completed + 1 WHERE user_id = ?", (user_id,))
        await db.commit()
    await update.message.reply_text(f"تم تسجيل مهمة مكتملة للمستخدم {user_id}")

async def note_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.message.from_user.id not in ADMIN_USER_IDS:
        await update.message.reply_text("أمر مخصص للمشرفين فقط.")
        return
    if len(context.args) < 2:
        await update.message.reply_text("Usage: /note <user_id> <text>")
        return
    user_id = int(context.args[0])
    note_text = ' '.join(context.args[1:])
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT qualitative_notes FROM user_stats WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        current = row[0] if row and row[0] else ''
        new_notes = current + ' | ' + note_text if current else note_text
        await db.execute("UPDATE user_stats SET qualitative_notes = ? WHERE user_id = ?", (new_notes, user_id))
        await db.commit()
    await update.message.reply_text(f"تمت إضافة الملاحظة للمستخدم {user_id}")

# --------------------------- MAIN ---------------------------

async def main():
    await init_db()

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler('start', start_cmd))
    app.add_handler(CommandHandler('help', help_cmd))
    app.add_handler(CommandHandler('myid', myid_cmd))
    app.add_handler(CommandHandler('report', report_cmd))
    app.add_handler(CommandHandler('react', react_cmd))
    app.add_handler(CommandHandler('task_done', task_done_cmd))
    app.add_handler(CommandHandler('note', note_cmd))
    app.add_handler(MessageHandler(filters.ALL & filters.ChatType.GROUPS, message_collector))
    


    logger.info('Starting bot...')
    await app.run_polling()
    
if __name__ == '__main__':
    import asyncio
    import nest_asyncio
    nest_asyncio.apply()  # يحل مشكلة "event loop already running"
    asyncio.get_event_loop().run_until_complete(main())
