"""Initial system-account bootstrap, protection, and password-change tests."""

import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, delete, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import load_initial_hr_management_credentials
from app.core.password import verify_password
from app.database.connection import get_db
from app.domain.hr_roles import HRRole
from app.main import app
from app.models.user import User
from app.services.initial_hr_management import (
    InitialHRManagementError,
    bootstrap_initial_hr_management,
)
from app.services import initial_hr_management as initial_hr_management_service
from app.services.staff_password import (
    StaffPasswordChangeError,
    change_staff_password,
)
from app.services.user_session import AuthenticatedHR, issue_session
from app.storage.filesystem_question_image_storage import FileSystemQuestionImageStorage
from app.storage.question_image_service import (
    QuestionImageLimits,
    QuestionImageService,
)


BACKEND_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    BACKEND_ROOT
    / "alembic"
    / "versions"
    / "20261208_0000_protect_initial_hr_management.py"
)


def _migration_module():
    spec = importlib.util.spec_from_file_location(
        "protect_initial_hr_management", MIGRATION_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def db_session(tmp_path):
    engine = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'initial-hr-management.db'}",
        connect_args={"check_same_thread": False},
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY, "
            "username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, "
            "first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, "
            "position VARCHAR(150) NOT NULL, "
            "display_name VARCHAR(255), "
            "role VARCHAR(32), "
            "profile_image_reference VARCHAR(500), "
            "CONSTRAINT ck_users_role_allowed CHECK "
            "(role IS NULL OR role IN "
            "('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport')))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE user_sessions ("
            "id INTEGER PRIMARY KEY, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
            "issued_at DATETIME NOT NULL, "
            "expires_at DATETIME NOT NULL, "
            "revoked_at DATETIME)"
        )

    with engine.begin() as connection:
        migration_context = MigrationContext.configure(connection)
        with Operations.context(migration_context):
            _migration_module().upgrade()

    session_factory = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
    with session_factory() as session:
        yield session
    engine.dispose()


@pytest.fixture
def profile_image_service(tmp_path):
    return QuestionImageService(
        FileSystemQuestionImageStorage(tmp_path / "profile-images"),
        limits=QuestionImageLimits(max_bytes=5 * 1024 * 1024, max_pixels=40_000_000),
    )


def test_bootstrap_creates_argon2id_system_account(
    db_session: Session,
    profile_image_service: QuestionImageService,
    tmp_path: Path,
):
    password = "bootstrap-password-not-stored"

    account = bootstrap_initial_hr_management(
        db_session, username="initial-hr", password=password,
        profile_image_service=profile_image_service,
    )
    db_session.commit()
    stored = db_session.get(User, account.id)

    assert stored is not None
    assert stored.username == "initial-hr"
    assert stored.first_name == "علیرضا"
    assert stored.last_name == "فراهانی"
    assert stored.position == "مدیر سیستم"
    assert stored.role == "HRManagement"
    assert stored.is_system_account is True
    assert stored.password_hash.startswith("$argon2id$")
    assert password not in stored.password_hash
    assert verify_password(password, stored.password_hash)
    assert stored.profile_image_reference
    stored_image = profile_image_service.retrieve(stored.profile_image_reference)
    assert stored_image.content_type == "image/jpeg"
    assert stored_image.content == initial_hr_management_service.INITIAL_PROFILE_IMAGE_PATH.read_bytes()
    assert len(list((tmp_path / "profile-images").glob("*"))) == 1


def test_bootstrap_is_idempotent_and_does_not_overwrite_account(
    db_session: Session,
    profile_image_service: QuestionImageService,
    tmp_path: Path,
):
    original = bootstrap_initial_hr_management(
        db_session, username="initial-hr", password="original-password",
        profile_image_service=profile_image_service,
    )
    db_session.commit()
    original.password_hash = "preserved-hash"
    original.position = "Preserved position"
    db_session.commit()

    repeated = bootstrap_initial_hr_management(
        db_session, username="initial-hr", password="replacement-password",
        profile_image_service=profile_image_service,
    )

    assert repeated.id == original.id
    assert repeated.password_hash == "preserved-hash"
    assert repeated.position == "Preserved position"
    assert repeated.profile_image_reference == original.profile_image_reference
    assert len(list((tmp_path / "profile-images").glob("*"))) == 1


def test_existing_system_account_without_image_gets_default_without_other_changes(
    db_session: Session,
    profile_image_service: QuestionImageService,
):
    account = User(
        username="initial-hr",
        password_hash="preserved-hash",
        first_name="Existing",
        last_name="Manager",
        position="Preserved position",
        role="HRManagement",
        is_system_account=True,
        profile_image_reference=None,
    )
    db_session.add(account)
    db_session.commit()

    bootstrapped = bootstrap_initial_hr_management(
        db_session,
        username="initial-hr",
        password="replacement-password",
        profile_image_service=profile_image_service,
    )

    assert bootstrapped.id == account.id
    assert bootstrapped.password_hash == "preserved-hash"
    assert bootstrapped.first_name == "Existing"
    assert bootstrapped.position == "Preserved position"
    assert bootstrapped.profile_image_reference
    assert profile_image_service.retrieve(bootstrapped.profile_image_reference).content_type == "image/jpeg"


