#!/usr/bin/env python3
# Pinterest Downloader for Bale Messenger
# Dependencies: requests, yt-dlp; system dependency: ffmpeg
# Run: export BALE_BOT_TOKEN="YOUR_BALE_TOKEN" && python bot.py

import os
import re
import json
import time
import uuid
import sqlite3
import logging
import subprocess
import threading
import mimetypes
import hmac
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, quote_plus

import requests
import yt_dlp

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOAD_DIR = DATA_DIR / "downloads"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "bale_bot.sqlite3"
TOKEN = os.getenv("BALE_BOT_TOKEN", "").strip()
API_BASE = "https://tapi.bale.ai/bot"
MAX_UPLOAD_MB = 45
AUDIO_CAPTION = (
    "🎧 فایل صوتی ویدیو بالا\n\n"
    "📌 اگه این فایل بعد از اینکه «ذخیره در موزیک» رو زدی، توی پلیر موزیک "
    "گوشیت نمایش داده نشد، نگران نباش! بعضی از پلیرهای رسمی (مثل پلیر "
    "پیش‌فرض شیائومی) فایل‌های صوتی کوتاه رو توی لیست آهنگ‌ها نشون نمی‌دن. "
    "کافیه از یه پلیر موزیک دیگه (غیررسمی) مثل «Omnia» استفاده کنی تا فایل رو ببینی."
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
log = logging.getLogger("bale-pinterest")

_DOWNLOAD_CANCEL = {}
_DOWNLOAD_CANCEL_LOCK = threading.Lock()



def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users (
            user_id TEXT PRIMARY KEY, language TEXT DEFAULT 'fa',
            notifications INTEGER DEFAULT 1, ui_chat_id TEXT, ui_message_id TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT,
            url TEXT, media_type TEXT, file_path TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS recent_deliveries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
            method TEXT NOT NULL, file_path TEXT NOT NULL,
            caption TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
        delivery_columns = {row["name"] for row in c.execute("PRAGMA table_info(recent_deliveries)").fetchall()}
        if "expires_at" not in delivery_columns:
            c.execute("ALTER TABLE recent_deliveries ADD COLUMN expires_at REAL")
        c.execute("""CREATE TABLE IF NOT EXISTS pending_media_cleanup (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, chat_id TEXT NOT NULL,
            message_id TEXT NOT NULL, method TEXT NOT NULL, file_path TEXT NOT NULL,
            caption TEXT, delete_at REAL NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS processed_updates (
            update_id INTEGER PRIMARY KEY, processed_at REAL NOT NULL
        )""")
        # Old resend-cache files from previous versions are no longer retained.
        old_deliveries = c.execute("SELECT id,file_path FROM recent_deliveries").fetchall()
        for item in old_deliveries:
            try:
                Path(item["file_path"]).unlink(missing_ok=True)
            except Exception:
                log.exception("Could not remove old cached media on startup: %s", item["file_path"])
            c.execute("DELETE FROM recent_deliveries WHERE id=?", (item["id"],))
        c.execute("""CREATE TABLE IF NOT EXISTS pending_quality (
            token TEXT PRIMARY KEY, user_id TEXT, url TEXT, format_id TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS search_results (
            token TEXT PRIMARY KEY, user_id TEXT, url TEXT, title TEXT
        )""")
        columns = {row["name"] for row in c.execute("PRAGMA table_info(users)").fetchall()}
        if "awaiting_search" not in columns:
            c.execute("ALTER TABLE users ADD COLUMN awaiting_search TEXT")
        if "welcomed" not in columns:
            c.execute("ALTER TABLE users ADD COLUMN welcomed INTEGER DEFAULT 0")
        if "language_chosen" not in columns:
            c.execute("ALTER TABLE users ADD COLUMN language_chosen INTEGER DEFAULT 0")


class BaleAPI:
    def __init__(self, token):
        self.base = f"{API_BASE}{token}/"
        self._local = threading.local()

    def _session(self):
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update({"User-Agent": "PinterestDownloaderBale/1.1"})
            self._local.session = session
        return session

    def call(self, method, data=None, files=None, timeout=90):
        response = self._session().post(
            self.base + method,
            data=data or {},
            files=files,
            timeout=timeout
        )
        try:
            payload = response.json()
        except Exception:
            raise RuntimeError(f"Bale API پاسخ نامعتبر داد: HTTP {response.status_code}")
        if not response.ok or not payload.get("ok", False):
            raise RuntimeError(payload.get("description", f"خطای API بله: {response.status_code}"))
        return payload.get("result")

    def get_updates(self, offset):
        response = self._session().get(
            self.base + "getUpdates",
            params={"offset": offset, "timeout": 10},
            timeout=18
        )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise RuntimeError(payload.get("description", "getUpdates failed"))
        return payload.get("result", [])

    def send_message(self, chat_id, text, keyboard=None):
        data = {"chat_id": chat_id, "text": text}
        if keyboard:
            data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
        return self.call("sendMessage", data, timeout=20)

    def send_photo(self, chat_id, photo_path, caption, keyboard=None):
        data = {"chat_id": chat_id, "caption": caption}
        if keyboard:
            data["reply_markup"] = json.dumps(keyboard, ensure_ascii=False)
        photo_path = Path(photo_path)
        with photo_path.open("rb") as f:
            return self.call(
                "sendPhoto", data,
                files={"photo": (photo_path.name, f, "image/jpeg")},
                timeout=90
            )

    def edit_message(self, chat_id, message_id, text, keyboard=None):
        markup = json.dumps(keyboard, ensure_ascii=False) if keyboard else None
        data = {"chat_id": chat_id, "message_id": message_id, "text": text}
        if markup:
            data["reply_markup"] = markup
        try:
            return self.call("editMessageText", data, timeout=12)
        except Exception as text_error:
            # A preview is a photo message, so edit its caption instead of
            # deleting it and sending a second message.
            caption_data = {"chat_id": chat_id, "message_id": message_id, "caption": text}
            if markup:
                caption_data["reply_markup"] = markup
            try:
                return self.call("editMessageCaption", caption_data, timeout=12)
            except Exception:
                raise text_error

    def delete_message(self, chat_id, message_id):
        try:
            return self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=15)
        except Exception as e:
            log.warning("Could not delete old UI message: %s", e)

    def get_chat_member(self, chat_id, user_id):
        return self.call("getChatMember", {"chat_id": chat_id, "user_id": user_id}, timeout=8)

    def edit_media_caption(self, chat_id, message_id, caption):
        return self.call("editMessageCaption", {
            "chat_id": chat_id, "message_id": message_id, "caption": caption
        }, timeout=8)

    def send_temporary_file(self, method, chat_id, path, caption=None, seconds=60):
        # Media messages show a live countdown, then the bot deletes its own message.
        sent = self.send_file(method, chat_id, path, caption)
        message_id = sent.get("message_id") if isinstance(sent, dict) else None
        if message_id:
            original = caption or ("📥 فایل ارسال شد.")
            def countdown():
                for remaining in range(seconds, 0, -1):
                    try:
                        self.edit_media_caption(
                            chat_id, message_id,
                            f"{original}\n\n⏳ این پیام تا {remaining} ثانیه دیگر حذف می‌شود."
                        )
                    except Exception as exc:
                        log.debug("Media countdown edit failed: %s", exc)
                    time.sleep(1)
                self.delete_message(chat_id, message_id)
            timer = threading.Thread(target=countdown, name=f"media-expiry-{message_id}", daemon=True)
            timer.start()
        return sent

    def answer_callback(self, callback_id, text=""):
        try:
            return self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text}, timeout=8)
        except Exception:
            pass

    def send_file(self, method, chat_id, path, caption=None):
        path = Path(path)
        if not path.exists():
            raise FileNotFoundError(path)
        if path.stat().st_size > MAX_UPLOAD_MB * 1024 * 1024:
            raise RuntimeError(f"حجم فایل بیشتر از محدودیت تنظیم‌شده ربات ({MAX_UPLOAD_MB} مگابایت) است.")
        data = {"chat_id": chat_id}
        if caption:
            data["caption"] = caption
        field = {"sendVideo": "video", "sendAudio": "audio", "sendPhoto": "photo", "sendDocument": "document"}[method]
        mime = {
            "sendVideo": "video/mp4", "sendAudio": "audio/mpeg",
            "sendPhoto": mimetypes.guess_type(path.name)[0] or "image/jpeg",
            "sendDocument": "application/octet-stream"
        }[method]
        with path.open("rb") as f:
            return self.call(method, data, files={field: (path.name, f, mime)}, timeout=240)


