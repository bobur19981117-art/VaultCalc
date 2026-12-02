"""Telegram Userbot Media Agent (24/7 Cloud + Lokal) — Tezkor ko'p oqimli server moduli."""

import asyncio
import copy
import hashlib
import json
import logging
import os
import time
import urllib.request
from collections import deque
from contextlib import asynccontextmanager

import requests
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from telethon import TelegramClient, errors, events, helpers, utils
from telethon.network import MTProtoSender
from telethon.sessions import StringSession
from telethon.tl import functions, types
from telethon.tl.alltlobjects import LAYER
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo

from config_utils import (
    extract_invite_hash,
    find_allowed_entry,
    format_bytes,
    load_config,
    load_dotenv_file,
    matches_allowed_entry,
    normalize_username,
    parse_target_ref,
    record_transfer_stat,
    save_config,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logging.getLogger("telethon.network.mtprotosender").setLevel(logging.ERROR)
logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
CONFIG_FILE = os.path.join(BASE_DIR, "allowed_contacts.json")
SESSION_SECRET_FILE = os.path.join(BASE_DIR, "session_secret.txt")
LOCAL_SESSION_BASE = os.path.join(BASE_DIR, "agent_session")

VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".3gp", ".flv", ".ts")
MAX_CONCURRENT_TRANSFERS = 2
SENDER_POOL_SIZE = 3
STREAM_FETCH_WORKERS = 12
STREAM_UPLOAD_WORKERS = 12
STREAM_QUEUE_MAXSIZE = 24

_forwarded_media_keys = deque(maxlen=20000)
_transfer_semaphores = {}
_protected_chats = set()
_cached_target = {"key": None, "entity": None}
_active_transfers = {}
_waiting_transfers = 0
_last_transfers = deque(maxlen=5)
_active_history_jobs = {}
_transfer_seq = 0
_self_id = None
_sender_pool = None
_render_sync_task = None
_client = None


def _get_peer_id_safe(entity):
    """Telethon entity'sidan peer ID (-100..., -..., yoki musbat user ID) qaytaradi."""
    if entity is None:
        return None
    if isinstance(entity, int):
        return entity
    try:
        return utils.get_peer_id(entity)
    except Exception:
        return getattr(entity, "id", None)


def _get_transfer_semaphore() -> asyncio.Semaphore:
    """Joriy event loop uchun parallel media uzatish semaforini qaytaradi."""
    loop = asyncio.get_running_loop()
    sem = _transfer_semaphores.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_TRANSFERS)
        _transfer_semaphores[loop] = sem
    return sem


def get_configured_target():
    """Muhit o'zgaruvchisidan maqsadli kanal manzilini (ID, havola yoki username) oladi."""
    raw = os.environ.get("ALBUM_TARGET") or os.environ.get("ALBUM_CHANNEL_ID") or ""
    return parse_target_ref(raw)