@pytest.mark.parametrize(
    ("image_content", "missing", "log_message"),
    [
        (None, True, "is missing"),
        (b"not an image", False, "is invalid"),
    ],
)
def test_missing_or_invalid_default_image_does_not_block_account_creation(
    db_session: Session,
    profile_image_service: QuestionImageService,
    tmp_path: Path,
    monkeypatch,
    caplog,
    image_content: bytes | None,
    missing: bool,
    log_message: str,
):
    source = tmp_path / "broken.jpeg"
    if not missing:
        source.write_bytes(image_content)
    monkeypatch.setattr(
        initial_hr_management_service, "INITIAL_PROFILE_IMAGE_PATH", source
    )

    account = bootstrap_initial_hr_management(
        db_session,
        username="initial-hr",
        password="initial-password",
        profile_image_service=profile_image_service,
    )

    assert account.is_system_account is True
    assert account.profile_image_reference is None
    assert log_message in caplog.text


def test_bootstrap_refuses_to_take_over_existing_non_system_username(
    db_session: Session, profile_image_service: QuestionImageService,
):
    db_session.add(
        User(
            id=5,
            username="claimed",
            password_hash="$argon2id$existing",
            first_name="Existing",
            last_name="User",
            position="HR",
            role="HR",
            is_system_account=False,
        )
    )
    db_session.commit()

    with pytest.raises(InitialHRManagementError, match="non-system"):
        bootstrap_initial_hr_management(
            db_session, username="claimed", password="new-password",
            profile_image_service=profile_image_service,
        )

    owner = db_session.query(User).filter_by(username="claimed").one()
    assert owner.role == "HR"
    assert owner.is_system_account is False


def test_migration_protects_system_account_from_delete_or_role_change(
    db_session: Session, profile_image_service: QuestionImageService,
):
    account = bootstrap_initial_hr_management(
        db_session, username="initial-hr", password="initial-password",
        profile_image_service=profile_image_service,
    )
    db_session.commit()

    with pytest.raises(IntegrityError):
        db_session.execute(delete(User).where(User.id == account.id))
    db_session.rollback()

    account = db_session.get(User, account.id)
    assert account is not None
    with pytest.raises(IntegrityError):
        db_session.execute(
            update(User).where(User.id == account.id).values(role="HR")
        )
    db_session.rollback()
    with pytest.raises(IntegrityError):
        db_session.execute(
            update(User).where(User.id == account.id).values(role=None)
        )
    db_session.rollback()

    preserved = db_session.get(User, account.id)
    assert preserved is not None
    assert preserved.role == "HRManagement"
    assert preserved.is_system_account is True


def test_system_account_password_can_be_changed_with_reauthentication(
    db_session: Session, profile_image_service: QuestionImageService,
):
    account = bootstrap_initial_hr_management(
        db_session, username="initial-hr", password="initial-password",
        profile_image_service=profile_image_service,
    )
    current_session = issue_session(db_session, account.id)
    other_session = issue_session(db_session, account.id)
    db_session.commit()
    actor = AuthenticatedHR(
        hr_user=account,
        role=HRRole.HR_MANAGEMENT,
        session=current_session.session,
    )

    change_staff_password(
        db_session,
        actor,
        current_password="initial-password",
        new_password="changed-password",
    )
    db_session.commit()

    db_session.refresh(account)
    db_session.refresh(current_session.session)
    db_session.refresh(other_session.session)
    assert verify_password("changed-password", account.password_hash)
    assert not verify_password("initial-password", account.password_hash)
    assert current_session.session.revoked_at is None
    assert other_session.session.revoked_at is not None


def test_password_change_requires_correct_current_password(
    db_session: Session, profile_image_service: QuestionImageService
):
    account = bootstrap_initial_hr_management(
        db_session, username="initial-hr", password="initial-password",
        profile_image_service=profile_image_service,
    )
    current_session = issue_session(db_session, account.id)
    db_session.commit()
    actor = AuthenticatedHR(
        hr_user=account,
        role=HRRole.HR_MANAGEMENT,
        session=current_session.session,
    )

    with pytest.raises(StaffPasswordChangeError):
        change_staff_password(
            db_session,
            actor,
            current_password="wrong-password",
            new_password="changed-password",
        )

    assert verify_password("initial-password", account.password_hash)


def test_authenticated_password_change_endpoint_updates_system_password(
    db_session: Session, profile_image_service: QuestionImageService,
):
    account = bootstrap_initial_hr_management(
        db_session, username="initial-hr", password="initial-password",
        profile_image_service=profile_image_service,
    )
    issued = issue_session(db_session, account.id)
    db_session.commit()
    session_factory = sessionmaker(
        bind=db_session.get_bind(), class_=Session, expire_on_commit=False
    )

    def override_get_db():
        with session_factory() as request_session:
            yield request_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        response = TestClient(app).post(
            "/api/v1/auth/change-password",
            headers={"Authorization": f"Bearer {issued.raw_token}"},
            json={
                "current_password": "initial-password",
                "new_password": "updated-password",
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 204
    db_session.refresh(account)
    assert verify_password("updated-password", account.password_hash)


def test_initial_account_credentials_are_required_and_secret_safe():
    with pytest.raises(RuntimeError, match="INITIAL_HR_MANAGEMENT_USERNAME"):
        load_initial_hr_management_credentials({})

    username, password = load_initial_hr_management_credentials(
        {
            "INITIAL_HR_MANAGEMENT_USERNAME": "initial-hr",
            "INITIAL_HR_MANAGEMENT_PASSWORD": "do-not-print",
        }
    )
    assert username == "initial-hr"
    assert "do-not-print" not in repr(password)
