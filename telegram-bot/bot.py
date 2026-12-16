"""Standalone Okala Telegram bot using long polling and in-memory staff keys."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import urllib.error
import urllib.request
from dataclasses import dataclass

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import ErrorEvent, Message

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    token: str
    backend_api_url: str


def load_settings() -> Settings:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be set")
    backend_api_url = os.getenv("BACKEND_API_URL", "http://backend:8000").strip().rstrip("/")
    if not backend_api_url:
        raise RuntimeError("BACKEND_API_URL must be set")
    return Settings(token=token, backend_api_url=backend_api_url)


def _api_request(base_url: str, path: str, key: str, *, method: str = "GET", payload: dict | None = None) -> dict:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        f"{base_url}/api/v1/telegram/{path}",
        data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return json.loads(response.read().decode("utf-8"))
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, ValueError):
        raise RuntimeError("Backend request failed") from None


def create_dispatcher(settings: Settings | None = None) -> Dispatcher:
    dispatcher = Dispatcher()
    config = settings or Settings(token="", backend_api_url="http://backend:8000")
    # Deliberately process-local. Restarting the worker clears every Telegram link.
    linked_keys: dict[int, str] = {}

    @dispatcher.message(Command("start"))
    async def start(message: Message) -> None:
        await message.answer(
            "سلام! برای اتصال حساب، کلید دائمی سازمانی خود را ارسال کنید.\n"
            "کلید فقط در حافظه موقت ربات نگهداری می‌شود."
        )

    @dispatcher.message(Command("help"))
    async def help_command(message: Message) -> None:
        await message.answer(
            "راهنمای ربات Okala\n"
            "ابتدا کلید دائمی حساب خود را ارسال کنید.\n"
            "/start - شروع و اتصال حساب\n"
            "/templates - مشاهده قالب‌های آزمون (ویژه HR)\n"
            "/exams - مشاهده آزمون‌های ساخته‌شده\n"
            "/help - راهنما\n"
            "/about - درباره ربات\n"
            "/support - پشتیبانی"
        )

    @dispatcher.message(Command("about"))
    async def about(message: Message) -> None:
        await message.answer("دستیار تلگرامی Okala برای کارکنان مجاز سازمان.")

    @dispatcher.message(Command("support"))
    async def support(message: Message) -> None:
        await message.answer("برای پشتیبانی از مسیرهای رسمی Okala استفاده کنید.")

    @dispatcher.message(F.text)
    async def handle_text_message(message: Message) -> None:
        telegram_id = message.from_user.id if message.from_user else None
        if telegram_id is None or message.text is None:
            return
        key = linked_keys.get(telegram_id)
        if key is None:
            candidate = message.text.strip()
            if len(candidate) < 32 or len(candidate) > 128:
                await message.answer("برای اتصال، کلید دائمی معتبر خود را ارسال کنید.")
                return
            try:
                await message.delete()
            except TelegramAPIError:
                pass
            try:
                identity = await asyncio.to_thread(_api_request, config.backend_api_url, "me", candidate)
            except RuntimeError:
                await message.answer("کلید نامعتبر است یا سرویس موقتاً در دسترس نیست.")
                return
            linked_keys[telegram_id] = candidate
            full_name = " ".join(part for part in (identity.get("first_name"), identity.get("last_name")) if part)
            await message.answer(
                f"اتصال با موفقیت انجام شد.\nکاربر: {full_name or identity.get('username', 'کاربر')}\n"
                f"نقش: {identity.get('role', 'نامشخص')}\nبرای راهنما /help را بفرستید."
            )
            return

        command = message.text.strip().lower()
        if command in {"/templates", "قالب‌ها", "قالب های آزمون"}:
            try:
                result = await asyncio.to_thread(_api_request, config.backend_api_url, "exam-templates", key)
            except RuntimeError:
                linked_keys.pop(telegram_id, None)
                await message.answer("اعتبار اتصال تأیید نشد؛ لطفاً کلید را دوباره ارسال کنید.")
                return
            items = result.get("items", [])
            if not items:
                await message.answer("قالب آزمونی ثبت نشده است.")
                return
            lines = ["قالب‌های آزمون:"]
            lines.extend(f"{item.get('id')}. {item.get('name')}" for item in items)
            await message.answer("\n".join(lines))
            return
        if command == "/exams":
            try:
                result = await asyncio.to_thread(_api_request, config.backend_api_url, "exams", key)
            except RuntimeError:
                linked_keys.pop(telegram_id, None)
                await message.answer("اعتبار اتصال تأیید نشد؛ لطفاً کلید را دوباره ارسال کنید.")
                return
            items = result.get("items", [])
            if not items:
                await message.answer("آزمونی ثبت نشده است.")
                return
            lines = ["آزمون‌های موجود:"]
            lines.extend(f"{item.get('id')}. {item.get('name')} — {item.get('status')}" for item in items)
            await message.answer("\n".join(lines))
            return
        await message.answer("حساب شما متصل است. برای مشاهده قالب‌ها /templates را ارسال کنید.")

    @dispatcher.message()
    async def handle_unsupported_message(message: Message) -> None:
        await message.answer("این نوع پیام پشتیبانی نمی‌شود. لطفاً از فرمان‌های متنی استفاده کنید: /help")

    @dispatcher.errors()
    async def handle_update_error(event: ErrorEvent) -> bool:
        error = event.exception
        if isinstance(error, TelegramAPIError):
            logger.warning("Telegram API request failed (%s)", type(error).__name__)
        else:
            logger.error("Unexpected update handler failure (%s)", type(error).__name__)
        return True

    return dispatcher


async def main() -> None:
    settings = load_settings()
    bot = Bot(token=settings.token)
    dispatcher = create_dispatcher(settings)
    try:
        logger.info("Starting Telegram long polling")
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    except Exception as error:
        logger.error("Telegram polling stopped (%s)", type(error).__name__)
        raise SystemExit(1) from None
    finally:
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(main())
