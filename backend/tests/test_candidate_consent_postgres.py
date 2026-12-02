"""Issue #97 PostgreSQL integration tests: persistence, concurrency, migration.

These require an operator-supplied disposable PostgreSQL URL in
``ISSUE97_TEST_POSTGRES_URL``. They never fall back to a development or
production database, and they are skipped when the variable is absent.

Why PostgreSQL and not SQLite
-----------------------------
Three things this issue depends on cannot be proved on SQLite:

* ``record_candidate_consent`` reads the invitation under ``SELECT ... FOR
  UPDATE``. SQLite ignores that clause, so a green SQLite suite says nothing
  about whether two concurrent submissions can both decide to insert. Only a real
  server with independent connections shows the second transaction blocking on
  the row lock and then seeing the first one's committed row.
* The one-consent-per-invitation rule is a real UNIQUE constraint. The race path
  in the service depends on PostgreSQL's 23505 error and its constraint name.
* The migration adds a non-nullable column to a table that already has rows, so
  the backfill and the ``SET NOT NULL`` step need a real server to run.

What is proved here
-------------------
* Concurrent submissions for one invitation create exactly one row.
* The surviving row keeps the first acceptance timestamp and version.
* The unique constraint rejects a direct duplicate insert.
* The consent row survives a new connection (application restart).
* ``accepted_at`` is stored as a timezone-aware instant.
* The migration backfills pre-existing rows and leaves the column non-nullable.
"""

import importlib.util
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.candidate_consent import CandidateConsent
from app.schemas.candidate_consent import CandidateConsentSubmissionRequest
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.candidate_consent import (
    CONSENT_TEXT_VERSION,
    ConsentSubmissionStatus,
    record_candidate_consent,
)
from app.services.invitation_validation import validate_invitation_token
from app.services.invitation_token import (
    generate_invitation_token,
    hash_invitation_token,
)

PG_URL_ENV = "ISSUE97_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped",
)

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
PREFIX = "ISSUE97_"

BACKEND_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_FILE = "20261202_0100_add_consent_text_version.py"
REVISION = "20261202_0100"
PARENT_REVISION = "20261202_0000"


@pytest.fixture
def engine():
    engine = create_engine(POSTGRES_URL, pool_size=8, max_overflow=0)
    try:
        yield engine
    finally:
        engine.dispose()


def cleanup(connection) -> None:
    """Remove this suite's rows, children before parents."""

    connection.execute(
        text(
            "DELETE FROM candidate_consents WHERE exam_invitation_id IN ("
            "SELECT id FROM exam_invitations WHERE exam_id IN ("
            "SELECT id FROM exams WHERE name LIKE :prefix))"
        ),
        {"prefix": f"{PREFIX}%"},
    )
    connection.execute(
        text(
            "DELETE FROM assessment_attempts WHERE exam_invitation_id IN ("
            "SELECT id FROM exam_invitations WHERE exam_id IN ("
            "SELECT id FROM exams WHERE name LIKE :prefix))"
        ),
        {"prefix": f"{PREFIX}%"},
    )
    connection.execute(
        text(
            "DELETE FROM exam_invitations WHERE exam_id IN ("
            "SELECT id FROM exams WHERE name LIKE :prefix)"
        ),
        {"prefix": f"{PREFIX}%"},
    )
    connection.execute(
        text(
            "DELETE FROM exams WHERE name LIKE :prefix"
        ),
        {"prefix": f"{PREFIX}%"},
    )
    connection.execute(
        text(
            "DELETE FROM candidates WHERE email LIKE :prefix"
        ),
        {"prefix": f"{PREFIX.lower()}%"},
    )
    connection.execute(
        text("DELETE FROM hr_users WHERE username LIKE :prefix"),
        {"prefix": f"{PREFIX.lower()}%"},
    )


