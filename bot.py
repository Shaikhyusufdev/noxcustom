import asyncio
import html
import json
import logging
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("NOXCUSTOM")

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DATA_FILE = os.path.join(os.getenv("DATA_DIR", "."), "settings.json")

DEFAULTS = {
    "text": "",              # your custom banner text
    "link_text": "Click here",  # clickable text
    "link": "",              # URL behind the clickable text
    "mode": "replace",       # replace = remove old caption | append = keep old caption on top
    "delete_original": False,  # delete the file you sent after the edited copy is posted
}


# ---------- settings storage ----------
def load_settings() -> dict:
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return {**DEFAULTS, **json.load(f)}
    except Exception:
        return dict(DEFAULTS)


def save_settings(data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(DATA_FILE)), exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


SETTINGS = load_settings()


def is_admin(update: Update) -> bool:
    u = update.effective_user
    return bool(u and u.id in ADMIN_IDS)


# ---------- caption builder ----------
def build_caption(msg) -> str:
    parts = []
    if SETTINGS["mode"] == "append" and msg.caption:
        parts.append(msg.caption_html)
    if SETTINGS["text"]:
        parts.append(html.escape(SETTINGS["text"]))
    if SETTINGS["link"]:
        label = html.escape(SETTINGS["link_text"] or SETTINGS["link"])
        parts.append(f'<a href="{html.escape(SETTINGS["link"], quote=True)}">{label}</a>')
    caption = "\n\n".join(parts)
    return caption[:1024]  # Telegram caption limit


# ---------- one-by-one queue per chat ----------
QUEUES: dict[int, asyncio.Queue] = {}


async def worker(chat_id: int, q: asyncio.Queue, bot):
    while True:
        msg = await q.get()
        try:
            while True:
                try:
                    await bot.copy_message(
                        chat_id=chat_id,
                        from_chat_id=chat_id,
                        message_id=msg.message_id,
                        caption=build_caption(msg),
                        parse_mode=ParseMode.HTML,
                    )
                    if SETTINGS["delete_original"]:
                        try:
                            await bot.delete_message(chat_id, msg.message_id)
                        except Exception:
                            pass
                    break
                except RetryAfter as e:  # flood control: wait then retry same file
                    await asyncio.sleep(e.retry_after + 1)
        except Exception as e:
            log.exception("Failed on message %s", msg.message_id)
            try:
                await bot.send_message(chat_id, f"❌ Failed: {e}", reply_to_message_id=msg.message_id)
            except Exception:
                pass
        finally:
            q.task_done()
            await asyncio.sleep(0.3)


async def on_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    msg = update.effective_message
    chat_id = update.effective_chat.id
    if chat_id not in QUEUES:
        QUEUES[chat_id] = asyncio.Queue()
        asyncio.create_task(worker(chat_id, QUEUES[chat_id], context.bot))
    QUEUES[chat_id].put_nowait(msg)  # updates arrive in order -> processed in order


# ---------- commands ----------
HELP = (
    "<b>NOXCUSTOM Bot</b>\n\n"
    "Send me files/videos/photos and I'll re-post them with your custom text + link.\n\n"
    "<b>Admin commands</b>\n"
    "/admin set text &lt;your text&gt;\n"
    "/admin set linktext &lt;clickable text&gt;\n"
    "/admin set link &lt;https://url&gt;\n"
    "/admin set mode replace|append\n"
    "/admin set delete on|off\n"
    "/admin clear (remove text &amp; link)\n"
    "/admin show"
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("⛔ You are not allowed to use this bot.")
        return
    await update.message.reply_text(HELP, parse_mode=ParseMode.HTML)


def preview_text() -> str:
    s = SETTINGS
    return (
        "<b>Current settings</b>\n"
        f"Text: {html.escape(s['text']) or '—'}\n"
        f"Link text: {html.escape(s['link_text']) or '—'}\n"
        f"Link: {html.escape(s['link']) or '—'}\n"
        f"Mode: {s['mode']}\n"
        f"Delete original: {'on' if s['delete_original'] else 'off'}"
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    reply = update.message.reply_text
    raw = update.message.text  # keep newlines
    parts = raw.split(None, 3)  # /admin set <field> <value...>
    sub = parts[1].lower() if len(parts) > 1 else ""

    if sub == "show" or not sub:
        await reply(preview_text(), parse_mode=ParseMode.HTML)
        return
    if sub == "clear":
        SETTINGS["text"] = ""
        SETTINGS["link"] = ""
        save_settings(SETTINGS)
        await reply("🧹 Text and link cleared.")
        return
    if sub != "set" or len(parts) < 4:
        await reply(HELP, parse_mode=ParseMode.HTML)
        return

    field, value = parts[2].lower(), parts[3].strip()
    if field == "text":
        SETTINGS["text"] = value
    elif field in ("linktext", "link_text"):
        SETTINGS["link_text"] = value
    elif field == "link":
        if not value.startswith(("http://", "https://", "tg://")):
            await reply("❌ Link must start with https://")
            return
        SETTINGS["link"] = value
    elif field == "mode":
        if value.lower() not in ("replace", "append"):
            await reply("❌ Use: replace or append")
            return
        SETTINGS["mode"] = value.lower()
    elif field == "delete":
        SETTINGS["delete_original"] = value.lower() in ("on", "yes", "true", "1")
    else:
        await reply(HELP, parse_mode=ParseMode.HTML)
        return

    save_settings(SETTINGS)
    await reply("✅ Saved.\n\n" + preview_text(), parse_mode=ParseMode.HTML)


# ---------- health check + keep-alive (Render sleep na kare) ----------
class Health(BaseHTTPRequestHandler):
    def _ok(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()

    def do_GET(self):
        self._ok()
        self.wfile.write(b"NOXCUSTOM OK")

    def do_HEAD(self):
        self._ok()

    def log_message(self, *a):
        pass


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    srv = HTTPServer(("0.0.0.0", port), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log.info("Health server on port %s", port)


def start_keepalive():
    url = os.getenv("RENDER_EXTERNAL_URL")
    if not url:
        return

    def loop():
        while True:
            time.sleep(600)  # every 10 min (Render sleeps after 15 min idle)
            try:
                urllib.request.urlopen(url + "/health", timeout=15).read()
                log.info("keep-alive ping ok")
            except Exception as e:
                log.warning("keep-alive failed: %s", e)

    threading.Thread(target=loop, daemon=True).start()


# ---------- main ----------
def main():
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty - nobody can use the bot!")

    asyncio.set_event_loop(asyncio.new_event_loop())  # fixes "no current event loop"
    start_health_server()
    start_keepalive()

    app = Application.builder().token(TOKEN).concurrent_updates(False).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_cmd))
    media = (
        filters.VIDEO | filters.Document.ALL | filters.PHOTO | filters.AUDIO
        | filters.ANIMATION | filters.VOICE | filters.VIDEO_NOTE
    )
    app.add_handler(MessageHandler(media & filters.ChatType.PRIVATE, on_media))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
