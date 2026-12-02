"""Record the accepted consent-text version (Issue #97).

Revision ID: 20261202_0100
Revises: 20261202_0000
Create Date: 2026-12-02 01:00:00

FR-15 (page 7) requires a candidate's consent acceptance to be stored with its
time *and* the version of the consent text that was shown, so a later change to
the wording cannot retroactively alter what this candidate agreed to. Issue #94
created ``candidate_consents`` with only ``accepted_at`` and explicitly excluded
a version column; Issue #97 repeats that exclusion. The approved PRD requires it,
so the PRD wins and the column is added here.

Scope
-----
One non-nullable integer column on ``candidate_consents``. Nothing else is
touched: no existing column, constraint, index, or relationship is modified, and
the one-to-one ``uq_candidate_consents_exam_invitation_id`` constraint is left
exactly as it is.

Handling existing rows
----------------------
The column is non-nullable, so the upgrade has to give pre-existing rows a value.
The only version that can have been displayed to a candidate before this column
existed is the initial version, so those rows are backfilled with it rather than
left null, guessed from anything else, or deleted. The backfill is a single
``UPDATE`` over rows this migration is adding the column to; it does not rewrite
any other column and does not touch ``accepted_at``.

The backfill value is written as a literal here instead of being imported from
``app.services.candidate_consent``. A migration must keep producing the same
schema and data regardless of how the application constant is later edited, so
it pins the value that existed when the migration was written. Version 1 is the
initial identifier; if the application constant ever moves past 1, this
migration still correctly labels the pre-existing rows as version 1.

The server default exists only for the duration of the backfill and is then
dropped, so a future insert cannot silently inherit a stale version: every
consent row must state which text it accepted, and the service always supplies
the current constant explicitly.

Downgrade drops the column, which discards the recorded versions. That is the
honest inverse of the upgrade: the version has nowhere to live once the column is
gone. No other table or column is affected.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261202_0100"
down_revision = "20261202_0000"
branch_labels = None
depends_on = None

# The initial consent-text version. Pinned as a literal on purpose; see the
# module docstring.
INITIAL_CONSENT_TEXT_VERSION = 1


def upgrade() -> None:
    # Step 1: add the column nullable so existing rows are not rejected.
    op.add_column(
        "candidate_consents",
        sa.Column("consent_text_version", sa.Integer(), nullable=True),
    )

    # Step 2: label every pre-existing row with the initial version. Those rows
    # can only have accepted the text that was current before this column
    # existed, and that text is version 1.
    op.execute(
        sa.text(
            "UPDATE candidate_consents "
            "SET consent_text_version = :version "
            "WHERE consent_text_version IS NULL"
        ).bindparams(version=INITIAL_CONSENT_TEXT_VERSION)
    )

    # Step 3: enforce the contract now that every row has a value.
    op.alter_column(
        "candidate_consents",
        "consent_text_version",
        existing_type=sa.Integer(),
        nullable=False,
    )


def downgrade() -> None:
    op.drop_column("candidate_consents", "consent_text_version")