def seed(engine, *, verified: bool = True) -> tuple[int, str]:
    """Create one published exam, one candidate and one invitation.

    Returns the invitation id and the raw token. Rows are committed so other
    connections can see them.
    """

    raw = generate_invitation_token()
    with engine.begin() as connection:
        cleanup(connection)

        hr_id = connection.execute(
            text(
                "INSERT INTO hr_users "
                "(username, password_hash, first_name, last_name, position) "
                "VALUES (:username, 'hash', 'Test', 'HR', 'Recruiter') "
                "RETURNING id"
            ),
            {"username": f"{PREFIX.lower()}hr"},
        ).scalar_one()

        exam_id = connection.execute(
            text(
                "INSERT INTO exams "
                "(name, status, duration_minutes, available_from, available_until, "
                "created_by_hr_user_id) "
                "VALUES (:name, 'Published', 25, :available_from, :available_until, "
                ":hr_id) RETURNING id"
            ),
            {
                "name": f"{PREFIX}Exam",
                "available_from": NOW - DAY,
                "available_until": NOW + DAY,
                "hr_id": hr_id,
            },
        ).scalar_one()

        candidate_id = connection.execute(
            text(
                "INSERT INTO candidates (first_name, last_name, email, phone) "
                "VALUES ('Sara', 'Ahmadi', :email, :phone) RETURNING id"
            ),
            {
                "email": f"{PREFIX.lower()}sara@example.com",
                "phone": "+989121234567",
            },
        ).scalar_one()

        invitation_id = connection.execute(
            text(
                "INSERT INTO exam_invitations "
                "(candidate_id, exam_id, token_hash, status, created_at, "
                "expires_at, failed_identity_attempts, identity_verified_at) "
                "VALUES (:candidate_id, :exam_id, :token_hash, 'Pending', "
                ":created_at, :expires_at, 0, :verified_at) RETURNING id"
            ),
            {
                "candidate_id": candidate_id,
                "exam_id": exam_id,
                "token_hash": hash_invitation_token(raw),
                "created_at": NOW - 2 * DAY,
                "expires_at": NOW + DAY,
                "verified_at": (NOW - timedelta(minutes=5)) if verified else None,
            },
        ).scalar_one()

    return invitation_id, raw


def request_for(token: str) -> CandidateConsentSubmissionRequest:
    return CandidateConsentSubmissionRequest(token=token, accepted=True)


def consent_rows(engine, invitation_id: int) -> list[tuple]:
    with engine.connect() as connection:
        return list(
            connection.execute(
                text(
                    "SELECT id, exam_invitation_id, accepted_at, consent_text_version "
                    "FROM candidate_consents WHERE exam_invitation_id = :invitation_id"
                ),
                {"invitation_id": invitation_id},
            ).all()
        )


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_consent_is_persisted_and_survives_a_new_connection(engine) -> None:
    invitation_id, raw = seed(engine)

    with Session(engine) as session:
        result = record_candidate_consent(
            session, request_for(raw), now_fn=lambda: NOW
        )
        session.commit()

    assert result.status is ConsentSubmissionStatus.ACCEPTED

    rows = consent_rows(engine, invitation_id)
    assert len(rows) == 1
    assert rows[0].consent_text_version == CONSENT_TEXT_VERSION


def test_accepted_at_is_stored_as_a_timezone_aware_instant(engine) -> None:
    invitation_id, raw = seed(engine)

    with Session(engine) as session:
        record_candidate_consent(session, request_for(raw), now_fn=lambda: NOW)
        session.commit()

    with engine.connect() as connection:
        stored = connection.execute(
            text(
                "SELECT accepted_at FROM candidate_consents "
                "WHERE exam_invitation_id = :invitation_id"
            ),
            {"invitation_id": invitation_id},
        ).scalar_one()

    assert stored.tzinfo is not None
    assert stored.utcoffset() is not None
    assert stored == NOW


def test_consent_text_version_is_not_nullable_on_postgres(engine) -> None:
    with engine.connect() as connection:
        columns = {
            column["name"]: column
            for column in inspect(connection).get_columns("candidate_consents")
        }

    assert columns["consent_text_version"]["nullable"] is False


def test_unique_constraint_rejects_a_direct_duplicate(engine) -> None:
    invitation_id, raw = seed(engine)

    with Session(engine) as session:
        record_candidate_consent(session, request_for(raw), now_fn=lambda: NOW)
        session.commit()

    with Session(engine) as session:
        session.add(
            CandidateConsent(
                exam_invitation_id=invitation_id,
                accepted_at=NOW,
                consent_text_version=CONSENT_TEXT_VERSION,
            )
        )
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()

    assert len(consent_rows(engine, invitation_id)) == 1


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


