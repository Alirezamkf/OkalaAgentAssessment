# Okala Telegram Bot

A standalone Telegram bot worker. It uses **long polling** through Telegram's
outbound HTTPS API; it does not expose an HTTP server, webhook, public IP, or
custom domain.

## Scope of this first step

The bot currently provides static informational commands only:

- `/start`
- `/help`
- `/about`
- `/support`

It does not authenticate users, read candidate or HR information, call the
Okala backend, access PostgreSQL, or invoke the Agent Service. No database
schema or data changes are required.

## Run locally

Python 3.12 or newer is recommended.

1. Create a bot with Telegram's BotFather and copy its token.
2. In this directory, create a local environment file based on `.env.example`.
3. Set `TELEGRAM_BOT_TOKEN` in your shell or environment manager. Do not commit
   the token or paste it into source code.
4. Install dependencies and start the worker:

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

## Next integration boundary

Any future Okala feature integration must go through authenticated backend
APIs. The bot must never connect directly to PostgreSQL. User identity linking
and persistence must use existing approved backend capabilities; any proposal
requiring a database schema change is out of scope unless separately approved.