def ui_photo(api, chat_id, user_id, photo_path, caption, keyboard=None):
    """Replace the previous interface message with one photo+caption+keyboard message."""
    row = user_row(user_id)
    if row["ui_chat_id"] and row["ui_message_id"]:
        api.delete_message(row["ui_chat_id"], row["ui_message_id"])
    sent = api.send_photo(chat_id, photo_path, caption, keyboard)
    msg_id = sent.get("message_id") if isinstance(sent, dict) else None
    with db() as c:
        c.execute(
            "UPDATE users SET ui_chat_id=?, ui_message_id=? WHERE user_id=?",
            (str(chat_id), str(msg_id or ""), str(user_id))
        )
    return sent


def language_keyboard():
    return {"inline_keyboard":[[
        {"text":"🇮🇷 فارسی","callback_data":"setlang|fa"},
        {"text":"🇬🇧 English","callback_data":"setlang|en"}]]}


def membership_keyboard(lang="fa"):
    title = ("⚠️ Please join this channel to use the bot." if lang=="en"
             else "⚠️برای استفاده از این ربات باید در کانال زیر عضو باشید⚠️")
    verify = "I've joined ✅" if lang=="en" else "تایید عضویت✅️"
    channel_line = "Channel: @toktok_downloader 🆔️" if lang=="en" else "کانال: @toktok_downloader 🆔️"
    return title + "\n\n" + channel_line, {"inline_keyboard":[
        [{"text":"📢 @toktok_downloader","url":"https://ble.ir/toktok_downloader"}],
        [{"text":verify,"callback_data":"verify_membership"}]]}


def ensure_membership(api, chat_id, user_id, lang):
    try:
        member=api.get_chat_member("@toktok_downloader", user_id)
        if (member or {}).get("status") in ("creator","administrator","member"):
            return True
    except Exception as exc:
        log.warning("Membership verification failed: %s", exc)
    text, keyboard=membership_keyboard(lang)
    ui(api, chat_id, user_id, text, keyboard)
    return False


def choose_language(api, chat_id, user_id):
    ui(api, chat_id, user_id, "Choose your language 🌐", language_keyboard())


def user_row(user_id):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO users(user_id) VALUES (?)", (str(user_id),))
        return c.execute("SELECT * FROM users WHERE user_id=?", (str(user_id),)).fetchone()


def ui(api, chat_id, user_id, text, keyboard=None):
    """Keep one active interface message; edit it in place whenever possible."""
    text = str(text or "").replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    row = user_row(user_id)
    old_chat, old_id = row["ui_chat_id"], row["ui_message_id"]
    if old_chat and old_id and str(old_chat) == str(chat_id):
        try:
            api.edit_message(chat_id, old_id, text, keyboard)
            return {"message_id": int(old_id)}
        except Exception:
            # Media previews cannot always be edited as text; replace them instead.
            api.delete_message(old_chat, old_id)
    sent = api.send_message(chat_id, text, keyboard)
    msg_id = sent.get("message_id") if isinstance(sent, dict) else None
    with db() as c:
        c.execute(
            "UPDATE users SET ui_chat_id=?, ui_message_id=? WHERE user_id=?",
            (str(chat_id), str(msg_id or ""), str(user_id))
        )
    return sent


def main_keyboard(lang="fa"):
    if lang == "en":
        rows = [
            [{"text":"📥 Download media","callback_data":"download"},{"text":"🔎 Search images","callback_data":"search_image"}],
            [{"text":"🎬 Search videos","callback_data":"search_video"},{"text":"⚙️ Settings","callback_data":"settings"}],
            [{"text":"📖 Help","callback_data":"help"}]]
    else:
        rows = [
            [{"text":"📥 دانلود رسانه","callback_data":"download"},{"text":"🔎 جستجوی عکس","callback_data":"search_image"}],
            [{"text":"🎬 جستجوی ویدیو","callback_data":"search_video"},{"text":"⚙️ تنظیمات","callback_data":"settings"}],
            [{"text":"📖 راهنما","callback_data":"help"}]]
    return {"inline_keyboard": rows}

def back_keyboard(lang="fa"):
    return {"inline_keyboard":[[{"text":"⬅️ Back" if lang=="en" else "⬅️ برگشت به منو","callback_data":"home"}]]}



def _media_countdown_caption(user_id, remaining):
    lang = user_row(user_id)["language"] or "fa"
    if lang == "en":
        return (
            "Please forward the file to Saved Messages or to your friends.\n\n"
            f"⏳ This file will be deleted in ( {remaining} ) seconds."
        )
    return (
        "لطفاً فایل را به پیام‌های ذخیره‌شده یا به دوستان خود بفرستید.\n\n"
        f"⏳ فایل بعد از ( {remaining} ) ثانیه پاک می‌شود."
    )


def _finish_pending_media(api, pending_id, user_id, chat_id, message_id, method, file_path, caption, delete_at):
    # Use the persisted wall-clock deadline, so countdown resumes correctly after restart.
    while True:
        remaining = max(0, int(float(delete_at) - time.time() + 0.999))
        if remaining <= 0:
            break
        try:
            api.edit_media_caption(
                chat_id, message_id,
                _media_countdown_caption(user_id, remaining)
            )
        except Exception as exc:
            log.debug("Media countdown edit failed for %s: %s", message_id, exc)
        time.sleep(min(1.0, max(0.05, float(delete_at) - time.time())))
    try:
        api.delete_message(chat_id, message_id)
    except Exception:
        log.exception("Could not delete expired media message %s", message_id)
    # Remove the downloaded file and every cache/reference to it.
    try:
        Path(file_path).unlink(missing_ok=True)
    except Exception:
        log.exception("Could not remove expired media file: %s", file_path)
    try:
        with db() as c:
            c.execute("DELETE FROM pending_media_cleanup WHERE id=?", (pending_id,))
            c.execute("DELETE FROM recent_deliveries WHERE file_path=?", (str(file_path),))
            c.execute("DELETE FROM history WHERE file_path=?", (str(file_path),))
    except Exception:
        log.exception("Could not clear expired media references: %s", file_path)
    lang = user_row(user_id)["language"] or "fa"
    message = "The media was deleted after 60 seconds." if lang == "en" else "رسانه پس از ۶۰ ثانیه حذف شد."
    try:
        ui(api, chat_id, user_id, message, back_keyboard(lang))
    except Exception:
        log.exception("Could not show menu-only message after media expiry")