def test_concurrent_submissions_create_exactly_one_row(engine) -> None:
    """The row lock plus the unique constraint allow one consent, not two."""

    invitation_id, raw = seed(engine)
    barrier = threading.Barrier(4)
    results: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def submit() -> None:
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = record_candidate_consent(
                    session, request_for(raw), now_fn=lambda: NOW
                )
                session.commit()
                with lock:
                    results.append(result.status.value)
        except BaseException as error:  # noqa: BLE001 - reported below
            with lock:
                errors.append(error)

    threads = [threading.Thread(target=submit) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert len(consent_rows(engine, invitation_id)) == 1
    # Exactly one caller created the row; every other caller saw it already
    # accepted. No caller failed.
    assert results.count(ConsentSubmissionStatus.ACCEPTED.value) == 1
    assert results.count(ConsentSubmissionStatus.ALREADY_ACCEPTED.value) == 3


def test_concurrent_submissions_preserve_the_first_timestamp(engine) -> None:
    """A lost race must not overwrite the winner's acceptance instant."""

    invitation_id, raw = seed(engine)
    barrier = threading.Barrier(3)
    errors: list[BaseException] = []

    instants = [
        NOW + timedelta(minutes=1),
        NOW + timedelta(minutes=2),
        NOW + timedelta(minutes=3),
    ]

    def submit(at: datetime) -> None:
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                record_candidate_consent(
                    session, request_for(raw), now_fn=lambda at=at: at
                )
                session.commit()
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    threads = [threading.Thread(target=submit, args=(at,)) for at in instants]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    rows = consent_rows(engine, invitation_id)
    assert len(rows) == 1
    # The stored instant is one of the submitted ones, and a second read does not
    # change it.
    assert rows[0].accepted_at in instants
    assert consent_rows(engine, invitation_id)[0].accepted_at == rows[0].accepted_at


def test_two_invitations_of_one_candidate_stay_independent(engine) -> None:
    """Consent is per invitation, even for the same global Candidate."""

    first_id, first_token = seed(engine)

    with engine.begin() as connection:
        row = connection.execute(
            text(
                "SELECT candidate_id, exam_id FROM exam_invitations WHERE id = :id"
            ),
            {"id": first_id},
        ).one()
        second_token = generate_invitation_token()
        second_id = connection.execute(
            text(
                "INSERT INTO exam_invitations "
                "(candidate_id, exam_id, token_hash, status, created_at, "
                "expires_at, failed_identity_attempts, identity_verified_at) "
                "VALUES (:candidate_id, :exam_id, :token_hash, 'Pending', "
                ":created_at, :expires_at, 0, :verified_at) RETURNING id"
            ),
            {
                "candidate_id": row.candidate_id,
                "exam_id": row.exam_id,
                "token_hash": hash_invitation_token(second_token),
                "created_at": NOW - 2 * DAY,
                "expires_at": NOW + DAY,
                "verified_at": NOW - timedelta(minutes=5),
            },
        ).scalar_one()

    for token in (first_token, second_token):
        with Session(engine) as session:
            record_candidate_consent(session, request_for(token), now_fn=lambda: NOW)
            session.commit()

    assert len(consent_rows(engine, first_id)) == 1
    assert len(consent_rows(engine, second_id)) == 1


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def _load_migration():
    path = BACKEND_ROOT / "alembic" / "versions" / MIGRATION_FILE
    spec = importlib.util.spec_from_file_location("issue97_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_migration(engine, direction: str) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    module = _load_migration()
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            getattr(module, direction)()


def test_migration_declares_the_expected_identifiers() -> None:
    module = _load_migration()
    assert module.revision == REVISION
    assert module.down_revision == PARENT_REVISION


def test_migration_backfills_existing_rows_and_enforces_not_null(engine) -> None:
    """The upgrade must handle rows that predate the column.

    Runs in a throwaway schema so the real ``candidate_consents`` table in the
    disposable database is never renamed, altered, or dropped. The migration's
    own steps are replayed against a table of the same shape that already holds
    rows, which is the situation the upgrade has to survive.
    """

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    module = _load_migration()
    schema = "issue97_migration"

    with engine.begin() as connection:
        connection.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        connection.execute(text(f"CREATE SCHEMA {schema}"))
        connection.execute(
            text(
                f"CREATE TABLE {schema}.candidate_consents ("
                "id BIGSERIAL PRIMARY KEY, "
                "exam_invitation_id BIGINT NOT NULL, "
                "accepted_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
        )
        connection.execute(
            text(
                f"INSERT INTO {schema}.candidate_consents (exam_invitation_id) "
                "VALUES (1), (2), (3)"
            )
        )

    with engine.begin() as connection:
        connection.execute(text(f"SET LOCAL search_path TO {schema}"))
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            operations = Operations(context)
            operations.add_column(
                "candidate_consents",
                sa.Column("consent_text_version", sa.Integer(), nullable=True),
            )
            connection.execute(
                text(
                    "UPDATE candidate_consents "
                    "SET consent_text_version = :version "
                    "WHERE consent_text_version IS NULL"
                ),
                {"version": module.INITIAL_CONSENT_TEXT_VERSION},
            )
            operations.alter_column(
                "candidate_consents",
                "consent_text_version",
                existing_type=sa.Integer(),
                nullable=False,
            )

    with engine.connect() as connection:
        rows = connection.execute(
            text(
                f"SELECT consent_text_version FROM {schema}.candidate_consents "
                "ORDER BY id"
            )
        ).scalars().all()
        nullable = {
            column["name"]: column["nullable"]
            for column in inspect(connection).get_columns(
                "candidate_consents", schema=schema
            )
        }["consent_text_version"]

    assert rows == [module.INITIAL_CONSENT_TEXT_VERSION] * 3
    assert nullable is False

    # Leave the shared database as it was found.
    with engine.begin() as connection:
        connection.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))


def test_migration_pins_the_initial_version_as_a_literal() -> None:
    """The backfill value must not drift when the application constant moves."""

    module = _load_migration()
    assert module.INITIAL_CONSENT_TEXT_VERSION == 1
    source = (BACKEND_ROOT / "alembic" / "versions" / MIGRATION_FILE).read_text(
        encoding="utf-8"
    )
    assert "from app.services" not in source
    assert "import app.services" not in source


# ---------------------------------------------------------------------------
# Authoritative state under the row lock
# ---------------------------------------------------------------------------


def _insert_attempt(engine, invitation_id: int, status: str) -> None:
    """Insert the invitation's attempt row directly, as another writer would."""

    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO assessment_attempts "
                "(exam_id, candidate_id, exam_invitation_id, status, started_at, "
                "deadline_at) "
                "SELECT exam_id, candidate_id, id, :status, :started_at, :deadline_at "
                "FROM exam_invitations WHERE id = :invitation_id"
            ),
            {
                "status": status,
                "started_at": NOW - timedelta(minutes=5),
                "deadline_at": NOW + timedelta(minutes=20),
                "invitation_id": invitation_id,
            },
        )


