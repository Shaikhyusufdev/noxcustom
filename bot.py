import asyncio
import html
import json
import logging
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont
from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("NOXCUSTOM")

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DATA_FILE = os.path.join(os.getenv("DATA_DIR", "."), "settings.json")

DEFAULTS = {
    "text": "",
    "links": [],              # [{"label": "...", "url": "..."}]
    "link_style": "text",     # text = links inside caption | buttons = buttons under post
    "mode": "replace",        # replace old caption | append (keep old caption)
    "delete_original": False,
    "wm_on": True,
    "wm_text": "@NOXHUB",
}


# ---------- settings ----------
def load_settings() -> dict:
    try:
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    s = {**DEFAULTS, **data}
    if data.get("link") and not data.get("links"):  # migrate old single link
        s["links"] = [{"label": data.get("link_text") or "Click here", "url": data["link"]}]
    return s


def save_settings() -> None:
    os.makedirs(os.path.dirname(os.path.abspath(DATA_FILE)), exist_ok=True)
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(SETTINGS, f, ensure_ascii=False, indent=2)


SETTINGS = load_settings()


def is_admin(update: Update) -> bool:
    u = update.effective_user
    return bool(u and u.id in ADMIN_IDS)


# ---------- caption / buttons ----------
def build_caption(msg) -> str:
    parts = []
    if SETTINGS["mode"] == "append" and msg.caption:
        parts.append(msg.caption_html)
    if SETTINGS["text"]:
        parts.append(html.escape(SETTINGS["text"]))
    if SETTINGS["link_style"] == "text" and SETTINGS["links"]:
        anchors = [
            f'<a href="{html.escape(l["url"], quote=True)}">{html.escape(l["label"])}</a>'
            for l in SETTINGS["links"]
        ]
        parts.append(" | ".join(anchors))
    return "\n\n".join(parts)[:1024]


def link_markup():
    if SETTINGS["link_style"] != "buttons" or not SETTINGS["links"]:
        return None
    btns = [Btn(l["label"], url=l["url"]) for l in SETTINGS["links"]]
    return InlineKeyboardMarkup([btns[i:i + 2] for i in range(0, len(btns), 2)])


# ---------- watermark (photos) ----------
FONT_PATHS = [
    "font.ttf",
    "fonts/font.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


def get_font(size: int):
    for p in FONT_PATHS:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size)  # Pillow >= 10.1 scalable font
    except TypeError:
        return ImageFont.load_default()


def add_watermark(data: bytes, text: str) -> BytesIO:
    img = Image.open(BytesIO(data)).convert("RGBA")
    w, h = img.size
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)
    size = max(16, int(w * 0.06))
    while True:
        font = get_font(size)
        stroke = max(2, size // 14)
        bbox = d.textbbox((0, 0), text, font=font, stroke_width=stroke)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        if tw <= w * 0.9 or size <= 12:
            break
        size -= 2
    x = (w - tw) // 2 - bbox[0]                 # center horizontally
    y = h - th - int(h * 0.04) - bbox[1]        # bottom, small margin
    d.text((x, y), text, font=font, fill=(255, 255, 255, 215),
           stroke_width=stroke, stroke_fill=(0, 0, 0, 200))
    out = Image.alpha_composite(img, overlay).convert("RGB")
    buf = BytesIO()
    out.save(buf, "JPEG", quality=93)
    buf.seek(0)
    return buf


# ---------- one-by-one queue per chat ----------
QUEUES: dict[int, asyncio.Queue] = {}


async def process(bot, chat_id: int, msg):
    caption = build_caption(msg)
    markup = link_markup()
    if msg.photo and SETTINGS["wm_on"] and SETTINGS["wm_text"]:
        f = await msg.photo[-1].get_file()
        raw = bytes(await f.download_as_bytearray())
        buf = await asyncio.to_thread(add_watermark, raw, SETTINGS["wm_text"])
        while True:
            try:
                buf.seek(0)
                await bot.send_photo(chat_id, buf, caption=caption,
                                     parse_mode=ParseMode.HTML, reply_markup=markup)
                break
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
    else:
        while True:
            try:
                await bot.copy_message(chat_id, chat_id, msg.message_id, caption=caption,
                                       parse_mode=ParseMode.HTML, reply_markup=markup)
                break
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
    if SETTINGS["delete_original"]:
        try:
            await bot.delete_message(chat_id, msg.message_id)
        except Exception:
            pass


async def worker(chat_id: int, q: asyncio.Queue, bot):
    while True:
        msg = await q.get()
        try:
            await process(bot, chat_id, msg)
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
    chat_id = update.effective_chat.id
    if chat_id not in QUEUES:
        QUEUES[chat_id] = asyncio.Queue()
        asyncio.create_task(worker(chat_id, QUEUES[chat_id], context.bot))
    QUEUES[chat_id].put_nowait(update.effective_message)


# ---------- admin panel (buttons) ----------
def panel():
    s = SETTINGS
    links = "\n".join(
        f"  {i + 1}. {html.escape(l['label'])} → {html.escape(l['url'])}"
        for i, l in enumerate(s["links"])
    ) or "  —"
    text = (
        "⚙️ <b>NOXCUSTOM Admin Panel</b>\n\n"
        f"📝 <b>Text:</b> {html.escape(s['text']) or '—'}\n"
        f"🔗 <b>Links:</b>\n{links}\n"
        f"💧 <b>Watermark:</b> {'ON' if s['wm_on'] else 'OFF'} ({html.escape(s['wm_text'])})\n"
        f"🔁 <b>Old caption:</b> {s['mode']}\n"
        f"🔗 <b>Link style:</b> {s['link_style']}\n"
        f"🗑 <b>Delete original:</b> {'ON' if s['delete_original'] else 'OFF'}"
    )
    kb = InlineKeyboardMarkup([
        [Btn("📝 Set Text", callback_data="adm:text"), Btn("🧹 Clear Text", callback_data="adm:cleartext")],
        [Btn("➕ Add Link(s)", callback_data="adm:addlink"), Btn("➖ Remove Link", callback_data="adm:rmlist")],
        [Btn(f"💧 Watermark: {'ON ✅' if s['wm_on'] else 'OFF ❌'}", callback_data="adm:wmtoggle"),
         Btn("✏️ Watermark Text", callback_data="adm:wmtext")],
        [Btn(f"🔁 Old caption: {s['mode']}", callback_data="adm:mode"),
         Btn(f"🔗 Links: {s['link_style']}", callback_data="adm:style")],
        [Btn(f"🗑 Delete original: {'ON ✅' if s['delete_original'] else 'OFF ❌'}", callback_data="adm:del")],
        [Btn("🔄 Refresh", callback_data="adm:home"), Btn("❌ Close", callback_data="adm:close")],
    ])
    return text, kb


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    context.user_data.pop("await", None)
    text, kb = panel()
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                    disable_web_page_preview=True)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("⛔ You are not allowed to use this bot.")
        return
    await update.message.reply_text(
        "👋 <b>NOXCUSTOM</b>\nFile/video/photo bhejo, main custom text + links ke saath repost karunga.\n"
        "Settings ke liye /admin dabao.", parse_mode=ParseMode.HTML)


