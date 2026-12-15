#!/usr/bin/env python3
"""
Single-file Telegram Multi-Bot Hosting Panel
Usage:
  1. pip install python-telegram-bot
  2. export PANEL_BOT_TOKEN="123456:ABC..."
  3. python panel_bot.py

How users add bots:
  - Send a .py file to the panel bot
  - Put the hosted bot's TOKEN in the file caption
  - Hosted script must read its token from env var BOT_TOKEN
"""

import os
import sys
import sqlite3
import signal
import subprocess
from pathlib import Path
from datetime import datetime

from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters, ContextTypes
)

# ================= CONFIG =================
PANEL_BOT_TOKEN = os.environ.get("PANEL_BOT_TOKEN", "YOUR_PANEL_BOT_TOKEN_HERE")
MAX_BOTS_PER_USER = 10
MAX_LOG_CHARS = 3500

DB_PATH = Path("panel.db")
BOTS_DIR = Path("hosted_bots")
BOTS_DIR.mkdir(exist_ok=True)

# ================= DB =================
def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            bot_token TEXT NOT NULL,
            script_path TEXT NOT NULL,
            log_path TEXT NOT NULL,
            pid INTEGER,
            status TEXT DEFAULT 'stopped',
            created_at TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()

def db_rows(sql, params=()):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(sql, params).fetchall()
    conn.close()
    return rows

def db_one(sql, params=()):
    r = db_rows(sql, params)
    return r[0] if r else None

def db_exec(sql, params=()):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.execute(sql, params)
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return rid