def _read_session_string() -> str:
    """TELEGRAM_STRING_SESSION ni env yoki lokal maxfiy fayldan o'qiydi."""
    env_sess = os.environ.get("TELEGRAM_STRING_SESSION", "").strip()
    if env_sess:
        return env_sess
    if os.path.exists(SESSION_SECRET_FILE):
        with open(SESSION_SECRET_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    return ""


def get_telegram_credentials():
    """Kerakli API_ID va API_HASH qiymatlarini tekshirib qaytaradi."""
    load_dotenv_file(ENV_FILE)
    raw_id = os.environ.get("TELEGRAM_API_ID", "").strip()
    raw_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    if not raw_id:
        raise RuntimeError("TELEGRAM_API_ID environment variable o'rnatilmagan")
    if not raw_hash:
        raise RuntimeError("TELEGRAM_API_HASH environment variable o'rnatilmagan")
    try:
        api_id = int(raw_id)
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_API_ID butun son (int) bo'lishi kerak") from exc
    return api_id, raw_hash


DEVICE_KWARGS = {
    "device_model": "Samsung SM-S918B",
    "system_version": "Android 14",
    "app_version": "11.4.0",
}


def create_client() -> TelegramClient:
    """Telethon mijozini StringSession yoki lokal sessiya bilan yaratadi."""
    api_id, api_hash = get_telegram_credentials()
    session_str = _read_session_string()
    if session_str:
        return TelegramClient(StringSession(session_str), api_id, api_hash, **DEVICE_KWARGS)
    if os.environ.get("PORT") and not os.path.exists(f"{LOCAL_SESSION_BASE}.session"):
        raise RuntimeError(
            "TELEGRAM_STRING_SESSION topilmadi. Bulutda ishga tushirish uchun avval StringSession yarating."
        )
    return TelegramClient(LOCAL_SESSION_BASE, api_id, api_hash, **DEVICE_KWARGS)


def get_entity_display_name(entity) -> str:
    """Foydalanuvchi, bot yoki kanalning ko'rinadigan nomini qaytaradi."""
    first = getattr(entity, "first_name", "") or ""
    last = getattr(entity, "last_name", "") or ""
    title = getattr(entity, "title", "") or ""
    return f"{first} {last}".strip() or title or getattr(entity, "username", None) or str(entity.id)


def _sync_config_to_render_sync(cfg: dict) -> None:
    """ALLOWED_CONTACTS_JSON ni Render env var'ga sinxron saqlaydi (fon thread uchun)."""
    api_key = os.environ.get("RENDER_API_KEY", "").strip()
    srv_id = os.environ.get("RENDER_SERVICE_ID", "").strip()
    if not api_key or not srv_id:
        return
    try:
        url = f"https://api.render.com/v1/services/{srv_id}/env-vars/ALLOWED_CONTACTS_JSON"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload = {"value": json.dumps(cfg, ensure_ascii=False)}
        resp = requests.put(url, headers=headers, json=payload, timeout=15)
        if resp.status_code not in (200, 201):
            logger.warning(f"Render config sync ogohlantirish ({resp.status_code}): {resp.text[:160]}")
    except Exception as e:
        logger.warning(f"Render config sync xatosi: {e}")


def persist_config(cfg: dict, sync_delay: float = 0.5) -> None:
    """Konfiguratsiyani lokal saqlab, Render env'ga fonda sinxronlaydi."""
    global _render_sync_task
    save_config(CONFIG_FILE, cfg)
    if not (os.environ.get("RENDER_API_KEY") and os.environ.get("RENDER_SERVICE_ID")):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    snapshot = copy.deepcopy(cfg)
    if _render_sync_task and not _render_sync_task.done():
        _render_sync_task.cancel()

    async def _delayed_sync():
        await asyncio.sleep(sync_delay)
        await loop.run_in_executor(None, _sync_config_to_render_sync, snapshot)

    _render_sync_task = loop.create_task(_delayed_sync())


class _MediaSenderPool:
    """Ko'p oqimli yuklash va jo'natish uchun DC bo'yicha MTProtoSender ulanishlar havzasi."""

    def __init__(self, client: TelegramClient):
        self.client = client
        self._pools = {}
        self._lock = None

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def _create_aux_sender(self, dc_id: int) -> MTProtoSender:
        dc = await self.client._get_dc(dc_id)
        is_home = dc_id == self.client.session.dc_id
        auth_key = self.client.session.auth_key if is_home else None
        sender = MTProtoSender(auth_key, loggers=self.client._log, auto_reconnect=True)
        await sender.connect(
            self.client._connection(
                dc.ip_address,
                dc.port,
                dc.id,
                loggers=self.client._log,
                proxy=self.client._proxy,
                local_addr=self.client._local_addr,
            )
        )

        init_req = copy.copy(self.client._init_request)
        if is_home:
            init_req.query = functions.help.GetConfigRequest()
        else:
            auth = await self.client(functions.auth.ExportAuthorizationRequest(dc_id))
            init_req.query = functions.auth.ImportAuthorizationRequest(id=auth.id, bytes=auth.bytes)

        wrapped = functions.InvokeWithLayerRequest(
            LAYER, functions.InvokeWithoutUpdatesRequest(init_req)
        )
        await sender.send(wrapped)
        return sender

    async def get_senders(self, dc_id: int, count: int = SENDER_POOL_SIZE) -> list:
        """Ko'rsatilgan DC uchun paralel ishlaydigan ulangan senderlar ro'yxatini qaytaradi."""
        if not dc_id:
            dc_id = self.client.session.dc_id

        existing = self._pools.get(dc_id)
        if existing:
            healthy = [s for s in existing if s.is_connected()]
            if len(healthy) == len(existing):
                return healthy

        async with self._get_lock():
            existing = self._pools.get(dc_id) or []
            healthy = [s for s in existing if s.is_connected()]
            if len(healthy) >= count:
                return healthy

            created = list(healthy)
            for idx in range(len(created), count):
                try:
                    sender = await self._create_aux_sender(dc_id)
                    created.append(sender)
                except Exception as exc:
                    logger.warning(f"DC {dc_id} uchun qo'shimcha ulanish #{idx + 1} xatosi: {exc}")
                    break

            if created:
                self._pools[dc_id] = created
                if len(created) > len(healthy):
                    logger.info(f"⚡ DC {dc_id} uchun {len(created)} ta tezkor media kanali tayyor.")
                return created

        if dc_id == self.client.session.dc_id:
            return [self.client._sender]
        borrowed = await self.client._borrow_exported_sender(dc_id)
        return [borrowed]

    async def close_all(self) -> None:
        """Barcha qo'shimcha media ulanishlarini yopadi."""
        for senders in self._pools.values():
            for sender in senders:
                try:
                    await sender.disconnect()
                except Exception:
                    pass
        self._pools.clear()


def _get_sender_pool(client: TelegramClient) -> _MediaSenderPool:
    global _sender_pool
    if _sender_pool is None or _sender_pool.client is not client:
        _sender_pool = _MediaSenderPool(client)
    return _sender_pool


async def _resolve_via_invite_link(client: TelegramClient, invite_hash: str):
    """Yopiq Telegram kanal taklif havolasi orqali kanal entity'sini topadi yoki unga qo'shiladi."""
    info = await client(functions.messages.CheckChatInviteRequest(hash=invite_hash))
    if isinstance(info, types.ChatInviteAlready):
        return info.chat
    if isinstance(info, (types.ChatInvite, types.ChatInvitePeek)):
        try:
            updates = await client(functions.messages.ImportChatInviteRequest(hash=invite_hash))
            chats = getattr(updates, "chats", None) or []
            if chats:
                return chats[0]
        except errors.UserAlreadyParticipantError:
            refreshed = await client(functions.messages.CheckChatInviteRequest(hash=invite_hash))
            if hasattr(refreshed, "chat"):
                return refreshed.chat
    return None


async def resolve_album_target(client: TelegramClient, target_ref=None, force_refresh: bool = False):
    """Kanal ID, @username yoki taklif havolasidan maqsadli kanal entity'sini kesh bilan aniqlaydi."""
    cfg = load_config(CONFIG_FILE, get_configured_target())
    album_cfg = cfg["album_settings"]

    effective_ref = parse_target_ref(target_ref)
    if effective_ref is None:
        effective_ref = album_cfg.get("channel_id") or parse_target_ref(album_cfg.get("channel_ref"))
    if effective_ref is None:
        effective_ref = get_configured_target()
    if effective_ref is None:
        raise RuntimeError("Maqsadli kanal (ALBUM_TARGET) ko'rsatilmagan.")

    if not force_refresh and _cached_target["entity"] is not None and _cached_target["key"] == effective_ref:
        return _cached_target["entity"]

    cached_id = album_cfg.get("channel_id")
    if isinstance(effective_ref, str) and cached_id and album_cfg.get("channel_ref") == effective_ref:
        try:
            entity = await client.get_entity(cached_id)
            _cached_target.update({"key": effective_ref, "entity": entity})
            return entity
        except Exception:
            pass

    invite_hash = extract_invite_hash(effective_ref)
    if invite_hash:
        entity = await _resolve_via_invite_link(client, invite_hash)
        if entity is not None:
            peer_id = utils.get_peer_id(entity)
            album_cfg["channel_id"] = peer_id
            album_cfg["channel_ref"] = effective_ref
            persist_config(cfg)
            _cached_target.update({"key": peer_id, "entity": entity})
            return entity
        raise RuntimeError("Taklif havolasi orqali kanalni aniqlab bo'lmadi.")

    try:
        entity = await client.get_entity(effective_ref)
    except Exception:
        entity = None
        if isinstance(effective_ref, int):
            async for dialog in client.iter_dialogs(limit=None):
                if dialog.id == effective_ref:
                    entity = dialog.entity
                    break
        if entity is None:
            entity = effective_ref

    if not isinstance(entity, int) and hasattr(entity, "id"):
        peer_id = utils.get_peer_id(entity)
        if album_cfg.get("channel_id") != peer_id:
            album_cfg["channel_id"] = peer_id
            if isinstance(effective_ref, str):
                album_cfg["channel_ref"] = effective_ref
            persist_config(cfg)
        _cached_target.update({"key": peer_id, "entity": entity})
    else:
        _cached_target.update({"key": effective_ref, "entity": entity})

    return entity


async def preload_album_entities(client: TelegramClient):
    """Startup vaqtida maqsadli kanal, sender pool va username kontaktlarni oldindan tayyorlaydi."""
    try:
        entity = await resolve_album_target(client, force_refresh=True)
        if not isinstance(entity, int):
            logger.info(
                f"🎯 Maqsadli kanal ulandi: {get_entity_display_name(entity)} (id={utils.get_peer_id(entity)})"
            )
    except Exception as e:
        logger.warning(f"Maqsadli kanalni oldindan yuklashda ogohlantirish: {e}")

    # Home DC uchun tezkor upload ulanishlarini oldindan ochib qo'yamiz
    try:
        await _get_sender_pool(client).get_senders(client.session.dc_id, count=SENDER_POOL_SIZE)
    except Exception as e:
        logger.warning(f"Media ulanish havzasini tayyorlashda ogohlantirish: {e}")

    cfg = load_config(CONFIG_FILE, get_configured_target())
    changed = False
    for entry in cfg["album_settings"].get("allowed_users", []):
        if entry.get("id") is None and entry.get("username"):
            try:
                ent = await client.get_entity(entry["username"])
                entry["id"] = _get_peer_id_safe(ent)
                entry["name"] = entry.get("name") or get_entity_display_name(ent)
                if getattr(ent, "username", None):
                    entry["username"] = ent.username
                changed = True
            except Exception as e:
                logger.warning(f"Username ({entry.get('username')}) ID sini aniqlashda xato: {e}")
    if changed:
        persist_config(cfg)


def check_media_type(message):
    """Xabar media turini va bir martalik (View Once / TTL) ekanligini aniqlaydi."""
    is_photo = bool(getattr(message, "photo", False))
    is_video_note = bool(getattr(message, "video_note", False))
    is_video = False
    is_voice = bool(getattr(message, "voice", False))
    is_audio = bool(getattr(message, "audio", False))
    is_sticker = False
    is_animated = bool(getattr(message, "gif", False))
    file_name = ""
    mime_type = ""

    doc = getattr(getattr(message, "media", None), "document", None)
    if doc:
        mime_type = (getattr(doc, "mime_type", "") or "").lower()
        for attr in getattr(doc, "attributes", []) or []:
            attr_name = attr.__class__.__name__
            if attr_name == "DocumentAttributeSticker":
                is_sticker = True
            elif attr_name == "DocumentAttributeAnimated":
                is_animated = True
            elif attr_name == "DocumentAttributeFilename":
                file_name = (getattr(attr, "file_name", "") or "").lower()
            elif attr_name == "DocumentAttributeVideo":
                if getattr(attr, "round_message", False):
                    is_video_note = True
                elif not is_sticker and not is_animated:
                    is_video = True

    if is_sticker or is_animated:
        is_video = False

    if not is_video_note and not is_sticker and not is_animated and not is_voice and not is_audio:
        if bool(getattr(message, "video", False)):
            is_video = True
        elif mime_type.startswith("video/") or file_name.endswith(VIDEO_EXTENSIONS):
            is_video = True

    ttl_seconds = None
    if getattr(message, "media", None):
        ttl_seconds = getattr(message.media, "ttl_seconds", None)
    if not ttl_seconds:
        ttl_seconds = getattr(message, "ttl_period", None)

    return is_photo, is_video, is_video_note, bool(ttl_seconds), ttl_seconds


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
    """Oqimli uzatish CDN yoki maxsus holat tufayli disk rejimiga o'tishi kerak."""


def _infer_media_filename(message, doc, is_video: bool) -> str:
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


def _extract_video_send_kwargs(message, is_video: bool, is_video_note: bool, file_name=None) -> dict:
    """Qayta yuklashda video o'lchami, nomi va davomiyligini saqlash uchun atributlar tayyorlaydi."""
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


async def _download_video_thumb(client, message, doc, temp_dir, is_video, is_video_note):
    """Video uchun thumbnail eskizini vaqtincha yuklab oladi."""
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


async def _call_with_flood_wait(coro_factory, max_retries: int = 5):
    """Telegram FloodWaitError bo'lsa kerakli soniya kutib qayta urinadi."""
    for attempt in range(max_retries):
        try:
            return await coro_factory()
        except errors.FloodWaitError as fw:
            if attempt == max_retries - 1:
                raise
            wait_sec = min(max(int(getattr(fw, "seconds", 5) or 5), 1), 600) + 1
            logger.warning(f"⏳ Telegram FloodWait: {wait_sec}s kutilmoqda...")
            await asyncio.sleep(wait_sec)


async def _stream_protected_document(
    client, target, message, temp_dir, is_video, is_video_note, caption=None, tracker=None
):
    """Himoyalangan video/hujjatni diskka yozmasdan ko'p TCP ulanishda konveyer (pipeline) usulida uzatadi."""
    doc = getattr(getattr(message, "media", None), "document", None)
    file_size = getattr(doc, "size", 0) or 0
    if not doc or file_size <= 0:
        return False

    try:
        info = utils._get_file_info(doc)
    except Exception:
        return False

    is_big = file_size > 10 * 1024 * 1024
    part_size = 512 * 1024 if is_big else utils.get_appropriated_part_size(file_size) * 1024
    if part_size <= 0:
        part_size = 512 * 1024

    location = info.location
    part_count = (file_size + part_size - 1) // part_size
    if tracker is not None:
        tracker["total_parts"] = part_count
        tracker["done_parts"] = 0
        tracker["mode"] = "oqim"
    file_id = helpers.generate_random_long()
    file_name = _infer_media_filename(message, doc, is_video)

    pool = _get_sender_pool(client)
    dl_state = {"dc_id": info.dc_id or client.session.dc_id, "senders": []}
    ul_state = {"senders": await pool.get_senders(client.session.dc_id, count=SENDER_POOL_SIZE)}
    dl_state["senders"] = await pool.get_senders(dl_state["dc_id"], count=SENDER_POOL_SIZE)

    ref_lock = asyncio.Lock()
    thumb_task = asyncio.create_task(
        _download_video_thumb(client, message, doc, temp_dir, is_video, is_video_note)
    )
    thumb_path = None
    t0 = time.monotonic()

    upload_queue = asyncio.Queue(maxsize=STREAM_QUEUE_MAXSIZE)
    next_fetch_idx = [0]
    dl_workers_active = [min(STREAM_FETCH_WORKERS, part_count)]
    abort_event = asyncio.Event()
    first_error = [None]

    md5_hash = hashlib.md5() if not is_big else None
    md5_pending = {}
    md5_next_idx = [0]

    def _feed_md5(idx: int, chunk: bytes):
        md5_pending[idx] = chunk
        while md5_next_idx[0] in md5_pending:
            md5_hash.update(md5_pending.pop(md5_next_idx[0]))
            md5_next_idx[0] += 1

    async def fetch_chunk(part_index: int) -> bytes:
        offset = part_index * part_size
        for attempt in range(5):
            if abort_event.is_set():
                raise asyncio.CancelledError()
            try:
                senders = dl_state["senders"]
                sender = senders[part_index % len(senders)]
                req = functions.upload.GetFileRequest(location, offset=offset, limit=part_size)
                result = await client._call(sender, req)
                if isinstance(result, types.upload.FileCdnRedirect):
                    raise _FallbackToDisk("FileCdnRedirect")
                data = bytes(result.bytes)
                if not data:
                    raise RuntimeError(f"Empty chunk at part {part_index}")
                return data
            except errors.FileMigrateError as e:
                async with ref_lock:
                    if dl_state["dc_id"] != e.new_dc:
                        dl_state["senders"] = await pool.get_senders(e.new_dc, count=SENDER_POOL_SIZE)
                        dl_state["dc_id"] = e.new_dc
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
                async with ref_lock:
                    dl_state["senders"] = await pool.get_senders(dl_state["dc_id"], count=SENDER_POOL_SIZE)
                await asyncio.sleep(0.5)
        raise RuntimeError(f"GetFileRequest failed at part {part_index}")

    async def upload_part(part_index: int, chunk: bytes) -> None:
        for attempt in range(5):
            if abort_event.is_set():
                raise asyncio.CancelledError()
            try:
                senders = ul_state["senders"]
                sender = senders[part_index % len(senders)]
                if is_big:
                    req = functions.upload.SaveBigFilePartRequest(file_id, part_index, part_count, chunk)
                else:
                    req = functions.upload.SaveFilePartRequest(file_id, part_index, chunk)
                if await client._call(sender, req):
                    return
            except errors.FloodWaitError as e:
                await asyncio.sleep(e.seconds + 1)
            except (errors.TimedOutError, asyncio.TimeoutError, ConnectionError):
                if attempt == 4:
                    raise
                async with ref_lock:
                    ul_state["senders"] = await pool.get_senders(client.session.dc_id, count=SENDER_POOL_SIZE)
                await asyncio.sleep(0.5)
        raise RuntimeError(f"SavePart failed at part {part_index}")

    async def _put_queue(item):
        while not abort_event.is_set():
            try:
                upload_queue.put_nowait(item)
                return
            except asyncio.QueueFull:
                await asyncio.sleep(0.02)

    async def dl_worker():
        try:
            while not abort_event.is_set():
                idx = next_fetch_idx[0]
                if idx >= part_count:
                    return
                next_fetch_idx[0] += 1
                chunk = await fetch_chunk(idx)
                await _put_queue((idx, chunk))
        except Exception as exc:
            if first_error[0] is None:
                first_error[0] = exc
            abort_event.set()
        finally:
            dl_workers_active[0] -= 1
            if dl_workers_active[0] == 0 and not abort_event.is_set():
                ul_count = min(STREAM_UPLOAD_WORKERS, part_count)
                for _ in range(ul_count):
                    await _put_queue(None)

    async def ul_worker():
        try:
            while not abort_event.is_set():
                try:
                    item = await asyncio.wait_for(upload_queue.get(), timeout=0.1)
                except asyncio.TimeoutError:
                    continue
                if item is None:
                    return
                idx, chunk = item
                if md5_hash is not None:
                    _feed_md5(idx, chunk)
                await upload_part(idx, chunk)
                if tracker is not None:
                    tracker["done_parts"] += 1
        except Exception as exc:
            if first_error[0] is None:
                first_error[0] = exc
            abort_event.set()

    try:
        logger.info(
            f"⚡ Konveyer oqimli uzatish boshlandi: {file_size / (1024 * 1024):.1f} MB "
            f"({part_count} qism, DL={len(dl_state['senders'])}, UL={len(ul_state['senders'])})"
        )
        dl_count = min(STREAM_FETCH_WORKERS, part_count)
        ul_count = min(STREAM_UPLOAD_WORKERS, part_count)
        tasks = [asyncio.create_task(dl_worker()) for _ in range(dl_count)] + [
            asyncio.create_task(ul_worker()) for _ in range(ul_count)
        ]
        await asyncio.gather(*tasks)

        if first_error[0] is not None:
            raise first_error[0]

        thumb_path = await thumb_task
        if is_big:
            input_file = types.InputFileBig(file_id, part_count, file_name)
        else:
            input_file = types.InputFile(file_id, part_count, file_name, md5_hash.hexdigest())

        send_kwargs = _extract_video_send_kwargs(message, is_video, is_video_note, file_name=file_name)
        if getattr(doc, "mime_type", None):
            send_kwargs["mime_type"] = doc.mime_type
        if caption and not is_video_note:
            send_kwargs["caption"] = caption[:1024]
        if thumb_path:
            send_kwargs["thumb"] = thumb_path

        await _call_with_flood_wait(lambda: client.send_file(target, input_file, **send_kwargs))
        elapsed = max(time.monotonic() - t0, 0.01)
        speed = (file_size / (1024 * 1024)) / elapsed
        if tracker is not None:
            tracker["speed_mbps"] = speed
        logger.info(
            f"🚀 Tezkor oqimli uzatish yakunlandi: {file_size / (1024 * 1024):.1f} MB "
            f"({elapsed:.1f}s, {speed:.1f} MB/s)"
        )
        return True
    except TargetWriteForbiddenError:
        raise
    except _FallbackToDisk as e:
        logger.info(f"ℹ️ Oqimli uzatishdan disk rejimiga o'tildi: {e}")
        return False
    except Exception as e:
        if _is_write_forbidden_error(e):
            raise TargetWriteForbiddenError(str(e)) from e
        logger.warning(f"⚠️ Tezkor oqimli uzatish muvaffaqiyatsiz ({e}), oddiy yuklash sinab ko'riladi...")
        return False
    finally:
        if not thumb_task.done():
            thumb_task.cancel()
        elif not thumb_task.cancelled():
            try:
                tpath = thumb_task.result()
                if tpath and os.path.exists(tpath):
                    os.remove(tpath)
            except Exception:
                pass
        if thumb_path and os.path.exists(thumb_path):
            try:
                os.remove(thumb_path)
            except Exception:
                pass


async def _send_downloaded_media(client, target, message, temp_dir, prefix, is_video, is_video_note, caption=None):
    """Media faylni vaqtincha yuklab olib, kanalga mustaqil fayl sifatida yuboradi."""
    temp_file = os.path.join(temp_dir, f"{prefix}_{int(time.time())}_{message.id}")
    doc = getattr(getattr(message, "media", None), "document", None)
    thumb_task = asyncio.create_task(
        _download_video_thumb(client, message, doc, temp_dir, is_video, is_video_note)
    )
    downloaded = await client.download_media(message, file=temp_file)
    if not downloaded or not os.path.exists(downloaded):
        if not thumb_task.done():
            thumb_task.cancel()
        return False

    thumb_path = None
    try:
        send_kwargs = _extract_video_send_kwargs(message, is_video, is_video_note)
        if caption and not is_video_note:
            send_kwargs["caption"] = caption[:1024]

        thumb_path = await thumb_task
        if thumb_path:
            send_kwargs["thumb"] = thumb_path

        await _call_with_flood_wait(lambda: client.send_file(target, downloaded, **send_kwargs))
        return True
    finally:
        for path in (downloaded, thumb_path):
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass


class TargetWriteForbiddenError(PermissionError):
    """Maqsadli kanal yoki chatga yozish/post joylash huquqi yo'q."""


def _is_write_forbidden_error(err: Exception) -> bool:
    """Maqsadli chatga yozish taqiqlangan (admin/post huquqi yo'q) xatosini aniqlaydi."""
    if isinstance(err, (errors.ChatWriteForbiddenError, errors.ChatAdminRequiredError, TargetWriteForbiddenError)):
        return True
    msg = str(err).lower()
    return (
        "you can't write in this chat" in msg
        or "chat_write_forbidden" in msg
        or "chat_admin_required" in msg
    )


def _can_post_to_target(entity) -> bool:
    """Kanalga post joylash huquqi bor-yo'qligini entity atributlaridan tekshiradi."""
    if entity is None or isinstance(entity, int):
        return True
    if getattr(entity, "broadcast", False):
        if getattr(entity, "creator", False):
            return True
        rights = getattr(entity, "admin_rights", None)
        return bool(rights and getattr(rights, "post_messages", False))
    return True


def _is_forward_restricted_error(err: Exception) -> bool:
    """Forward taqiqlangan (noforwards / protected chat) xatosini aniqlaydi."""
    if _is_write_forbidden_error(err):
        return False
    if isinstance(err, errors.ChatForwardsRestrictedError):
        return True
    return "protected chat" in str(err).lower() or "forwards restricted" in str(err).lower()


def _estimate_message_bytes(message) -> int:
    """Xabardagi media fayl hajmini baytlarda aniqlaydi."""
    media = getattr(message, "media", None)
    doc = getattr(media, "document", None)
    if doc is not None:
        return int(getattr(doc, "size", 0) or 0)
    photo = getattr(media, "photo", None)
    if photo is not None:
        sizes = getattr(photo, "sizes", None) or []
        best = 0
        for s in sizes:
            sz = getattr(s, "size", 0) or 0
            if sz > best:
                best = sz
        return int(best)
    return 0


def format_stats_report(cfg: dict) -> str:
    """Kunlik va umumiy statistika hisobotini formatlaydi."""
    from config_utils import _normalize_stats_dict

    stats = _normalize_stats_dict(cfg.get("stats"))
    today = stats["today"]
    total = stats["total"]
    today_cnt = today["videos"] + today["photos"] + today["krujoks"]
    total_cnt = total["videos"] + total["photos"] + total["krujoks"]

    lines = [
        f"📈 **USERBOT AGENT 2 — STATISTIKA ({stats['today_date']}):**\n",
        f"📅 **Bugun:** {today_cnt} ta media ({format_bytes(today['bytes'])})",
        f"   • Video: `{today['videos']}` | Rasm: `{today['photos']}` | Krujok: `{today['krujoks']}` | ViewOnce: `{today['view_once']}`",
        f"   • Xatoliklar: `{today['errors']}`\n",
        f"🗄 **Jami (umumiy):** {total_cnt} ta media ({format_bytes(total['bytes'])})",
        f"   • Video: `{total['videos']}` | Rasm: `{total['photos']}` | Krujok: `{total['krujoks']}` | ViewOnce: `{total['view_once']}`",
    ]
    if stats.get("last_speed_mbps", 0) > 0:
        lines.append(f"⚡ **Oxirgi oqim tezligi:** `{stats['last_speed_mbps']:.1f} MB/s`")

    by_src = stats.get("by_source") or {}
    if by_src:
        top_src = sorted(by_src.items(), key=lambda kv: (kv[1]["count"], kv[1]["bytes"]), reverse=True)[:5]
        lines.append("\n🏆 **Top manbalar:**")
        for idx, (name, info) in enumerate(top_src, 1):
            lines.append(f"{idx}. **{name}** — {info['count']} ta ({format_bytes(info['bytes'])})")
    return "\n".join(lines)


def format_queue_report() -> str:
    """Hozir yuklanayotgan videolar, tarix vazifalari va oxirgi uzatishlar holatini chiqaradi."""
    lines = ["⏳ **NAVBAT VA JONLI YUKLASH HOLATI:**\n"]

    if not _active_transfers:
        lines.append("🟢 Hozir aktiv video yuklash yo'q (tizim bo'sh).")
    else:
        lines.append(f"🔄 **Aktiv uzatishlar ({len(_active_transfers)}/{MAX_CONCURRENT_TRANSFERS}):**")
        now = time.monotonic()
        for idx, tr in enumerate(_active_transfers.values(), 1):
            elapsed = max(now - tr["started_at"], 0.1)
            total_p = tr.get("total_parts") or 0
            done_p = tr.get("done_parts") or 0
            pct = f"{(done_p * 100 // total_p)}% ({done_p}/{total_p})" if total_p > 0 else tr.get("mode", "oqim")
            lines.append(
                f"{idx}. **{tr['source']}** — `{tr['size_mb']:.1f} MB` | {pct} | `{elapsed:.0f}s`"
            )

    if _waiting_transfers > 0:
        lines.append(f"\n🕒 **Navbatda kutayotganlar:** `{_waiting_transfers}` ta")

    if _active_history_jobs:
        lines.append("\n📚 **Tarixni ko'chirish jarayonlari:**")
        for job in _active_history_jobs.values():
            lines.append(
                f"• **{job['title']}**: `{job['done']}/{job['total']}` (xato: `{job['failed']}`)"
            )

    if _last_transfers:
        lines.append("\n⚡ **Oxirgi tugallanganlar:**")
        for item in reversed(_last_transfers):
            spd = f", `{item['speed_mbps']:.1f} MB/s`" if item.get("speed_mbps") else ""
            lines.append(
                f"• **{item['source']}** ({item['media']}, `{item['size_mb']:.1f} MB`) — `{item['elapsed']:.1f}s`{spd}"
            )
    return "\n".join(lines)


async def _run_tracked_transfer(sender_name: str, media_kind: str, file_bytes: int, mode: str, runner):
    """Navbat va faol yuklash holatini xavfsiz kuzatib semafor ichida uzatishni bajaradi."""
    global _waiting_transfers, _transfer_seq
    _waiting_transfers += 1
    acquired = False
    try:
        async with _get_transfer_semaphore():
            acquired = True
            _waiting_transfers = max(0, _waiting_transfers - 1)
            _transfer_seq += 1
            tid = _transfer_seq
            tracker = {
                "source": sender_name,
                "media": media_kind,
                "size_mb": round(file_bytes / (1024 * 1024), 1),
                "done_parts": 0,
                "total_parts": 0,
                "started_at": time.monotonic(),
                "mode": mode,
            }
            _active_transfers[tid] = tracker
            try:
                return await runner(tracker), tracker
            finally:
                _active_transfers.pop(tid, None)
    finally:
        if not acquired:
            _waiting_transfers = max(0, _waiting_transfers - 1)


async def forward_to_album(
    client: TelegramClient,
    event,
    sender,
    target_ref=None,
    media_key=None,
    raise_on_write_forbidden: bool = False,
) -> bool:
    """Ruxsat berilgan kontakt/bot/kanal/guruh mediaini kanalga tezkor uzatadi."""
    msg_obj = getattr(event, "message", None)
    message = msg_obj if hasattr(msg_obj, "id") else event
    is_photo, is_video, is_video_note, is_view_once, ttl_seconds = check_media_type(message)
    sender_name = get_entity_display_name(sender)
    chat_id = getattr(message, "chat_id", None) or _get_peer_id_safe(sender)
    file_bytes = _estimate_message_bytes(message)

    if is_video_note:
        media_name = "dumaloq video xabar (krujok)"
        media_kind = "krujok"
    elif is_photo:
        media_name = "rasm"
        media_kind = "photo"
    elif is_video:
        media_name = "video"
        media_kind = "video"
    else:
        media_name = "media"
        media_kind = "video"

    tag = f" ⏱ [Bir martalik / View Once ({ttl_seconds}s)]" if is_view_once else ""
    t_start = time.monotonic()

    def _record_success(speed_mbps=None):
        elapsed = max(time.monotonic() - t_start, 0.01)
        _last_transfers.append(
            {
                "source": sender_name,
                "media": media_kind,
                "size_mb": round(file_bytes / (1024 * 1024), 1),
                "elapsed": elapsed,
                "speed_mbps": speed_mbps,
            }
        )
        cfg_now = load_config(CONFIG_FILE, get_configured_target())
        record_transfer_stat(
            cfg_now,
            source_name=sender_name,
            media_kind=media_kind,
            byte_size=file_bytes,
            is_view_once=is_view_once,
            speed_mbps=speed_mbps,
        )
        persist_config(cfg_now, sync_delay=5.0)

    try:
        target = await resolve_album_target(client, target_ref)
        if not _can_post_to_target(target):
            target = await resolve_album_target(client, target_ref, force_refresh=True)
            if not _can_post_to_target(target):
                raise TargetWriteForbiddenError(
                    f"Maqsadli kanalga ({get_entity_display_name(target)}) yozish huquqi yo'q — agent akkauntini kanalda Admin qiling."
                )

        temp_dir = os.path.join(BASE_DIR, "temp_downloads")
        os.makedirs(temp_dir, exist_ok=True)

        if is_view_once:
            caption = f"⏱ [Bir martalik {media_name}] {sender_name} dan"

            async def _view_once_runner(_tracker):
                return await _send_downloaded_media(
                    client, target, message, temp_dir, "viewonce", is_video, is_video_note, caption=caption
                )

            ok, _ = await _run_tracked_transfer(sender_name, media_kind, file_bytes, "viewonce", _view_once_runner)
            if ok:
                logger.info(f"🔥 BIR MARTALIK {media_name} saqlandi! ({sender_name})")
                _record_success()
                return True

        skip_forward = chat_id in _protected_chats or bool(getattr(sender, "noforwards", False))
        forward_err = None
        if not skip_forward:
            try:
                await _call_with_flood_wait(lambda: client.forward_messages(target, message))
                logger.info(f"✅ {sender_name} dan {media_name}{tag} kanalga uzatildi.")
                _record_success()
                return True
            except errors.FloodWaitError:
                raise
            except Exception as err:
                if _is_write_forbidden_error(err):
                    raise TargetWriteForbiddenError(
                        f"Maqsadli kanalga ({get_entity_display_name(target)}) yozish huquqi yo'q — agent akkauntini kanalda Admin qiling."
                    ) from err
                forward_err = err
                if _is_forward_restricted_error(err) and chat_id is not None:
                    _protected_chats.add(chat_id)
                logger.warning(f"⚠️ Forward taqiqlangan ({err}), tezkor oqimga o'tilmoqda...")
        else:
            logger.info(f"⚡ Himoyalangan chat ({sender_name}), to'g'ridan-to'g'ri tezkor oqim boshlandi...")

        caption = getattr(message, "message", None) or None

        async def _protected_runner(tracker):
            if await _stream_protected_document(
                client, target, message, temp_dir, is_video, is_video_note, caption=caption, tracker=tracker
            ):
                logger.info(f"✅ {sender_name} dan {media_name} tezkor oqimda uzatildi.")
                return True
            tracker["mode"] = "disk"
            if await _send_downloaded_media(
                client, target, message, temp_dir, "media", is_video, is_video_note, caption=caption
            ):
                logger.info(f"✅ {sender_name} dan {media_name} yuklab uzatildi.")
                return True
            if forward_err is not None:
                raise forward_err
            raise RuntimeError("Media faylni uzatib bo'lmadi.")

        _, tracker = await _run_tracked_transfer(sender_name, media_kind, file_bytes, "oqim", _protected_runner)
        _record_success(speed_mbps=tracker.get("speed_mbps"))
        return True
    except TargetWriteForbiddenError as perm_err:
        if media_key is not None:
            try:
                _forwarded_media_keys.remove(media_key)
            except ValueError:
                pass
        logger.error(f"🚫 {perm_err}")
        if raise_on_write_forbidden:
            raise
        return False
    except Exception as e:
        if media_key is not None:
            try:
                _forwarded_media_keys.remove(media_key)
            except ValueError:
                pass
        if _is_write_forbidden_error(e):
            logger.error(f"🚫 Maqsadli kanalga yozish huquqi yo'q: {e}")
            if raise_on_write_forbidden:
                raise TargetWriteForbiddenError(str(e)) from e
            return False
        cfg_err = load_config(CONFIG_FILE, get_configured_target())
        record_transfer_stat(cfg_err, source_name=sender_name, media_kind=media_kind, is_error=True)
        persist_config(cfg_err, sync_delay=5.0)
        logger.error(f"❌ Kanalga uzatishda xatolik: {e}")
        return False


def _parse_outgoing_command(text: str, is_private: bool, is_saved: bool):
    """Chiquvchi xabardan agent buyrug'i va argumentlarini ajratadi."""
    text_lower = text.lower()
    if text.startswith("!"):
        parts = text.split(maxsplit=1)
        cmd = parts[0].lower()
        args = parts[1].strip() if len(parts) > 1 else ""
        alias_map = {
            "!agent": args or "menyu",
            "!ag": args or "menyu",
            "!allow": f"ruxsat {args}".strip(),
            "!ruxsat": f"ruxsat {args}".strip(),
            "!stop": f"stop {args}".strip(),
            "!toxtat": f"stop {args}".strip(),
            "!disallow": f"stop {args}".strip(),
            "!uzat": "uzat",
            "!saqla": "uzat",
            "!tarix": f"tarix {args}".strip(),
            "!history": f"tarix {args}".strip(),
            "!stat": f"statistika {args}".strip(),
            "!statistika": f"statistika {args}".strip(),
            "!stats": f"statistika {args}".strip(),
            "!navbat": "navbat",
            "!queue": "navbat",
            "!holat": "holat",
            "!status": "holat",
            "!kanal": f"kanal {args}".strip(),
            "!allowlist": "jadval",
            "!whitelist": "jadval",
            "!royxat": "jadval",
            "!help": "menyu",
            "!yordam": "menyu",
            "!salom": "menyu",
        }
        if cmd in alias_map:
            return True, alias_map[cmd]
        return False, ""

    if text_lower == "agent" or text_lower.startswith("agent "):
        return True, text[5:].strip() or "menyu"
    if text_lower == "ruxsat" and is_private and not is_saved:
        return True, "ruxsat"
    if text_lower in ("stop", "toxtat", "to'xtat") and is_private and not is_saved:
        return True, "stop"
    if text_lower in ("jadval", "royxat", "ro'yxat"):
        return True, "jadval"
    if text_lower in ("statistika", "stat"):
        return True, "statistika"
    if text_lower in ("navbat", "queue"):
        return True, "navbat"
    if text_lower in ("menyu", "menu"):
        return True, "menyu"
    return False, ""


async def _resolve_entity_from_ref(client: TelegramClient, raw_ref: str):
    """Matnli manzildan (ID, -100ID, @username, t.me/+havola) entity topadi."""
    parsed = parse_target_ref(raw_ref)
    if parsed is None:
        return None
    invite_hash = extract_invite_hash(parsed)
    if invite_hash:
        return await _resolve_via_invite_link(client, invite_hash)
    return await client.get_entity(parsed)


async def _resolve_command_target(client: TelegramClient, event, subarg: str, is_saved: bool):
    """Buyruq qaratilgan chat, kanal, guruh, bot yoki foydalanuvchini topadi."""
    if subarg:
        return await _resolve_entity_from_ref(client, subarg)
    if not is_saved:
        return await event.get_chat()
    reply_msg = await event.get_reply_message()
    if reply_msg:
        fwd = getattr(reply_msg, "forward", None)
        if fwd:
            fwd_peer = getattr(fwd, "chat_id", None) or getattr(fwd, "sender_id", None)
            if fwd_peer:
                try:
                    return await client.get_entity(fwd_peer)
                except Exception:
                    pass
        return await reply_msg.get_chat() or await reply_msg.get_sender()
    return None


def _parse_history_args(subarg: str):
    """'agent tarix [soni|cheksiz] [chat]' argumentlarini ajratadi."""
    tokens = subarg.split() if subarg else []
    if tokens and tokens[0].lower() in ("stop", "toxtat", "to'xtat", "cancel"):
        return "stop", 0, " ".join(tokens[1:]).strip()

    limit = 50
    target_tokens = list(tokens)
    if tokens:
        first = tokens[0].lower()
        if first in ("all", "hammasi", "barchasi", "cheksiz", "inf"):
            limit = None
            target_tokens = tokens[1:]
        elif first.isdigit():
            limit = max(1, int(first))
            target_tokens = tokens[1:]
    return "run", limit, " ".join(target_tokens).strip()


async def _run_history_migration(client: TelegramClient, source_chat, media_limit, saved_status_msg=None):
    """Chat/kanaldagi avvalgi barcha videolarni eskidan-yangiga tartib bilan kanalga ko'chiradi."""
    source_id = _get_peer_id_safe(source_chat)
    title = get_entity_display_name(source_chat)
    job = {"title": title, "done": 0, "total": 0, "failed": 0, "task": asyncio.current_task()}
    _active_history_jobs[source_id] = job
    limit_label = "cheksiz (barcha)" if media_limit is None else f"{media_limit} ta"

    async def _update_status(text: str):
        if saved_status_msg is not None:
            try:
                await saved_status_msg.edit(text)
                return
            except Exception:
                pass
        try:
            await client.send_message("me", text)
        except Exception:
            pass

    try:
        target = await resolve_album_target(client, force_refresh=True)
        if not _can_post_to_target(target):
            t_name = get_entity_display_name(target)
            t_id = _get_peer_id_safe(target)
            await _update_status(
                f"🚫 **{t_name}** (`{t_id}`) kanaliga post joylash huquqingiz yo'q!\n"
                "Agent ulangan Telegram akkauntingizni kanalda **Admin (Post messages)** qiling "
                "yoki `agent kanal <ID>` bilan o'zingizning kanalingizni tanlang."
            )
            return

        logger.info(f"📚 Tarix skanerlash boshlandi: {title} (limit={limit_label})")
        collected_refs = []
        scanned = 0
        async for msg in client.iter_messages(source_chat, limit=None, wait_time=0.4):
            scanned += 1
            _, is_video, _, _, _ = check_media_type(msg)
            if is_video:
                key = get_message_media_key(msg)
                if key not in _forwarded_media_keys:
                    collected_refs.append((msg.id, key))
                    if media_limit is not None and len(collected_refs) >= media_limit:
                        break
            if saved_status_msg is not None and scanned % 500 == 0:
                try:
                    await saved_status_msg.edit(
                        f"🔍 **{title}** skanerlanmoqda: `{scanned}` xabar tekshirildi, `{len(collected_refs)}` ta video topildi..."
                    )
                except Exception:
                    pass

        if not collected_refs:
            await _update_status(
                f"ℹ️ **{title}** chatida ko'chirish uchun yangi video topilmadi (`{scanned}` ta xabar tekshirildi)."
            )
            return

        collected_refs.reverse()
        job["total"] = len(collected_refs)
        logger.info(f"📚 {title}: {scanned} xabar tekshirildi, {len(collected_refs)} ta video ko'chirilmoqda.")
        if saved_status_msg is not None:
            try:
                await saved_status_msg.edit(
                    f"📚 **{title}** tarixidan `{len(collected_refs)}` ta video topildi (`{scanned}` xabardan). Eskidan-yangiga uzatish boshlandi..."
                )
            except Exception:
                pass

        progress_step = 10 if job["total"] > 50 else 5
        processed = 0
        for start_i in range(0, len(collected_refs), 25):
            batch = collected_refs[start_i : start_i + 25]
            batch_ids = [mid for mid, _ in batch]
            fresh_msgs = await _call_with_flood_wait(
                lambda: client.get_messages(source_chat, ids=batch_ids)
            )
            if not isinstance(fresh_msgs, list):
                fresh_msgs = [fresh_msgs]

            for (mid, key), msg in zip(batch, fresh_msgs):
                processed += 1
                if msg is None:
                    job["failed"] += 1
                    continue

                _forwarded_media_keys.append(key)
                ok = False
                for attempt in range(3):
                    try:
                        ok = await forward_to_album(
                            client, msg, source_chat, media_key=key, raise_on_write_forbidden=True
                        )
                        break
                    except TargetWriteForbiddenError:
                        raise
                    except errors.FloodWaitError as fw:
                        wait_sec = min(max(int(getattr(fw, "seconds", 5) or 5), 1), 600) + 1
                        await asyncio.sleep(wait_sec)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        if attempt == 2:
                            ok = False
                        await asyncio.sleep(1)

                if ok:
                    job["done"] += 1
                else:
                    job["failed"] += 1

                if saved_status_msg is not None and (processed % progress_step == 0 or processed == job["total"]):
                    try:
                        await saved_status_msg.edit(
                            f"📚 **{title}** tarixi uzatilmoqda: `{job['done']}/{job['total']}` (xato: `{job['failed']}`)"
                        )
                    except Exception:
                        pass
                await asyncio.sleep(0.25)

        logger.info(f"✅ {title} tarixi yakunlandi: {job['done']}/{job['total']} (xato={job['failed']})")
        await _update_status(
            f"✅ **{title}** tarixi yakunlandi!\n"
            f"• Uzatildi: `{job['done']}/{job['total']}`\n"
            f"• Xatolar: `{job['failed']}`"
        )
    except TargetWriteForbiddenError as perm_err:
        await _update_status(
            f"🚫 **{title}** tarixi to'xtatildi: {perm_err}\n"
            "Agent ulangan akkauntingizni maqsadli kanalda **Admin (Post messages)** qiling."
        )
    except asyncio.CancelledError:
        await _update_status(
            f"🛑 **{title}** tarixini ko'chirish to'xtatildi (`{job['done']}/{job['total']}` uzatilgan edi)."
        )
    except Exception as exc:
        logger.error(f"Tarix ko'chirish xatosi ({title}): {exc}")
        await _update_status(f"❌ **{title}** tarixida xatolik: {exc}")
    finally:
        _active_history_jobs.pop(source_id, None)


def register_handlers(client: TelegramClient):
    """Telethon xabar handlerlarini ro'yxatdan o'tkazadi."""

    async def handle_incoming_album_media(event):
        if getattr(event, "out", False):
            return

        cfg = load_config(CONFIG_FILE, get_configured_target())
        album_cfg = cfg["album_settings"]
        if not album_cfg.get("enabled", True):
            return

        target_ch_id = album_cfg.get("channel_id")
        chat_id = getattr(event, "chat_id", None)
        if target_ch_id is not None and chat_id == target_ch_id:
            return

        chat = await event.get_chat()
        sender = chat if not event.is_private else (await event.get_sender() or chat)
        if not sender or getattr(sender, "is_self", False):
            return

        source_id = _get_peer_id_safe(sender) or chat_id
        source_username = getattr(sender, "username", None)
        matched_entry = find_allowed_entry(
            album_cfg.get("allowed_users", []),
            user_id=source_id,
            username=source_username,
        )
        if not matched_entry and album_cfg.get("include_all_allowed", False):
            matched_entry = find_allowed_entry(
                cfg.get("allowed_users", []),
                user_id=source_id,
                username=source_username,
            )
        if not matched_entry:
            return

        if matched_entry.get("id") is None and source_id is not None:
            matched_entry["id"] = source_id
            if source_username:
                matched_entry["username"] = source_username
            persist_config(cfg)

        is_photo, is_video, is_video_note, _, _ = check_media_type(event.message)
        if not (is_photo or is_video or is_video_note):
            return

        media_key = get_message_media_key(event.message)
        if media_key in _forwarded_media_keys:
            return
        _forwarded_media_keys.append(media_key)

        asyncio.create_task(forward_to_album(client, event, sender, media_key=media_key))

    @client.on(events.NewMessage(incoming=True))
    async def on_new_message(event):
        await handle_incoming_album_media(event)

    @client.on(events.MessageEdited(incoming=True))
    async def on_edited_message(event):
        await handle_incoming_album_media(event)

    @client.on(events.NewMessage(outgoing=True))
    async def on_outgoing_message(event):
        global _self_id
        text = (event.raw_text or "").strip()
        if not text:
            return

        if _self_id is None:
            cached_self = getattr(getattr(client, "_mb_entity_cache", None), "self_id", None)
            _self_id = cached_self or (await client.get_me()).id
        is_saved = event.chat_id == _self_id

        is_cmd, raw_args = _parse_outgoing_command(text, event.is_private, is_saved)
        if not is_cmd:
            return

        subargs = raw_args.split(maxsplit=1)
        action = subargs[0].lower() if subargs else "menyu"
        subarg = subargs[1].strip() if len(subargs) > 1 else ""

        cfg = load_config(CONFIG_FILE, get_configured_target())
        album_cfg = cfg["album_settings"]
        album_allowed = album_cfg.setdefault("allowed_users", [])

        async def respond(msg_text: str, auto_delete: bool = True, delay: int = 4):
            await event.edit(msg_text)
            if auto_delete and not is_saved:
                await asyncio.sleep(delay)
                try:
                    await event.delete(revoke=True)
                except Exception:
                    pass

        if action in ("ruxsat", "start", "allow", "yoq", "qosh"):
            try:
                target_entity = await _resolve_command_target(client, event, subarg, is_saved)
            except Exception:
                await respond(f"❌ Chat/kanal topilmadi: `{subarg}`", delay=4)
                return

            if not target_entity or getattr(target_entity, "is_self", False):
                await respond(
                    "ℹ️ Chat/guruh ichida `agent ruxsat` deb yozing yoki Saved Messages'da `agent ruxsat @kanal` yuboring.",
                    delay=5,
                )
                return

            peer_id = _get_peer_id_safe(target_entity)
            if album_cfg.get("channel_id") and peer_id == album_cfg.get("channel_id"):
                await respond("⚠️ Maqsadli albom kanalining o'ziga ruxsat berib bo'lmaydi.", delay=4)
                return

            name = get_entity_display_name(target_entity)
            target_username = getattr(target_entity, "username", "") or ""
            existing = find_allowed_entry(album_allowed, user_id=peer_id, username=target_username)
            if existing:
                if existing.get("id") != peer_id and peer_id is not None:
                    existing["id"] = peer_id
                    existing["name"] = existing.get("name") or name
                    if target_username:
                        existing["username"] = target_username
                    persist_config(cfg)
                    await respond(
                        f"✅ **Ruxsat faollashtirildi!**\n📌 {name} dan video, rasm va krujoklar kanalga tezkor uzatiladi.",
                        delay=4,
                    )
                else:
                    await respond(f"ℹ️ **{name}** allaqachon ro'yxatda bor.", delay=4)
                return

            album_allowed.append({"id": peer_id, "name": name, "username": target_username})
            persist_config(cfg)
            await respond(
                f"✅ **Ruxsat berildi!**\n📌 {name} dan video, rasm va krujoklar kanalga tezkor uzatiladi.",
                delay=4,
            )

        elif action in ("stop", "toxtat", "to'xtat", "ochir", "o'chir"):
            try:
                target_entity = await _resolve_command_target(client, event, subarg, is_saved)
            except Exception:
                target_entity = None

            if not target_entity or getattr(target_entity, "is_self", False):
                if subarg:
                    parsed = parse_target_ref(subarg)
                    norm_arg = normalize_username(subarg)
                    new_allowed = [
                        u for u in album_allowed
                        if not matches_allowed_entry(
                            u,
                            user_id=parsed if isinstance(parsed, int) else None,
                            username=norm_arg,
                        )
                    ]
                    if len(new_allowed) != len(album_allowed):
                        album_cfg["allowed_users"] = new_allowed
                        persist_config(cfg)
                        await respond(f"🛑 **{subarg}** ro'yxatdan o'chirildi.", delay=4)
                        return
                await respond("ℹ️ Chatda `agent stop` yoki Saved Messages'da `agent stop @kanal` yozing.", delay=4)
                return

            name = get_entity_display_name(target_entity)
            peer_id = _get_peer_id_safe(target_entity)
            target_username = getattr(target_entity, "username", "") or ""
            new_allowed = [
                u for u in album_allowed
                if not matches_allowed_entry(u, user_id=peer_id, username=target_username)
            ]
            if len(new_allowed) == len(album_allowed):
                await respond(f"ℹ️ **{name}** ruxsat berilganlar ro'yxatida topilmadi.", delay=4)
            else:
                album_cfg["allowed_users"] = new_allowed
                persist_config(cfg)
                await respond(f"🛑 **Agent to'xtatildi!**\n📌 {name} dan media uzatish to'xtatildi.", delay=4)

        elif action in ("tarix", "history", "yukla"):
            mode, limit, target_str = _parse_history_args(subarg)
            if mode == "stop":
                if not _active_history_jobs:
                    await respond("ℹ️ Hozir ishlayotgan tarix ko'chirish jarayoni yo'q.", delay=4)
                    return
                count = len(_active_history_jobs)
                for job in list(_active_history_jobs.values()):
                    t = job.get("task")
                    if t and not t.done():
                        t.cancel()
                await respond(f"🛑 `{count}` ta tarix ko'chirish jarayoni to'xtatildi.", delay=5)
                return

            try:
                source_chat = await _resolve_command_target(client, event, target_str, is_saved)
            except Exception:
                await respond(f"❌ Manba chat/kanal topilmadi: `{target_str}`", delay=4)
                return

            if not source_chat or getattr(source_chat, "is_self", False):
                await respond(
                    "ℹ️ Chat ichida `agent tarix 50` yoki Saved Messages'da `agent tarix 50 @kanal` deb yozing.",
                    delay=6,
                )
                return

            source_id = _get_peer_id_safe(source_chat)
            if album_cfg.get("channel_id") and source_id == album_cfg.get("channel_id"):
                await respond("⚠️ Maqsadli kanalning o'zidan tarix ko'chirib bo'lmaydi.", delay=4)
                return

            if source_id in _active_history_jobs:
                await respond(f"⏳ **{get_entity_display_name(source_chat)}** tarixi allaqachon ko'chirilmoqda (`agent navbat` da ko'ring).", delay=5)
                return

            title = get_entity_display_name(source_chat)
            limit_desc = "barcha (cheksiz)" if limit is None else f"oxirgi `{limit}` ta"
            if is_saved:
                await event.edit(f"⏳ **{title}** dan {limit_desc} video qidirilmoqda...")
                status_msg = event
            else:
                status_msg = await client.send_message(
                    "me", f"⏳ **{title}** dan {limit_desc} video qidirilmoqda..."
                )
                await respond(f"📚 **{title}** tarixi ({limit_desc} video) boshlandi — hisobot Saved Messages'da.", delay=4)

            asyncio.create_task(_run_history_migration(client, source_chat, limit, saved_status_msg=status_msg))

        elif action in ("uzat", "saqla", "save", "forward"):
            reply_msg = await event.get_reply_message()
            if not reply_msg:
                await respond("ℹ️ Biror video yoki rasmga **reply** qilib `agent uzat` deb yozing.", delay=4)
                return
            is_photo, is_video, is_video_note, _, _ = check_media_type(reply_msg)
            if not (is_photo or is_video or is_video_note):
                await respond("ℹ️ Reply qilingan xabarda video, rasm yoki krujok topilmadi.", delay=4)
                return
            sender = await reply_msg.get_chat() or await reply_msg.get_sender()
            ok = await forward_to_album(client, reply_msg, sender)
            await respond(
                "✅ Kanalga uzatildi!" if ok else "❌ Kanalga uzatishda xatolik yuz berdi.",
                delay=4,
            )

        elif action in ("statistika", "stat", "stats"):
            if subarg.lower() in ("reset", "tozala", "nol"):
                from config_utils import _normalize_stats_dict

                cfg["stats"] = _normalize_stats_dict(None)
                persist_config(cfg)
                await respond("🧹 Statistika nolga tushirildi.", delay=4)
                return
            await respond(format_stats_report(cfg), delay=15)

        elif action in ("navbat", "queue"):
            await respond(format_queue_report(), delay=12)

        elif action in ("kanal", "channel"):
            if not subarg:
                ch_id = album_cfg.get("channel_id") or album_cfg.get("channel_ref") or "belgilanmagan"
                await respond(f"ℹ️ Hozirgi kanal: `{ch_id}`\nO'zgartirish: `agent kanal <ID yoki havola>`", delay=6)
                return
            try:
                entity = await resolve_album_target(client, subarg, force_refresh=True)
                resolved_id = _get_peer_id_safe(entity)
                warn = ""
                if not _can_post_to_target(entity):
                    warn = (
                        "\n\n⚠️ **Diqqat:** Agent ulangan akkaunt bu kanalda **Admin** emas (post joylash huquqi yo'q). "
                        "Videolar o'tishi uchun kanalda Admin qiling!"
                    )
                await respond(
                    f"✅ Kanal yangilandi: **{get_entity_display_name(entity)}** (`{resolved_id}`){warn}",
                    delay=8,
                )
            except Exception as e:
                await respond(f"❌ Kanalni ulashda xatolik: {e}", delay=6)

        elif action in ("yoqish", "on"):
            album_cfg["enabled"] = True
            persist_config(cfg)
            await respond("🟢 **Media uzatish yoqildi!**", delay=4)

        elif action in ("ochirish", "off"):
            album_cfg["enabled"] = False
            persist_config(cfg)
            await respond("🔴 **Media uzatish vaqtincha o'chirildi.**", delay=4)

        elif action in ("holat", "status", "info"):
            ch_id = album_cfg.get("channel_id") or album_cfg.get("channel_ref") or "belgilanmagan"
            if not is_saved:
                target_chat = await event.get_chat()
                name = get_entity_display_name(target_chat)
                entry = find_allowed_entry(
                    album_allowed,
                    user_id=_get_peer_id_safe(target_chat),
                    username=getattr(target_chat, "username", None),
                )
                st = "🟢 Ruxsat berilgan" if entry else "🔴 Ruxsat yo'q"
                await respond(f"ℹ️ **{name}** holati: {st}\nKanal: `{ch_id}`", delay=4)
            else:
                status_str = "🟢 Yoniq" if album_cfg.get("enabled", True) else "🔴 O'chiq"
                await respond(
                    f"ℹ️ Agent holati: {status_str} ({len(album_allowed)} ta manba)\nKanal: `{ch_id}`",
                    delay=6,
                )

        elif action in ("jadval", "royxat", "ro'yxat", "list"):
            status_str = "🟢 Yoniq" if album_cfg.get("enabled", True) else "🔴 O'chiq"
            ch_id = album_cfg.get("channel_id") or album_cfg.get("channel_ref") or "belgilanmagan"
            msg = f"📊 **USERBOT AGENT 2 — Ruxsat berilgan manbalar:**\n• Holat: {status_str} | Kanal: `{ch_id}`\n\n"
            if not album_allowed:
                msg += "Hozircha hech kimga ruxsat berilmagan."
            else:
                for idx, u in enumerate(album_allowed, 1):
                    uname = f"@{u['username']}" if u.get("username") else "yo'q"
                    uid = u.get("id") if u.get("id") is not None else "avto-aniqlanadi"
                    msg += f"{idx}. **{u.get('name', 'Noma`lum')}** ({uname}) — `{uid}`\n"
                msg += f"\nJami: {len(album_allowed)} ta manba (kontakt/bot/kanal/guruh)"
            await respond(msg, delay=12)

        else:
            menu_msg = (
                "📱 **USERBOT AGENT 2 — BUYRUQLAR:**\n\n"
                "• `agent ruxsat` — Chat/bot/guruh/kanalga ruxsat berish (Saved'da: `agent ruxsat @kanal`)\n"
                "• `agent stop` — Manbadan uzatishni to'xtatish\n"
                "• `agent tarix 1000` / `agent tarix cheksiz` — Avvalgi barcha videolarni ko'chirish (`agent tarix stop` to'xtatadi)\n"
                "• `agent uzat` — Reply qilingan video/rasmni darhol kanalga uzatish\n"
                "• `agent statistika` — Bugungi va umumiy statistika (`reset` tozalaydi)\n"
                "• `agent navbat` — Hozir yuklanayotgan videolar va tezlik\n"
                "• `agent holat` | `agent jadval` — Holat va ruxsatlar ro'yxati\n"
                "• `agent kanal <ID|havola>` — Maqsadli kanalni almashtirish\n"
                "• `agent on` / `agent off` — Uzatishni yoqish/o'chirish\n"
                "📌 Video, Krujok va Rasm uzatiladi (shaxsiy, bot, guruh va kanallardan)."
            )
            await respond(menu_msg, delay=12)


async def keep_alive_loop():
    """Render bepul servisi uxlab qolmasligi uchun har 10 daqiqada /health ga ping yuboradi."""
    render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    if not render_url:
        logger.info("RENDER_EXTERNAL_URL yo'q — ichki keep-alive o'chirildi.")
        return

    ping_url = render_url.rstrip("/") + "/health"
    logger.info(f"Keep-alive yoqildi: har 10 daqiqada {ping_url} ga ping.")
    while True:
        await asyncio.sleep(10 * 60)
        try:
            req = urllib.request.Request(ping_url, headers={"User-Agent": "KeepAlive/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                logger.info(f"Keep-alive ping OK: {resp.status}")
        except Exception as e:
            logger.warning(f"Keep-alive ping xatosi (servis yiqilmaydi): {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _client, _self_id
    _client = create_client()
    register_handlers(_client)
    logger.info("🚀 Telethon Userbot Agent 2 ulanmoqda...")
    await _client.start()
    me = await _client.get_me()
    _self_id = me.id
    logger.info(f"✅ Telethon ulandi: {get_entity_display_name(me)} (id={me.id})")
    await preload_album_entities(_client)

    keepalive_task = asyncio.create_task(keep_alive_loop())
    try:
        yield
    finally:
        keepalive_task.cancel()
        for job in list(_active_history_jobs.values()):
            t = job.get("task")
            if t and not t.done():
                t.cancel()
        if _render_sync_task and not _render_sync_task.done():
            _render_sync_task.cancel()
        if _sender_pool is not None:
            await _sender_pool.close_all()
        logger.info("🛑 Telethon uzilmoqda...")
        if _client is not None:
            await _client.disconnect()


app = FastAPI(title="Userbot Agent 2", lifespan=lifespan)


@app.get("/")
async def root():
    return {
        "status": "online",
        "telethon_connected": bool(_client and _client.is_connected()),
    }


@app.api_route("/health", methods=["GET", "HEAD"])
async def health(request: Request):
    return JSONResponse(
        content={
            "status": "ok",
            "telethon_connected": bool(_client and _client.is_connected()),
        }
    )


if __name__ == "__main__":
    load_dotenv_file(ENV_FILE)
    port = int(os.environ.get("PORT", 10000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, log_level="info")
