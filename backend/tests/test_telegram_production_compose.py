from pathlib import Path

import yaml


def test_production_telegram_bot_receives_optional_openai_key():
    compose_path = Path(__file__).resolve().parents[2] / "docker-compose.prod.yml"
    config = yaml.safe_load(compose_path.read_text(encoding="utf-8"))

    telegram_environment = config["services"]["telegram-bot"]["environment"]
    assert telegram_environment["OPENAI_API_KEY"] == "${OPENAI_API_KEY:-}"