def send_media_with_auto_delete(api, user_id, chat_id, method, path, caption=None, seconds=60):
    # All media sent through this helper receives a visible live countdown.
    caption = _media_countdown_caption(user_id, int(seconds))
    sent = api.send_file(method, chat_id, path, caption)
    message_id = sent.get("message_id") if isinstance(sent, dict) else None
    if not message_id:
        raise RuntimeError("بله شناسه پیام رسانه را برنگرداند؛ امکان زمان‌بندی حذف نیست.")
    delete_at = time.time() + seconds
    with db() as c:
        cur = c.execute(
            "INSERT INTO pending_media_cleanup(user_id,chat_id,message_id,method,file_path,caption,delete_at) VALUES (?,?,?,?,?,?,?)",
            (str(user_id), str(chat_id), str(message_id), method, str(Path(path).resolve()), caption, delete_at)
        )
        pending_id = cur.lastrowid
    threading.Thread(
        target=_finish_pending_media,
        args=(api, pending_id, str(user_id), str(chat_id), str(message_id), method,
              str(Path(path).resolve()), caption, delete_at),
        name=f"media-cleanup-{pending_id}", daemon=True
    ).start()
    return sent


def resume_persistent_cleanup(api):
    with db() as c:
        pending = c.execute("SELECT * FROM pending_media_cleanup").fetchall()
    for item in pending:
        threading.Thread(
            target=_finish_pending_media,
            args=(api, item["id"], item["user_id"], item["chat_id"], item["message_id"],
                  item["method"], item["file_path"], item["caption"], item["delete_at"]),
            name=f"media-recovery-{item['id']}", daemon=True
        ).start()


def settings_keyboard(row):
    lang = "فارسی" if row["language"] == "fa" else "English"
    notify = "روشن" if row["notifications"] else "خاموش"
    return {"inline_keyboard": [
        [{"text": f"🌐 زبان: {lang}", "callback_data": "toggle_lang"}],
        [{"text": f"🔔 اعلان‌ها: {notify}", "callback_data": "toggle_notify"}],
        [{"text": "🗂 تاریخچه دانلود", "callback_data": "history"}],
        [{"text": "⬅️ برگشت", "callback_data": "home"}]
    ]}


def home(api, chat_id, user, welcome=False):
    user_id=user.get("id")
    row=user_row(user_id)
    lang=row["language"] or "fa"
    name=user.get("first_name") or ("friend" if lang=="en" else "دوست من")
    text=(f"Hello {name} 👋\nWelcome to Pinterest Downloader!\n\nChoose an option:"
          if lang=="en" else f"سلام {name} 👋\nبه پینترست دانلودر خوش اومدی!\n\nیکی از گزینه‌های زیر رو انتخاب کن:")
    if welcome:
        with db() as c:
            c.execute("UPDATE users SET welcomed=1 WHERE user_id=?",(str(user_id),))
    ui(api,chat_id,user_id,text,main_keyboard(lang))

def help_page(api, chat_id, user_id):
    lang=user_row(user_id)["language"]
    text=("📖 Help\n\n1) Send a public Pinterest link.\n2) Select the media/quality.\n"
          "Media messages are deleted after 60 seconds. Save them to your device or Saved Messages first."
          if lang=="en" else
          "📖 راهنمای ربات\n\n۱) لینک عمومی Pinterest رو بفرست.\n۲) رسانه یا کیفیت دلخواه رو انتخاب کن.\n"
          "پیام رسانه‌ای بعد از ۶۰ ثانیه خودکار حذف می‌شه؛ شمارش معکوس روی پیام نمایش داده می‌شه. قبلش ذخیره‌اش کن.")
    ui(api,chat_id,user_id,text,back_keyboard(lang))

def show_settings(api, chat_id, user_id):
    row=user_row(user_id)
    if row["language"]=="en":
        kb={"inline_keyboard":[
            [{"text":"🌐 Language: English","callback_data":"toggle_lang"}],
            [{"text":f"🔔 Notifications: {'On' if row['notifications'] else 'Off'}","callback_data":"toggle_notify"}],
            [{"text":"🗂 Download history","callback_data":"history"}],
            [{"text":"⬅️ Back","callback_data":"home"}]]}
        ui(api,chat_id,user_id,"⚙️ Bot settings:",kb)
    else:
        ui(api,chat_id,user_id,"⚙️ تنظیمات ربات:",settings_keyboard(row))

def show_history(api, chat_id, user_id):
    with db() as c:
        rows = c.execute(
            "SELECT url, media_type, created_at FROM history WHERE user_id=? ORDER BY id DESC LIMIT 10",
            (str(user_id),)
        ).fetchall()
    if not rows:
        text = "🗂 هنوز دانلودی در تاریخچه ثبت نشده."
    else:
        lines = ["🗂 آخرین دانلودها:"]
        for r in rows:
            lines.append(f"• {r['media_type']} | {r['created_at']}\n{r['url'][:110]}")
        text = "\n\n".join(lines)
    ui(api, chat_id, user_id, text, back_keyboard())


def clean_url(text):
    match = re.search(r"https?://\S+", text or "")
    return match.group(0).rstrip(").,،") if match else None


def ytdlp_info(url):
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def is_video_info(info):
    """Only classify as video when yt-dlp exposes an actual video codec."""
    if info.get("vcodec") not in (None, "", "none"):
        return True
    return any(
        f.get("vcodec") not in (None, "", "none")
        for f in (info.get("formats") or [])
    )


def available_formats(info):
    found = {}
    for f in info.get("formats") or []:
        if f.get("vcodec") in (None, "", "none"):
            continue
        height = f.get("height")
        if not height:
            continue
        size = f.get("filesize") or f.get("filesize_approx")
        label = f"{height}p"
        if label not in found or (size or 0) > (found[label][1] or 0):
            found[label] = (f.get("format_id"), size)
    return sorted(found.items(), key=lambda x: int(x[0][:-1]), reverse=True)


def image_url_from_info(info):
    candidates = []
    if info.get("url"):
        candidates.append(info["url"])
    for fmt in info.get("formats") or []:
        if fmt.get("url") and fmt.get("vcodec") in (None, "", "none"):
            candidates.append(fmt["url"])
    thumbs = sorted(
        info.get("thumbnails") or [],
        key=lambda x: (x.get("width") or 0) * (x.get("height") or 0),
        reverse=True
    )
    candidates.extend(t.get("url") for t in thumbs if t.get("url"))
    if info.get("thumbnail"):
        candidates.append(info["thumbnail"])
    return next((u for u in candidates if isinstance(u, str) and u.startswith("https://")), None)


def download_image(info):
    image_url = image_url_from_info(info)
    if not image_url:
        raise RuntimeError(
            "لینک مستقیم عکس از Pinterest دریافت نشد؛ ممکن است پین خصوصی باشد "
            "یا Pinterest دسترسی مهمان را محدود کرده باشد."
        )
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/121.0 Mobile Safari/537.36",
        "Referer": "https://www.pinterest.com/"
    }
    response = requests.get(image_url, headers=headers, stream=True, timeout=35)
    response.raise_for_status()
    content_type = response.headers.get("Content-Type", "").split(";")[0].lower()
    if not content_type.startswith("image/"):
        raise RuntimeError("Pinterest به‌جای فایل عکس، پاسخ غیرتصویری برگرداند.")
    ext = mimetypes.guess_extension(content_type) if content_type.startswith("image/") else None
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        ext = Path(image_url.split("?")[0]).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        ext = ".jpg"
    path = DOWNLOAD_DIR / f"pinterest_image_{uuid.uuid4().hex[:12]}{ext}"
    with path.open("wb") as f:
        for chunk in response.iter_content(128 * 1024):
            if chunk:
                f.write(chunk)
    if path.stat().st_size == 0:
        path.unlink(missing_ok=True)
        raise RuntimeError("فایل عکس خالی دریافت شد.")
    return path


