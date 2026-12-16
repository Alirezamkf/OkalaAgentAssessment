"""Standalone Okala Telegram bot with Redis-backed candidate invitation flow."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import ErrorEvent, Message
from redis.asyncio import Redis

logger = logging.getLogger(__name__)
STATE_TTL_SECONDS = 30 * 60


@dataclass(frozen=True)
class Settings:
    token: str
    backend_url: str
    shared_secret: str
    redis_url: str = "redis://redis:6379/0"
    frontend_url: str = ""


def load_settings() -> Settings:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    backend_url = os.getenv("BACKEND_URL", "http://backend:8000").strip().rstrip("/")
    shared_secret = os.getenv("TELEGRAM_BOT_SHARED_SECRET", "").strip()
    redis_url = os.getenv("REDIS_URL", "redis://redis:6379/0").strip()
    frontend_url = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN must be set")
    if not shared_secret:
        raise RuntimeError("TELEGRAM_BOT_SHARED_SECRET must be set")
    if not backend_url.startswith(("http://", "https://")):
        raise RuntimeError("BACKEND_URL must be an HTTP(S) URL")
    if not redis_url.startswith(("redis://", "rediss://")):
        raise RuntimeError("REDIS_URL must be a Redis URL")
    return Settings(token, backend_url, shared_secret, redis_url, frontend_url)


def _state_key(telegram_user_id: int) -> str:
    return f"okala:telegram:assessment-flow:{telegram_user_id}"


def _parse_candidate_name(message: str) -> str | None:
    normalized = re.sub(r"\s+", " ", message.strip())
    patterns = (
        r"(?:برای|واسه)\s+(.+?)\s+(?:لینک|آزمون|امتحان)",
        r"(?:لینک|آزمون)\s+(?:برای|واسه)\s+(.+?)(?:\s+بساز|\s+ایجاد کن|$)",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized, flags=re.IGNORECASE)
        if match:
            name = match.group(1).strip(" ،,.:؛")
            if 2 <= len(name) <= 200:
                return name
    return None


def _split_name(full_name: str) -> tuple[str, str]:
    parts = full_name.strip().split()
    if len(parts) < 2:
        return (parts[0], "") if parts else ("", "")
    return parts[0], " ".join(parts[1:])


def _parse_contact(value: str) -> dict[str, str] | None:
    value = value.strip()
    email_match = re.search(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", value)
    if email_match:
        return {"email": email_match.group(0)}
    phone_match = re.search(r"\+?[0-9۰-۹٠-٩][0-9۰-۹٠-٩ ()-]{7,20}", value)
    if phone_match:
        raw_phone = phone_match.group(0).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        return {"phone": raw_phone, **({} if raw_phone.startswith("+") else {"phone_region": "IR"})}
    return None


def create_dispatcher(settings: Settings) -> Dispatcher:
    dispatcher = Dispatcher()
    client = httpx.AsyncClient(
        base_url=settings.backend_url,
        timeout=httpx.Timeout(15.0, connect=3.0),
        headers={"X-Telegram-Service-Secret": settings.shared_secret},
    )
    redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)

    async def get_state(user_id: int) -> dict[str, Any] | None:
        raw = await redis.get(_state_key(user_id))
        if not raw:
            return None
        try:
            value = json.loads(raw)
            return value if isinstance(value, dict) else None
        except (TypeError, ValueError):
            await redis.delete(_state_key(user_id))
            return None

    async def set_state(user_id: int, value: dict[str, Any]) -> None:
        await redis.set(_state_key(user_id), json.dumps(value, ensure_ascii=False), ex=STATE_TTL_SECONDS)

    async def clear_state(user_id: int) -> None:
        await redis.delete(_state_key(user_id))

    @dispatcher.shutdown()
    async def close_clients() -> None:
        await client.aclose()
        await redis.aclose()

    @dispatcher.message(Command("start"))
    async def start(message: Message) -> None:
        await message.answer("سلام! برای اتصال حساب کارمندی Okala از /link استفاده کنید.\n/help")

    @dispatcher.message(Command("help"))
    async def help_command(message: Message) -> None:
        await message.answer(
            "راهنمای ربات Okala\n/start - شروع\n/link - دریافت کد اتصال حساب\n"
            "/new_exam - ساخت لینک آزمون برای داوطلب\n/cancel - لغو فرایند جاری\n"
            "/templates - مشاهده قالب‌های آزمون\n/ask <متن> - پرسش از دستیار HR\n"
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
            f"کد اتصال شما: {code}\nاین کد ۵ دقیقه اعتبار دارد و فقط یک‌بار قابل استفاده است. "
            "آن را در پنل Okala وارد کنید."
        )

    @dispatcher.message(Command("status"))
    async def status_command(message: Message) -> None:
        if message.from_user is None:
            await message.answer("شناسه تلگرام شما قابل شناسایی نیست.")
            return
        try:
            response = await client.post("/api/v1/telegram/resolve", json={"telegram_user_id": message.from_user.id})
            if response.status_code == 404:
                await message.answer("حسابی متصل نیست. ابتدا /link را انجام دهید.")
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
            response = await client.post("/api/v1/telegram/assessment/templates",
                                         json={"telegram_user_id": message.from_user.id})
            if response.status_code == 401:
                await message.answer("حساب شما متصل نیست یا دسترسی HR ندارید. ابتدا /link را انجام دهید.")
                return
            response.raise_for_status()
            items = response.json().get("items", [])
            if not items:
                await message.answer("قالب آزمونی برای نمایش وجود ندارد.")
                return
            lines = ["قالب‌های آزمون:"]
            lines.extend(f"{index}. {item['name']} ({item['question_count']} سؤال)" for index, item in enumerate(items, 1))
            await message.answer("\n".join(lines))
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            await message.answer("فعلاً امکان دریافت فهرست قالب‌ها وجود ندارد.")

    @dispatcher.message(Command("new_exam"))
    async def new_exam(message: Message) -> None:
        if message.from_user is None:
            await message.answer("شناسه تلگرام شما قابل شناسایی نیست.")
            return
        await set_state(message.from_user.id, {"step": "candidate_name"})
        await message.answer("نام و نام خانوادگی داوطلب را وارد کنید.")

    @dispatcher.message(Command("cancel"))
    async def cancel_flow(message: Message) -> None:
        if message.from_user is not None:
            await clear_state(message.from_user.id)
        await message.answer("فرایند ساخت لینک آزمون لغو شد.")

    async def ask_assistant(message: Message, prompt: str) -> None:
        if message.from_user is None:
            await message.answer("شناسه تلگرام شما قابل شناسایی نیست.")
            return
        if not prompt.strip():
            await message.answer("پرسش خود را پس از /ask بنویسید.")
            return
        try:
            response = await client.post("/api/v1/assistant/telegram-chat",
                                         json={"telegram_user_id": message.from_user.id, "message": prompt.strip()})
            if response.status_code == 401:
                await message.answer("حساب شما متصل نیست یا دسترسی HR ندارید. ابتدا /link را انجام دهید.")
                return
            response.raise_for_status()
            answer = response.json().get("answer", "")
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
        await ask_assistant(message, prompt)

    @dispatcher.message(Command("about"))
    async def about(message: Message) -> None:
        await message.answer("ربات رسمی اتصال و دسترسی تلگرامی Okala است.")

    @dispatcher.message(Command("support"))
    async def support(message: Message) -> None:
        await message.answer("برای پشتیبانی، لطفاً از مسیرهای رسمی ارتباطی Okala استفاده کنید.")

    @dispatcher.message(F.text)
    async def handle_text_message(message: Message) -> None:
        if message.from_user is None or not message.text:
            await message.answer("پیام متنی معتبر نیست.")
            return
        user_id = message.from_user.id
        text = message.text.strip()
        state = await get_state(user_id)
        if state is None:
            name = _parse_candidate_name(text)
            if name:
                await set_state(user_id, {"step": "contact", "candidate_name": name})
                await message.answer(f"برای داوطلب «{name}» ایمیل یا شماره تلفن را وارد کنید.")
                return
            await message.answer("برای ساخت لینک آزمون /new_exam را بزنید یا درخواستتان را مانند «برای علی رضایی لینک آزمون بساز» بنویسید.")
            return

        step = state.get("step")
        if step == "candidate_name":
            if len(text) < 2 or len(text) > 200:
                await message.answer("نام داوطلب معتبر نیست. نام و نام خانوادگی را دوباره وارد کنید.")
                return
            state["candidate_name"] = text
            state["step"] = "contact"
            await set_state(user_id, state)
            await message.answer("ایمیل یا شماره تلفن داوطلب را وارد کنید.")
            return

        if step == "contact":
            contact = _parse_contact(text)
            if contact is None:
                await message.answer("لطفاً یک ایمیل معتبر یا شماره تلفن وارد کنید.")
                return
            state.update(contact)
            state["step"] = "template"
            try:
                response = await client.post("/api/v1/telegram/assessment/templates", json={"telegram_user_id": user_id})
                if response.status_code == 401:
                    await clear_state(user_id)
                    await message.answer("حساب متصل نیست یا دسترسی HR ندارید. ابتدا /link را انجام دهید.")
                    return
                response.raise_for_status()
                items = response.json().get("items", [])
                if not items:
                    await clear_state(user_id)
                    await message.answer("قالب آزمونی برای انتخاب وجود ندارد.")
                    return
                state["templates"] = [{"id": int(item["id"]), "name": str(item["name"]), "question_count": int(item["question_count"])} for item in items]
                await set_state(user_id, state)
                lines = ["قالب آزمون موردنظر را با شماره انتخاب کنید:"]
                lines.extend(f"{i}. {item['name']} ({item['question_count']} سؤال)" for i, item in enumerate(state["templates"], 1))
                await message.answer("\n".join(lines))
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                await clear_state(user_id)
                await message.answer("دریافت قالب‌ها ناموفق بود. دوباره /new_exam را اجرا کنید.")
            return

        if step == "template":
            try:
                index = int(text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")))
            except ValueError:
                index = 0
            templates = state.get("templates", [])
            if not 1 <= index <= len(templates):
                await message.answer("شماره قالب معتبر نیست. یکی از شماره‌های فهرست را ارسال کنید.")
                return
            selected = templates[index - 1]
            state["exam_template_id"] = selected["id"]
            state["template_name"] = selected["name"]
            state["step"] = "confirm"
            await set_state(user_id, state)
            await message.answer(
                f"لطفاً اطلاعات را تأیید کنید:\nداوطلب: {state['candidate_name']}\n"
                f"قالب: {selected['name']}\nمدت آزمون: ۲۵ دقیقه\nاعتبار لینک: ۲۴ ساعت\n"
                "برای ساخت لینک «بله» و برای لغو /cancel را بفرستید."
            )
            return

        if step == "confirm":
            if text.casefold() not in {"بله", "بلی", "yes", "y", "تأیید", "تایید"}:
                if text.casefold() in {"خیر", "نه", "no", "n"}:
                    await clear_state(user_id)
                    await message.answer("فرایند لغو شد.")
                else:
                    await message.answer("برای ساخت لینک «بله» را ارسال کنید یا /cancel را بزنید.")
                return
            first_name, last_name = _split_name(state.get("candidate_name", ""))
            if not last_name:
                state["step"] = "candidate_name"
                await set_state(user_id, state)
                await message.answer("لطفاً نام و نام خانوادگی داوطلب را کامل وارد کنید.")
                return
            payload = {
                "telegram_user_id": user_id,
                "first_name": first_name,
                "last_name": last_name,
                "exam_template_id": state["exam_template_id"],
                **({"email": state["email"]} if state.get("email") else {}),
                **({"phone": state["phone"]} if state.get("phone") else {}),
                **({"phone_region": state["phone_region"]} if state.get("phone_region") else {}),
            }
            await clear_state(user_id)
            try:
                response = await client.post("/api/v1/telegram/assessment/invitations", json=payload)
                if response.status_code == 401:
                    await message.answer("حساب متصل نیست یا دسترسی HR ندارید. ابتدا /link را انجام دهید.")
                    return
                if response.status_code == 422:
                    await message.answer("قالب انتخاب‌شده برای انتشار آماده نیست یا اطلاعات داوطلب معتبر نیست.")
                    return
                response.raise_for_status()
                data = response.json()
                await message.answer(
                    f"لینک آزمون برای {data['candidate_name']} ساخته شد.\n"
                    f"قالب: {data['template_name']}\nمدت آزمون: {data['duration_minutes']} دقیقه\n"
                    f"اعتبار تا: {data['available_until']}\n{data['invitation_url']}"
                )
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                await message.answer("ساخت لینک آزمون ناموفق بود. لطفاً وضعیت آزمون را در پنل بررسی کنید.")
            return

        await clear_state(user_id)
        await message.answer("مرحله مکالمه معتبر نیست. لطفاً /new_exam را دوباره اجرا کنید.")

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
