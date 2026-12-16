"""Focused tests for the standalone Telegram worker."""
import os
import unittest
from unittest.mock import AsyncMock, patch

from bot import create_dispatcher, load_settings


class SettingsTests(unittest.TestCase):
    def test_token_is_required(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": ""}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "TELEGRAM_BOT_TOKEN"):
                load_settings()

    def test_token_is_trimmed(self):
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "  test-token  "}):
            self.assertEqual(load_settings().token, "test-token")


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.dispatcher = create_dispatcher()

    def test_dispatcher_registers_command_and_fallback_handlers(self):
        self.assertTrue(self.dispatcher.resolve_used_update_types())
        self.assertEqual(len(self.dispatcher.message.handlers), 6)
        self.assertEqual(len(self.dispatcher.errors.handlers), 1)

    def test_text_fallback_returns_safe_helpful_message(self):
        import asyncio

        message = AsyncMock()
        asyncio.run(self.dispatcher.message.handlers[4].callback(message))
        message.answer.assert_awaited_once_with(
            "پیام شما دریافت شد، اما این قابلیت هنوز فعال نیست. "
            "برای مشاهده فرمان‌های موجود، /help را ارسال کنید."
        )

    def test_unsupported_message_fallback_returns_help_hint(self):
        import asyncio

        message = AsyncMock()
        asyncio.run(self.dispatcher.message.handlers[5].callback(message))
        message.answer.assert_awaited_once_with(
            "این نوع پیام در نسخه فعلی پشتیبانی نمی‌شود. "
            "لطفاً از فرمان‌های موجود استفاده کنید: /help"
        )


if __name__ == "__main__":
    unittest.main()