def download_preview_thumbnail(info):
    url = info.get("thumbnail")
    if not url:
        thumbs = sorted(
            info.get("thumbnails") or [],
            key=lambda x: (x.get("width") or 0) * (x.get("height") or 0),
            reverse=True
        )
        url = next((t.get("url") for t in thumbs if t.get("url")), None)
    if not url:
        return None
    try:
        r = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.pinterest.com/"},
            timeout=15
        )
        r.raise_for_status()
        if not r.headers.get("Content-Type", "").lower().startswith("image/"):
            return None
        temp = DOWNLOAD_DIR / f"preview_{uuid.uuid4().hex[:8]}.jpg"
        temp.write_bytes(r.content)
        return temp
    except Exception:
        return None

def human_size(size):
    if not size:
        return "نامشخص"
    return f"{size / (1024 * 1024):.1f} MB"


def download_media(url, format_id=None, is_video=True, progress_callback=None, cancel_event=None):
    unique = uuid.uuid4().hex[:10]
    template = str(DOWNLOAD_DIR / f"%(id)s_{unique}.%(ext)s")
    first = f"{format_id}+bestaudio/best" if format_id else (
        "bestvideo*+bestaudio/best" if is_video else "best"
    )
    # Eight fallback strategies against the original Pinterest URL.
    selectors = [
        first,
        "bestvideo*+bestaudio/best",
        "bestvideo+bestaudio/best",
        "best[ext=mp4]/best",
        "best",
        "bestvideo*/best",
        "best[height<=1080]/best",
        "best[height<=720]/best",
    ]
    base_opts = {
        "outtmpl": template, "merge_output_format": "mp4",
        "noplaylist": True, "quiet": True, "no_warnings": True,
        "overwrites": False, "restrictfilenames": True,
        # Pinterest media servers can return broken byte ranges on chunked /
        # parallel downloads. Use one fragment at a time and avoid HTTP chunking.
        "concurrent_fragment_downloads": 1,
        "retries": 5, "fragment_retries": 10,
        "file_access_retries": 3,
        "socket_timeout": 30, "buffersize": 1024 * 256,
        "extractor_retries": 3,
        "continuedl": True,
    }
    last_error = None
    last_progress_update = [0.0]
    def ytdlp_progress(data):
        if cancel_event and cancel_event.is_set():
            raise yt_dlp.utils.DownloadError("دانلود توسط کاربر لغو شد.")
        if progress_callback and data.get("status") == "downloading":
            now = time.monotonic()
            if now - last_progress_update[0] >= 1.0 or data.get("fragment_index"):
                last_progress_update[0] = now
                downloaded = int(data.get("downloaded_bytes") or 0)
                total = int(data.get("total_bytes") or data.get("total_bytes_estimate") or 0)
                speed = data.get("speed")
                eta = data.get("eta")
                progress_callback(downloaded, total, speed, eta)
    for selector in selectors[:8]:
        try:
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("دانلود توسط کاربر لغو شد.")
            opts = dict(base_opts)
            opts["format"] = selector
            opts["progress_hooks"] = [ytdlp_progress]
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            requested = info.get("requested_downloads") or []
            candidate = requested[0].get("filepath") if requested else info.get("_filename")
            if candidate and Path(candidate).is_file():
                return info, Path(candidate)
            files = sorted(
                DOWNLOAD_DIR.glob(f"*_{unique}.*"),
                key=lambda p: p.stat().st_mtime,
                reverse=True
            )
            if files:
                return info, files[0]
            raise RuntimeError("downloaded file was not created")
        except Exception as exc:
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("دانلود توسط کاربر لغو شد.")
            last_error = exc
            # Remove incomplete files from the failed attempt before trying the next one.
            for partial in DOWNLOAD_DIR.glob(f"*_{unique}.*"):
                try:
                    partial.unlink()
                except OSError:
                    pass
    raise RuntimeError(f"all 8 Pinterest extraction strategies failed: {last_error}")


def extract_audio(video_path):
    audio_path = video_path.with_suffix(".mp3")
    cmd = ["ffmpeg", "-y", "-i", str(video_path), "-vn", "-codec:a", "libmp3lame",
           "-q:a", "4", str(audio_path)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not audio_path.exists():
        raise RuntimeError("استخراج صدا ناموفق بود. مطمئن شو ffmpeg نصب شده.")
    return audio_path


def upload_status(api, chat_id, path, lang):
    size_mb = Path(path).stat().st_size / (1024 * 1024)
    text = (f"📤 Uploading file to Bale…\nFile size: {size_mb:.1f} MB\nPlease wait…"
            if lang == "en" else
            f"📤 در حال آپلود فایل برای ارسال…\nحجم فایل: {size_mb:.1f} مگابایت\nلطفاً کمی صبر کن…")
    sent = api.send_message(chat_id, text)
    return sent.get("message_id") if isinstance(sent, dict) else None


def pinterest_page_image(url):
    """Extract a public image URL from Pinterest page metadata when yt-dlp has no image entry."""
    from html import unescape
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/121.0 Mobile Safari/537.36",
        "Referer": "https://www.pinterest.com/",
    }
    response = requests.get(url, headers=headers, timeout=30)
    response.raise_for_status()
    html = response.text
    patterns = [
        r'<meta[^>]+property=[\"\']og:image[\"\'][^>]+content=[\"\']([^\"\']+)',
        r'<meta[^>]+content=[\"\']([^\"\']+)[\"\'][^>]+property=[\"\']og:image[\"\']',
        r'<meta[^>]+name=[\"\']twitter:image[\"\'][^>]+content=[\"\']([^\"\']+)',
        r'"image_url"\s*:\s*"(https?:\\?/\\?/[^\"]+)"',
    ]
    for pattern in patterns:
        m = re.search(pattern, html, re.I)
        if m:
            candidate = unescape(m.group(1)).replace('\\/', '/')
            if candidate.startswith('https://') and any(x in candidate.lower() for x in ('pinimg.com', 'pinterest')):
                return candidate
    # Pinterest sometimes embeds image URLs in JSON without an og:image tag.
    candidates = re.findall(r'https?:\\?/\\?/[^\"\' ]+\.(?:jpg|jpeg|png|webp)(?:\\?[^\"\' ]*)?', html, re.I)
    for candidate in candidates:
        candidate = unescape(candidate).replace('\\/', '/')
        if 'pinimg.com' in candidate.lower():
            return candidate
    return None


def download_image_url(image_url):
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/121.0 Mobile Safari/537.36",
        "Referer": "https://www.pinterest.com/",
    }
    response = requests.get(image_url, headers=headers, stream=True, timeout=40)
    response.raise_for_status()
    content_type = response.headers.get("Content-Type", "").split(";")[0].lower()
    if not content_type.startswith("image/"):
        raise RuntimeError("Pinterest آدرس تصویر معتبر برنگرداند.")
    ext = mimetypes.guess_extension(content_type) or Path(image_url.split("?")[0]).suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        ext = ".jpg"
    path = DOWNLOAD_DIR / f"pinterest_image_{uuid.uuid4().hex[:12]}{ext}"
    try:
        with path.open("wb") as f:
            for chunk in response.iter_content(128 * 1024):
                if chunk:
                    f.write(chunk)
        if not path.exists() or path.stat().st_size == 0:
            raise RuntimeError("فایل عکس خالی دریافت شد.")
        return path
    except Exception:
        path.unlink(missing_ok=True)
        raise


