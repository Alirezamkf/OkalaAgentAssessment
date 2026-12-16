"""Print a secret-free Redis endpoint fingerprint and test connectivity."""
import hashlib
import hmac
import os
from urllib.parse import urlsplit

from redis import Redis

url = os.getenv("REDIS_URL", "").strip()
if not url:
    print("redis_fingerprint=missing status=unavailable")
    raise SystemExit(2)
parsed = urlsplit(url)
try:
    database = int((parsed.path or "/0").lstrip("/") or "0")
    port = parsed.port or (6380 if parsed.scheme == "rediss" else 6379)
except ValueError:
    database, port = -1, -1
endpoint = f"{parsed.scheme.lower()}://{(parsed.hostname or '').lower()}:{port}/db:{database}"
key = os.getenv("TELEGRAM_DIAGNOSTIC_FINGERPRINT_KEY", "").encode()
digest = hmac.new(key, endpoint.encode(), hashlib.sha256).hexdigest() if len(key) >= 32 else hashlib.sha256(endpoint.encode()).hexdigest()
print(f"redis_fingerprint=sha256:{digest[:16]} db:{database}")
client = Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)
try:
    client.ping()
    print("redis_status=available")
except Exception as error:
    print(f"redis_status=unavailable error_type={type(error).__name__}")
    raise SystemExit(1)
finally:
    client.close()