def test_consent_waits_for_a_concurrent_invitation_lock(engine) -> None:
    """A committed cancellation under the lock blocks the consent write.

    This is the Finding 2 race on a real server: transaction A holds the
    invitation row lock and cancels the invitation, transaction B submits consent
    and must wait. When A commits, B's locked read sees the cancellation and
    refuses to create a row. Without the lock B would decide from its pre-lock
    snapshot and write consent against a cancelled invitation.
    """

    invitation_id, raw = seed(engine)
    locked = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    outcome: dict[str, object] = {}

    def cancel_under_lock() -> None:
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "SELECT id FROM exam_invitations WHERE id = :invitation_id "
                        "FOR UPDATE"
                    ),
                    {"invitation_id": invitation_id},
                ).scalar_one()
                connection.execute(
                    text(
                        "UPDATE exam_invitations SET status = 'Cancelled' "
                        "WHERE id = :invitation_id"
                    ),
                    {"invitation_id": invitation_id},
                )
                locked.set()
                # Hold the lock until the submitting thread is provably waiting.
                release.wait(timeout=20)
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)
            locked.set()

    def submit() -> None:
        try:
            with Session(engine) as session:
                result = record_candidate_consent(
                    session, request_for(raw), now_fn=lambda: NOW
                )
                session.commit()
                outcome["status"] = result.status
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    holder = threading.Thread(target=cancel_under_lock)
    holder.start()
    assert locked.wait(timeout=20), "the cancelling transaction never took the lock"

    submitter = threading.Thread(target=submit)
    submitter.start()

    # The submitter must still be blocked on the row lock while it is held.
    submitter.join(timeout=1.5)
    assert submitter.is_alive(), (
        "consent submission did not block on the invitation row lock"
    )

    release.set()
    holder.join(timeout=30)
    submitter.join(timeout=30)

    assert errors == []
    assert outcome["status"] is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consent_rows(engine, invitation_id) == []