def process_url(api, chat_id, user_id, url, format_id=None, progress_callback=None, cancel_event=None, progress_message_id=None):
    lang = user_row(user_id)["language"] or "fa"
    if not progress_message_id:
        old_ui = user_row(user_id)
        if old_ui["ui_chat_id"] and old_ui["ui_message_id"]:
            api.delete_message(old_ui["ui_chat_id"], old_ui["ui_message_id"])
        with db() as c:
            c.execute("UPDATE users SET ui_chat_id=NULL, ui_message_id=NULL WHERE user_id=?", (str(user_id),))
        sent_check = api.send_message(chat_id, "Checking link" if lang == "en" else "درحال برسی لینک")
        check_id = sent_check.get("message_id") if isinstance(sent_check, dict) else None
        with db() as c:
            c.execute("UPDATE users SET ui_chat_id=?,ui_message_id=? WHERE user_id=?",
                      (str(chat_id), str(check_id or ""), str(user_id)))

    page_image_url = None
    if format_id:
        info, is_video = {}, True
    else:
        try:
            info = ytdlp_info(url)
            is_video = is_video_info(info)
            # Some Pinterest image pins expose the image only in page metadata.
            if not is_video:
                page_image_url = image_url_from_info(info)
        except Exception as extract_error:
            page_image_url = pinterest_page_image(url)
            if not page_image_url:
                raise RuntimeError(f"Pinterest نتوانست رسانه این لینک را استخراج کند: {extract_error}")
            info, is_video = {}, False

    if not is_video:
        path = download_image_url(page_image_url) if page_image_url else download_image(info)
        if path.stat().st_size > MAX_UPLOAD_MB * 1024 * 1024:
            raise RuntimeError(f"حجم عکس بیشتر از {MAX_UPLOAD_MB} مگابایت است.")
        upload_msg_id = upload_status(api, chat_id, path, lang)
        try:
            send_media_with_auto_delete(api, user_id, chat_id, "sendPhoto", path, seconds=60)
        finally:
            if upload_msg_id:
                api.delete_message(chat_id, upload_msg_id)
        # Once Bale confirms delivery, never report the whole download as failed
        # because a history write or a follow-up UI update failed.
        try:
            with db() as c:
                c.execute(
                    "INSERT INTO history(user_id,url,media_type,file_path) VALUES (?,?,?,?)",
                    (str(user_id), url, "عکس", str(path))
                )
        except Exception:
            log.exception("Photo delivered; history update failed")
        return True

    if not format_id:
        formats = available_formats(info)
        rows = []
        for label, (fid, size) in formats[:8]:
            if not fid:
                continue
            token = uuid.uuid4().hex[:12]
            with db() as c:
                c.execute(
                    "INSERT OR REPLACE INTO pending_quality(token,user_id,url,format_id) VALUES (?,?,?,?)",
                    (token, str(user_id), url, str(fid))
                )
            rows.append([{"text": f"{label} • {human_size(size)}",
                          "callback_data": f"quality|{token}"}])
        best_token = uuid.uuid4().hex[:12]
        with db() as c:
            c.execute(
                "INSERT OR REPLACE INTO pending_quality(token,user_id,url,format_id) VALUES (?,?,?,?)",
                (best_token, str(user_id), url, "best")
            )
        rows.append([{"text": "⬇️ بهترین کیفیت", "callback_data": f"quality|{best_token}"}])
        rows.append([{"text": "❌ لغو", "callback_data": "home"}])
        duration = int(info.get("duration") or 0)
        mm, ss = divmod(duration, 60)
        preview = (
            f"🎬 پیش‌نمایش ویدیو\n\n"
            f"عنوان: {(info.get('title') or 'بدون عنوان')[:140]}\n"
            f"مدت: {mm}:{ss:02d}\n"
            f"کانال: {info.get('uploader') or info.get('channel') or 'نامشخص'}\n"
            f"توضیحات: {(info.get('description') or 'ندارد')[:260]}\n\n"
            f"کیفیت موردنظرت رو انتخاب کن:"
        )
        thumb = download_preview_thumbnail(info)
        if thumb:
            try:
                ui_photo(api, chat_id, user_id, thumb, preview, {"inline_keyboard": rows})
            finally:
                thumb.unlink(missing_ok=True)
        else:
            ui(api, chat_id, user_id, preview, {"inline_keyboard": rows})
        return False

    _, path = download_media(
        url,
        None if format_id in (None, "best") else format_id,
        is_video=True,
        progress_callback=progress_callback,
        cancel_event=cancel_event
    )
    if path.stat().st_size > MAX_UPLOAD_MB * 1024 * 1024:
        raise RuntimeError(f"حجم فایل بیشتر از {MAX_UPLOAD_MB} مگابایت است.")

    # Extract the soundtrack as MP3 and send it as a second message directly
    # below the video. Each message has its own persisted 60-second countdown
    # and its own cleanup record, so both files are deleted independently.
    audio_path = None
    try:
        audio_path = extract_audio(path)
        if audio_path.stat().st_size > MAX_UPLOAD_MB * 1024 * 1024:
            log.warning("Extracted MP3 exceeds upload limit; sending video without MP3")
            audio_path.unlink(missing_ok=True)
            audio_path = None
    except Exception:
        log.exception("Could not extract MP3 soundtrack; video will still be sent")

    if progress_message_id:
        api.delete_message(chat_id, progress_message_id)
        with db() as c:
            c.execute("UPDATE users SET ui_chat_id=NULL, ui_message_id=NULL WHERE user_id=?", (str(user_id),))

    upload_msg_id = upload_status(api, chat_id, path, lang)
    try:
        send_media_with_auto_delete(api, user_id, chat_id, "sendVideo", path, seconds=60)
    finally:
        if upload_msg_id:
            api.delete_message(chat_id, upload_msg_id)

    if audio_path and audio_path.exists():
        audio_upload_msg_id = upload_status(api, chat_id, audio_path, lang)
        try:
            send_media_with_auto_delete(api, user_id, chat_id, "sendAudio", audio_path, seconds=60)
        except Exception:
            log.exception("Video was sent, but extracted MP3 could not be delivered")
            audio_path.unlink(missing_ok=True)
        finally:
            if audio_upload_msg_id:
                api.delete_message(chat_id, audio_upload_msg_id)

    try:
        with db() as c:
            c.execute(
                "INSERT INTO history(user_id,url,media_type,file_path) VALUES (?,?,?,?)",
                (str(user_id), url, "ویدیو", str(path))
            )
    except Exception:
        log.exception("Video delivered; history update failed")
    return True


