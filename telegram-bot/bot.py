"""Standalone Okala Telegram bot using Telegram long polling only."""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass

from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message


@dataclass(frozen=True)
class Settings:
    token: str


def load_settings() -> Settings:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be set")
    return Settings(token=token)


def create_dispatcher() -> Dispatcher:
    dispatcher = Dispatcher()

    @dispatcher.message(Command("start"))
    async def start(message: Message) -> None:
        await message.answer(
            "سلام! به ربات تلگرام Okala خوش آمدید.\n"
            "برای مشاهده راهنما، دستور /help را ارسال کنید."
        )

    @dispatcher.message(Command("help"))
    async def help_command(message: Message) -> None:
        await message.answer(
            "راهنمای ربات Okala\n"
            "/start - شروع\n"
            "/help - راهنما\n"
            "/about - درباره ربات\n"
            "/support - راه ارتباط با پشتیبانی"
        )

    @dispatcher.message(Command("about"))
    async def about(message: Message) -> None:
        await message.answer(
            "این ربات نقطه ورود تلگرامی Okala است. "
            "در نسخه فعلی فقط فرمان‌های اطلاع‌رسانی فعال هستند."
        )

    @dispatcher.message(Command("support"))
    async def support(message: Message) -> None:
        await message.answer(
            "برای پشتیبانی، لطفاً از مسیرهای رسمی ارتباطی Okala استفاده کنید."
        )

    return dispatcher


async def main() -> None:
    settings = load_settings()
    bot = Bot(token=settings.token)
    dispatcher = create_dispatcher()
    try:
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    finally:
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(main())
