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

    def test_token_and_backend_url_are_loaded(self):
        with patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "  test-token  ",
            "BACKEND_API_URL": " http://backend:8000/ ",
        }):
            settings = load_settings()
        self.assertEqual(settings.token, "test-token")
        self.assertEqual(settings.backend_api_url, "http://backend:8000")


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.dispatcher = create_dispatcher()

    def test_dispatcher_registers_command_and_fallback_handlers(self):
        self.assertTrue(self.dispatcher.resolve_used_update_types())
        self.assertEqual(len(self.dispatcher.message.handlers), 6)
        self.assertEqual(len(self.dispatcher.errors.handlers), 1)

    def test_start_prompts_for_permanent_key(self):
        import asyncio

        message = AsyncMock()
        asyncio.run(self.dispatcher.message.handlers[0].callback(message))
        self.assertIn("کلید دائمی", message.answer.await_args.args[0])

    def test_unsupported_message_fallback_returns_help_hint(self):
        import asyncio

        message = AsyncMock()
        asyncio.run(self.dispatcher.message.handlers[5].callback(message))
        message.answer.assert_awaited_once_with(
            "این نوع پیام پشتیبانی نمی‌شود. لطفاً از فرمان‌های متنی استفاده کنید: /help"
        )


if __name__ == "__main__":
    unittest.main()
