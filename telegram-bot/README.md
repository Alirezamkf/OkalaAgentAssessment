# Okala Telegram Bot

A standalone Telegram bot worker. It uses **long polling** through Telegram's
outbound HTTPS API; it does not expose an HTTP server, webhook, public IP, or
custom domain.

## Current scope

The bot provides informational commands:

- `/start`
- `/help`
- `/about`
- `/support`

Phase two adds safe handling for ordinary text and unsupported message types.
Unrecognized text receives a short notice that the feature is not available;
unsupported content receives a help hint. Telegram API and unexpected update
handler failures are logged by exception type only. Exception messages,
message contents, user details, and bot tokens are not written to logs.

This remains a standalone informational bot. It does not authenticate users,
read candidate or HR information, call the Okala backend, access PostgreSQL,
or invoke the Agent Service. No database schema or data changes are required.

## Run locally

Python 3.12 or newer is recommended.

1. Create a bot with Telegram's BotFather and copy its token.
2. Set `TELEGRAM_BOT_TOKEN` in your shell or environment manager. Do not commit
   the token or paste it into source code.
3. Install dependencies and start the worker:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   $env:TELEGRAM_BOT_TOKEN = "your-token"
   python bot.py
   ```

The process must be running to receive updates. Stop it with Ctrl+C.

## Run with Docker

Build from this directory:

```sh
docker build -t okala-telegram-bot .
docker run --rm -e TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" okala-telegram-bot
```

The container makes outbound HTTPS requests to Telegram. No inbound port needs
to be published.

## Run with the project Compose stack

The bot is opt-in and does not start with the normal Compose stack. Add
`TELEGRAM_BOT_TOKEN` to the local, uncommitted root `.env` file, then enable
the `telegram` profile:

```sh
docker compose --profile telegram up --build telegram-bot
```

For production:

```sh
docker compose -f docker-compose.prod.yml --profile telegram up --build -d telegram-bot
```

The service has no published ports and only needs outbound HTTPS access to
Telegram. Without the profile, it is not started.

## Next integration boundary

Any future Okala feature integration must go through authenticated backend
APIs. The bot must never connect directly to PostgreSQL. User identity linking
and persistence must use existing approved backend capabilities; any proposal
requiring a database schema change is out of scope unless separately approved.