PROMPTS = {
    "text": "📝 Apna banner text bhejo (multi-line chalega):",
    "addlink": ("➕ Link(s) bhejo, har line me ek:\n\n<code>Label | https://link</code>\n\n"
                "Example:\n<code>Join Channel | https://t.me/noxhub\nDownload | https://example.com</code>"),
    "wmtext": "✏️ Watermark text bhejo (example: @NOXHUB):",
}


async def on_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(update):
        await q.answer("Not allowed", show_alert=True)
        return
    await q.answer()
    action = q.data.split(":", 1)[1]
    ud = context.user_data

    async def show_panel():
        text, kb = panel()
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                  disable_web_page_preview=True)

    if action == "home":
        ud.pop("await", None)
        await show_panel()
    elif action == "close":
        ud.pop("await", None)
        await q.message.delete()
    elif action in PROMPTS:
        ud["await"] = action
        await q.edit_message_text(PROMPTS[action], parse_mode=ParseMode.HTML,
                                  reply_markup=InlineKeyboardMarkup([[Btn("↩️ Cancel", callback_data="adm:home")]]))
    elif action == "cleartext":
        SETTINGS["text"] = ""
        save_settings()
        await show_panel()
    elif action == "wmtoggle":
        SETTINGS["wm_on"] = not SETTINGS["wm_on"]
        save_settings()
        await show_panel()
    elif action == "mode":
        SETTINGS["mode"] = "append" if SETTINGS["mode"] == "replace" else "replace"
        save_settings()
        await show_panel()
    elif action == "style":
        SETTINGS["link_style"] = "buttons" if SETTINGS["link_style"] == "text" else "text"
        save_settings()
        await show_panel()
    elif action == "del":
        SETTINGS["delete_original"] = not SETTINGS["delete_original"]
        save_settings()
        await show_panel()
    elif action == "rmlist":
        if not SETTINGS["links"]:
            await q.answer("Koi link nahi hai", show_alert=True)
            return
        rows = [[Btn(f"❌ {l['label']}", callback_data=f"adm:rm{i}")] for i, l in enumerate(SETTINGS["links"])]
        rows.append([Btn("↩️ Back", callback_data="adm:home")])
        await q.edit_message_text("Jo link hatana hai uspe tap karo:", reply_markup=InlineKeyboardMarkup(rows))
    elif action.startswith("rm") and action[2:].isdigit():
        i = int(action[2:])
        if 0 <= i < len(SETTINGS["links"]):
            SETTINGS["links"].pop(i)
            save_settings()
        await show_panel()


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    mode = context.user_data.pop("await", None)
    if not mode:
        return
    val = update.message.text.strip()
    if mode == "text":
        SETTINGS["text"] = val
    elif mode == "wmtext":
        SETTINGS["wm_text"] = val
    elif mode == "addlink":
        added = 0
        for line in val.splitlines():
            if "|" not in line:
                continue
            label, url = (x.strip() for x in line.split("|", 1))
            if label and url.startswith(("http://", "https://", "tg://")):
                SETTINGS["links"].append({"label": label, "url": url})
                added += 1
        if not added:
            context.user_data["await"] = "addlink"
            await update.message.reply_text("❌ Format galat hai. Aise bhejo:\n<code>Label | https://link</code>",
                                            parse_mode=ParseMode.HTML)
            return
    save_settings()
    text, kb = panel()
    await update.message.reply_text("✅ Saved\n\n" + text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                    disable_web_page_preview=True)


# ---------- health check + keep-alive ----------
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
            time.sleep(600)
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
    asyncio.set_event_loop(asyncio.new_event_loop())
    start_health_server()
    start_keepalive()

    app = Application.builder().token(TOKEN).concurrent_updates(False).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(on_cb, pattern=r"^adm:"))
    media = (filters.VIDEO | filters.Document.ALL | filters.PHOTO | filters.AUDIO
             | filters.ANIMATION | filters.VOICE | filters.VIDEO_NOTE)
    app.add_handler(MessageHandler(media & filters.ChatType.PRIVATE, on_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
