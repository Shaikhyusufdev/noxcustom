import asyncio
import html
import json
import logging
import os
import re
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
    "banner_file_id": "",     # Telegram file_id of banner photo (used as video cover)
    "admins": [],             # extra admins added from the panel (user IDs)
    "banner_on": False,       # custom banner/thumbnail on every file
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
BANNER_FILE = os.path.join(os.path.dirname(os.path.abspath(DATA_FILE)), "banner.jpg")


def is_admin(update: Update) -> bool:
    u = update.effective_user
    return bool(u and (u.id in ADMIN_IDS or u.id in SETTINGS["admins"]))


def uid_from_forward(msg):
    u = getattr(getattr(msg, "forward_origin", None), "sender_user", None)
    return u.id if u else None


def admins_panel():
    owners = "\n".join(f"  👑 <code>{i}</code>" for i in sorted(ADMIN_IDS)) or "  —"
    extra = "\n".join(f"  👤 <code>{i}</code>" for i in SETTINGS["admins"]) or "  —"
    text = f"👥 <b>Admins</b>\n\n<b>Owners (permanent):</b>\n{owners}\n\n<b>Added admins:</b>\n{extra}"
    kb = InlineKeyboardMarkup([
        [Btn("➕ Add Admin", callback_data="adm:addadmin"), Btn("➖ Remove Admin", callback_data="adm:rmadmlist")],
        [Btn("↩️ Back", callback_data="adm:home")],
    ])
    return text, kb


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


def make_thumb(raw: bytes) -> bytes:
    """Telegram thumbnail rules: JPEG, max 320x320, under 200 KB."""
    img = Image.open(BytesIO(raw)).convert("RGB")
    img.thumbnail((320, 320))
    q = 90
    while True:
        buf = BytesIO()
        img.save(buf, "JPEG", quality=q)
        if buf.tell() < 195 * 1024 or q <= 40:
            return buf.getvalue()
        q -= 10


def banner_bytes():
    if SETTINGS["banner_on"] and os.path.exists(BANNER_FILE):
        with open(BANNER_FILE, "rb") as f:
            return f.read()
    return None


# ---------- one-by-one queue per chat ----------
QUEUES: dict[int, asyncio.Queue] = {}


MAX_DL = 20 * 1024 * 1024  # Bot API download limit


async def retry(fn):
    while True:
        try:
            return await fn()
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)


