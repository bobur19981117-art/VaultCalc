import os
import sys
import json
import time
import asyncio
import uvicorn
import logging
from collections import deque
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from telethon import TelegramClient, events, errors, helpers, utils
from telethon.sessions import StringSession
from telethon.tl import functions, types
from telethon.tl.types import DocumentAttributeVideo, DocumentAttributeFilename

# ==========================================================
# LOGGING SOZLAMASI (maxfiy ma'lumot logga chiqmasin)
# ==========================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

# ==========================================================
# SOZLAMALAR — faqat environment variable'dan o'qiladi
# ==========================================================
if "TELEGRAM_API_ID" not in os.environ or not os.environ["TELEGRAM_API_ID"].strip():
    logger.critical("TELEGRAM_API_ID environment variable o'rnatilmagan")
    sys.exit(1)

if "TELEGRAM_API_HASH" not in os.environ or not os.environ["TELEGRAM_API_HASH"].strip():
    logger.critical("TELEGRAM_API_HASH environment variable o'rnatilmagan")
    sys.exit(1)

try:
    API_ID = int(os.environ["TELEGRAM_API_ID"])
except ValueError:
    logger.critical("TELEGRAM_API_ID butun son (int) bo'lishi kerak")
    sys.exit(1)

API_HASH = os.environ["TELEGRAM_API_HASH"].strip()
SESSION_STRING = os.environ.get("TELEGRAM_STRING_SESSION", "").strip()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "allowed_contacts.json")

# Telethon mijozini yaratish
if SESSION_STRING:
    client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
else:
    session_path = os.path.join(BASE_DIR, "my_userbot")
    client = TelegramClient(session_path, API_ID, API_HASH)

# ==========================================================
# KONFIGURATSIYA BOSHQARUVI
# ==========================================================
DEFAULT_CONFIG = {
    "allowed_users": [],
    "auto_reply": False,
    "custom_persona": "",
    "album_settings": {
        "enabled": True,
        "channel_id": int(os.environ.get("ALBUM_CHANNEL_ID", "-1004342721043")),
        "allowed_users": [
            {"id": 8577897810, "name": "Bobur Men", "username": "Bobur19981117"},
            {"id": 7531752464, "name": "❤️❤️❤️", "username": ""},
            {"id": 7820432591, "name": "Onam", "username": ""},
            {"id": 8909974827, "name": "Baxodir", "username": "bahodir7975"},
            {"id": 1041716231, "name": "OTABEK", "username": ""},
            {"id": 6377510094, "name": "Otajonim", "username": ""},
            {"id": None, "name": "Kinomanku Bot", "username": "Kinomankubot"}
        ],
        "include_all_allowed": False
    }
}

VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".3gp", ".flv", ".ts")
_forwarded_media_keys = deque(maxlen=500)
_forward_locks = {}


def _get_forward_lock():
    """Joriy asyncio event loop uchun yagona forward lock qaytaradi."""
    loop = asyncio.get_running_loop()
    lock = _forward_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _forward_locks[loop] = lock
    return lock


def normalize_username(username):
    """Telegram username ni taqqoslash uchun standart ko'rinishga keltiradi."""
    return (username or "").strip().lstrip("@").lower()


def matches_allowed_entry(entry, user_id=None, username=None):
    """Kontakt yoki bot yozuvi ID yoki username bo'yicha mos kelishini tekshiradi."""
    if user_id is not None and entry.get("id") == user_id:
        return True
    norm_target = normalize_username(username)
    norm_entry = normalize_username(entry.get("username"))
    return bool(norm_target and norm_entry and norm_target == norm_entry)


def find_allowed_entry(entries, user_id=None, username=None):
    """Ro'yxatdan ID yoki username bo'yicha birinchi mos yozuvni topadi."""
    for entry in entries:
        if matches_allowed_entry(entry, user_id=user_id, username=username):
            return entry
    return None


def get_entity_display_name(entity):
    """Foydalanuvchi yoki botning to'liq ismini qaytaradi."""
    first = getattr(entity, "first_name", "") or ""
    last = getattr(entity, "last_name", "") or ""
    title = getattr(entity, "title", "") or ""
    return f"{first} {last}".strip() or title or getattr(entity, "username", None) or str(entity.id)

