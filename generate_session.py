"""Telegram StringSession yaratish (QR kod va Telefon/Kod) va kanalni tekshirish yordamchisi."""

import argparse
import asyncio
import getpass
import json
import os
import sys

import qrcode
from telethon import TelegramClient, errors, functions, utils
from telethon.sessions import StringSession

from config_utils import load_config, load_dotenv_file, save_config, upsert_env_var
from main import (
    CONFIG_FILE,
    DEVICE_KWARGS,
    ENV_FILE,
    SESSION_SECRET_FILE,
    get_configured_target,
    get_entity_display_name,
    get_telegram_credentials,
    resolve_album_target,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PENDING_AUTH_FILE = os.path.join(BASE_DIR, ".pending_auth.json")


def describe_sent_code_type(sent_type) -> str:
    """Telegram yuborgan tasdiqlash kodi turini tushunarli o'zbekcha matnga o'giradi."""
    name = getattr(type(sent_type), "__name__", str(sent_type))
    mapping = {
        "SentCodeTypeApp": (
            "📱 Telegram ilovasi ichidagi rasmiy 'Telegram' chatiga yuborildi (SMS emas!). "
            "Shu raqam ochiq turgan Telegram ilovasini tekshiring."
        ),
        "SentCodeTypeSms": "💬 Oddiy SMS orqali telefon raqamingizga yuborildi.",
        "SentCodeTypeCall": "📞 Telefon qo'ng'irog'i orqali aytiladi.",
        "SentCodeTypeFlashCall": "📞 Kiruvchi qo'ng'iroq raqamining oxirgi raqamlari orqali.",
        "SentCodeTypeMissedCall": "📞 O'tkazib yuborilgan qo'ng'iroq raqami orqali.",
        "SentCodeTypeEmailCode": "📧 Bog'langan email manzilga yuborildi.",
        "SentCodeTypeSetUpEmailRequired": "⚠️ Telegram login uchun avval email tasdiqlash talab qilmoqda.",
        "SentCodeTypeFragmentSms": "💎 Fragment/anonim raqam xabariga yuborildi.",
    }
    return mapping.get(name, f"ℹ️ Yuborish turi: {name}")


def _render_ascii_qr(url: str) -> str:
    """Terminalda ko'rinadigan ixcham ASCII QR kod tayyorlaydi."""
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    lines = []
    matrix = qr.get_matrix()
    for r in range(0, len(matrix), 2):
        top = matrix[r]
        bottom = matrix[r + 1] if r + 1 < len(matrix) else [False] * len(top)
        row_chars = []
        for t, b in zip(top, bottom):
            if t and b:
                row_chars.append("█")
            elif t and not b:
                row_chars.append("▀")
            elif not t and b:
                row_chars.append("▄")
            else:
                row_chars.append(" ")
        lines.append("".join(row_chars))
    return "\n".join(lines)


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


async def _finalize_login(client: TelegramClient, print_session: bool = False) -> int:
    """Avtorizatsiyadan keyin sessiyani saqlaydi va kanalni tekshiradi."""
    me = await client.get_me()
    session_str = client.session.save()
    _save_session_artifacts(session_str)
    print(f"✅ Muvaffaqiyatli kirdi: {get_entity_display_name(me)} (id={me.id})")
    await _verify_target_channel(client)
    print(f"💾 Sessiya saqlandi: {SESSION_SECRET_FILE} va .env")
    if print_session:
        print(f"STRING_SESSION={session_str}")
    return 0


async def qr_login_flow(print_session: bool = False) -> int:
    """Telegram QR kod orqali (SMS/kodsiz) ulanish."""
    load_dotenv_file(ENV_FILE)
    api_id, api_hash = get_telegram_credentials()

    client = TelegramClient(StringSession(), api_id, api_hash, **DEVICE_KWARGS)
    await client.connect()
    try:
        if await client.is_user_authorized():
            return await _finalize_login(client, print_session=print_session)

        print("\n📷 QR KOD ORQALI KIRISH (SMS/Kod shart emas):")
        print("1. Kerakli Telegram akkauntda: Sozlamalar -> Qurilmalar -> Qurilma ulash")
        print("2. Pastdagi QR kodni skanerlang:\n")

        for attempt in range(4):
            qr_login = await client.qr_login()
            print(_render_ascii_qr(qr_login.url))
            print(f"\n🔗 Yoki havola (30s amal qiladi, urinish {attempt + 1}/4): {qr_login.url}")
            try:
                await qr_login.wait(timeout=30)
                return await _finalize_login(client, print_session=print_session)
            except asyncio.TimeoutError:
                print("\n⏳ QR kod vaqti tugadi, yangisi chiqarilmoqda...\n")
            except errors.SessionPasswordNeededError:
                pw = getpass.getpass("🔒 Ikki bosqichli parol (2FA) ni kiriting: ")
                await client.sign_in(password=pw)
                return await _finalize_login(client, print_session=print_session)

        print("❌ QR kod orqali ulanish vaqti tugadi.")
        return 1
    finally:
        await client.disconnect()


async def phone_login_flow(print_session: bool = False) -> int:
    """Telefon raqami, batafsil kod diagnostikasi va qayta yuborish bilan kirish."""
    load_dotenv_file(ENV_FILE)
    api_id, api_hash = get_telegram_credentials()

    client = TelegramClient(StringSession(), api_id, api_hash, **DEVICE_KWARGS)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            phone = input("📱 Telegram telefon raqamingiz (+7... / +998...): ").strip().replace(" ", "")
            try:
                sent = await client.send_code_request(phone)
            except errors.FloodWaitError as e:
                print(f"⏳ Telegram vaqtincha cheklov qo'ydi: {e.seconds} soniya kuting (--qr usulini sinang).")
                return 1
            except errors.PhoneNumberInvalidError:
                print("❌ Telefon raqami noto'g'ri formatda.")
                return 1

            print(describe_sent_code_type(sent.type))
            if getattr(sent, "next_type", None):
                print(
                    f"↪️ Keyingi zaxira usul: {getattr(type(sent.next_type), '__name__', sent.next_type)} "
                    "(qayta yuborish uchun 'r' yozing)"
                )

            while True:
                raw_code = input("🔑 Kodni kiriting (yoki qayta yuborish uchun 'r'): ").strip()
                if raw_code.lower() in ("r", "resend", "qayta", "sms"):
                    try:
                        sent = await client(functions.auth.ResendCodeRequest(phone, sent.phone_code_hash))
                        print("🔄 Qayta so'rov yuborildi:", describe_sent_code_type(sent.type))
                    except errors.FloodWaitError as e:
                        print(f"⏳ {e.seconds} soniya kutish kerak.")
                    except Exception as e:
                        print(f"⚠️ Qayta yuborib bo'lmadi: {e}")
                        print("💡 Maslahat: Bu raqam avval rasmiy Telegram ilovasida ochilgan bo'lishi kerak, yoki '--qr' bilan kiring.")
                    continue

                code = raw_code.replace(" ", "")
                if not code:
                    continue
                try:
                    await client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
                    break
                except errors.PhoneCodeInvalidError:
                    print("❌ Kod noto'g'ri, qayta tekshirib kiriting.")
                except errors.PhoneCodeExpiredError:
                    print("⌛ Kod eskirgan. Qayta yuborish uchun 'r' bosing.")
                except errors.SessionPasswordNeededError:
                    pw = getpass.getpass("🔒 Ikki bosqichli parol (2FA) ni kiriting: ")
                    await client.sign_in(password=pw)
                    break

        return await _finalize_login(client, print_session=print_session)
    finally:
        await client.disconnect()


async def interactive_menu(print_session: bool = False) -> int:
    """Foydalanuvchiga QR yoki Telefon orqali kirishni tanlash imkonini beradi."""
    print("\n🔐 USERBOT AGENT 2 — TELEGRAM SESSIYA YARATISH")
    print("1) 📷 QR kod orqali kirish (Tavsiya: SMS kelmasa shu usul ishlaydi)")
    print("2) 📱 Telefon raqami va kod orqali kirish")
    choice = input("Tanlang [1/2] (standart 1): ").strip()
    if choice == "2":
        return await phone_login_flow(print_session=print_session)
    return await qr_login_flow(print_session=print_session)


async def send_code_step(phone: str) -> int:
    """Ikki bosqichli loginning 1-qadami: SMS/Telegram kod so'raydi."""
    load_dotenv_file(ENV_FILE)
    api_id, api_hash = get_telegram_credentials()
    client = TelegramClient(StringSession(), api_id, api_hash, **DEVICE_KWARGS)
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
        print(describe_sent_code_type(sent.type))
        return 0
    finally:
        await client.disconnect()


async def finish_2fa_step(password: str = "") -> int:
    """Kod tasdiqlangandan keyin faqat 2FA parol bilan loginni yakunlaydi."""
    load_dotenv_file(ENV_FILE)
    api_id, api_hash = get_telegram_credentials()
    if not os.path.exists(PENDING_AUTH_FILE):
        print("❌ Kutilayotgan login sessiyasi topilmadi.", file=sys.stderr)
        return 1

    with open(PENDING_AUTH_FILE, "r", encoding="utf-8") as f:
        pending = json.load(f)

    if not password:
        password = getpass.getpass("🔒 Ikki bosqichli parol (2FA) ni kiriting: ")

    client = TelegramClient(StringSession(pending["temp_session"]), api_id, api_hash, **DEVICE_KWARGS)
    await client.connect()
    try:
        await client.sign_in(password=password)
        try:
            os.remove(PENDING_AUTH_FILE)
        except OSError:
            pass
        return await _finalize_login(client)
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

    client = TelegramClient(StringSession(pending["temp_session"]), api_id, api_hash, **DEVICE_KWARGS)
    await client.connect()
    try:
        try:
            await client.sign_in(
                phone=pending["phone"],
                code=code.strip(),
                phone_code_hash=pending["phone_code_hash"],
            )
        except errors.SessionPasswordNeededError:
            if not password and sys.stdin and sys.stdin.isatty():
                password = getpass.getpass("🔒 Ikki bosqichli parol (2FA) ni kiriting: ")
            if not password:
                print("🔒 2FA_REQUIRED: Ikki bosqichli parol talab qilinadi.", file=sys.stderr)
                return 2
            await client.sign_in(password=password)

        try:
            os.remove(PENDING_AUTH_FILE)
        except OSError:
            pass
        return await _finalize_login(client)
    finally:
        await client.disconnect()


def main():
    parser = argparse.ArgumentParser(description="Userbot Agent 2 StringSession yaratuvchi")
    parser.add_argument("--qr", action="store_true", help="QR kod orqali kirish (SMS shart emas)")
    parser.add_argument("--phone", action="store_true", help="Telefon raqami va kod orqali kirish")
    parser.add_argument("--send-code", help="Telefon raqamga Telegram tasdiqlash kodini yuborish")
    parser.add_argument("--code", help="Telegram'dan kelgan tasdiqlash kodi")
    parser.add_argument("--finish-2fa", action="store_true", help="Tasdiqlangan koddan keyin 2FA parol bilan kirish")
    parser.add_argument("--password", default="", help="Ixtiyoriy 2FA paroli")
    parser.add_argument("--print-session", action="store_true", help="Sessiyani ekranga chiqarish")
    args = parser.parse_args()

    if args.send_code:
        raise SystemExit(asyncio.run(send_code_step(args.send_code)))
    if args.finish_2fa:
        raise SystemExit(asyncio.run(finish_2fa_step(args.password)))
    if args.code:
        raise SystemExit(asyncio.run(sign_in_step(args.code, args.password)))
    if args.qr:
        raise SystemExit(asyncio.run(qr_login_flow(print_session=args.print_session)))
    if args.phone:
        raise SystemExit(asyncio.run(phone_login_flow(print_session=args.print_session)))
    raise SystemExit(asyncio.run(interactive_menu(print_session=args.print_session)))


if __name__ == "__main__":
    main()