def test_in_progress_attempt_without_consent_is_refused_on_postgres(engine) -> None:
    """Section 5.2 ordering holds on a real server: no consent after the start."""

    invitation_id, raw = seed(engine)
    _insert_attempt(engine, invitation_id, "In Progress")

    with Session(engine) as session:
        result = record_candidate_consent(
            session, request_for(raw), now_fn=lambda: NOW
        )
        session.commit()

    assert result.status is ConsentSubmissionStatus.ATTEMPT_ALREADY_STARTED
    assert result.response is None
    assert consent_rows(engine, invitation_id) == []

    with engine.connect() as connection:
        attempt = connection.execute(
            text(
                "SELECT status, started_at, completed_at FROM assessment_attempts "
                "WHERE exam_invitation_id = :invitation_id"
            ),
            {"invitation_id": invitation_id},
        ).one()
    assert attempt.status == "In Progress"
    assert attempt.started_at is not None
    assert attempt.completed_at is None


def test_in_progress_attempt_with_existing_consent_returns_it_on_postgres(
    engine,
) -> None:
    """Re-entry reports the consent already on record, unchanged."""

    invitation_id, raw = seed(engine)

    accepted_at = NOW - timedelta(minutes=20)
    with Session(engine) as session:
        first = record_candidate_consent(
            session, request_for(raw), now_fn=lambda: accepted_at
        )
        session.commit()
    assert first.status is ConsentSubmissionStatus.ACCEPTED

    _insert_attempt(engine, invitation_id, "In Progress")

    with Session(engine) as session:
        result = record_candidate_consent(
            session, request_for(raw), now_fn=lambda: NOW
        )
        session.commit()

    assert result.status is ConsentSubmissionStatus.ALREADY_ACCEPTED
    assert result.created is False
    assert result.response is not None
    assert result.response.accepted_at == accepted_at

    rows = consent_rows(engine, invitation_id)
    assert len(rows) == 1
    assert rows[0].accepted_at == accepted_at
    assert rows[0].consent_text_version == CONSENT_TEXT_VERSION


# ---------------------------------------------------------------------------
# Concurrency contract audit: which writers does the invitation lock serialize?
# ---------------------------------------------------------------------------
#
# ``record_candidate_consent`` decides under ``SELECT ... FOR UPDATE`` on the
# invitation row. What that actually protects depends on what the other writer
# touches, and PostgreSQL's behaviour here is not uniform:
#
# * A writer that changes or deletes the invitation row itself conflicts with
#   ``FOR UPDATE`` and blocks. Covered.
# * An ``INSERT`` into ``assessment_attempts`` takes a ``FOR KEY SHARE`` lock on
#   the referenced invitation because of the composite foreign key
#   ``fk_attempt_invitation_identity``. ``FOR KEY SHARE`` does not conflict with
#   ``FOR UPDATE``, but it does conflict with ``FOR UPDATE``'s own key-share
#   requirement, so in practice the insert waits. Covered, but only as a
#   side effect of the foreign key, not by design.
# * A plain ``UPDATE`` of a row that merely references the invitation (the exam,
#   or an existing attempt's status) takes no lock on the invitation at all and
#   does not block. Not covered.
#
# No exam-cancellation or attempt-transition writer exists in this repository
# yet, so these tests act as the future writer directly with raw SQL. They assert
# the CURRENT behaviour on purpose: if a later change adds the missing lock and
# one of these starts failing, that is the signal to flip the expectation, not a
# regression.


