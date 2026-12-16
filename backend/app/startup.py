"""Run database migrations and initial-account provisioning before serving."""

from pathlib import Path

import uvicorn
from alembic import command
from alembic.config import Config

from app.core.config import load_initial_hr_management_credentials
from app.api.dependencies.profile_images import get_profile_image_service
from app.database.connection import SessionLocal
from app.services.initial_hr_management import bootstrap_initial_hr_management


BACKEND_ROOT = Path(__file__).resolve().parents[1]


def initialize_database() -> None:
    """Apply all migrations, then provision the configured system account."""

    username, password = load_initial_hr_management_credentials()
    alembic_config = Config(str(BACKEND_ROOT / "alembic.ini"))
    command.upgrade(alembic_config, "head")

    with SessionLocal.begin() as db:
        bootstrap_initial_hr_management(
            db,
            username=username,
            password=password.get_secret_value(),
            profile_image_service=get_profile_image_service(),
        )


def main() -> None:
    initialize_database()
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
