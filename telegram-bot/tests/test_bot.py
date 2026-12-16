"""Focused tests for the standalone Telegram worker."""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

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


class ParsingTests(unittest.TestCase):
    def test_persian_candidate_request_extracts_full_name(self):
        self.assertEqual(_parse_candidate_name("برای علی رضایی لینک آزمون بساز"), "علی رضایی")

    def test_candidate_request_without_name_is_not_guessed(self):
        self.assertIsNone(_parse_candidate_name("لطفاً لینک آزمون بساز"))

    def test_contact_parser_accepts_email_and_iranian_phone(self):
        self.assertEqual(_parse_contact("ali@example.com"), {"email": "ali@example.com"})
        self.assertEqual(_parse_contact("+989121234567"), {"phone": "+989121234567"})
        self.assertEqual(_parse_contact("09121234567"), {"phone": "09121234567", "phone_region": "IR"})


class DispatcherTests(unittest.TestCase):
    def setUp(self):
        self.redis = AsyncMock()
        self.redis.get.return_value = None
        self.redis.set.return_value = True
        self.redis.delete.return_value = 1
        self.redis_patcher = patch("bot.Redis.from_url", return_value=self.redis)
        self.redis_patcher.start()
        self.addCleanup(self.redis_patcher.stop)
        self.dispatcher = create_dispatcher(
            Settings("test-token", "http://backend:8000", "test-secret")
        )

    def run_async(self, awaitable):
        import asyncio

        return asyncio.run(awaitable)

    def message_handler(self, name):
        return next(handler.callback for handler in self.dispatcher.message.handlers if handler.callback.__name__ == name)

    def test_dispatcher_registers_command_and_fallback_handlers(self):
        self.assertTrue(self.dispatcher.resolve_used_update_types())
        self.assertEqual(len(self.dispatcher.message.handlers), 13)
        self.assertEqual(len(self.dispatcher.errors.handlers), 1)

    def test_text_fallback_returns_linking_hint(self):
        import asyncio

        message = AsyncMock()
        message.from_user = SimpleNamespace(id=12345)
        message.chat = SimpleNamespace(id=-1001)
        message.text = "hello"
        with patch("bot.httpx.AsyncClient.post", new_callable=AsyncMock) as post:
            response = httpx.Response(200, json={"answer": "برای ساخت لینک آزمون /new_exam را بزنید یا درخواستتان را مانند «برای علی رضایی لینک آزمون بساز» بنویسید."}, request=httpx.Request("POST", "http://backend/report"))
            post.return_value = response
            asyncio.run(self.message_handler("handle_text_message")(message))
        message.answer.assert_awaited_once_with(
            "برای ساخت لینک آزمون /new_exam را بزنید یا درخواستتان را مانند «برای علی رضایی لینک آزمون بساز» بنویسید."
        )

    def test_unsupported_message_fallback_returns_help_hint(self):
        import asyncio

        message = AsyncMock()
        asyncio.run(self.message_handler("handle_unsupported_message")(message))
        message.answer.assert_awaited_once_with(
            "این نوع پیام پشتیبانی نمی‌شود. /help"
        )

    def test_candidate_state_namespace_is_separate_from_report_namespace(self):
        from bot import _report_state_key, _state_key

        self.assertNotEqual(_state_key(123), _report_state_key(-1001, 123))
        self.assertEqual(_report_state_key(-1001, 123), "okala:telegram:report-flow:-1001:123")

    def test_candidate_flow_state_uses_explicit_ttl(self):
        from bot import _state_key

        message = AsyncMock()
        message.from_user = SimpleNamespace(id=12345)
        self.run_async(self.dispatcher.message.handlers[5].callback(message))
        self.redis.set.assert_awaited_with(
            _state_key(12345), '{"step": "candidate_name"}', ex=1800
        )

    def test_natural_language_report_renders_inline_templates_and_persists_question(self):
        from bot import _report_state_key

        async def handler(message):
            response = httpx.Response(200, json={"answer": "", "requires_exam_template_selection": True}, request=httpx.Request("POST", "http://backend/report"))
            templates = httpx.Response(200, json={"items": [{"id": 7, "name": "ریاضی", "question_count": 12}]}, request=httpx.Request("POST", "http://backend/templates"))
            with patch("bot.httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=[response, templates]) as post:
                await self.message_handler("handle_text_message")(message)
            self.assertEqual(post.await_count, 2)
            return message.answer.await_args.kwargs["reply_markup"]

        message = AsyncMock()
        message.from_user = SimpleNamespace(id=456)
        message.chat = SimpleNamespace(id=-1002)
        message.text = "میانگین نمرات داوطلبان چقدر بوده؟"
        keyboard = self.run_async(handler(message))
        self.assertEqual(keyboard.inline_keyboard[0][0].text, "ریاضی")
        self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "report:7")
        key, value = self.redis.set.await_args.args
        self.assertEqual(key, _report_state_key(-1002, 456))
        self.assertEqual(value, '{"status": "pending", "telegram_user_id": 456, "chat_id": -1002, "question": "میانگین نمرات داوطلبان چقدر بوده؟", "templates": [{"id": 7, "name": "ریاضی"}]}')
        self.assertEqual(self.redis.set.await_args.kwargs["ex"], 900)

    def test_template_callback_executes_original_question_and_clears_state(self):
        from bot import _report_state_key

        key = _report_state_key(-1002, 456)
        self.redis.get.return_value = '{"status": "pending", "telegram_user_id": 456, "chat_id": -1002, "question": "میانگین نمرات؟", "templates": [{"id": 7, "name": "ریاضی"}]}'
        callback = AsyncMock()
        callback.data = "report:7"
        callback.from_user = SimpleNamespace(id=456)
        callback.message = AsyncMock()
        callback.message.chat = SimpleNamespace(id=-1002)

        async def invoke():
            response = httpx.Response(200, json={"answer": "میانگین ۸۰", "requires_exam_template_selection": False}, request=httpx.Request("POST", "http://backend/report"))
            with patch("bot.httpx.AsyncClient.post", new_callable=AsyncMock, return_value=response) as post:
                await self.dispatcher.callback_query.handlers[0].callback(callback)
            return post

        post = self.run_async(invoke())
        self.assertEqual(post.await_args.args[0], "/api/v1/assistant/telegram-chat")
        self.assertEqual(post.await_args.kwargs["json"], {"telegram_user_id": 456, "message": "میانگین نمرات؟", "exam_template_id": 7})
        self.redis.set.assert_any_await(f"{key}:claim", "1", ex=900, nx=True)
        self.redis.delete.assert_awaited_with(key, f"{key}:claim")
        callback.message.answer.assert_awaited_once_with("میانگین ۸۰")

    def test_callback_rejects_another_user_without_running_report(self):
        self.redis.get.return_value = '{"status": "pending", "telegram_user_id": 456, "chat_id": -1002, "question": "q", "templates": [{"id": 7}]}'
        callback = AsyncMock()
        callback.data = "report:7"
        callback.from_user = SimpleNamespace(id=789)
        callback.message = AsyncMock()
        callback.message.chat = SimpleNamespace(id=-1002)

        async def invoke():
            with patch("bot.httpx.AsyncClient.post", new_callable=AsyncMock) as post:
                await self.dispatcher.callback_query.handlers[0].callback(callback)
            return post

        post = self.run_async(invoke())
        post.assert_not_awaited()
        callback.answer.assert_awaited_once()

    def test_expired_or_replayed_callback_does_not_run_backend(self):
        self.redis.get.return_value = None
        callback = AsyncMock()
        callback.data = "report:7"
        callback.from_user = SimpleNamespace(id=456)
        callback.message = AsyncMock()
        callback.message.chat = SimpleNamespace(id=-1002)

        async def invoke():
            with patch("bot.httpx.AsyncClient.post", new_callable=AsyncMock) as post:
                await self.dispatcher.callback_query.handlers[0].callback(callback)
            return post

        post = self.run_async(invoke())
        post.assert_not_awaited()
        callback.answer.assert_awaited_once()

    def test_duplicate_callback_claim_is_atomic_and_rejected(self):
        from bot import _report_state_key

        self.redis.get.return_value = '{"status": "pending", "telegram_user_id": 456, "chat_id": -1002, "question": "q", "templates": [{"id": 7}]}'
        self.redis.set.return_value = None
        callback = AsyncMock()
        callback.data = "report:7"
        callback.from_user = SimpleNamespace(id=456)
        callback.message = AsyncMock()
        callback.message.chat = SimpleNamespace(id=-1002)

        async def invoke():
            with patch("bot.httpx.AsyncClient.post", new_callable=AsyncMock) as post:
                await self.dispatcher.callback_query.handlers[0].callback(callback)
            return post

        post = self.run_async(invoke())
        post.assert_not_awaited()
        self.redis.set.assert_awaited_with(f"{_report_state_key(-1002, 456)}:claim", "1", ex=900, nx=True)

    def test_callback_rejects_template_not_in_saved_server_list(self):
        self.redis.get.return_value = '{"status": "pending", "telegram_user_id": 456, "chat_id": -1002, "question": "q", "templates": [{"id": 8}]}'
        callback = AsyncMock()
        callback.data = "report:7"
        callback.from_user = SimpleNamespace(id=456)
        callback.message = AsyncMock()
        callback.message.chat = SimpleNamespace(id=-1002)

        async def invoke():
            with patch("bot.httpx.AsyncClient.post", new_callable=AsyncMock) as post:
                await self.dispatcher.callback_query.handlers[0].callback(callback)
            return post

        post = self.run_async(invoke())
        post.assert_not_awaited()
        callback.answer.assert_awaited_once()

    def test_redis_failure_returns_controlled_error_for_natural_request(self):
        self.redis.get.side_effect = [RuntimeError("redis offline")]
        message = AsyncMock()
        message.from_user = SimpleNamespace(id=456)
        message.chat = SimpleNamespace(id=-1002)
        message.text = "hello"

        async def invoke():
            with patch("bot.httpx.AsyncClient.post", new_callable=AsyncMock) as post:
                await self.message_handler("handle_text_message")(message)
            return post

        post = self.run_async(invoke())
        post.assert_not_awaited()
        message.answer.assert_awaited_once_with("دستیار فعلاً در دسترس نیست. کمی بعد دوباره تلاش کنید.")


    def test_voice_message_requires_speech_api_key(self):
        message = AsyncMock()
        message.voice = SimpleNamespace(file_size=100, file_id="voice-id")
        dispatcher = create_dispatcher(Settings("test-token", "http://backend:8000", "test-secret"))
        handler = next(
            item.callback
            for item in dispatcher.message.handlers
            if item.callback.__name__ == "handle_voice_message"
        )
        self.run_async(handler(message))
        message.answer.assert_awaited_once()
        self.assertIn("OPENAI_API_KEY", message.answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