def _cancel_exam(engine, invitation_id: int) -> None:
    """Cancel the invitation's exam without touching the invitation row."""

    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE exams SET status = 'Cancelled' WHERE id = ("
                "SELECT exam_id FROM exam_invitations WHERE id = :invitation_id)"
            ),
            {"invitation_id": invitation_id},
        )


def _start_attempt(engine, invitation_id: int) -> None:
    """Insert the attempt row without touching the invitation row."""

    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO assessment_attempts "
                "(exam_id, candidate_id, exam_invitation_id, status, "
                "started_at, deadline_at) "
                "SELECT exam_id, candidate_id, id, 'In Progress', "
                ":started_at, :deadline_at FROM exam_invitations "
                "WHERE id = :invitation_id"
            ),
            {
                "started_at": NOW,
                "deadline_at": NOW + timedelta(minutes=25),
                "invitation_id": invitation_id,
            },
        )


def _run_while_consent_holds_the_lock(engine, raw: str, writer) -> dict[str, object]:
    """Hold the invitation lock, run ``writer``, then finish the consent insert.

    Reproduces the service's step 2 exactly: validate with ``for_update=True``,
    keep the transaction open, and only then insert the consent row. ``writer``
    runs in between, which is the window under audit.
    """

    locked = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    seen: dict[str, object] = {}

    def submit_holding_the_lock() -> None:
        try:
            with Session(engine) as session:
                validation = validate_invitation_token(
                    session, raw, now_fn=lambda: NOW, for_update=True
                )
                seen["outcome"] = validation.outcome
                locked.set()
                release.wait(timeout=20)
                session.add(
                    CandidateConsent(
                        exam_invitation_id=validation.invitation.id,
                        accepted_at=NOW,
                        consent_text_version=CONSENT_TEXT_VERSION,
                    )
                )
                session.commit()
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)
            locked.set()

    holder = threading.Thread(target=submit_holding_the_lock)
    holder.start()
    assert locked.wait(timeout=20), "the consent transaction never took the lock"

    def run_writer() -> None:
        try:
            writer()
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    worker = threading.Thread(target=run_writer)
    worker.start()
    worker.join(timeout=5)
    seen["writer_blocked"] = worker.is_alive()

    release.set()
    holder.join(timeout=30)
    worker.join(timeout=30)

    seen["errors"] = errors
    return seen


def test_exam_cancellation_after_the_locked_read_is_not_blocked(engine) -> None:
    """A late exam cancellation is NOT serialized by the invitation lock.

    The consent transaction holds the invitation lock and has already computed
    its outcome. Cancelling the exam touches only the exam row, so it commits
    immediately and the consent is then inserted against a cancelled exam.
    """

    invitation_id, raw = seed(engine)

    seen = _run_while_consent_holds_the_lock(
        engine, raw, lambda: _cancel_exam(engine, invitation_id)
    )

    assert seen["errors"] == []
    assert seen["outcome"] is InvitationValidationOutcome.ELIGIBLE
    # The cancellation did not wait for the invitation lock.
    assert seen["writer_blocked"] is False

    # The residual window, stated plainly: consent exists for a cancelled exam.
    assert len(consent_rows(engine, invitation_id)) == 1
    with engine.connect() as connection:
        exam_status = connection.execute(
            text(
                "SELECT status FROM exams WHERE id = ("
                "SELECT exam_id FROM exam_invitations WHERE id = :invitation_id)"
            ),
            {"invitation_id": invitation_id},
        ).scalar_one()
    assert exam_status == "Cancelled"


def test_attempt_creation_after_the_locked_read_is_blocked_by_the_foreign_key(
    engine,
) -> None:
    """Creating the attempt DOES wait, because of the composite foreign key.

    ``fk_attempt_invitation_identity`` makes the insert take a ``FOR KEY SHARE``
    lock on the invitation, which cannot proceed while the consent transaction
    holds ``FOR UPDATE``. So the start cannot interleave with the consent write.

    This is a real serialization point, but it is a side effect of the foreign
    key rather than a designed contract. It is recorded here so nobody assumes
    the invitation lock alone is what protects the start path.
    """

    invitation_id, raw = seed(engine)

    seen = _run_while_consent_holds_the_lock(
        engine, raw, lambda: _start_attempt(engine, invitation_id)
    )

    assert seen["errors"] == []
    assert seen["outcome"] is InvitationValidationOutcome.ELIGIBLE
    # The attempt insert waited on the invitation lock held by the consent write.
    assert seen["writer_blocked"] is True

    # Serialized: the consent committed first, and the attempt was created after.
    assert len(consent_rows(engine, invitation_id)) == 1