async def process(bot, chat_id: int, msg):
    kw = dict(caption=build_caption(msg), parse_mode=ParseMode.HTML, reply_markup=link_markup())
    thumb = banner_bytes()
    media = msg.animation or msg.video or msg.document or msg.audio

    async def plain_copy():
        await retry(lambda: bot.copy_message(chat_id, chat_id, msg.message_id, **kw))

    if msg.photo and SETTINGS["wm_on"] and SETTINGS["wm_text"]:
        f = await msg.photo[-1].get_file()
        raw = bytes(await f.download_as_bytearray())
        buf = await asyncio.to_thread(add_watermark, raw, SETTINGS["wm_text"])

        async def send():
            buf.seek(0)
            return await bot.send_photo(chat_id, buf, **kw)
        await retry(send)
    elif msg.video and SETTINGS["banner_on"] and SETTINGS["banner_file_id"]:
        # Video cover via file_id: no download/upload, works for any size (even 4GB)
        try:
            await retry(lambda: bot.send_video(chat_id, msg.video.file_id, cover=SETTINGS["banner_file_id"],
                                               supports_streaming=True, **kw))
        except Exception as e:
            log.warning("cover failed: %s", e)
            await plain_copy()
            await bot.send_message(chat_id, f"⚠️ Banner nahi lag paya ({e}). Original video bhej di.",
                                   reply_to_message_id=msg.message_id)
    elif thumb and media:
        if media.file_size and media.file_size > MAX_DL:
            await plain_copy()
            await bot.send_message(
                chat_id, "⚠️ File 20MB se badi hai, banner nahi lag paya (original thumbnail rakha).",
                reply_to_message_id=msg.message_id)
        else:
            f = await media.get_file()
            buf = BytesIO()
            await f.download_to_memory(buf)

            async def send():
                buf.seek(0)
                if msg.animation:
                    a = msg.animation
                    return await bot.send_animation(chat_id, buf, duration=a.duration, width=a.width,
                                                    height=a.height, thumbnail=thumb,
                                                    filename=a.file_name or "animation.mp4", **kw)
                if msg.video:
                    v = msg.video
                    return await bot.send_video(chat_id, buf, duration=v.duration, width=v.width,
                                                height=v.height, thumbnail=thumb, supports_streaming=True,
                                                filename=v.file_name or "video.mp4", **kw)
                if msg.audio:
                    a = msg.audio
                    return await bot.send_audio(chat_id, buf, duration=a.duration, performer=a.performer,
                                                title=a.title, thumbnail=thumb,
                                                filename=a.file_name or "audio.mp3", **kw)
                d = msg.document
                return await bot.send_document(chat_id, buf, thumbnail=thumb,
                                               filename=d.file_name or "file", **kw)
            await retry(send)
    else:
        await plain_copy()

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
    msg = update.effective_message
    chat_id = update.effective_chat.id

    if context.user_data.get("await") == "addadmin":
        fid = uid_from_forward(msg)
        if not fid:
            await msg.reply_text("❌ User ID nahi mili (forward privacy hidden). Numeric ID text me bhejo.")
            return
        context.user_data.pop("await", None)
        if fid not in ADMIN_IDS and fid not in SETTINGS["admins"]:
            SETTINGS["admins"].append(fid)
            save_settings()
        text, kb = admins_panel()
        await msg.reply_text("✅ Admin added\n\n" + text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    # admin pressed "Set Banner Image" -> this image becomes the banner
    if context.user_data.get("await") == "banner":
        is_img = bool(msg.photo) or bool(msg.document and (msg.document.mime_type or "").startswith("image/"))
        if not is_img:
            await msg.reply_text("❌ Sirf image bhejo (photo).")
            return
        context.user_data.pop("await", None)
        try:
            tg = await (msg.photo[-1] if msg.photo else msg.document).get_file()
            raw = bytes(await tg.download_as_bytearray())
            thumb = await asyncio.to_thread(make_thumb, raw)
            os.makedirs(os.path.dirname(BANNER_FILE), exist_ok=True)
            with open(BANNER_FILE, "wb") as f:
                f.write(thumb)
            if msg.photo:
                fid = msg.photo[-1].file_id
            else:  # image sent as file -> upload once as photo to get a photo file_id
                m = await context.bot.send_photo(chat_id, BytesIO(raw))
                fid = m.photo[-1].file_id
                try:
                    await m.delete()
                except Exception:
                    pass
            SETTINGS["banner_file_id"] = fid
            SETTINGS["banner_on"] = True
            save_settings()
        except Exception as e:
            await msg.reply_text(f"❌ Banner save nahi hua: {e}")
            return
        text, kb = panel()
        await msg.reply_text("✅ Banner set! Ab jo bhi file bhejoge usme ye banner lagega.\n\n" + text,
                             parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
        return

    if chat_id not in QUEUES:
        QUEUES[chat_id] = asyncio.Queue()
        asyncio.create_task(worker(chat_id, QUEUES[chat_id], context.bot))
    QUEUES[chat_id].put_nowait(msg)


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
        f"🖼 <b>Banner image:</b> {'ON ✅' if s['banner_on'] else 'OFF'}\n"
        f"💧 <b>Watermark (photos):</b> {'ON' if s['wm_on'] else 'OFF'} ({html.escape(s['wm_text'])})\n"
        f"🔁 <b>Old caption:</b> {s['mode']}\n"
        f"🔗 <b>Link style:</b> {s['link_style']}\n"
        f"🗑 <b>Delete original:</b> {'ON' if s['delete_original'] else 'OFF'}"
    )
    banner_row = [Btn("🖼 Set Banner Image", callback_data="adm:banner")]
    if s["banner_on"]:
        banner_row.append(Btn("⏹ Stop Banner", callback_data="adm:bannerstop"))
    elif os.path.exists(BANNER_FILE):
        banner_row.append(Btn("▶️ Start Banner", callback_data="adm:bannerstart"))
    kb = InlineKeyboardMarkup([
        [Btn("📝 Set Text", callback_data="adm:text"), Btn("🧹 Clear Text", callback_data="adm:cleartext")],
        [Btn("➕ Add Link(s)", callback_data="adm:addlink"), Btn("➖ Remove Link", callback_data="adm:rmlist")],
        banner_row,
        [Btn(f"💧 Watermark: {'ON ✅' if s['wm_on'] else 'OFF ❌'}", callback_data="adm:wmtoggle"),
         Btn("✏️ Watermark Text", callback_data="adm:wmtext")],
        [Btn(f"🔁 Old caption: {s['mode']}", callback_data="adm:mode"),
         Btn(f"🔗 Links: {s['link_style']}", callback_data="adm:style")],
        [Btn(f"🗑 Delete original: {'ON ✅' if s['delete_original'] else 'OFF ❌'}", callback_data="adm:del")],
        [Btn("👥 Admins", callback_data="adm:admins")],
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
        await update.message.reply_text(
            f"⛔ You are not allowed to use this bot.\nYour ID: <code>{update.effective_user.id}</code>\n"
            "(Admin ko ye ID bhejo taaki wo tumhe add kar sake.)", parse_mode=ParseMode.HTML)
        return
    await update.message.reply_text(
        "👋 <b>NOXCUSTOM</b>\nFile/video/photo bhejo, main custom text + links ke saath repost karunga.\n"
        "Settings ke liye /admin dabao.", parse_mode=ParseMode.HTML)


PROMPTS = {
    "text": "📝 Apna banner text bhejo (multi-line chalega):",
    "addlink": ("➕ Link(s) bhejo, har line me ek:\n\n<code>Label | https://link</code>\n\n"
                "Example:\n<code>Join Channel | https://t.me/noxhub\nDownload | https://example.com</code>"),
    "banner": "🖼 Banner image bhejo (photo). Uske baad jo bhi file bhejoge usme ye banner lagega.",
    "addadmin": ("👤 Naye admin ki <b>numeric User ID</b> bhejo (ID @userinfobot se milti hai),\n"
                 "ya uska koi message yahan <b>forward</b> karo.\nEk saath kai ID bhi bhej sakte ho."),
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
    elif action == "admins":
        text, kb = admins_panel()
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    elif action == "rmadmlist":
        if not SETTINGS["admins"]:
            await q.answer("Koi added admin nahi hai", show_alert=True)
            return
        rows = [[Btn(f"❌ {i}", callback_data=f"adm:xa{i}")] for i in SETTINGS["admins"]]
        rows.append([Btn("↩️ Back", callback_data="adm:admins")])
        await q.edit_message_text("Jis admin ko hatana hai uspe tap karo:", reply_markup=InlineKeyboardMarkup(rows))
    elif action.startswith("xa") and action[2:].isdigit():
        uid = int(action[2:])
        if uid in SETTINGS["admins"]:
            SETTINGS["admins"].remove(uid)
            save_settings()
        text, kb = admins_panel()
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    elif action == "cleartext":
        SETTINGS["text"] = ""
        save_settings()
        await show_panel()
    elif action in ("bannerstop", "bannerstart"):
        SETTINGS["banner_on"] = action == "bannerstart"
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
    elif mode == "addadmin":
        ids = [int(x) for x in re.findall(r"\d{5,}", val)]
        fid = uid_from_forward(update.message)
        if fid:
            ids.append(fid)
        if not ids:
            context.user_data["await"] = "addadmin"
            await update.message.reply_text(
                "❌ ID nahi mili. Numeric ID bhejo, ya aisa message forward karo jisme user ka naam dikhe "
                "(privacy hidden ho to ID se add karo).")
            return
        for i in ids:
            if i not in ADMIN_IDS and i not in SETTINGS["admins"]:
                SETTINGS["admins"].append(i)
                try:
                    await context.bot.send_message(i, "✅ Tumhe NOXCUSTOM bot ka admin bana diya gaya hai. /admin dabao.")
                except Exception:
                    pass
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