def pinterest_search(query, mode="image", limit=40):
    """Parse publicly accessible Pinterest search results (no login/private bypass)."""
    from html.parser import HTMLParser

    kind = "videos" if mode == "video" else "pins"
    search_url = f"https://www.pinterest.com/search/{kind}/?q={quote_plus(query)}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/121.0.0.0 Mobile Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.pinterest.com/"
    }
    response = requests.get(search_url, headers=headers, timeout=25)
    if response.status_code in (403, 429):
        raise RuntimeError(
            "Pinterest درخواست جستجو را محدود کرده (403/429). کمی بعد دوباره تلاش کن."
        )
    response.raise_for_status()
    html = response.text

    class PinParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.items = []
        def handle_starttag(self, tag, attrs):
            if tag != "a":
                return
            a = dict(attrs)
            href = a.get("href", "")
            match = re.search(r"/pin/(\d+)", href)
            if match:
                self.items.append((match.group(1), a.get("aria-label") or a.get("title") or ""))

    parser = PinParser()
    parser.feed(html)
    results, seen = [], set()

    def add(pin_id, title=""):
        if pin_id.isdigit() and pin_id not in seen:
            seen.add(pin_id)
            results.append((f"https://www.pinterest.com/pin/{pin_id}/",
                            (title or f"Pin {len(results)+1}")[:100]))

    for pin_id, title in parser.items:
        add(pin_id, title)
        if len(results) >= limit:
            return results

    # Pinterest often stores pin records in embedded JSON instead of anchor tags.
    for pattern in (r'"pin_id"\s*:\s*"?(\d{10,})"?',
                    r'/pin/(\d{10,})'):
        for match in re.finditer(pattern, html):
            pin_id = match.group(1)
            nearby = html[max(0, match.start()-600):min(len(html), match.end()+600)]
            title_match = re.search(r'"(?:title|grid_title|seo_title)"\s*:\s*"([^"]{2,140})"', nearby)
            add(pin_id, title_match.group(1) if title_match else "")
            if len(results) >= limit:
                return results

    if not results:
        raise RuntimeError(
            "Pinterest نتیجه‌های جستجو را در صفحه عمومی نمایش نداد یا صفحه را "
            "با جاوااسکریپت بارگذاری کرد. جستجوی خودکار فعلاً از سمت Pinterest محدود است."
        )
    return results


def begin_search(api, chat_id, user_id, mode):
    with db() as c:
        c.execute("UPDATE users SET awaiting_search=? WHERE user_id=?", (mode, str(user_id)))
    lang=user_row(user_id)["language"]
    if lang=="en":
        prompt="🔎 Send a phrase to search for images:" if mode=="image" else "🔎 Send a phrase to search for videos:"
    else:
        kind="عکس" if mode=="image" else "ویدیو"
        prompt=f"🔎 عبارت موردنظرت برای جستجوی {kind} رو بفرست:"
    ui(api,chat_id,user_id,prompt,back_keyboard(lang))