def load_config():
    if not os.path.exists(CONFIG_FILE):
        env_contacts = os.environ.get("ALLOWED_CONTACTS_JSON")
        if env_contacts:
            try:
                cfg = json.loads(env_contacts)
                save_config(cfg)
                return cfg
            except Exception:
                pass
        save_config(DEFAULT_CONFIG)
        return DEFAULT_CONFIG
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg = json.load(f)
            if "album_settings" not in cfg:
                cfg["album_settings"] = DEFAULT_CONFIG["album_settings"]
            return cfg
    except Exception as e:
        logger.error(f"Config o'qish xatosi: {e}")
        return DEFAULT_CONFIG

def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Config saqlash xatosi: {e}")

# ==========================================================
# ICHKI KEEP-ALIVE (har 10 daqiqada o'ziga ping)
# ==========================================================
async def keep_alive_loop():
    """Fon vazifasi: har 10 daqiqada /health ga so'rov yuboradi."""
    render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if not render_url:
        logger.info("RENDER_EXTERNAL_URL yo'q — ichki keep-alive o'chirildi.")
        return

    ping_url = render_url.rstrip("/") + "/health"
    logger.info(f"Keep-alive yoqildi: har 10 daqiqada {ping_url} ga ping.")

    # Import shu yerda, tashqi kutubxona talab qilinmaydi
    import urllib.request

    while True:
        await asyncio.sleep(10 * 60)  # 10 daqiqa
        try:
            req = urllib.request.Request(ping_url, headers={"User-Agent": "KeepAlive/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                logger.info(f"Keep-alive ping OK: {resp.status}")
        except Exception as e:
            logger.warning(f"Keep-alive ping xatosi (servis yiqilmaydi): {e}")

# ==========================================================
# TELETHON: QAYTA ULANISH BILAN ISHGA TUSHIRISH
# ==========================================================
async def resolve_album_target(channel_id):
    """Albom kanali entity'sini keshdan yoki barcha dialoglardan topadi."""
    try:
        return await client.get_entity(channel_id)
    except Exception:
        async for dialog in client.iter_dialogs(limit=None):
            if dialog.id == channel_id:
                return dialog.entity
        return channel_id


async def preload_album_entities():
    """Startup vaqtida albom kanali va username orqali qo'shilgan bot/kontakt ID larini keshlaydi."""
    cfg = load_config()
    album_cfg = cfg.get("album_settings", {})
    ch_id = album_cfg.get("channel_id", -1004342721043)
    try:
        await resolve_album_target(ch_id)
    except Exception as e:
        logger.warning(f"Albom kanalini oldindan yuklashda ogohlantirish: {e}")

    changed = False
    for entry in album_cfg.get("allowed_users", []):
        if entry.get("id") is None and entry.get("username"):
            try:
                ent = await client.get_entity(entry["username"])
                entry["id"] = ent.id
                entry["name"] = entry.get("name") or get_entity_display_name(ent)
                if getattr(ent, "username", None):
                    entry["username"] = ent.username
                changed = True
            except Exception as e:
                logger.warning(f"Username ({entry.get('username')}) ID sini aniqlashda xato: {e}")
    if changed:
        save_config(cfg)


async def start_telethon():
    """Telethon ni ishga tushiradi. Xato bo'lsa log yozadi."""
    try:
        logger.info("🚀 Telethon Userbot ulanmoqda...")
        await client.start()
        me = await client.get_me()
        # Xavfsizlik: SESSION_STRING ni logga chiqarmaymiz
        logger.info(f"✅ Telethon muvaffaqiyatli ulandi: {me.first_name} (id={me.id})")
        await preload_album_entities()
    except Exception as e:
        logger.error(f"❌ Telethon ulanishda xato: {e}")
        raise

# ==========================================================
# MEDIA TEKSHIRUVI
# ==========================================================
def check_media_type(message):
    is_photo = bool(getattr(message, 'photo', False))
    is_video_note = False
    is_video = False
    is_voice = bool(getattr(message, 'voice', False))
    is_audio = bool(getattr(message, 'audio', False))
    is_sticker = False
    is_animated = bool(getattr(message, 'gif', False))
    file_name = ""
    mime_type = ""

    if getattr(message, 'video_note', False):
        is_video_note = True

    doc = getattr(getattr(message, 'media', None), 'document', None)
    if doc:
        mime_type = (getattr(doc, 'mime_type', '') or '').lower()
        for attr in getattr(doc, 'attributes', []) or []:
            attr_name = attr.__class__.__name__
            if attr_name == 'DocumentAttributeSticker':
                is_sticker = True
            elif attr_name == 'DocumentAttributeAnimated':
                is_animated = True
            elif attr_name == 'DocumentAttributeFilename':
                file_name = (getattr(attr, 'file_name', '') or '').lower()
            elif attr_name == 'DocumentAttributeVideo':
                if getattr(attr, 'round_message', False):
                    is_video_note = True
                elif not is_sticker and not is_animated:
                    is_video = True

    if is_sticker or is_animated:
        is_video = False

    if not is_video_note and not is_sticker and not is_animated and not is_voice and not is_audio:
        if bool(getattr(message, 'video', False)):
            is_video = True
        elif mime_type.startswith("video/") or file_name.endswith(VIDEO_EXTENSIONS):
            is_video = True

    ttl_seconds = None
    if getattr(message, 'media', None):
        ttl_seconds = getattr(message.media, 'ttl_seconds', None)
    if not ttl_seconds:
        ttl_seconds = getattr(message, 'ttl_period', None)

    is_view_once = bool(ttl_seconds)
    return is_photo, is_video, is_video_note, is_view_once, ttl_seconds


def get_message_media_key(message):
    """Xabar va uning media identifikatori bo'yicha takrorlanmas kalit qaytaradi."""
    media = getattr(message, "media", None)
    media_id = None
    if getattr(media, "document", None):
        media_id = ("doc", media.document.id)
    elif getattr(media, "photo", None):
        media_id = ("photo", media.photo.id)
    return (getattr(message, "chat_id", None), getattr(message, "id", None), media_id)


class _FallbackToDisk(Exception):
    """Oqimli uzatish CDN yoki maxsus holat tufayli disk orqali yuklashga o'tishi kerak."""


def _infer_media_filename(message, doc, is_video):
    """Document atributlari yoki MIME-turiga ko'ra fayl nomini aniqlaydi."""
    for attr in getattr(doc, "attributes", []) or []:
        if attr.__class__.__name__ == "DocumentAttributeFilename":
            fname = getattr(attr, "file_name", None)
            if fname:
                return fname
    mime = (getattr(doc, "mime_type", "") or "").lower()
    ext_map = {
        "video/mp4": ".mp4",
        "video/x-matroska": ".mkv",
        "video/webm": ".webm",
        "video/quicktime": ".mov",
        "video/x-msvideo": ".avi",
    }
    ext = ext_map.get(mime, ".mp4" if is_video else ".bin")
    return f"media_{getattr(message, 'id', int(time.time()))}{ext}"


def _extract_video_send_kwargs(message, is_video, is_video_note, file_name=None):
    """Qayta yuklashda video o'lchami, nomi va davomiyligini saqlab qolish uchun atributlar tayyorlaydi."""
    if is_video_note:
        return {"video_note": True}
    if not is_video:
        return {}

    kwargs = {"video_note": False, "supports_streaming": True}
    doc = getattr(getattr(message, "media", None), "document", None)
    attrs = []
    if doc:
        for attr in getattr(doc, "attributes", []) or []:
            if attr.__class__.__name__ == "DocumentAttributeVideo":
                attrs.append(
                    DocumentAttributeVideo(
                        duration=getattr(attr, "duration", 0) or 0,
                        w=getattr(attr, "w", 0) or 0,
                        h=getattr(attr, "h", 0) or 0,
                        round_message=False,
                        supports_streaming=True,
                    )
                )
                break
    if file_name:
        attrs.append(DocumentAttributeFilename(file_name))
    if attrs:
        kwargs["attributes"] = attrs
    return kwargs


async def _download_video_thumb(message, doc, temp_dir, is_video, is_video_note):
    """Video uchun kichik eskiz (thumbnail) faylini vaqtincha yuklab oladi."""
    if not (is_video and not is_video_note and doc and getattr(doc, "thumbs", None)):
        return None
    try:
        thumb_base = os.path.join(temp_dir, f"thumb_{int(time.time())}_{message.id}.jpg")
        thumb_path = await client.download_media(message, file=thumb_base, thumb=-1)
        if thumb_path and os.path.exists(thumb_path):
            return thumb_path
    except Exception:
        pass
    return None


async def _stream_protected_big_document(target, message, temp_dir, is_video, is_video_note, caption=None):
    """10 MB dan katta himoyalangan videoni diskka yozmasdan 6 oqimda parallel uzatadi."""
    doc = getattr(getattr(message, "media", None), "document", None)
    file_size = getattr(doc, "size", 0) or 0
    if not doc or file_size <= 10 * 1024 * 1024:
        return False

    try:
        info = utils._get_file_info(doc)
    except Exception:
        return False

    location = info.location
    dc_id = info.dc_id
    part_size = 512 * 1024
    part_count = (file_size + part_size - 1) // part_size
    file_id = helpers.generate_random_long()
    file_name = _infer_media_filename(message, doc, is_video)

    state = {"sender": None, "borrowed": False, "dc_id": dc_id}
    ref_lock = asyncio.Lock()
    thumb_path = None
    t0 = time.monotonic()

    try:
        if dc_id and dc_id != client.session.dc_id:
            state["sender"] = await client._borrow_exported_sender(dc_id)
            state["borrowed"] = True
        else:
            state["sender"] = client._sender

        async def fetch_chunk(part_index):
            offset = part_index * part_size
            for attempt in range(5):
                try:
                    req = functions.upload.GetFileRequest(location, offset=offset, limit=part_size)
                    result = await client._call(state["sender"], req)
                    if isinstance(result, types.upload.FileCdnRedirect):
                        raise _FallbackToDisk("FileCdnRedirect")
                    data = bytes(result.bytes)
                    if not data:
                        raise RuntimeError(f"Empty chunk at part {part_index}")
                    return data
                except errors.FileMigrateError as e:
                    async with ref_lock:
                        if state["dc_id"] != e.new_dc:
                            if state["borrowed"] and state["sender"] is not None:
                                await client._return_exported_sender(state["sender"])
                            state["sender"] = await client._borrow_exported_sender(e.new_dc)
                            state["borrowed"] = True
                            state["dc_id"] = e.new_dc
                except (errors.FilerefUpgradeNeededError, errors.FileReferenceExpiredError):
                    async with ref_lock:
                        refreshed = await client.get_messages(message.chat_id, ids=message.id)
                        new_doc = getattr(getattr(refreshed, "media", None), "document", None)
                        if not new_doc or new_doc.id != doc.id:
                            raise
                        location.file_reference = new_doc.file_reference
                except errors.FloodWaitError as e:
                    await asyncio.sleep(e.seconds + 1)
                except (errors.TimedOutError, asyncio.TimeoutError, ConnectionError):
                    if attempt == 4:
                        raise
                    await asyncio.sleep(1)
            raise RuntimeError(f"GetFileRequest failed at part {part_index}")

        async def upload_part(part_index, chunk):
            for attempt in range(5):
                try:
                    req = functions.upload.SaveBigFilePartRequest(file_id, part_index, part_count, chunk)
                    ok = await client(req)
                    if ok:
                        return
                except errors.FloodWaitError as e:
                    await asyncio.sleep(e.seconds + 1)
                except (errors.TimedOutError, asyncio.TimeoutError, ConnectionError):
                    if attempt == 4:
                        raise
                    await asyncio.sleep(1)
            raise RuntimeError(f"SaveBigFilePartRequest failed at part {part_index}")

        logger.info(f"🚀 Tezkor oqimli uzatish boshlandi: {file_size / (1024 * 1024):.1f} MB ({part_count} qism)")
        first_chunk = await fetch_chunk(0)
        await upload_part(0, first_chunk)

        if part_count > 1:
            next_idx = [1]

            async def worker():
                while True:
                    idx = next_idx[0]
                    if idx >= part_count:
                        return
                    next_idx[0] += 1
                    chunk = await fetch_chunk(idx)
                    await upload_part(idx, chunk)

            worker_count = min(6, part_count - 1)
            await asyncio.gather(*(worker() for _ in range(worker_count)))

        thumb_path = await _download_video_thumb(message, doc, temp_dir, is_video, is_video_note)
        input_file = types.InputFileBig(file_id, part_count, file_name)
        send_kwargs = _extract_video_send_kwargs(message, is_video, is_video_note, file_name=file_name)
        if getattr(doc, "mime_type", None):
            send_kwargs["mime_type"] = doc.mime_type
        if caption and not is_video_note:
            send_kwargs["caption"] = caption[:1024]
        if thumb_path:
            send_kwargs["thumb"] = thumb_path

        await client.send_file(target, input_file, **send_kwargs)
        logger.info(f"⚡ Tezkor oqimli uzatish yakunlandi: {file_size / (1024 * 1024):.1f} MB ({time.monotonic() - t0:.1f}s)")
        return True
    except _FallbackToDisk as e:
        logger.info(f"ℹ️ Oqimli uzatishdan disk rejimiga o'tildi: {e}")
        return False
    except Exception as e:
        logger.warning(f"⚠️ Tezkor oqimli uzatish muvaffaqiyatsiz ({e}), oddiy yuklash sinab ko'riladi...")
        return False
    finally:
        if thumb_path and os.path.exists(thumb_path):
            try:
                os.remove(thumb_path)
            except Exception:
                pass
        if state["borrowed"] and state["sender"] is not None:
            try:
                await client._return_exported_sender(state["sender"])
            except Exception:
                pass


async def _send_downloaded_media(target, message, temp_dir, prefix, is_video, is_video_note, caption=None):
    """Media faylni vaqtincha yuklab olib, kanalga mustaqil fayl sifatida yuboradi."""
    temp_file = os.path.join(temp_dir, f"{prefix}_{int(time.time())}_{message.id}")
    downloaded = await client.download_media(message, file=temp_file)
    if not downloaded or not os.path.exists(downloaded):
        return False

    thumb_path = None
    try:
        send_kwargs = _extract_video_send_kwargs(message, is_video, is_video_note)
        if caption and not is_video_note:
            send_kwargs["caption"] = caption[:1024]

        doc = getattr(getattr(message, "media", None), "document", None)
        thumb_path = await _download_video_thumb(message, doc, temp_dir, is_video, is_video_note)
        if thumb_path:
            send_kwargs["thumb"] = thumb_path

        await client.send_file(target, downloaded, **send_kwargs)
        return True
    finally:
        for path in (downloaded, thumb_path):
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass


# ==========================================================
# ALBOMGA UZATISH
# ==========================================================
async def forward_to_album(event, sender, channel_id, media_key=None):
    msg_obj = getattr(event, "message", None)
    message = msg_obj if hasattr(msg_obj, "id") else event
    is_photo, is_video, is_video_note, is_view_once, ttl_seconds = check_media_type(message)
    sender_name = get_entity_display_name(sender)

    if is_video_note:
        media_name = "dumaloq video xabar (krujok)"
    elif is_photo:
        media_name = "rasm"
    elif is_video:
        media_name = "video"
    else:
        media_name = "media"

    tag = f" ⏱ [Bir martalik / View Once ({ttl_seconds}s)]" if is_view_once else ""

    try:
        target = await resolve_album_target(channel_id)
        temp_dir = os.path.join(BASE_DIR, "temp_downloads")
        os.makedirs(temp_dir, exist_ok=True)

        if is_view_once:
            async with _get_forward_lock():
                caption = f"⏱ [Bir martalik {media_name}] {sender_name} dan"
                if await _send_downloaded_media(
                    target, message, temp_dir, "viewonce", is_video, is_video_note, caption=caption
                ):
                    logger.info(f"🔥 [МОЙ АЛЬБОМ] BIR MARTALIK {media_name} saqlandi! ({sender_name})")
                    return True

        try:
            await client.forward_messages(target, message)
            logger.info(f"✅ [МОЙ АЛЬБОМ] {sender_name} dan {media_name}{tag} uzatildi.")
            return True
        except Exception as forward_err:
            logger.warning(f"⚠️ Forward taqiqlangan ({forward_err}), yuklab yuborilmoqda...")
            caption = getattr(message, "message", None) or None
            async with _get_forward_lock():
                if await _stream_protected_big_document(
                    target, message, temp_dir, is_video, is_video_note, caption=caption
                ):
                    logger.info(f"✅ [МОЙ АЛЬБОМ] {sender_name} dan {media_name} tezkor oqimda uzatildi.")
                    return True
                if await _send_downloaded_media(
                    target, message, temp_dir, "media", is_video, is_video_note, caption=caption
                ):
                    logger.info(f"✅ [МОЙ АЛЬБОМ] {sender_name} dan {media_name} yuklandi.")
                    return True
                raise forward_err

    except Exception as e:
        if media_key is not None:
            try:
                _forwarded_media_keys.remove(media_key)
            except ValueError:
                pass
        logger.error(f"❌ [МОЙ АЛЬБОМ] Xatolik: {e}")
        return False


# ==========================================================
# TELETHON HANDLERLARI
# ==========================================================
async def handle_incoming_album_media(event):
    if not event.is_private:
        return

    sender = await event.get_sender()
    if not sender:
        try:
            sender = await event.get_chat()
        except Exception:
            sender = None
    # Eslatma: ruxsat berilgan botlar (masalan, @Kinomankubot) ham o'tishi uchun sender.bot bloklanmaydi
    if not sender or getattr(sender, 'is_self', False):
        return

    cfg = load_config()
    album_cfg = cfg.get("album_settings", {})
    if not album_cfg.get("enabled", True):
        return

    sender_id = getattr(sender, "id", None)
    sender_username = getattr(sender, "username", None)

    album_allowed = album_cfg.get("allowed_users", [])
    matched_entry = find_allowed_entry(album_allowed, user_id=sender_id, username=sender_username)

    if not matched_entry and album_cfg.get("include_all_allowed", False):
        matched_entry = find_allowed_entry(cfg.get("allowed_users", []), user_id=sender_id, username=sender_username)

    if not matched_entry:
        return

    # Agar avval faqat username orqali qo'shilgan bo'lsa, haqiqiy ID sini saqlab qo'yamiz
    if matched_entry.get("id") is None and sender_id is not None:
        matched_entry["id"] = sender_id
        if sender_username:
            matched_entry["username"] = sender_username
        save_config(cfg)

    is_photo, is_video, is_video_note, _, _ = check_media_type(event.message)
    if not (is_photo or is_video or is_video_note):
        return

    media_key = get_message_media_key(event.message)
    if media_key in _forwarded_media_keys:
        return
    _forwarded_media_keys.append(media_key)

    ch_id = album_cfg.get("channel_id", -1004342721043)
    asyncio.create_task(forward_to_album(event, sender, ch_id, media_key=media_key))


@client.on(events.NewMessage(incoming=True))
async def incoming_messages_handler(event):
    await handle_incoming_album_media(event)


@client.on(events.MessageEdited(incoming=True))
async def edited_messages_handler(event):
    # Ba'zi botlar avval "Yuklanmoqda..." yuborib, keyin xabarni videoga tahrirlaydi (editMessageMedia)
    await handle_incoming_album_media(event)


@client.on(events.NewMessage(outgoing=True))
async def outgoing_handler(event):
    text = (event.raw_text or "").strip()
    me = await client.get_me()
    is_saved = (event.chat_id == me.id)
    text_lower = text.lower()

    is_cmd = False
    cmd = ""
    args = ""

    if text.startswith("!"):
        is_cmd = True
        parts = text.split(maxsplit=1)
        cmd = parts[0].lower()
        args = parts[1].strip() if len(parts) > 1 else ""
    elif text_lower.startswith("agent ") or text_lower == "agent":
        is_cmd = True
        cmd = "!agent"
        args = text[5:].strip() if len(text) > 5 else "menyu"
    elif text_lower in ["ruxsat"] and event.is_private and not is_saved:
        is_cmd = True
        cmd = "!agent"
        args = "ruxsat"
    elif text_lower in ["stop", "toxtat", "to'xtat"] and event.is_private and not is_saved:
        is_cmd = True
        cmd = "!agent"
        args = "stop"
    elif text_lower in ["jadval", "royxat", "ro'yxat"]:
        is_cmd = True
        cmd = "!agent"
        args = "jadval"
    elif text_lower in ["menyu", "menu"]:
        is_cmd = True
        cmd = "!agent"
        args = "menyu"

    if not is_cmd:
        return

    async def respond(msg_text, auto_delete=True, delay=4):
        await event.edit(msg_text)
        if auto_delete and not is_saved:
            await asyncio.sleep(delay)
            try:
                await event.delete(revoke=True)
            except Exception:
                pass

    if cmd in ["!agent", "!ag"]:
        subargs = args.split(maxsplit=1)
        action = subargs[0].lower() if subargs else "menyu"
        subarg = subargs[1].strip() if len(subargs) > 1 else ""

        cfg = load_config()
        album_cfg = cfg.setdefault("album_settings", DEFAULT_CONFIG["album_settings"])
        album_allowed = album_cfg.setdefault("allowed_users", [])

        async def resolve_command_target():
            if subarg:
                return await client.get_entity(int(subarg) if subarg.isdigit() else subarg)
            if event.is_private and not is_saved:
                return await event.get_chat()
            reply_msg = await event.get_reply_message()
            if reply_msg:
                if reply_msg.forward and reply_msg.forward.sender_id:
                    try:
                        return await client.get_entity(reply_msg.forward.sender_id)
                    except Exception:
                        pass
                return await reply_msg.get_sender()
            return None

        if action in ["ruxsat", "start", "allow", "yoq", "qosh"]:
            try:
                target_user = await resolve_command_target()
            except Exception:
                await respond(f"❌ Foydalanuvchi topilmadi: `{subarg}`", auto_delete=True, delay=4)
                return

            if not target_user or getattr(target_user, 'is_self', False):
                await respond("ℹ️ Kontakt yoki bot chatida turib `agent ruxsat` deb yozing.", auto_delete=True, delay=4)
                return

            name = get_entity_display_name(target_user)
            target_username = getattr(target_user, "username", "") or ""
            existing = find_allowed_entry(album_allowed, user_id=target_user.id, username=target_username)
            if existing:
                if existing.get("id") is None:
                    existing["id"] = target_user.id
                    existing["name"] = existing.get("name") or name
                    if target_username:
                        existing["username"] = target_username
                    save_config(cfg)
                    await respond(
                        f"✅ **Ruxsat faollashtirildi!**\n👤 {name} dan video, rasm va krujoklar **МОЙ АЛЬБОМ**ga uzatiladi.",
                        auto_delete=True, delay=4
                    )
                else:
                    await respond(f"ℹ️ **{name}** allaqachon ro'yxatda bor.", auto_delete=True, delay=4)
                return

            album_allowed.append({"id": target_user.id, "name": name, "username": target_username})
            save_config(cfg)
            await respond(
                f"✅ **Ruxsat berildi!**\n👤 {name} dan video, rasm va krujoklar **МОЙ АЛЬБОМ**ga uzatiladi.",
                auto_delete=True, delay=4
            )

        elif action in ["stop", "toxtat", "to'xtat", "ochir", "o'chir"]:
            try:
                target_user = await resolve_command_target()
            except Exception:
                target_user = None

            if not target_user or getattr(target_user, 'is_self', False):
                await respond("ℹ️ Kontakt yoki bot chatida turib `agent stop` deb yozing.", auto_delete=True, delay=4)
                return

            name = get_entity_display_name(target_user)
            target_username = getattr(target_user, "username", "") or ""
            new_allowed = [
                u for u in album_allowed
                if not matches_allowed_entry(u, user_id=target_user.id, username=target_username)
            ]
            if len(new_allowed) == len(album_allowed):
                await respond(f"ℹ️ **{name}** ruxsat berilganlar ro'yxatida topilmadi.", auto_delete=True, delay=4)
            else:
                album_cfg["allowed_users"] = new_allowed
                save_config(cfg)
                await respond(
                    f"🛑 **Agent to'xtatildi!**\n👤 {name} dan media uzatish to'xtatildi.",
                    auto_delete=True, delay=4
                )

        elif action in ["uzat", "saqla", "save", "forward"]:
            reply_msg = await event.get_reply_message()
            if not reply_msg:
                await respond("ℹ️ Biror video yoki rasmga **reply** qilib `agent uzat` deb yozing.", auto_delete=True, delay=4)
                return
            is_photo, is_video, is_video_note, _, _ = check_media_type(reply_msg)
            if not (is_photo or is_video or is_video_note):
                await respond("ℹ️ Reply qilingan xabarda video, rasm yoki krujok topilmadi.", auto_delete=True, delay=4)
                return
            sender = await reply_msg.get_sender() or await event.get_chat()
            ch_id = album_cfg.get("channel_id", -1004342721043)
            ok = await forward_to_album(reply_msg, sender, ch_id)
            if ok:
                await respond("✅ **МОЙ АЛЬБОМ** kanaliga uzatildi!", auto_delete=True, delay=4)
            else:
                await respond("❌ Kanalga uzatishda xatolik yuz berdi.", auto_delete=True, delay=4)

        elif action in ["holat", "status", "info"]:
            if event.is_private and not is_saved:
                target_user = await event.get_chat()
                name = get_entity_display_name(target_user)
                entry = find_allowed_entry(
                    album_allowed,
                    user_id=target_user.id,
                    username=getattr(target_user, "username", None),
                )
                st = "🟢 Ruxsat berilgan" if entry else "🔴 Ruxsat yo'q"
                await respond(f"ℹ️ **{name}** uchun albom holati: {st}\nKanal: МОЙ АЛЬБОМ", auto_delete=True, delay=4)
            else:
                status_str = "🟢 Yoniq" if album_cfg.get("enabled", True) else "🔴 O'chiq"
                await respond(f"ℹ️ Albom holati: {status_str} ({len(album_allowed)} ta kontakt/bot ruxsatli)", auto_delete=True, delay=4)

        elif action in ["jadval", "royxat", "ro'yxat", "list"]:
            status_str = "🟢 Yoniq" if album_cfg.get("enabled", True) else "🔴 O'chiq"
            ch_id = album_cfg.get("channel_id", -1004342721043)
            msg = f"📊 **МОЙ АЛЬБОМ — Ruxsat berilgan kontaktlar:**\n• Holat: {status_str} | Kanal: `{ch_id}`\n\n"
            if not album_allowed:
                msg += "Hozircha hech kimga ruxsat berilmagan."
            else:
                for idx, u in enumerate(album_allowed, 1):
                    uname = f"@{u['username']}" if u.get('username') else "yo'q"
                    uid = u.get('id') if u.get('id') is not None else "avto-aniqlanadi"
                    msg += f"{idx}. **{u.get('name', 'Noma`lum')}** ({uname}) — `{uid}`\n"
                msg += f"\nJami: {len(album_allowed)} ta kontakt/bot"
            await respond(msg, auto_delete=True, delay=10)

        elif action in ["menyu", "menu", "help"]:
            menu_msg = (
                "📱 **USERBOT CLOUD (МОЙ АЛЬБОМ) — 24/7 BULUTDA:**\n\n"
                "• `agent ruxsat` — Kontakt/bot chatida ruxsat berish (4s da o'chadi)\n"
                "• `agent stop` — Kontakt/bot chatida to'xtatish (4s da o'chadi)\n"
                "• `agent uzat` — Reply qilingan video/rasmni darhol kanalga uzatish\n"
                "• `agent holat` — Shu chatdagi ruxsat holatini tekshirish\n"
                "• `agent jadval` — Ruxsat berilganlar ro'yxatini ko'rish\n"
                "• `agent menyu` — Qo'llanmani ko'rish\n"
                "📌 Faqat Video, Krujok va Rasm uzatiladi (View Once va ruxsatli botlar qo'llab-quvvatlanadi)."
            )
            await respond(menu_msg, auto_delete=True, delay=10)

# ==========================================================
# FASTAPI — LIFESPAN (STARTUP / SHUTDOWN)
# ==========================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Telethon ni ishga tushirish
    await start_telethon()
    # Ichki keep-alive fon vazifasini boshlash
    keepalive_task = asyncio.create_task(keep_alive_loop())
    yield
    # Shutdown
    keepalive_task.cancel()
    logger.info("🛑 Telethon uzilmoqda...")
    await client.disconnect()

app = FastAPI(title="Userbot Album Agent", lifespan=lifespan)

# ==========================================================
# WEB YO'LLARI
# ==========================================================
@app.get("/")
async def root():
    """Asosiy sahifa — faqat holat."""
    return {"status": "online"}

@app.api_route("/health", methods=["GET", "HEAD"])
async def health(request: Request):
    """Healthcheck — GET va HEAD uchun. UptimeRobot va keep-alive uchun."""
    return JSONResponse(content={"status": "ok"})

# ==========================================================
# ISHGA TUSHIRISH
# ==========================================================
if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, log_level="info")