# ================= PROCESS MGMT =================
def is_alive(pid, script_path=None):
    """True only if pid exists AND (optionally) cmdline matches our script."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    if script_path:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().decode(errors="ignore")
            if script_path not in cmd:
                return False
        except FileNotFoundError:
            return False
    return True

def start_process(bot_id):
    row = db_one("SELECT * FROM bots WHERE id=?", (bot_id,))
    if not row:
        return False, "Bot not found"
    if is_alive(row["pid"], row["script_path"]):
        return False, "Already running"
    if not os.path.exists(row["script_path"]):
        return False, "Script missing"

    logf = open(row["log_path"], "a", encoding="utf-8", errors="ignore")
    logf.write(f"\n=== START {datetime.now().isoformat()} ===\n")
    logf.flush()

    env = os.environ.copy()
    env["BOT_TOKEN"] = row["bot_token"]

    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", row["script_path"]],
            stdout=logf, stderr=subprocess.STDOUT,
            env=env, cwd=str(Path(row["script_path"]).parent),
            start_new_session=True,
        )
        db_exec("UPDATE bots SET pid=?, status='running' WHERE id=?",
                (proc.pid, bot_id))
        return True, f"Started (PID {proc.pid})"
    except Exception as e:
        return False, f"Failed: {e}"

def stop_process(bot_id):
    row = db_one("SELECT * FROM bots WHERE id=?", (bot_id,))
    if not row:
        return False, "Bot not found"
    if not is_alive(row["pid"], row["script_path"]):
        db_exec("UPDATE bots SET pid=NULL, status='stopped' WHERE id=?", (bot_id,))
        return False, "Not running"
    try:
        os.killpg(os.getpgid(row["pid"]), signal.SIGTERM)
    except ProcessLookupError:
        pass
    db_exec("UPDATE bots SET pid=NULL, status='stopped' WHERE id=?", (bot_id,))
    return True, "Stopped"

# ================= HELPERS =================
def user_bots(uid):
    return db_rows("SELECT * FROM bots WHERE user_id=? ORDER BY id", (uid,))

def get_user_bot(uid, bid):
    return db_one("SELECT * FROM bots WHERE user_id=? AND id=?", (uid, bid))

# ================= HANDLERS =================
HELP_TEXT = (
    "🤖 *Panel Bot — Commands*\n\n"
    "/add — info on adding a bot\n"
    "/list — your bots\n"
    "/start_bot `<id>` — start a bot\n"
    "/stop_bot `<id>` — stop a bot\n"
    "/delete_bot `<id>` — delete a bot\n"
    "/logs `<id>` — recent logs\n"
    "/status — system status\n\n"
    "*Add a bot:* Send a `.py` file with the bot token as the *caption*.\n"
    "Hosted script must do:\n"
    "```python\n"
    "import os\n"
    "from telegram.ext import Application\n"
    "app = Application.builder().token(os.environ['BOT_TOKEN']).build()\n"
    "app.run_polling()\n"
    "```"
)

async def cmd_start(u, c):
    await u.message.reply_text(HELP_TEXT, parse_mode="Markdown")

async def cmd_add(u, c):
    await u.message.reply_text(
        "📤 Send your `.py` file with the bot token in the *caption*.\n"
        "Example caption: `123456:ABC-DEF...`",
        parse_mode="Markdown",
    )

async def cmd_list(u, c):
    bots = user_bots(u.effective_user.id)
    if not bots:
        return await u.message.reply_text("No bots. Use /add.")
    lines = ["🤖 *Your bots:*\n"]
    for b in bots:
        alive = is_alive(b["pid"], b["script_path"])
        lines.append(
            f"*#{b['id']}* — {'🟢 running' if alive else '🔴 stopped'}\n"
            f"   `{b['name']}`"
        )
    await u.message.reply_text("\n".join(lines), parse_mode="Markdown")

async def _id_arg(u, c, usage):
    if not c.args:
        await u.message.reply_text(f"Usage: {usage}")
        return None
    try:
        return int(c.args[0])
    except ValueError:
        await u.message.reply_text("Invalid ID")
        return None

async def cmd_start_bot(u, c):
    bid = await _id_arg(u, c, "/start_bot <id>")
    if bid is None:
        return
    if not get_user_bot(u.effective_user.id, bid):
        return await u.message.reply_text("Bot not found")
    ok, msg = start_process(bid)
    await u.message.reply_text(("🟢 " if ok else "❌ ") + msg)

async def cmd_stop_bot(u, c):
    bid = await _id_arg(u, c, "/stop_bot <id>")
    if bid is None:
        return
    if not get_user_bot(u.effective_user.id, bid):
        return await u.message.reply_text("Bot not found")
    ok, msg = stop_process(bid)
    await u.message.reply_text(("✅ " if ok else "❌ ") + msg)

async def cmd_delete_bot(u, c):
    bid = await _id_arg(u, c, "/delete_bot <id>")
    if bid is None:
        return
    bot = get_user_bot(u.effective_user.id, bid)
    if not bot:
        return await u.message.reply_text("Bot not found")
    stop_process(bid)
    for p in (bot["script_path"], bot["log_path"]):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
    db_exec("DELETE FROM bots WHERE id=?", (bid,))
    await u.message.reply_text(f"✅ Deleted bot #{bid}")

async def cmd_logs(u, c):
    bid = await _id_arg(u, c, "/logs <id>")
    if bid is None:
        return
    bot = get_user_bot(u.effective_user.id, bid)
    if not bot:
        return await u.message.reply_text("Bot not found")
    if not os.path.exists(bot["log_path"]):
        return await u.message.reply_text("No logs yet.")
    data = open(bot["log_path"], "r", errors="ignore").read()
    tail = data[-MAX_LOG_CHARS:] if len(data) > MAX_LOG_CHARS else data
    if not tail.strip():
        tail = "(empty)"
    await u.message.reply_text(
        f"📜 Logs #{bid}:\n```\n{tail}\n```", parse_mode="Markdown"
    )

async def cmd_status(u, c):
    bots = user_bots(u.effective_user.id)
    running = sum(1 for b in bots if is_alive(b["pid"], b["script_path"]))
    await u.message.reply_text(
        f"📊 Total: {len(bots)}\n🟢 Running: {running}\n"
        f"🔴 Stopped: {len(bots) - running}"
    )

async def handle_doc(u: Update, c: ContextTypes.DEFAULT_TYPE):
    doc = u.message.document
    if not doc:
        return
    if not doc.file_name.endswith(".py"):
        return await u.message.reply_text("❌ Only .py files allowed")

    token = (u.message.caption or "").strip()
    if not token or ":" not in token:
        return await u.message.reply_text(
            "❌ Put the bot token in the *caption* (format: `12345:ABC...`)",
            parse_mode="Markdown",
        )

    uid = u.effective_user.id
    if len(user_bots(uid)) >= MAX_BOTS_PER_USER:
        return await u.message.reply_text(f"❌ Limit: {MAX_BOTS_PER_USER} bots")

    user_dir = BOTS_DIR / str(uid)
    user_dir.mkdir(exist_ok=True)
    safe = doc.file_name.replace("/", "_").replace("..", "_")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    script_path = user_dir / f"{ts}_{safe}"
    log_path = user_dir / f"{ts}_{safe}.log"

    f = await doc.get_file()
    await f.download_to_drive(str(script_path))

    bot_id = db_exec(
        "INSERT INTO bots (user_id, name, bot_token, script_path, log_path, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (uid, doc.file_name, token, str(script_path), str(log_path),
         datetime.now().isoformat()),
    )

    await u.message.reply_text(f"✅ Added as #{bot_id}. Starting...")
    ok, msg = start_process(bot_id)
    await u.message.reply_text(
        ("🟢 " if ok else "❌ ") + msg + f"\nCheck `/logs {bot_id}`",
        parse_mode="Markdown",
    )

# ================= MAIN =================
def main():
    if PANEL_BOT_TOKEN == "YOUR_PANEL_BOT_TOKEN_HERE":
        print("❌ Set PANEL_BOT_TOKEN env var first")
        sys.exit(1)

    init_db()

    print("Auto-restarting previously running bots...")
    for row in db_rows("SELECT * FROM bots WHERE status='running'"):
        if not is_alive(row["pid"], row["script_path"]):
            ok, msg = start_process(row["id"])
            print(f"  #{row['id']}: {msg}")

    app = Application.builder().token(PANEL_BOT_TOKEN).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("start_bot", cmd_start_bot))
    app.add_handler(CommandHandler("stop_bot", cmd_stop_bot))
    app.add_handler(CommandHandler("delete_bot", cmd_delete_bot))
    app.add_handler(CommandHandler("logs", cmd_logs))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_doc))

    print("✅ Panel running. Ctrl+C to stop.")
    app.run_polling()

if __name__ == "__main__":
    main()
