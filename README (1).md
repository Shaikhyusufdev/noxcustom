# NOXCUSTOM Telegram Bot

Send files/videos/photos -> bot re-posts them with your custom text + clickable link.
Multiple files are processed one by one, in order.

## Env variables
- `BOT_TOKEN` – token from @BotFather
- `ADMIN_IDS` – your Telegram user ID(s), comma separated (get it from @userinfobot)
- `DATA_DIR` – (optional) folder for settings.json, e.g. `/data` with a Render Disk

## Deploy on Render
1. Push this folder to GitHub.
2. Render -> New -> Web Service -> connect repo.
3. Build: `pip install -r requirements.txt`  Start: `python bot.py`
4. Add env vars above. Deploy.

## Commands
/admin set text <text>
/admin set linktext <clickable text>
/admin set link <https://url>
/admin set mode replace|append
/admin set delete on|off
/admin clear
/admin show
