"""Telegram StringSession yaratish va maqsadli kanalni tekshirish yordamchisi."""

import argparse
import asyncio
import getpass
import json
import os
import sys

from telethon import TelegramClient, errors, utils
from telethon.sessions import StringSession

from config_utils import load_config, load_dotenv_file, save_config, upsert_env_var
from main import (
    CONFIG_FILE,
    ENV_FILE,
    SESSION_SECRET_FILE,
    get_configured_target,
    get_entity_display_name,
    get_telegram_credentials,
    resolve_album_target,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PENDING_AUTH_FILE = os.path.join(BASE_DIR, ".pending_auth.json")


def _save_session_artifacts(session_str: str) -> None:
    """StringSession ni session_secret.txt va .env fayllariga xavfsiz saqlaydi."""
    with open(SESSION_SECRET_FILE, "w", encoding="utf-8") as f:
        f.write(session_str)
    try:
        os.chmod(SESSION_SECRET_FILE, 0o600)
    except OSError:
        pass
    upsert_env_var(ENV_FILE, "TELEGRAM_STRING_SESSION", session_str)


async def _verify_target_channel(client: TelegramClient) -> None:
    """Kanal havolasi yoki ID ni ulanib tekshiradi va numeric ID ni keshlaydi."""
    target = get_configured_target()
    if not target:
        print("ℹ️ ALBUM_TARGET .env da ko'rsatilmagan, kanal tekshiruvi o'tkazib yuborildi.")
        return

    try:
        entity = await resolve_album_target(client, target)
        peer_id = utils.get_peer_id(entity) if not isinstance(entity, int) else entity
        name = get_entity_display_name(entity) if not isinstance(entity, int) else str(entity)
        cfg = load_config(CONFIG_FILE, target)
        cfg["album_settings"]["channel_id"] = peer_id
        save_config(CONFIG_FILE, cfg)
        upsert_env_var(ENV_FILE, "ALBUM_CHANNEL_ID", str(peer_id))
        print(f"🎯 Kanal ulandi: {name} (ID: {peer_id})")
    except Exception as exc:
        print(f"⚠️ Kanalni ulashda xatolik: {exc}")


async def interactive_login(print_session: bool = False) -> int:
    """Terminalda telefon raqam va kod so'rab yangi StringSession yaratadi."""
    load_dotenv_file(ENV_FILE)
    api_id, api_hash = get_telegram_credentials()

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            phone = input("📱 Telegram telefon raqamingiz (+998...): ").strip()
            sent = await client.send_code_request(phone)
            code = input("🔑 Telegram'ga kelgan kodni kiriting: ").strip()
            try:
                await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
            except errors.SessionPasswordNeededError:
                pw = getpass.getpass("🔒 Ikki bosqichli parol (2FA) ni kiriting: ")
                await client.sign_in(password=pw)

        me = await client.get_me()
        session_str = client.session.save()
        _save_session_artifacts(session_str)
        print(f"✅ Muvaffaqiyatli kirdi: {get_entity_display_name(me)} (id={me.id})")
        await _verify_target_channel(client)
        print(f"💾 Sessiya saqlandi: {SESSION_SECRET_FILE} va .env")
        if print_session:
            print(f"STRING_SESSION={session_str}")
        return 0
    finally:
        await client.disconnect()


async def send_code_step(phone: str) -> int:
    """Ikki bosqichli loginning 1-qadami: SMS/Telegram kod so'raydi."""
    load_dotenv_file(ENV_FILE)
    api_id, api_hash = get_telegram_credentials()
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
        payload = {
            "phone": phone,
            "phone_code_hash": sent.phone_code_hash,
            "temp_session": client.session.save(),
        }
        with open(PENDING_AUTH_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        try:
            os.chmod(PENDING_AUTH_FILE, 0o600)
        except OSError:
            pass
        print(f"📩 Tasdiqlash kodi yuborildi: {phone}")
        return 0
    finally:
        await client.disconnect()


async def sign_in_step(code: str, password: str = "") -> int:
    """Ikki bosqichli loginning 2-qadami: kod (va kerak bo'lsa 2FA parol) bilan kiradi."""
    load_dotenv_file(ENV_FILE)
    api_id, api_hash = get_telegram_credentials()
    if not os.path.exists(PENDING_AUTH_FILE):
        print("❌ Avval --send-code <telefon> orqali kod so'rang.", file=sys.stderr)
        return 1

    with open(PENDING_AUTH_FILE, "r", encoding="utf-8") as f:
        pending = json.load(f)

    client = TelegramClient(StringSession(pending["temp_session"]), api_id, api_hash)
    await client.connect()
    try:
        try:
            await client.sign_in(
                phone=pending["phone"],
                code=code.strip(),
                phone_code_hash=pending["phone_code_hash"],
            )
        except errors.SessionPasswordNeededError:
            if not password:
                print("🔒 2FA_REQUIRED: Ikki bosqichli parol talab qilinadi.", file=sys.stderr)
                return 2
            await client.sign_in(password=password)

        me = await client.get_me()
        session_str = client.session.save()
        _save_session_artifacts(session_str)
        try:
            os.remove(PENDING_AUTH_FILE)
        except OSError:
            pass
        print(f"✅ Muvaffaqiyatli kirdi: {get_entity_display_name(me)} (id={me.id})")
        await _verify_target_channel(client)
        print(f"💾 Sessiya saqlandi: {SESSION_SECRET_FILE} va .env")
        return 0
    finally:
        await client.disconnect()


def main():
    parser = argparse.ArgumentParser(description="Userbot Agent 2 StringSession yaratuvchi")
    parser.add_argument("--send-code", help="Telefon raqamga Telegram tasdiqlash kodini yuborish")
    parser.add_argument("--code", help="Telegram'dan kelgan tasdiqlash kodi")
    parser.add_argument("--password", default="", help="Ixtiyoriy 2FA paroli")
    parser.add_argument("--print-session", action="store_true", help="Sessiyani ekranga chiqarish")
    args = parser.parse_args()

    if args.send_code:
        raise SystemExit(asyncio.run(send_code_step(args.send_code)))
    if args.code:
        raise SystemExit(asyncio.run(sign_in_step(args.code, args.password)))
    raise SystemExit(asyncio.run(interactive_login(print_session=args.print_session)))


if __name__ == "__main__":
    main()