def render_search_page(api, chat_id, user_id, mode, page):
    lang = user_row(user_id)["language"]
    page = max(0, min(9, int(page)))
    with db() as c:
        total = c.execute(
            "SELECT COUNT(*) AS n FROM search_results WHERE user_id=?", (str(user_id),)
        ).fetchone()["n"]
        rows = c.execute(
            "SELECT token,title FROM search_results WHERE user_id=? ORDER BY rowid LIMIT 4 OFFSET ?",
            (str(user_id), page * 4)
        ).fetchall()
    total_pages = max(1, min(10, (total + 3) // 4))
    if page >= total_pages:
        page = total_pages - 1
        with db() as c:
            rows = c.execute(
                "SELECT token,title FROM search_results WHERE user_id=? ORDER BY rowid LIMIT 4 OFFSET ?",
                (str(user_id), page * 4)
            ).fetchall()
    buttons = []
    for row in rows:
        title = (row["title"] or ("Pinterest item" if lang == "en" else "مورد پینترست"))[:32]
        buttons.append([{"text": f"⬇️ {title}", "callback_data": f"pick|{row['token']}"}])
    nav = []
    if page > 0:
        nav.append({"text": "⬅️ Previous" if lang == "en" else "⬅️ صفحه قبل",
                    "callback_data": f"searchpage|{mode}|{page-1}"})
    if page + 1 < total_pages:
        nav.append({"text": "Next ➡️" if lang == "en" else "صفحه بعد ➡️",
                    "callback_data": f"searchpage|{mode}|{page+1}"})
    if nav:
        buttons.append(nav)
    buttons.append([{"text": "🔎 Search again" if lang == "en" else "🔎 جستجوی دوباره",
                     "callback_data": f"search_{mode}"}])
    buttons.append([{"text": "🏠 Back to menu" if lang == "en" else "⬅️ برگشت به منو",
                     "callback_data": "home"}])
    text = (f"Page {page+1} of {total_pages} · {total} results" if lang == "en"
            else f"صفحه {page+1} از {total_pages} · {total} نتیجه")
    ui(api, chat_id, user_id, text, {"inline_keyboard": buttons})


def send_search_results(api, chat_id, user_id, query, mode):
    lang = user_row(user_id)["language"]
    ui(api, chat_id, user_id,
       "Searching Pinterest ⚡️" if lang == "en" else "در حال بررسی⚡️")
    results = pinterest_search(query, mode, limit=40)
    filtered = []
    for pin_url, title in results:
        try:
            pin_info = ytdlp_info(pin_url)
            pin_is_video = is_video_info(pin_info)
            if (mode == "video" and pin_is_video) or (mode == "image" and not pin_is_video):
                filtered.append((pin_url, title))
        except Exception as exc:
            log.info("Could not classify Pinterest search result %s: %s", pin_url, exc)
            if mode == "image":
                filtered.append((pin_url, title))
    results = filtered[:40]
    if not results:
        ui(api, chat_id, user_id,
           "No results found." if lang == "en" else "نتیجه‌ای پیدا نشد.",
           back_keyboard(lang))
        return
    with db() as c:
        c.execute("DELETE FROM search_results WHERE user_id=?", (str(user_id),))
        for pin_url, title in results:
            token = uuid.uuid4().hex[:12]
            c.execute(
                "INSERT INTO search_results(token,user_id,url,title) VALUES (?,?,?,?)",
                (token, str(user_id), pin_url, (title or "")[:150])
            )
    render_search_page(api, chat_id, user_id, mode, 0)


_ACTIVE_JOBS = set()
_ACTIVE_JOBS_LOCK = threading.Lock()

def start_background_job(api, user_id, chat_id, lang, job, failure_text):
    key = str(user_id)
    with _ACTIVE_JOBS_LOCK:
        if key in _ACTIVE_JOBS:
            return False
        _ACTIVE_JOBS.add(key)

    def runner():
        try:
            job()
        except Exception:
            log.exception("Background task failed for user %s", key)
            try:
                ui(api, chat_id, user_id, failure_text,
                   main_keyboard(lang))
            except Exception:
                log.exception("Could not display background task failure")
        finally:
            with _ACTIVE_JOBS_LOCK:
                _ACTIVE_JOBS.discard(key)

    threading.Thread(target=runner, name=f"media-job-{key}", daemon=True).start()
    return True

def handle_message(api, message):
    chat=message.get("chat") or {}; user=message.get("from") or {}
    chat_id=chat.get("id"); user_id=user.get("id",chat_id)
    text=(message.get("text") or "").strip()
    if not chat_id or not user_id: return
    row=user_row(user_id)
    if text.startswith("/start"):
        # Start a fresh onboarding flow every time /start is received.
        # Bale does not expose chat history, so delete the last interface
        # message tracked by this bot and clear its stored message ID.
        if row["ui_chat_id"] and row["ui_message_id"]:
            api.delete_message(row["ui_chat_id"], row["ui_message_id"])
        with db() as c:
            c.execute(
                "UPDATE users SET ui_chat_id=NULL, ui_message_id=NULL, "
                "language_chosen=0, welcomed=0, awaiting_search=NULL WHERE user_id=?",
                (str(user_id),)
            )
        choose_language(api,chat_id,user_id)
        return
    if not row["language_chosen"]:
        choose_language(api,chat_id,user_id); return
    lang=row["language"]
    if not ensure_membership(api,chat_id,user_id,lang): return
    if text.startswith("/help"):
        help_page(api,chat_id,user_id)
    elif text:
        row=user_row(user_id)
        if row["awaiting_search"]:
            mode=row["awaiting_search"]
            with db() as c: c.execute("UPDATE users SET awaiting_search=NULL WHERE user_id=?",(str(user_id),))
            start_background_job(
                api, user_id, chat_id, lang,
                lambda: send_search_results(api,chat_id,user_id,text,mode),
                "Search unavailable. Try again later." if lang=="en" else "جستجو فعلاً در دسترس نیست؛ بعداً دوباره تلاش کن."
            )
        else:
            url=clean_url(text)
            if url:
                incoming_id = message.get("message_id")
                if incoming_id:
                    api.delete_message(chat_id, incoming_id)
                start_background_job(
                    api, user_id, chat_id, lang,
                    lambda: process_url(api,chat_id,user_id,url),
                    "Sorry, this link could not be downloaded." if lang=="en" else "متأسفانه دریافت این لینک ممکن نشد؛ یک لینک عمومی دیگر امتحان کن."
                )
            else:
                ui(api,chat_id,user_id,"Send the link 👀" if lang=="en" else "لینک را بفرست👀",back_keyboard(lang))

def handle_callback(api, cq, already_answered=False):
    callback_id=cq.get("id"); data=cq.get("data","")
    msg=cq.get("message") or {}; chat_id=(msg.get("chat") or {}).get("id")
    user=cq.get("from") or {}; user_id=user.get("id",chat_id)
    if not already_answered:
        api.answer_callback(callback_id)
    if not chat_id or not user_id: return
    row=user_row(user_id)
    if data.startswith("setlang|"):
        lang=data.split("|",1)[1]
        if lang not in ("fa","en"): return
        with db() as c:
            c.execute("UPDATE users SET language=?,language_chosen=1 WHERE user_id=?",(lang,str(user_id)))
        if not ensure_membership(api,chat_id,user_id,lang): return
        # Completing language selection after /start always begins with
        # the welcome message, including for returning users.
        home(api,chat_id,user,welcome=True)
        return
    lang=row["language"] or "fa"
    if not row["language_chosen"]:
        choose_language(api,chat_id,user_id); return
    if data=="verify_membership":
        if ensure_membership(api,chat_id,user_id,lang):
            if not row["welcomed"]: home(api,chat_id,user,welcome=True)
            else: ui(api,chat_id,user_id,"Membership confirmed." if lang=="en" else "عضویت تأیید شد.",main_keyboard(lang))
        return
    if not ensure_membership(api,chat_id,user_id,lang): return
    if data=="home":
        # Returning from an in-bot page must not replay the /start greeting.
        menu_text = "Please select one of the options" if lang=="en" else "لطفاً یکی از گزینه‌ها را انتخاب کنید"
        ui(api,chat_id,user_id,menu_text,main_keyboard(lang))
    elif data=="download":
        ui(api,chat_id,user_id,"Send the link 👀" if lang=="en" else "لینک را بفرست👀",back_keyboard(lang))
    elif data.startswith("resend|"):
        # Legacy resend buttons from older bot messages are intentionally disabled.
        ui(api, chat_id, user_id, "برای دریافت دوباره، لینک را دوباره بفرست." if lang == "fa"
           else "To download again, send the link again.", main_keyboard(lang))
    elif data=="help": help_page(api,chat_id,user_id)
    elif data=="settings": show_settings(api,chat_id,user_id)
    elif data=="history": show_history(api,chat_id,user_id)
    elif data=="toggle_lang":
        new="en" if lang=="fa" else "fa"
        with db() as c: c.execute("UPDATE users SET language=? WHERE user_id=?",(new,str(user_id)))
        show_settings(api,chat_id,user_id)
    elif data=="toggle_notify":
        with db() as c: c.execute("UPDATE users SET notifications=? WHERE user_id=?",(0 if row["notifications"] else 1,str(user_id)))
        show_settings(api,chat_id,user_id)
    elif data=="search_image": begin_search(api,chat_id,user_id,"image")
    elif data=="search_video": begin_search(api,chat_id,user_id,"video")
    elif data.startswith("searchpage|"):
        try:
            _, mode, page = data.split("|", 2)
            if mode not in ("image", "video"):
                raise ValueError("invalid mode")
            render_search_page(api, chat_id, user_id, mode, int(page))
        except Exception:
            ui(api, chat_id, user_id,
               "Search page expired. Search again." if lang == "en"
               else "صفحه جستجو منقضی شده؛ دوباره جستجو کن.",
               main_keyboard(lang))
    elif data.startswith("pick|"):
        token=data.split("|",1)[1]
        with db() as c:
            item=c.execute("SELECT url FROM search_results WHERE token=? AND user_id=?",(token,str(user_id))).fetchone()
        if not item:
            ui(api,chat_id,user_id,"This result expired. Search again." if lang=="en" else "این نتیجه منقضی شده؛ دوباره جستجو کن.",main_keyboard(lang))
            return
        start_background_job(
            api, user_id, chat_id, lang,
            lambda: process_url(api,chat_id,user_id,item["url"]),
            "Could not download this result." if lang=="en" else "دریافت این نتیجه ممکن نشد."
        )
    elif data.startswith("cancel_download|"):
        job_id = data.split("|",1)[1]
        with _DOWNLOAD_CANCEL_LOCK:
            event = _DOWNLOAD_CANCEL.get(job_id)
            if event:
                event.set()
        if event:
            ui(api, chat_id, user_id,
               "⛔ Download cancellation requested." if lang=="en" else "⛔ درخواست لغو دانلود ثبت شد…",
               main_keyboard(lang))
        else:
            ui(api, chat_id, user_id,
               "No active download found." if lang=="en" else "دانلود فعالی پیدا نشد.",
               main_keyboard(lang))
    elif data.startswith("quality|"):
        token=data.split("|",1)[1]
        with db() as c:
            item=c.execute("SELECT url,format_id FROM pending_quality WHERE token=? AND user_id=?",(token,str(user_id))).fetchone()
        if not item:
            ui(api,chat_id,user_id,"This quality choice expired. Send the link again." if lang=="en" else "این انتخاب کیفیت منقضی شده؛ لینک رو دوباره بفرست.",main_keyboard(lang))
            return
        # Remove the old preview and show a dedicated live download report.
        row_now = user_row(user_id)
        if row_now["ui_chat_id"] and row_now["ui_message_id"]:
            api.delete_message(row_now["ui_chat_id"], row_now["ui_message_id"])
        job_id = uuid.uuid4().hex[:10]
        cancel_event = threading.Event()
        with _DOWNLOAD_CANCEL_LOCK:
            _DOWNLOAD_CANCEL[job_id] = cancel_event
        progress_text = (
            "⬇️ Download starting…\nDownloaded: 0 MB\nRemaining: calculating…\nSpeed: calculating…"
            if lang=="en" else
            "⬇️ دانلود شروع شد…\nحجم: در حال محاسبه\nدانلود شده: ۰ مگابایت\nمانده: در حال محاسبه\nسرعت دانلود: در حال محاسبه"
        )
        cancel_keyboard = {"inline_keyboard":[[
            {"text":"✖️ Cancel download" if lang=="en" else "✖️ لغو دانلود",
             "callback_data":f"cancel_download|{job_id}"}
        ]]}
        progress_msg = api.send_message(chat_id, progress_text, cancel_keyboard)
        progress_id = progress_msg.get("message_id") if isinstance(progress_msg, dict) else None
        with db() as c:
            c.execute("UPDATE users SET ui_chat_id=?, ui_message_id=? WHERE user_id=?",
                      (str(chat_id), str(progress_id or ""), str(user_id)))

        def fmt_bytes(n):
            return f"{n/(1024*1024):.1f} MB"
        def update_progress(downloaded, total, speed, eta):
            if not progress_id or cancel_event.is_set():
                return
            pct = (downloaded / total * 100) if total else 0
            remaining = max(total-downloaded, 0) if total else 0
            speed_text = f"{speed/(1024*1024):.2f} MB/s" if speed else "نامشخص"
            eta_text = f"{int(eta)} ثانیه" if eta is not None else "نامشخص"
            if lang=="en":
                text = (f"⬇️ Downloading… {pct:.1f}%\nSize: {fmt_bytes(total) if total else 'unknown'}"
                        f"\nDownloaded: {fmt_bytes(downloaded)}\nRemaining: {fmt_bytes(remaining) if total else 'unknown'}"
                        f"\nSpeed: {speed_text}\nETA: {eta_text}")
            else:
                text = (f"⬇️ در حال دانلود… {pct:.1f}%\nحجم کل: {fmt_bytes(total) if total else 'نامشخص'}"
                        f"\nدانلود شده: {fmt_bytes(downloaded)}\nمانده: {fmt_bytes(remaining) if total else 'نامشخص'}"
                        f"\nسرعت دانلود: {speed_text}\nزمان باقی‌مانده: {eta_text}")
            try:
                api.edit_message(chat_id, progress_id, text, cancel_keyboard)
            except Exception:
                pass

        def selected_quality_job():
            try:
                try:
                    process_url(api,chat_id,user_id,item["url"],item["format_id"],
                                progress_callback=update_progress, cancel_event=cancel_event,
                                progress_message_id=progress_id)
                except Exception:
                    if cancel_event.is_set():
                        if progress_id:
                            api.delete_message(chat_id, progress_id)
                        ui(api, chat_id, user_id,
                           "⛔ Download cancelled." if lang=="en" else "⛔ دانلود لغو شد.",
                           main_keyboard(lang))
                        return
                    raise
            finally:
                with _DOWNLOAD_CANCEL_LOCK:
                    _DOWNLOAD_CANCEL.pop(job_id, None)
                with db() as c:
                    c.execute("DELETE FROM pending_quality WHERE token=?",(token,))
        started = start_background_job(
            api, user_id, chat_id, lang, selected_quality_job,
            "Could not download this video." if lang=="en" else "دریافت این ویدیو ممکن نشد."
        )
        if not started:
            with _DOWNLOAD_CANCEL_LOCK:
                _DOWNLOAD_CANCEL.pop(job_id, None)
            if progress_id:
                api.delete_message(chat_id, progress_id)
            ui(api, chat_id, user_id,
               "A download is already running." if lang=="en" else "یک دانلود دیگه در حال انجامه؛ کمی صبر کن.",
               main_keyboard(lang))


def dispatch_update(api, update):
    """Handle one Bale update and remember it to make webhook retries idempotent."""
    update_id = update.get("update_id")
    if update_id is not None:
        with db() as c:
            exists = c.execute(
                "SELECT 1 FROM processed_updates WHERE update_id=?", (int(update_id),)
            ).fetchone()
        if exists:
            return

    if update.get("message"):
        handle_message(api, update["message"])
    elif update.get("callback_query"):
        cq = update["callback_query"]
        api.answer_callback(cq.get("id"))
        threading.Thread(
            target=handle_callback, args=(api, cq, True),
            name=f"callback-{(cq.get('from') or {}).get('id', 'user')}", daemon=True
        ).start()

    if update_id is not None:
        with db() as c:
            c.execute(
                "INSERT OR IGNORE INTO processed_updates(update_id, processed_at) VALUES (?, ?)",
                (int(update_id), time.time())
            )
            c.execute(
                "DELETE FROM processed_updates WHERE update_id NOT IN "
                "(SELECT update_id FROM processed_updates ORDER BY update_id DESC LIMIT 3000)"
            )


def run_polling(api):
    """Local/Termux fallback. Render uses the webhook server below."""
    offset = 0
    log.info("Bale Pinterest Downloader started in polling mode.")
    while True:
        try:
            updates = api.get_updates(offset)
            for update in updates:
                offset = update.get("update_id", offset) + 1
                dispatch_update(api, update)
        except KeyboardInterrupt:
            print("\\nربات متوقف شد.")
            break
        except Exception:
            log.exception("Polling error")
            time.sleep(4)


def run_webhook(api):
    external_url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
    webhook_secret = os.getenv("WEBHOOK_SECRET", "").strip()
    if not external_url or not webhook_secret:
        raise RuntimeError("RENDER_EXTERNAL_URL و WEBHOOK_SECRET برای حالت وب‌هوک لازم‌اند.")

    # Bale's webhook API accepts a URL; use an unguessable secret path because
    # a custom secret header is not part of the documented webhook contract.
    webhook_path = f"/bale/webhook/{quote(webhook_secret, safe='')}"
    webhook_url = external_url + webhook_path

    class BaleWebhookHandler(BaseHTTPRequestHandler):
        def _reply(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self._reply(200, {"ok": True, "service": "bale-pinterest-bot"})
            else:
                self._reply(404, {"ok": False})

        def do_POST(self):
            if not hmac.compare_digest(self.path, webhook_path):
                self._reply(404, {"ok": False})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 2 * 1024 * 1024:
                    self._reply(413, {"ok": False})
                    return
                update = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(update, dict):
                    raise ValueError("Update body must be a JSON object")
                dispatch_update(api, update)
                self._reply(200, {"ok": True})
            except Exception:
                log.exception("Webhook update processing failed")
                self._reply(500, {"ok": False})

        def log_message(self, fmt, *args):
            # Never log the request path: it contains the webhook secret.
            log.info("Webhook request from %s", self.client_address[0])

    port = int(os.getenv("PORT", "10000"))
    # Bind/listen before registering so Bale cannot race the server startup.
    server = ThreadingHTTPServer(("0.0.0.0", port), BaleWebhookHandler)
    server.daemon_threads = True
    result = api.call("setWebhook", {"url": webhook_url}, timeout=30)
    if result is False:
        server.server_close()
        raise RuntimeError("بله ثبت وب‌هوک را تأیید نکرد.")
    log.info("Bale webhook registered successfully.")
    log.info("Webhook HTTP server listening on port %s.", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main():
    if not TOKEN:
        raise SystemExit(
            'توکن بله تنظیم نشده است. متغیر BALE_BOT_TOKEN را در محیط اجرا تنظیم کن.'
        )
    init_db()
    api = BaleAPI(TOKEN)
    resume_persistent_cleanup(api)
    if os.getenv("RENDER_EXTERNAL_URL") and os.getenv("WEBHOOK_SECRET"):
        run_webhook(api)
    else:
        run_polling(api)


if __name__ == "__main__":
    main()
