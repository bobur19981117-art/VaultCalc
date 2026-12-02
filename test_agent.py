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
    clear_config_cache,
    default_config,
    extract_invite_hash,
    find_allowed_entry,
    format_bytes,
    load_config,
    load_dotenv_file,
    matches_allowed_entry,
    parse_target_ref,
    record_transfer_stat,
    save_config,
    upsert_env_var,
)
from generate_session import _render_ascii_qr, describe_sent_code_type
from main import (
    TargetWriteForbiddenError,
    _active_history_jobs,
    _active_transfers,
    _call_with_flood_wait,
    _can_post_to_target,
    _forwarded_media_keys,
    _get_peer_id_safe,
    _is_forward_restricted_error,
    _is_write_forbidden_error,
    _last_transfers,
    _parse_history_args,
    _parse_outgoing_command,
    _run_history_migration,
    _stream_protected_document,
    check_media_type,
    format_queue_report,
    format_stats_report,
    forward_to_album,
    get_message_media_key,
    health,
    root,
)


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
            clear_config_cache(cfg_path)
            os.environ["ALLOWED_CONTACTS_JSON"] = json.dumps(
                [{"id": 42, "name": "Test", "username": "tester"}]
            )
            cfg = load_config(cfg_path, "-100999888777")
            self.assertEqual(cfg["album_settings"]["channel_id"], -100999888777)
            self.assertEqual(cfg["album_settings"]["allowed_users"][0]["id"], 42)
            cfg["album_settings"]["enabled"] = False
            save_config(cfg_path, cfg)
            self.assertFalse(load_config(cfg_path)["album_settings"]["enabled"])
            clear_config_cache(cfg_path)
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

    def test_forward_restricted_detection_and_streaming_pipeline(self):
        import asyncio
        import hashlib
        from unittest.mock import patch
        from telethon import errors, functions, types

        self.assertTrue(_is_forward_restricted_error(Exception("You can't forward messages from a protected chat")))
        self.assertTrue(_is_forward_restricted_error(errors.ChatForwardsRestrictedError(request=None)))
        self.assertFalse(_is_forward_restricted_error(Exception("random error")))

        payload = b"0123456789ABCDEF" * 125000  # 2 MB -> ko'p qismli parallel oqim + tartibli MD5 testi
        expected_md5 = hashlib.md5(payload).hexdigest()
        uploaded_parts = {}
        sent_files = []

        class FakeClient:
            def __init__(self):
                self.session = SimpleNamespace(dc_id=2)
                self._sender = object()

            async def _call(self, sender, req):
                if isinstance(req, functions.upload.GetFileRequest):
                    chunk = payload[req.offset : req.offset + req.limit]
                    return SimpleNamespace(bytes=chunk)
                if isinstance(req, functions.upload.SaveFilePartRequest):
                    uploaded_parts[req.file_part] = req.bytes
                    return True
                raise AssertionError(f"Unexpected req: {req}")

            async def send_file(self, target, file_obj, **kwargs):
                sent_files.append((target, file_obj, kwargs))

        class FakePool:
            def __init__(self, client):
                self.client = client

            async def get_senders(self, dc_id, count=3):
                return ["s1", "s2"]

        fake_doc = types.Document(
            id=555,
            access_hash=777,
            file_reference=b"ref",
            date=0,
            dc_id=2,
            size=len(payload),
            mime_type="video/mp4",
            thumbs=[],
            attributes=[DocumentAttributeFilename("demo.mp4")],
        )
        fake_msg = SimpleNamespace(id=10, chat_id=20, media=SimpleNamespace(document=fake_doc))

        with tempfile.TemporaryDirectory() as tmpdir, patch("main._get_sender_pool", side_effect=FakePool):
            ok = asyncio.run(
                _stream_protected_document(FakeClient(), -100123, fake_msg, tmpdir, True, False)
            )
        self.assertTrue(ok)
        self.assertEqual(len(sent_files), 1)
        input_file = sent_files[0][1]
        self.assertIsInstance(input_file, types.InputFile)
        self.assertEqual(input_file.md5_checksum, expected_md5)
        reconstructed = b"".join(uploaded_parts[i] for i in sorted(uploaded_parts))
        self.assertEqual(reconstructed, payload)

        # Abort holatida (FileCdnRedirect) queue deadlock qilmasligini tekshirish
        class CdnFakeClient(FakeClient):
            async def _call(self, sender, req):
                if isinstance(req, functions.upload.GetFileRequest):
                    return types.upload.FileCdnRedirect(
                        dc_id=2, file_token=b"tok", encryption_key=b"k" * 32, encryption_iv=b"i" * 16, file_hashes=[]
                    )
                return True

        with tempfile.TemporaryDirectory() as tmpdir, patch("main._get_sender_pool", side_effect=FakePool):
            cdn_ok = asyncio.run(
                _stream_protected_document(CdnFakeClient(), -100123, fake_msg, tmpdir, True, False)
            )
        self.assertFalse(cdn_ok)

    def test_history_args_stats_queue_and_peer_ids(self):
        import time
        from datetime import datetime, timezone, timedelta
        from telethon import types

        self.assertEqual(_parse_history_args("50 @TarjimaHD"), ("run", 50, "@TarjimaHD"))
        self.assertEqual(_parse_history_args("all @kanal"), ("run", None, "@kanal"))
        self.assertEqual(_parse_history_args("cheksiz @kanal"), ("run", None, "@kanal"))
        self.assertEqual(_parse_history_args("9999"), ("run", 9999, ""))
        self.assertEqual(_parse_history_args("stop"), ("stop", 0, ""))
        self.assertEqual(_parse_outgoing_command("!tarix 30 @bot", False, True), (True, "tarix 30 @bot"))
        self.assertEqual(_parse_outgoing_command("!stat", True, False), (True, "statistika"))
        self.assertEqual(_parse_outgoing_command("navbat", False, True), (True, "navbat"))

        ch = types.Channel(id=9876543210, title="Kino", photo=types.ChatPhotoEmpty(), date=0)
        grp = types.Chat(id=123456, title="Guruh", photo=types.ChatPhotoEmpty(), participants_count=3, date=0, version=0)
        usr = types.User(id=998877)
        self.assertEqual(_get_peer_id_safe(ch), -1009876543210)
        self.assertEqual(_get_peer_id_safe(grp), -123456)
        self.assertEqual(_get_peer_id_safe(usr), 998877)

        cfg = default_config("-1009876543210")
        day1 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone(timedelta(hours=5)))
        day2 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone(timedelta(hours=5)))
        record_transfer_stat(cfg, "Tarjima HD", "video", 500 * 1024 * 1024, speed_mbps=18.5, now_dt=day1)
        record_transfer_stat(cfg, "Dost", "photo", 2 * 1024 * 1024, is_view_once=True, now_dt=day1)
        record_transfer_stat(cfg, "Tarjima HD", "krujok", 5 * 1024 * 1024, now_dt=day2)
        record_transfer_stat(cfg, "Tarjima HD", "video", is_error=True, now_dt=day2)

        self.assertEqual(cfg["stats"]["today"]["krujoks"], 1)
        self.assertEqual(cfg["stats"]["today"]["videos"], 0)
        self.assertEqual(cfg["stats"]["today"]["errors"], 1)
        self.assertEqual(cfg["stats"]["total"]["videos"], 1)
        self.assertEqual(cfg["stats"]["total"]["photos"], 1)
        self.assertEqual(cfg["stats"]["total"]["krujoks"], 1)
        self.assertEqual(cfg["stats"]["total"]["view_once"], 1)
        self.assertEqual(format_bytes(1024 * 1024), "1.0 MB")

        report = format_stats_report(cfg)
        self.assertIn("Tarjima HD", report)
        self.assertIn("18.5 MB/s", report)

        _active_transfers[999] = {
            "source": "Secret Kinolar",
            "media": "video",
            "size_mb": 393.5,
            "done_parts": 400,
            "total_parts": 800,
            "started_at": time.monotonic() - 10,
            "mode": "oqim",
        }
        _active_history_jobs[-1001] = {"title": "Arxiv", "done": 12, "total": 50, "failed": 0}
        _last_transfers.append({"source": "Kino", "media": "video", "size_mb": 100.0, "elapsed": 5.0, "speed_mbps": 20.0})
        try:
            q_report = format_queue_report()
            self.assertIn("Secret Kinolar", q_report)
            self.assertIn("50% (400/800)", q_report)
            self.assertIn("Arxiv", q_report)
            self.assertIn("20.0 MB/s", q_report)
        finally:
            _active_transfers.pop(999, None)
            _active_history_jobs.pop(-1001, None)
            _last_transfers.clear()

    def test_history_migration_forwards_only_videos_oldest_first(self):
        import asyncio
        from unittest.mock import patch
        from telethon import types

        photo_msg = SimpleNamespace(
            chat_id=-1001, id=1, photo=True, video=False, video_note=False, voice=False, audio=False, gif=False,
            media=SimpleNamespace(photo=SimpleNamespace(id=11), document=None),
        )
        krujok_msg = SimpleNamespace(
            chat_id=-1001, id=2, photo=False, video=False, video_note=True, voice=False, audio=False, gif=False,
            media=SimpleNamespace(document=SimpleNamespace(id=22, mime_type="video/mp4", attributes=[]), photo=None),
        )
        old_video = SimpleNamespace(
            chat_id=-1001, id=3, photo=False, video=True, video_note=False, voice=False, audio=False, gif=False,
            media=SimpleNamespace(document=SimpleNamespace(id=33, mime_type="video/mp4", attributes=[]), photo=None),
        )
        new_video = SimpleNamespace(
            chat_id=-1001, id=4, photo=False, video=True, video_note=False, voice=False, audio=False, gif=False,
            media=SimpleNamespace(document=SimpleNamespace(id=44, mime_type="video/mp4", attributes=[]), photo=None),
        )
        newest_first = [new_video, krujok_msg, photo_msg, old_video]
        forwarded_ids = []

        by_id = {m.id: m for m in newest_first}

        class FakeHistClient:
            async def iter_messages(self, entity, limit=None, wait_time=0):
                items = newest_first if limit is None else newest_first[:limit]
                for m in items:
                    yield m

            async def get_messages(self, entity, ids=None):
                return [by_id.get(i) for i in (ids or [])]

            async def send_message(self, target, text):
                return SimpleNamespace(text=text)

        async def fake_forward(client, event, sender, media_key=None, **_kwargs):
            forwarded_ids.append(event.id)
            return True

        source = types.Channel(id=1, title="Kino", photo=types.ChatPhotoEmpty(), date=0)
        writable_target = types.Channel(
            id=99, title="Target", photo=types.ChatPhotoEmpty(), date=0, broadcast=True, creator=True
        )
        _forwarded_media_keys.clear()
        with patch("main.resolve_album_target", return_value=writable_target), \
             patch("main.forward_to_album", side_effect=fake_forward):
            asyncio.run(_run_history_migration(FakeHistClient(), source, media_limit=None))
        _forwarded_media_keys.clear()

        self.assertEqual(forwarded_ids, [3, 4])

    def test_call_with_flood_wait_retries(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        from telethon import errors

        attempts = [0]

        async def flaky():
            attempts[0] += 1
            if attempts[0] == 1:
                raise errors.FloodWaitError(request=None, capture=3)
            return "ok"

        with patch("main.asyncio.sleep", new=AsyncMock()) as sleep_mock:
            res = asyncio.run(_call_with_flood_wait(flaky))
        self.assertEqual(res, "ok")
        self.assertEqual(attempts[0], 2)
        sleep_mock.assert_awaited_once_with(4)

    def test_write_forbidden_and_admin_permission_guard(self):
        import asyncio
        from unittest.mock import AsyncMock, patch
        from telethon import errors, types

        self.assertTrue(_is_write_forbidden_error(errors.ChatWriteForbiddenError(request=None)))
        self.assertTrue(_is_write_forbidden_error(Exception("You can't write in this chat")))
        self.assertFalse(_is_forward_restricted_error(Exception("You can't write in this chat")))

        ro_ch = types.Channel(
            id=1122334455, title="Public", photo=types.ChatPhotoEmpty(), date=0, broadcast=True, creator=False
        )
        rw_ch = types.Channel(
            id=1122334455,
            title="Public",
            photo=types.ChatPhotoEmpty(),
            date=0,
            broadcast=True,
            admin_rights=types.ChatAdminRights(post_messages=True),
        )
        self.assertFalse(_can_post_to_target(ro_ch))
        self.assertTrue(_can_post_to_target(rw_ch))

        vid_msg = SimpleNamespace(
            chat_id=-1001, id=9, photo=False, video=True, video_note=False, voice=False, audio=False, gif=False,
            media=SimpleNamespace(document=SimpleNamespace(id=99, size=500_000_000, mime_type="video/mp4", attributes=[]), photo=None),
        )
        source = types.Channel(id=1, title="Kino", photo=types.ChatPhotoEmpty(), date=0)

        with patch("main.resolve_album_target", new=AsyncMock(return_value=ro_ch)), \
             patch("main._stream_protected_document", new=AsyncMock()) as stream_mock:
            with self.assertRaises(TargetWriteForbiddenError):
                asyncio.run(
                    forward_to_album(SimpleNamespace(), vid_msg, source, raise_on_write_forbidden=True)
                )
            stream_mock.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
