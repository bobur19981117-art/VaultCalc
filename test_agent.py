"""Userbot Agent 2 uchun lokal birlik testlari (tarmoq va sirli kalitlarsiz)."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    auth as auth_types,
)

from config_utils import (
    extract_invite_hash,
    find_allowed_entry,
    load_config,
    load_dotenv_file,
    matches_allowed_entry,
    parse_target_ref,
    upsert_env_var,
)
from generate_session import _render_ascii_qr, describe_sent_code_type
from main import _parse_outgoing_command, check_media_type, get_message_media_key, health, root


class TestConfigAndTargetParsing(unittest.TestCase):
    def test_invite_hash_and_target_ref_parsing(self):
        self.assertEqual(
            extract_invite_hash("https://t.me/+AbCdEf123_456"),
            "AbCdEf123_456",
        )
        self.assertEqual(
            extract_invite_hash("t.me/joinchat/XYZ987"),
            "XYZ987",
        )
        self.assertIsNone(extract_invite_hash("https://t.me/public_channel"))
        self.assertEqual(parse_target_ref("-1001234567890"), -1001234567890)
        self.assertEqual(parse_target_ref("https://t.me/my_channel"), "@my_channel")
        self.assertEqual(
            parse_target_ref("https://t.me/+AbCdEf123_456"),
            "https://t.me/+AbCdEf123_456",
        )

    def test_allowed_entry_matching(self):
        entries = [
            {"id": 111, "name": "User One", "username": "UserOne"},
            {"id": None, "name": "Movie Bot", "username": "Kinomankubot"},
        ]
        self.assertIsNotNone(find_allowed_entry(entries, user_id=111))
        self.assertIsNotNone(find_allowed_entry(entries, username="@userone"))
        self.assertIsNotNone(find_allowed_entry(entries, username="kinomankubot"))
        self.assertFalse(matches_allowed_entry(entries[0], user_id=222, username="other"))

    def test_dotenv_and_config_loading(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = os.path.join(tmpdir, ".env")
            upsert_env_var(env_path, "TEST_AGENT_KEY", "val1")
            upsert_env_var(env_path, "TEST_AGENT_KEY", "val2")
            os.environ.pop("TEST_AGENT_KEY", None)
            load_dotenv_file(env_path)
            self.assertEqual(os.environ.get("TEST_AGENT_KEY"), "val2")

            cfg_path = os.path.join(tmpdir, "allowed_contacts.json")
            os.environ["ALLOWED_CONTACTS_JSON"] = json.dumps(
                [{"id": 42, "name": "Test", "username": "tester"}]
            )
            cfg = load_config(cfg_path, "-100999888777")
            self.assertEqual(cfg["album_settings"]["channel_id"], -100999888777)
            self.assertEqual(cfg["album_settings"]["allowed_users"][0]["id"], 42)
            os.environ.pop("ALLOWED_CONTACTS_JSON", None)


class TestMediaAndCommandParsing(unittest.TestCase):
    def test_media_detection_rules(self):
        photo_msg = SimpleNamespace(
            photo=True, video=False, video_note=False, voice=False, audio=False, gif=False,
            media=SimpleNamespace(ttl_seconds=10, document=None),
        )
        self.assertEqual(check_media_type(photo_msg), (True, False, False, True, 10))

        krujok_msg = SimpleNamespace(
            photo=False, video=False, video_note=True, voice=False, audio=False, gif=False,
            media=SimpleNamespace(
                ttl_seconds=None,
                document=SimpleNamespace(
                    mime_type="video/mp4",
                    attributes=[DocumentAttributeVideo(duration=5, w=360, h=360, round_message=True)],
                ),
            ),
        )
        self.assertEqual(check_media_type(krujok_msg), (False, False, True, False, None))

        doc_video_msg = SimpleNamespace(
            photo=False, video=False, video_note=False, voice=False, audio=False, gif=False,
            media=SimpleNamespace(
                ttl_seconds=None,
                document=SimpleNamespace(
                    mime_type="application/octet-stream",
                    attributes=[DocumentAttributeFilename(file_name="clip.MKV")],
                ),
            ),
        )
        self.assertEqual(check_media_type(doc_video_msg), (False, True, False, False, None))

        sticker_msg = SimpleNamespace(
            photo=False, video=False, video_note=False, voice=False, audio=False, gif=False,
            media=SimpleNamespace(
                ttl_seconds=None,
                document=SimpleNamespace(
                    mime_type="video/webm",
                    attributes=[
                        DocumentAttributeSticker(alt="😀", stickerset=None),
                        DocumentAttributeVideo(duration=2, w=512, h=512),
                    ],
                ),
            ),
        )
        self.assertEqual(check_media_type(sticker_msg), (False, False, False, False, None))

        gif_msg = SimpleNamespace(
            photo=False, video=False, video_note=False, voice=False, audio=False, gif=True,
            media=SimpleNamespace(
                ttl_seconds=None,
                document=SimpleNamespace(
                    mime_type="video/mp4",
                    attributes=[DocumentAttributeAnimated()],
                ),
            ),
        )
        self.assertEqual(check_media_type(gif_msg), (False, False, False, False, None))

        voice_msg = SimpleNamespace(
            photo=False, video=False, video_note=False, voice=True, audio=False, gif=False,
            media=SimpleNamespace(ttl_seconds=None, document=None),
        )
        self.assertEqual(check_media_type(voice_msg), (False, False, False, False, None))

    def test_message_media_key(self):
        msg = SimpleNamespace(
            chat_id=123,
            id=456,
            media=SimpleNamespace(document=SimpleNamespace(id=789), photo=None),
        )
        self.assertEqual(get_message_media_key(msg), (123, 456, ("doc", 789)))

    def test_outgoing_command_parser(self):
        self.assertEqual(_parse_outgoing_command("agent ruxsat", True, False), (True, "ruxsat"))
        self.assertEqual(_parse_outgoing_command("agent stop @bot", False, True), (True, "stop @bot"))
        self.assertEqual(_parse_outgoing_command("!allow @user", False, True), (True, "ruxsat @user"))
        self.assertEqual(_parse_outgoing_command("!agent", False, True), (True, "menyu"))
        self.assertEqual(_parse_outgoing_command("!uzat", False, True), (True, "uzat"))
        self.assertEqual(_parse_outgoing_command("!kanal -100123", False, True), (True, "kanal -100123"))
        self.assertEqual(_parse_outgoing_command("!holat", True, False), (True, "holat"))
        self.assertEqual(_parse_outgoing_command("ruxsat", True, False), (True, "ruxsat"))
        self.assertEqual(_parse_outgoing_command("ruxsat", True, True), (False, ""))
        self.assertEqual(_parse_outgoing_command("salom do'stim", True, False), (False, ""))

    def test_health_and_root_handlers(self):
        import asyncio
        from fastapi.requests import Request

        root_res = asyncio.run(root())
        self.assertEqual(root_res["status"], "online")
        self.assertIn("telethon_connected", root_res)

        scope = {"type": "http", "method": "HEAD", "path": "/health", "headers": []}
        req = Request(scope)
        health_res = asyncio.run(health(req))
        self.assertEqual(health_res.status_code, 200)
        self.assertEqual(json.loads(health_res.body.decode("utf-8"))["status"], "ok")

    def test_session_helper_formatting(self):
        app_msg = describe_sent_code_type(auth_types.SentCodeTypeApp(length=5))
        self.assertIn("Telegram", app_msg)
        sms_msg = describe_sent_code_type(auth_types.SentCodeTypeSms(length=5))
        self.assertIn("SMS", sms_msg)
        qr_art = _render_ascii_qr("tg://login?token=test_token_123")
        self.assertTrue(len(qr_art.splitlines()) >= 5)


if __name__ == "__main__":
    unittest.main()
