"""Focused tests for the standalone Telegram worker."""
import os
import unittest
from unittest.mock import AsyncMock, patch

from bot import Settings, _parse_candidate_name, _parse_contact, create_dispatcher, load_settings


class SettingsTests(unittest.TestCase):
    def test_token_is_required(self):
        with patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_BOT_SHARED_SECRET": "test-secret"},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_TOKEN"):
                load_settings()

    def test_shared_secret_is_required(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "test-token"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_SHARED_SECRET"):
                load_settings()

    def test_settings_are_loaded_from_environment(self):
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "  test-token  ",
                "TELEGRAM_BOT_SHARED_SECRET": " test-secret ",
                "BACKEND_URL": "http://backend:8000/",
            },
            clear=True,
        ):
            settings = load_settings()
        self.assertEqual(settings.token, "test-token")
        self.assertEqual(settings.shared_secret, "test-secret")
        self.assertEqual(settings.backend_url, "http://backend:8000")


class ParsingTests(unittest.TestCase):\n    def test_persian_candidate_request_extracts_full_name(self):\n        self.assertEqual(_parse_candidate_name("برای علی رضایی لینک آزمون بساز"), "علی رضایی")\n\n    def test_candidate_request_without_name_is_not_guessed(self):\n        self.assertIsNone(_parse_candidate_name("لطفاً لینک آزمون بساز"))\n\n    def test_contact_parser_accepts_email_and_iranian_phone(self):\n        self.assertEqual(_parse_contact("ali@example.com"), {"email": "ali@example.com"})\n        self.assertEqual(_parse_contact("+989121234567"), {"phone": "+989121234567"})\n        self.assertIsNone(_parse_contact("09121234567"))\n\n\nclass DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.dispatcher = create_dispatcher(
            Settings("test-token", "http://backend:8000", "test-secret")
        )

    def test_dispatcher_registers_command_and_fallback_handlers(self):
        self.assertTrue(self.dispatcher.resolve_used_update_types())
        self.assertEqual(len(self.dispatcher.message.handlers), 12)
        self.assertEqual(len(self.dispatcher.errors.handlers), 1)

    def test_text_fallback_returns_linking_hint(self):
        import asyncio

        message = AsyncMock()
        asyncio.run(self.dispatcher.message.handlers[10].callback(message))
        message.answer.assert_awaited_once_with(
            "برای ساخت لینک آزمون /new_exam را بزنید یا درخواستتان را مانند «برای علی رضایی لینک آزمون بساز» بنویسید."
        )

    def test_unsupported_message_fallback_returns_help_hint(self):
        import asyncio

        message = AsyncMock()
        asyncio.run(self.dispatcher.message.handlers[11].callback(message))
        message.answer.assert_awaited_once_with(
            "این نوع پیام پشتیبانی نمی‌شود. /help"
        )


if __name__ == "__main__":
    unittest.main()
