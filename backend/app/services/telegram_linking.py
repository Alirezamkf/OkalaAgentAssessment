"""Ephemeral Telegram account pairing state; PostgreSQL is never modified."""
from __future__ import annotations

import hashlib
import os
import secrets
from urllib.parse import urlsplit
from typing import Protocol

from redis import Redis


CHALLENGE_TTL_SECONDS = 300
LINK_TTL_SECONDS = 30 * 24 * 60 * 60
_CHALLENGE_PREFIX = "okala:telegram:challenge:"
_LINK_PREFIX = "okala:telegram:link:"
_USER_PREFIX = "okala:telegram:user:"


class RedisLike(Protocol):
    def set(self, name: str, value: str, *, ex: int, nx: bool = False): ...
    def getdel(self, name: str): ...
    def get(self, name: str): ...
    def delete(self, *names: str): ...
    def ttl(self, name: str): ...
    def exists(self, name: str): ...


def redis_endpoint_fingerprint(url: str) -> str:
    """Stable safe comparison of Redis host, port, and database index."""
    parsed = urlsplit(url)
    try:
        database = int((parsed.path or "/0").lstrip("/") or "0")
        port = parsed.port or (6380 if parsed.scheme == "rediss" else 6379)
    except ValueError:
        database, port = -1, -1
    endpoint = f"{parsed.scheme.lower()}://{(parsed.hostname or '').lower()}:{port}/db:{database}"
    key = os.getenv("TELEGRAM_DIAGNOSTIC_FINGERPRINT_KEY", "").encode()
    digest = hmac.new(key, endpoint.encode(), hashlib.sha256).hexdigest() if len(key) >= 32 else hashlib.sha256(endpoint.encode()).hexdigest()
    return f"sha256:{digest[:16]} db:{database}"


def challenge_key(code: str) -> str:
    return _CHALLENGE_PREFIX + _digest(code)


def inspect_pairing_code(redis: RedisLike, code: str) -> tuple[bool, int]:
    """Non-consuming existence/TTL check. Never retrieves the stored value."""
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return False, -2
    key = challenge_key(code)
    ttl = int(redis.ttl(key))
    exists = bool(redis.exists(key))
    return exists and ttl >= 0, ttl


def _digest(code: str) -> str:
    return hashlib.sha256(code.encode("ascii")).hexdigest()


def issue_pairing_code(redis: RedisLike, telegram_user_id: int) -> str:
    if isinstance(telegram_user_id, bool) or telegram_user_id <= 0:
        raise ValueError("Invalid Telegram user")
    for _ in range(5):
        code = f"{secrets.randbelow(1_000_000):06d}"
        if redis.set(
            challenge_key(code),
            str(telegram_user_id),
            ex=CHALLENGE_TTL_SECONDS,
            nx=True,
        ):
            return code
    raise RuntimeError("Could not allocate pairing code")


def consume_pairing_code(redis: RedisLike, code: str) -> int | None:
    if len(code) != 6 or not code.isascii() or not code.isdigit():
        return None
    value = redis.getdel(_CHALLENGE_PREFIX + _digest(code))
    if value is None:
        return None
    try:
        telegram_user_id = int(value)
    except (TypeError, ValueError):
        return None
    return telegram_user_id if telegram_user_id > 0 else None


def link_telegram_user(redis: RedisLike, telegram_user_id: int, user_id: int) -> None:
    if telegram_user_id <= 0 or user_id <= 0:
        raise ValueError("Invalid account identifier")
    # A Telegram account and an Okala account each have at most one active link.
    previous_user = redis.get(_LINK_PREFIX + str(telegram_user_id))
    if previous_user is not None:
        redis.delete(_USER_PREFIX + str(previous_user))
    previous_telegram = redis.get(_USER_PREFIX + str(user_id))
    if previous_telegram is not None:
        redis.delete(_LINK_PREFIX + str(previous_telegram))
    redis.set(_LINK_PREFIX + str(telegram_user_id), str(user_id), ex=LINK_TTL_SECONDS)
    redis.set(_USER_PREFIX + str(user_id), str(telegram_user_id), ex=LINK_TTL_SECONDS)


def unlink_user(redis: RedisLike, user_id: int) -> None:
    telegram_user = redis.get(_USER_PREFIX + str(user_id))
    if telegram_user is not None:
        redis.delete(_LINK_PREFIX + str(telegram_user))
    redis.delete(_USER_PREFIX + str(user_id))


def linked_telegram_user(redis: RedisLike, user_id: int) -> int | None:
    value = redis.get(_USER_PREFIX + str(user_id))
    if value is None:
        return None
    try:
        telegram_user_id = int(value)
    except (TypeError, ValueError):
        return None
    return telegram_user_id if telegram_user_id > 0 else None


def resolve_telegram_user(redis: RedisLike, telegram_user_id: int) -> int | None:
    value = redis.get(_LINK_PREFIX + str(telegram_user_id))
    if value is None:
        return None
    try:
        user_id = int(value)
    except (TypeError, ValueError):
        return None
    return user_id if user_id > 0 else None


def create_redis_client(url: str) -> Redis:
    return Redis.from_url(url, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
