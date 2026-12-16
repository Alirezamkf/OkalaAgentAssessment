"""Focused HR account management and authorization tests (Issue #245).

These exercise the real API routes with an isolated SQLite database and the
existing #82 session services. Role and target identity always come from
persisted state; the client never supplies an actor role.
"""

from datetime import timedelta
import logging
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.password import hash_password, verify_password
from app.database.connection import get_db
from app.api.dependencies.profile_images import get_profile_image_service
from app.main import app
from app.models.user_session import UserSession
from app.domain.hr_roles import HRRole
from app.models.user import User
from app.services.user_session import issue_session, revoke_session
from app.storage.filesystem_question_image_storage import (
    FileSystemQuestionImageStorage,
)
from app.storage.question_image_service import QuestionImageService

PASSWORD = "a-very-strong-password"


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
            "is_system_account BOOLEAN NOT NULL DEFAULT 0, "
            "role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE user_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "user_id INTEGER NOT NULL, issued_at DATETIME NOT NULL, "
            "expires_at DATETIME NOT NULL, revoked_at DATETIME)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def make_hr(db: Session, username: str, role: HRRole) -> User:
    user = User(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Test",
        last_name="User",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    user.role = role.value
    db.commit()
    return user


def make_technical(db: Session, username: str = "tech.user", password: str = PASSWORD) -> User:
    user = User(
        username=username,
        password_hash=hash_password(password),
        first_name="Technical User",
        last_name="",
        position="Technical Support",
        role="TechnicalSupport",
        display_name="Technical User",
    )
    db.add(user)
    db.commit()
    return user


def auth_header(db: Session, username: str) -> dict[str, str]:
    user = db.scalar(select(User).where(User.username == username))
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


CREATE_PATH = "/api/v1/hr/accounts"


def create_payload(username: str = "new.hr", role: str = "HR") -> dict:
    return {
        "username": username,
        "password": PASSWORD,
        "first_name": "New",
        "last_name": "Hr",
        "position": "Recruiter",
        "role": role,
    }


def roles(db: Session) -> dict[str, str]:
    return {
        user.username: user.role
        for user in db.scalars(select(User))
    }


# Assessment-area permissions are unchanged: all three roles keep their role
# value in the trusted authentication response.
@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_all_hr_roles_keep_the_same_assessment_role(client, db, role) -> None:
    make_hr(db, "actor", role)
    response = client.post(
        "/api/v1/auth/staff-login",
        json={
            "username": "actor",
            "password": PASSWORD,
        },
    )
    assert response.status_code == 200
    assert response.json()["identity"]["hr_role"] == role.value


# Account creation authorization.
def test_hr_cannot_create_hr_account(client, db) -> None:
    make_hr(db, "plain.hr", HRRole.HR)
    response = client.post(
        CREATE_PATH, json=create_payload(), headers=auth_header(db, "plain.hr")
    )
    assert response.status_code == 403
    assert db.scalar(select(User).where(User.username == "new.hr")) is None


@pytest.mark.parametrize("actor_role", [HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_management_roles_can_create_ordinary_hr_accounts(client, db, actor_role) -> None:
    make_hr(db, "actor", actor_role)
    response = client.post(
        CREATE_PATH, json=create_payload(), headers=auth_header(db, "actor")
    )
    assert response.status_code == 201
    assert response.json()["role"] == "HR"
    assert roles(db)["new.hr"] == "HR"


def test_hr_admin_can_create_hr_but_not_hr_admin(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    ok = client.post(
        CREATE_PATH, json=create_payload("new.hr", "HR"), headers=auth_header(db, "actor")
    )
    denied = client.post(
        CREATE_PATH,
        json=create_payload("new.admin", "HRAdmin"),
        headers=auth_header(db, "actor"),
    )
    assert ok.status_code == 201
    assert denied.status_code == 403
    assert db.scalar(select(User).where(User.username == "new.admin")) is None


def test_hr_management_can_create_hr_admin(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    response = client.post(
        CREATE_PATH,
        json=create_payload("new.admin", "HRAdmin"),
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 201
    assert roles(db)["new.admin"] == "HRAdmin"


def test_no_application_operation_can_create_hrmanagement(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    response = client.post(
        CREATE_PATH,
        json=create_payload("new.manager", "HRManagement"),
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 422
    assert db.scalar(select(User).where(User.username == "new.manager")) is None


def test_created_account_hashes_password_and_has_no_plaintext(client, db, caplog) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            CREATE_PATH, json=create_payload(), headers=auth_header(db, "actor")
        )
    assert response.status_code == 201
    created = db.scalar(select(User).where(User.username == "new.hr"))
    assert created.password_hash.startswith("$argon2id$")
    assert created.password_hash != PASSWORD
    assert verify_password(PASSWORD, created.password_hash)
    assert PASSWORD not in caplog.text
    assert created.password_hash not in caplog.text


def test_duplicate_hr_username_is_rejected(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    make_hr(db, "taken", HRRole.HR)
    response = client.post(
        CREATE_PATH,
        json=create_payload("taken"),
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 409
    assert len(list(db.scalars(select(User)))) == 2


def test_technical_username_blocks_hr_creation(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    make_technical(db, "tech.only")
    response = client.post(
        CREATE_PATH,
        json=create_payload("tech.only"),
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 409
    technical_user = db.scalar(select(User).where(User.username == "tech.only"))
    assert technical_user.role == "TechnicalSupport"


def test_invalid_request_fields_are_rejected(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    payload = create_payload()
    payload.pop("first_name")
    response = client.post(CREATE_PATH, json=payload, headers=auth_header(db, "actor"))
    assert response.status_code == 422


def test_client_cannot_choose_identity_or_account_source(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    payload = create_payload()
    payload["identity_type"] = "TECHNICAL_SUPPORT"
    payload["account_source"] = "TechnicalSupport"
    response = client.post(CREATE_PATH, json=payload, headers=auth_header(db, "actor"))
    assert response.status_code == 422


# HRAdmin grant/revoke authorization.
def grant_path(target_id: int) -> str:
    return f"/api/v1/hr/accounts/{target_id}/grant-hr-admin"


def revoke_path(target_id: int) -> str:
    return f"/api/v1/hr/accounts/{target_id}/revoke-hr-admin"


@pytest.mark.parametrize("actor_role", [HRRole.HR, HRRole.HR_ADMIN])
def test_non_hrmanagement_cannot_grant_or_revoke(client, db, actor_role) -> None:
    actor = make_hr(db, "actor", actor_role)
    target = make_hr(db, "target", HRRole.HR_ADMIN)
    headers = auth_header(db, "actor")
    assert client.post(grant_path(target.id), headers=headers).status_code == 403
    assert client.post(revoke_path(target.id), headers=headers).status_code == 403
    assert roles(db)["target"] == "HRAdmin"
    assert actor.id != target.id or actor_role is not HRRole.HR_ADMIN


def test_hrmanagement_can_grant_and_revoke_hr_admin(client, db, caplog) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    target = make_hr(db, "target", HRRole.HR)
    headers = auth_header(db, "actor")
    with caplog.at_level(logging.INFO):
        granted = client.post(grant_path(target.id), headers=headers)
        assert granted.status_code == 200
        assert roles(db)["target"] == "HRAdmin"
        revoked = client.post(revoke_path(target.id), headers=headers)
    assert revoked.status_code == 200
    assert roles(db)["target"] == "HR"
    assert "hr_admin_granted" in caplog.text
    assert "hr_admin_revoked" in caplog.text
    assert PASSWORD not in caplog.text


def test_hrmanagement_cannot_grant_or_revoke_hrmanagement(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    target = make_hr(db, "target", HRRole.HR_MANAGEMENT)
    headers = auth_header(db, "actor")
    assert client.post(grant_path(target.id), headers=headers).status_code == 422
    assert client.post(revoke_path(target.id), headers=headers).status_code == 422
    assert roles(db)["target"] == "HRManagement"


def test_repeated_grant_and_revoke_are_safe(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    target = make_hr(db, "target", HRRole.HR)
    headers = auth_header(db, "actor")
    assert client.post(grant_path(target.id), headers=headers).status_code == 200
    assert client.post(grant_path(target.id), headers=headers).status_code == 200
    assert roles(db)["target"] == "HRAdmin"
    assert client.post(revoke_path(target.id), headers=headers).status_code == 200
    assert client.post(revoke_path(target.id), headers=headers).status_code == 200
    assert roles(db)["target"] == "HR"


def test_nonexistent_target_is_404(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    response = client.post(grant_path(999999), headers=auth_header(db, "actor"))
    assert response.status_code == 404


def test_technical_session_cannot_access_hr_management(client, db) -> None:
    make_technical(db, "tech.only")
    user = db.scalar(select(User).where(User.username == "tech.only"))
    issued = issue_session(db, user.id)
    db.commit()
    headers = {"Authorization": f"Bearer {issued.raw_token}"}
    assert client.post(CREATE_PATH, json=create_payload(), headers=headers).status_code == 401


@pytest.mark.parametrize("header", [None, "Bearer malformed.token"])
def test_missing_or_invalid_session_is_rejected(client, db, header) -> None:
    headers = {"Authorization": header} if header else {}
    response = client.post(CREATE_PATH, json=create_payload(), headers=headers)
    assert response.status_code == 401


def test_expired_and_revoked_sessions_are_rejected(client, db) -> None:
    from datetime import datetime, timedelta, timezone

    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    user = db.scalar(select(User).where(User.username == "actor"))
    expired = issue_session(db, user.id, lifetime_seconds=1)
    expired.session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    revoked = issue_session(db, user.id)
    revoked.session.revoked_at = datetime.now(timezone.utc)
    db.commit()
    for issued in (expired, revoked):
        response = client.post(
            CREATE_PATH,
            json=create_payload(),
            headers={"Authorization": f"Bearer {issued.raw_token}"},
        )
        assert response.status_code == 401


def test_hr_management_routes_do_not_expose_candidate_data(client, db) -> None:
    paths = {route.path for route in app.routes}
    assert not any(
        "candidate" in path or "answer" in path
        for path in paths
        if path.startswith("/api/v1/hr")
    )


def technical_payload(username: str = "new.tech") -> dict:
    return {
        "username": username,
        "password": PASSWORD,
        "first_name": "New",
        "last_name": "Technical",
        "position": "Support Engineer",
    }


@pytest.mark.parametrize("actor_role", [HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_management_roles_can_create_technical_support_accounts(
    client, db, actor_role
) -> None:
    make_hr(db, "actor", actor_role)
    response = client.post(
        "/api/v1/hr/technical-support-accounts",
        json=technical_payload(),
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 201
    assert response.json()["role"] == "TechnicalSupport"
    created = db.scalar(select(User).where(User.username == "new.tech"))
    assert created.role == "TechnicalSupport"
    assert created.first_name == "New"
    assert created.last_name == "Technical"
    assert created.position == "Support Engineer"


def test_hr_cannot_list_or_create_technical_support_accounts(client, db) -> None:
    make_hr(db, "plain.hr", HRRole.HR)
    headers = auth_header(db, "plain.hr")
    assert client.get("/api/v1/hr/accounts", headers=headers).status_code == 403
    response = client.post(
        "/api/v1/hr/technical-support-accounts",
        json=technical_payload(),
        headers=headers,
    )
    assert response.status_code == 403
    assert db.scalar(select(User).where(User.username == "new.tech")) is None


def test_technical_creation_rejects_role_override_and_duplicate_username(
    client, db
) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    invalid_role = client.post(
        "/api/v1/hr/technical-support-accounts",
        json={**technical_payload("invalid.tech"), "role": "HR"},
        headers=auth_header(db, "actor"),
    )
    assert invalid_role.status_code == 422

    make_technical(db, "taken.tech")
    duplicate = client.post(
        "/api/v1/hr/technical-support-accounts",
        json=technical_payload("taken.tech"),
        headers=auth_header(db, "actor"),
    )
    assert duplicate.status_code == 409


@pytest.mark.parametrize("actor_role", [HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_account_list_filters_and_omits_sensitive_fields(
    client, db, actor_role
) -> None:
    make_hr(db, "actor", actor_role)
    make_hr(db, "person.hr", HRRole.HR)
    make_technical(db, "person.tech")
    headers = auth_header(db, "actor")

    response = client.get(
        "/api/v1/hr/accounts?search=Technical&account_type=TechnicalSupport",
        headers=headers,
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 1
    assert payload["items"][0]["username"] == "person.tech"
    assert payload["items"][0]["account_type"] == "TechnicalSupport"
    assert payload["items"][0]["role"] == "TechnicalSupport"
    assert payload["page"] == 1
    assert "password_hash" not in payload["items"][0]
    assert "profile_image_path" not in payload["items"][0]


def _png_bytes() -> bytes:
    image = Image.new("RGB", (2, 2), color=(30, 80, 120))
    content = BytesIO()
    image.save(content, format="PNG")
    return content.getvalue()


def test_profile_image_upload_attach_and_authorized_retrieval(
    client, db, tmp_path
) -> None:
    make_hr(db, "manager", HRRole.HR_MANAGEMENT)
    make_hr(db, "plain.hr", HRRole.HR)
    image_service = QuestionImageService(
        FileSystemQuestionImageStorage(tmp_path / "profile-images")
    )
    app.dependency_overrides[get_profile_image_service] = lambda: image_service
    manager_headers = auth_header(db, "manager")

    uploaded = client.post(
        "/api/v1/hr/profile-images",
        headers=manager_headers,
        files={"file": ("profile.png", _png_bytes(), "image/png")},
    )
    assert uploaded.status_code == 201
    reference = uploaded.json()["profile_image_reference"]
    assert str(tmp_path) not in uploaded.text

    created = client.post(
        CREATE_PATH,
        json={
            **create_payload("image.hr"),
            "profile_image_reference": reference,
        },
        headers=manager_headers,
    )
    assert created.status_code == 201
    assert db.scalar(
        select(User.profile_image_reference).where(User.username == "image.hr")
    ) == reference

    listing = client.get("/api/v1/hr/accounts", headers=manager_headers)
    item = next(
        item for item in listing.json()["items"] if item["username"] == "image.hr"
    )
    assert item["profile_image_reference"] == reference
    assert item["profile_image_url"] == f"/api/v1/hr/profile-images/{reference}"

    image = client.get(item["profile_image_url"], headers=manager_headers)
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png"
    assert image.headers["cache-control"] == "private, no-store"
    assert image.content == _png_bytes()
    assert (
        client.get(item["profile_image_url"], headers=auth_header(db, "plain.hr"))
        .status_code
        == 200
    )
    make_hr(db, "admin.hr", HRRole.HR_ADMIN)
    assert (
        client.get(item["profile_image_url"], headers=auth_header(db, "admin.hr"))
        .status_code
        == 200
    )
    make_technical(db, "other.tech")
    assert (
        client.get(item["profile_image_url"], headers=auth_header(db, "other.tech"))
        .status_code
        == 200
    )
    assert (
        client.delete(item["profile_image_url"], headers=manager_headers).status_code
        == 409
    )


def test_invalid_profile_image_reference_is_rejected(client, db, tmp_path) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    app.dependency_overrides[get_profile_image_service] = lambda: QuestionImageService(
        FileSystemQuestionImageStorage(tmp_path / "profile-images")
    )
    response = client.post(
        CREATE_PATH,
        json={
            **create_payload("invalid.image"),
            "profile_image_reference": "not-a-stored-image",
        },
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 422
    assert db.scalar(
        select(User).where(User.username == "invalid.image")
    ) is None


@pytest.mark.parametrize(
    "filename,content,content_type",
    [
        ("not-image.png", b"not an image", "image/png"),
        ("wrong-type.jpg", _png_bytes(), "image/jpeg"),
        (
            "oversized.png",
            b"x" * (5 * 1024 * 1024 + 1),
            "image/png",
        ),
    ],
)
def test_profile_image_upload_validates_content_and_size(
    client, db, tmp_path, filename, content, content_type
) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    app.dependency_overrides[get_profile_image_service] = lambda: QuestionImageService(
        FileSystemQuestionImageStorage(tmp_path / "profile-images")
    )
    response = client.post(
        "/api/v1/hr/profile-images",
        headers=auth_header(db, "actor"),
        files={"file": (filename, content, content_type)},
    )
    if filename == "wrong-type.jpg":
        assert response.status_code == 201
        image = client.get(
            response.json()["profile_image_url"],
            headers=auth_header(db, "actor"),
        )
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/png"
    else:
        assert response.status_code == 422


def test_profile_image_upload_requires_management_role(client, db) -> None:
    make_hr(db, "plain.hr", HRRole.HR)
    headers = auth_header(db, "plain.hr")
    assert (
        client.post(
            "/api/v1/hr/profile-images",
            headers=headers,
            files={"file": ("profile.png", _png_bytes(), "image/png")},
        ).status_code
        == 403
    )
    assert (
        client.delete(
            "/api/v1/hr/profile-images/opaque-reference-1234567890",
            headers=headers,
        ).status_code
        == 403
    )


def test_profile_image_requires_valid_active_session(client, db, tmp_path) -> None:
    user = make_hr(db, "image.reader", HRRole.HR)
    image_service = QuestionImageService(
        FileSystemQuestionImageStorage(tmp_path / "profile-images")
    )
    stored = image_service.store(BytesIO(_png_bytes()))
    app.dependency_overrides[get_profile_image_service] = lambda: image_service
    url = f"/api/v1/hr/profile-images/{stored.identifier}"

    assert client.get(url).status_code == 401
    assert (
        client.get(url, headers={"Authorization": "Bearer invalid-token"}).status_code
        == 401
    )

    expired = issue_session(db, user.id)
    expired.session.expires_at -= timedelta(days=1)
    db.commit()
    assert (
        client.get(url, headers={"Authorization": f"Bearer {expired.raw_token}"})
        .status_code
        == 401
    )

    revoked = issue_session(db, user.id)
    revoke_session(db, revoked.raw_token)
    db.commit()
    assert (
        client.get(url, headers={"Authorization": f"Bearer {revoked.raw_token}"})
        .status_code
        == 401
    )
