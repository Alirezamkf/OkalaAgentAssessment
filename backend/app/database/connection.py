"""Database connection boundary for the backend.

The engine keeps only the configuration and connection setup, and it does not
establish a network connection during import. The session factory creates an
independent session for each request.
"""

from collections.abc import Generator

from sqlalchemy import create_engine, event
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.services.operational_events import record_operational_event


# The engine manages the connection pool and creates SQLAlchemy connections to PostgreSQL.
# create_engine does not connect to the database until a query or explicit connection is made.
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
)


def _record_database_connectivity_failure(context) -> None:
    """Record a database *connectivity* failure as an operational event.

    SQLAlchemy calls this for every statement-level error. Only a connectivity
    failure is recorded: a disconnect, or an ``OperationalError`` /
    ``InterfaceError``, which is what a down, refused, or timed-out PostgreSQL
    produces. A query-level error (a constraint violation, a missing column) is
    a defect in the caller, not a connectivity incident, and is left to the
    exception handler.

    The exception text is deliberately not recorded: it carries the host, port,
    user, and sometimes the connection string.
    """

    sqlalchemy_exception = getattr(context, "sqlalchemy_exception", None)
    if not (
        getattr(context, "is_disconnect", False)
        or isinstance(sqlalchemy_exception, (OperationalError, InterfaceError))
    ):
        return
    record_operational_event(
        category="database_error",
        severity="error",
        service="postgresql",
        message="PostgreSQL connectivity failure",
        error_type=type(sqlalchemy_exception or context.original_exception).__name__,
    )


event.listen(engine, "handle_error", _record_database_connectivity_failure)


# The factory standardizes session creation so each request has its own session
# and transaction state is not shared between requests.
SessionLocal = sessionmaker(
    bind=engine,
    class_=Session,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,
)


def get_db() -> Generator[Session, None, None]:
    """Create an independent session for a request and close it afterward.

    FastAPI executes yield dependencies before the yield and runs the finally
    block after the response or when an exception occurs, so the session is
    closed in every execution path.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
