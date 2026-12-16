"""Standalone Okala Telegram bot using long polling and backend account pairing."""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import ErrorEvent, Message

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    token: str
    backend_url: str
    shared_secret: str


def load_settings() -> Settings:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    backend_url = os.getenv("BACKEND_URL", "http://backend:8000").strip().rstrip("/")
    shared_secret = os.getenv("TELEGRAM_BOT_SHARED_SECRET", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be set")
    if not shared_secret:
        raise RuntimeError("TELEGRAM_BOT_SHARED_SECRET must be set")
    if not backend_url.startswith(("http://", "https://")):
        raise RuntimeError("BACKEND_URL must be an HTTP(S) URL")
    return Settings(token, backend_url, shared_secret)


def create_dispatcher(settings: Settings) -> Dispatcher:
    dispatcher = Dispatcher()
    client = httpx.AsyncClient(
        base_url=settings.backend_url,
        timeout=httpx.Timeout(5.0, connect=2.0),
        headers={"X-Telegram-Service-Secret": settings.shared_secret},
    )

    @dispatcher.shutdown()
    async def close_client() -> None:
        await client.aclose()

    @dispatcher.message(Command("start"))
    async def start(message: Message) -> None:
        await message.answer("سلام! برای اتصال حساب کارمندی Okala از /link استفاده کنید.\n/help")

    @dispatcher.message(Command("help"))
    async def help_command(message: Message) -> None:
        await message.answer(
            "راهنمای ربات Okala\n/start - شروع\n/link - دریافت کد اتصال حساب\n"
            "/templates - فهرست قالب‌های آزمون\n"
            "/ask <متن> - پرسش از دستیار HR\n"
            "/ask --template <شناسه> <متن> - گزارش آمار نمره قالب انتخابی\n"
            "/about - درباره ربات\n/support - پشتیبانی"
        )

    @dispatcher.message(Command("link"))
    async def link(message: Message) -> None:
        if message.from_user is None:
            await message.answer("شناسه تلگرام شما قابل شناسایی نیست.")
            return
        try:
            response = await client.post("/api/v1/telegram/challenge", json={"telegram_user_id": message.from_user.id})
            response.raise_for_status()
            code = response.json()["code"]
        except (httpx.HTTPError, ValueError, KeyError):
            await message.answer("فعلاً امکان ساخت کد اتصال وجود ندارد. کمی بعد دوباره تلاش کنید.")
            return
        await message.answer(
            f"کد اتصال شما: {code}\n"
            "این کد ۵ دقیقه اعتبار دارد و فقط یک‌بار قابل استفاده است. "
            "آن را در پنل Okala، بخش اتصال تلگرام وارد کنید. هرگز آن را برای دیگران نفرستید."
        )

    @dispatcher.message(Command("status"))
    async def status_command(message: Message) -> None:
        if message.from_user is None:
            await message.answer("شناسه تلگرام شما قابل شناسایی نیست.")
            return
        try:
            response = await client.post("/api/v1/telegram/resolve", json={"telegram_user_id": message.from_user.id})
            if response.status_code == 404:
                await message.answer("حسابی به تلگرام شما متصل نیست. برای اتصال /link را ارسال کنید.")
                return
            response.raise_for_status()
        except httpx.HTTPError:
            await message.answer("فعلاً امکان بررسی وضعیت اتصال وجود ندارد.")
            return
        await message.answer("حساب تلگرام شما به حساب کارمندی Okala متصل است.")

    @dispatcher.message(Command("templates"))
    async def templates_command(message: Message) -> None:
        if message.from_user is None:
            await message.answer("شناسه تلگرام شما قابل شناسایی نیست.")
            return
        try:
            response = await client.post(
                "/api/v1/assistant/telegram-templates",
                json={"telegram_user_id": message.from_user.id},
            )
            if response.status_code == 401:
                await message.answer("حساب شما متصل نیست یا دسترسی HR ندارید. ابتدا /link را انجام دهید.")
                return
            response.raise_for_status()
            data = response.json()
            items = data.get("items", [])
            if not items:
                await message.answer("قالب آزمونی برای نمایش وجود ندارد.")
                return
            lines = ["قالب‌های آزمون (برای گزارش نمره از شناسه استفاده کنید):"]
            lines.extend(f"{item['id']} — {item['name']} ({item['question_count']} سؤال)" for item in items)
            await message.answer("\n".join(lines))
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            await message.answer("فعلاً امکان دریافت فهرست قالب‌ها وجود ندارد.")

    async def ask_assistant(message: Message, text: str, exam_template_id: int | None = None) -> None:
        if message.from_user is None:
            await message.answer("شناسه تلگرام شما قابل شناسایی نیست.")
            return
        prompt = text.strip()
        if not prompt:
            await message.answer("پرسش خود را پس از /ask بنویسید.")
            return
        try:
            response = await client.post(
                "/api/v1/assistant/telegram-chat",
                json={
                    "telegram_user_id": message.from_user.id,
                    "message": prompt,
                    "exam_template_id": exam_template_id,
                },
            )
            if response.status_code == 401:
                await message.answer("حساب شما متصل نیست یا دسترسی HR ندارید. ابتدا /link را انجام دهید.")
                return
            response.raise_for_status()
            data = response.json()
            answer = data.get("answer", "")
            if data.get("requires_exam_template_selection"):
                answer += "\nبرای مشاهده قالب‌ها /templates را ارسال کنید و سپس از دستور زیر استفاده کنید:\n/ask --template <شناسه> " + prompt
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("Invalid assistant response")
        except (httpx.HTTPError, ValueError, TypeError):
            await message.answer("دستیار فعلاً در دسترس نیست. کمی بعد دوباره تلاش کنید.")
            return
        for offset in range(0, len(answer), 4000):
            await message.answer(answer[offset:offset + 4000])

    @dispatcher.message(Command("ask"))
    async def ask_command(message: Message) -> None:
        text = message.text or ""
        _, _, prompt = text.partition(" ")
        template_id = None
        if prompt.startswith("--template "):
            _, _, remainder = prompt.partition(" ")
            raw_id, separator, prompt = remainder.partition(" ")
            try:
                template_id = int(raw_id)
            except ValueError:
                await message.answer("شناسه قالب نامعتبر است. نمونه: /ask --template 12 میانگین نمرات")
                return
            if not separator or template_id <= 0:
                await message.answer("متن گزارش را پس از شناسه قالب وارد کنید.")
                return
        await ask_assistant(message, prompt, template_id)

    @dispatcher.message(Command("about"))
    async def about(message: Message) -> None:
        await message.answer("ربات رسمی اتصال و دسترسی تلگرامی Okala است.")

    @dispatcher.message(Command("support"))
    async def support(message: Message) -> None:
        await message.answer("برای پشتیبانی، لطفاً از مسیرهای رسمی ارتباطی Okala استفاده کنید.")

    @dispatcher.message(F.text)
    async def handle_text_message(message: Message) -> None:
        await message.answer("برای پرسش از دستیار، از /ask استفاده کنید. برای راهنما /help را ببینید.")

    @dispatcher.message()
    async def handle_unsupported_message(message: Message) -> None:
        await message.answer("این نوع پیام پشتیبانی نمی‌شود. /help")

    @dispatcher.errors()
    async def handle_update_error(event: ErrorEvent) -> bool:
        logger.warning("Telegram update handler failed (%s)", type(event.exception).__name__)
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