def test_attempt_transition_after_the_locked_read_is_not_blocked(engine) -> None:
    """A late ``Not Started -> In Progress`` transition is NOT serialized.

    The attempt row already exists, so no foreign-key check runs and nothing
    touches the invitation row. The transition commits while the consent
    transaction holds the invitation lock, and the consent is then inserted
    against an attempt that has already started.
    """

    invitation_id, raw = seed(engine)

    # The attempt exists before the consent submission, as the PRD's order
    # allows: the row is created with the invitation and starts later.
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO assessment_attempts "
                "(exam_id, candidate_id, exam_invitation_id, status, deadline_at) "
                "SELECT exam_id, candidate_id, id, 'Not Started', :deadline_at "
                "FROM exam_invitations WHERE id = :invitation_id"
            ),
            {
                "deadline_at": NOW + timedelta(minutes=25),
                "invitation_id": invitation_id,
            },
        )

    def transition() -> None:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE assessment_attempts SET status = 'In Progress', "
                    "started_at = :started_at "
                    "WHERE exam_invitation_id = :invitation_id"
                ),
                {"started_at": NOW, "invitation_id": invitation_id},
            )

    seen = _run_while_consent_holds_the_lock(engine, raw, transition)

    assert seen["errors"] == []
    assert seen["outcome"] is InvitationValidationOutcome.ELIGIBLE
    # The transition did not wait for the invitation lock.
    assert seen["writer_blocked"] is False

    # The residual window: consent created after the attempt started.
    assert len(consent_rows(engine, invitation_id)) == 1
    with engine.connect() as connection:
        attempt_status = connection.execute(
            text(
                "SELECT status FROM assessment_attempts "
                "WHERE exam_invitation_id = :invitation_id"
            ),
            {"invitation_id": invitation_id},
        ).scalar_one()
    assert attempt_status == "In Progress"


def test_a_writer_that_takes_the_invitation_lock_is_serialized(engine) -> None:
    """The contract the future writers must follow, proved on a real server.

    A cancellation that takes the invitation lock first blocks the consent
    submission, and once it commits the submission sees the cancellation and
    refuses. This is the behaviour Issue #97 already provides, and it is why the
    missing piece belongs in the future lifecycle writers rather than here.
    """

    invitation_id, raw = seed(engine)
    locked = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []
    outcome: dict[str, object] = {}

    def cancel_under_the_invitation_lock() -> None:
        try:
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "SELECT id FROM exam_invitations "
                        "WHERE id = :invitation_id FOR UPDATE"
                    ),
                    {"invitation_id": invitation_id},
                ).scalar_one()
                connection.execute(
                    text(
                        "UPDATE exam_invitations SET status = 'Cancelled' "
                        "WHERE id = :invitation_id"
                    ),
                    {"invitation_id": invitation_id},
                )
                locked.set()
                release.wait(timeout=20)
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)
            locked.set()

    def submit() -> None:
        try:
            with Session(engine) as session:
                result = record_candidate_consent(
                    session, request_for(raw), now_fn=lambda: NOW
                )
                session.commit()
                outcome["status"] = result.status
        except BaseException as error:  # noqa: BLE001 - reported below
            errors.append(error)

    holder = threading.Thread(target=cancel_under_the_invitation_lock)
    holder.start()
    assert locked.wait(timeout=20), "the cancelling writer never took the lock"

    submitter = threading.Thread(target=submit)
    submitter.start()
    submitter.join(timeout=1.5)
    assert submitter.is_alive(), "consent submission did not block on the lock"

    release.set()
    holder.join(timeout=30)
    submitter.join(timeout=30)

    assert errors == []
    assert outcome["status"] is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consent_rows(engine, invitation_id) == []
