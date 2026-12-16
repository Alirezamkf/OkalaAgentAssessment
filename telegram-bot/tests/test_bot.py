"""Focused tests for the standalone Telegram worker."""
import os
import unittest
from unittest.mock import patch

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
    def test_dispatcher_registers_message_and_error_handlers(self):
        dispatcher = create_dispatcher()
        self.assertTrue(dispatcher.resolve_used_update_types())
        # Four commands, a text fallback, and an unsupported-content fallback.
        self.assertEqual(len(dispatcher.message.handlers), 6)
        self.assertEqual(len(dispatcher.errors.handlers), 1)


if __name__ == "__main__":
    unittest.main()
