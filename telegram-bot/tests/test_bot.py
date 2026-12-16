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
    def test_dispatcher_registers_command_handlers(self):
        dispatcher = create_dispatcher()
        # The dispatcher resolves command updates from registered handlers.
        self.assertTrue(dispatcher.resolve_used_update_types())


if __name__ == "__main__":
    unittest.main()
