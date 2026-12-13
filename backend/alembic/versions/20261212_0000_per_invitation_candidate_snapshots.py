"""Move question snapshots from Exams to individual invitations.

Revision ID: 20261212_0000
Revises: 20261208_0000
"""

from collections import defaultdict

from alembic import op
import sqlalchemy as sa


revision = "20261212_0000"
down_revision = "20261208_0000"
branch_labels = None
depends_on = None


def _read_rows(bind, table_name: str) -> list[dict[str, object]]:
    table = sa.Table(table_name, sa.MetaData(), autoload_with=bind)
    return [dict(row) for row in bind.execute(sa.select(table)).mappings()]


def _create_snapshot_tables() -> None:
    op.create_table(
        "exam_questions",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("exam_invitation_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("image_reference", sa.String(length=500), nullable=True),
        sa.CheckConstraint("score > 0", name="ck_exam_questions_score_positive"),
        sa.ForeignKeyConstraint(
            ["exam_invitation_id"],
            ["exam_invitations.id"],
            name="fk_exam_questions_exam_invitation_id_exam_invitations",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "exam_invitation_id",
            "id",
            name="uq_exam_questions_id_invitation",
        ),
    )
    op.create_index(
        "ix_exam_questions_exam_invitation_id",
        "exam_questions",
        ["exam_invitation_id"],
        unique=False,
    )
    op.create_table(
        "exam_question_options",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("exam_question_id", sa.BigInteger(), nullable=False),
        sa.Column("exam_invitation_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("is_correct", sa.Boolean(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "position >= 1",
            name="ck_exam_question_options_position_positive",
        ),
        sa.ForeignKeyConstraint(
            ["exam_invitation_id", "exam_question_id"],
            ["exam_questions.exam_invitation_id", "exam_questions.id"],
            name="fk_exam_question_options_question_invitation",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "exam_question_id",
            "position",
            name="uq_exam_question_options_question_position",
        ),
        sa.UniqueConstraint(
            "id",
            "exam_question_id",
            name="uq_exam_question_options_id_question",
        ),
    )
    op.create_index(
        "uq_exam_question_options_one_correct",
        "exam_question_options",
        ["exam_question_id"],
        unique=True,
        postgresql_where=sa.text("is_correct = true"),
    )


def _create_order_and_answer_tables() -> None:
    op.create_table(
        "attempt_question_orders",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("attempt_id", sa.BigInteger(), nullable=False),
        sa.Column("exam_invitation_id", sa.BigInteger(), nullable=False),
        sa.Column("exam_question_id", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "position >= 1",
            name="ck_attempt_question_orders_position_positive",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id", "exam_invitation_id"],
            ["assessment_attempts.id", "assessment_attempts.exam_invitation_id"],
            name="fk_attempt_question_orders_attempt_invitation",
        ),
        sa.ForeignKeyConstraint(
            ["exam_invitation_id", "exam_question_id"],
            ["exam_questions.exam_invitation_id", "exam_questions.id"],
            name="fk_attempt_question_orders_question_invitation",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "attempt_id",
            "position",
            name="uq_attempt_question_orders_attempt_position",
        ),
        sa.UniqueConstraint(
            "attempt_id",
            "exam_question_id",
            name="uq_attempt_question_orders_attempt_question",
        ),
    )
    op.create_index(
        "ix_attempt_question_orders_exam_question_id",
        "attempt_question_orders",
        ["exam_question_id"],
        unique=False,
    )
    op.create_table(
        "candidate_answers",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("attempt_id", sa.BigInteger(), nullable=False),
        sa.Column("exam_question_id", sa.BigInteger(), nullable=False),
        sa.Column("selected_option_id", sa.BigInteger(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["attempt_id", "exam_question_id"],
            ["attempt_question_orders.attempt_id", "attempt_question_orders.exam_question_id"],
            name="fk_candidate_answers_attempt_question_order",
        ),
        sa.ForeignKeyConstraint(
            ["selected_option_id", "exam_question_id"],
            ["exam_question_options.id", "exam_question_options.exam_question_id"],
            name="fk_candidate_answers_selected_option_exam_question",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["assessment_attempts.id"],
            name="fk_candidate_answers_attempt_id_assessment_attempts",
        ),
        sa.ForeignKeyConstraint(
            ["exam_question_id"],
            ["exam_questions.id"],
            name="fk_candidate_answers_exam_question_id_exam_questions",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "attempt_id",
            "exam_question_id",
            name="uq_candidate_answers_attempt_question",
        ),
    )
    op.create_index(
        "ix_candidate_answers_exam_question_id",
        "candidate_answers",
        ["exam_question_id"],
        unique=False,
    )
    op.create_index(
        "ix_candidate_answers_selected_option_id",
        "candidate_answers",
        ["selected_option_id"],
        unique=False,
    )


def _create_legacy_order_and_answer_tables() -> None:
    op.create_table(
        "attempt_question_orders",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("attempt_id", sa.BigInteger(), nullable=False),
        sa.Column("exam_invitation_id", sa.BigInteger(), nullable=False),
        sa.Column("exam_question_id", sa.BigInteger(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "position >= 1",
            name="ck_attempt_question_orders_position_positive",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id", "exam_invitation_id"],
            ["assessment_attempts.id", "assessment_attempts.exam_invitation_id"],
            name="fk_attempt_question_orders_attempt_invitation",
        ),
        sa.ForeignKeyConstraint(
            ["exam_invitation_id", "exam_question_id"],
            [
                "exam_invitation_questions.exam_invitation_id",
                "exam_invitation_questions.exam_question_id",
            ],
            name="fk_attempt_question_orders_selected_exam_question",
        ),
        sa.ForeignKeyConstraint(
            ["exam_question_id"],
            ["exam_questions.id"],
            name="fk_attempt_question_orders_exam_question_id_exam_questions",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "attempt_id",
            "position",
            name="uq_attempt_question_orders_attempt_position",
        ),
        sa.UniqueConstraint(
            "attempt_id",
            "exam_question_id",
            name="uq_attempt_question_orders_attempt_question",
        ),
    )
    op.create_index(
        "ix_attempt_question_orders_exam_question_id",
        "attempt_question_orders",
        ["exam_question_id"],
        unique=False,
    )
    op.create_table(
        "candidate_answers",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("attempt_id", sa.BigInteger(), nullable=False),
        sa.Column("exam_question_id", sa.BigInteger(), nullable=False),
        sa.Column("selected_option_id", sa.BigInteger(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["attempt_id", "exam_question_id"],
            ["attempt_question_orders.attempt_id", "attempt_question_orders.exam_question_id"],
            name="fk_candidate_answers_attempt_question_order",
        ),
        sa.ForeignKeyConstraint(
            ["selected_option_id", "exam_question_id"],
            ["exam_question_options.id", "exam_question_options.exam_question_id"],
            name="fk_candidate_answers_selected_option_exam_question",
        ),
        sa.ForeignKeyConstraint(
            ["attempt_id"],
            ["assessment_attempts.id"],
            name="fk_candidate_answers_attempt_id_assessment_attempts",
        ),
        sa.ForeignKeyConstraint(
            ["exam_question_id"],
            ["exam_questions.id"],
            name="fk_candidate_answers_exam_question_id_exam_questions",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "attempt_id",
            "exam_question_id",
            name="uq_candidate_answers_attempt_question",
        ),
    )
    op.create_index(
        "ix_candidate_answers_exam_question_id",
        "candidate_answers",
        ["exam_question_id"],
        unique=False,
    )
    op.create_index(
        "ix_candidate_answers_selected_option_id",
        "candidate_answers",
        ["selected_option_id"],
        unique=False,
    )


def _reset_postgresql_sequence(table_name: str) -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute(
            sa.text(
                "SELECT setval(pg_get_serial_sequence(:table_name, 'id'), "
                "COALESCE((SELECT MAX(id) FROM " + table_name + "), 1), "
                "EXISTS (SELECT 1 FROM " + table_name + "))"
            ).bindparams(table_name=table_name)
        )


def upgrade() -> None:
    bind = op.get_bind()
    questions = _read_rows(bind, "exam_questions")
    options = _read_rows(bind, "exam_question_options")
    selections = _read_rows(bind, "exam_invitation_questions")
    attempts = _read_rows(bind, "assessment_attempts")
    orders = _read_rows(bind, "attempt_question_orders")
    answers = _read_rows(bind, "candidate_answers")

    invitation_by_attempt = {
        int(row["id"]): int(row["exam_invitation_id"]) for row in attempts
    }
    questions_by_id = {int(row["id"]): row for row in questions}
    options_by_question: dict[int, list[dict[str, object]]] = defaultdict(list)
    for row in options:
        options_by_question[int(row["exam_question_id"])].append(row)
    invitations_by_question: dict[int, list[int]] = defaultdict(list)
    for row in selections:
        invitations_by_question[int(row["exam_question_id"])].append(
            int(row["exam_invitation_id"])
        )
    for invitation_ids in invitations_by_question.values():
        invitation_ids.sort()

    old_question_ids = set(questions_by_id)
    max_question_id = max(old_question_ids, default=0)
    max_option_id = max((int(row["id"]) for row in options), default=0)
    question_ids: dict[tuple[int, int], int] = {}
    option_ids: dict[tuple[int, int, int], int] = {}
    snapshot_questions: list[dict[str, object]] = []
    snapshot_options: list[dict[str, object]] = []

    # Exam-wide copies that were never selected for an invitation are not
    # Candidate Snapshots. The reusable template remains their source of truth.
    for old_question_id in sorted(invitations_by_question):
        invitation_ids = invitations_by_question[old_question_id]
        source = questions_by_id[old_question_id]
        for index, invitation_id in enumerate(invitation_ids):
            if index == 0:
                new_question_id = old_question_id
            else:
                max_question_id += 1
                new_question_id = max_question_id
            question_ids[(old_question_id, invitation_id)] = new_question_id
            snapshot_questions.append(
                {
                    "id": new_question_id,
                    "exam_invitation_id": invitation_id,
                    "text": source["text"],
                    "score": source["score"],
                    "image_reference": source["image_reference"],
                }
            )
            for option_index, source_option in enumerate(
                sorted(
                    options_by_question[old_question_id],
                    key=lambda item: int(item["position"]),
                )
            ):
                if index == 0:
                    new_option_id = int(source_option["id"])
                else:
                    max_option_id += 1
                    new_option_id = max_option_id
                option_ids[
                    (int(source_option["id"]), old_question_id, invitation_id)
                ] = new_option_id
                snapshot_options.append(
                    {
                        "id": new_option_id,
                        "exam_question_id": new_question_id,
                        "exam_invitation_id": invitation_id,
                        "text": source_option["text"],
                        "is_correct": source_option["is_correct"],
                        "position": source_option["position"],
                    }
                )

    snapshot_orders: list[dict[str, object]] = []
    for row in orders:
        invitation_id = invitation_by_attempt[int(row["attempt_id"])]
        key = (int(row["exam_question_id"]), invitation_id)
        if key not in question_ids:
            raise RuntimeError(
                "Attempt question has no invitation snapshot mapping: "
                f"attempt={row['attempt_id']} question={row['exam_question_id']}"
            )
        snapshot_orders.append(
            {
                **row,
                "exam_invitation_id": invitation_id,
                "exam_question_id": question_ids[key],
            }
        )

    snapshot_answers: list[dict[str, object]] = []
    for row in answers:
        invitation_id = invitation_by_attempt[int(row["attempt_id"])]
        old_question_id = int(row["exam_question_id"])
        new_question_id = question_ids[(old_question_id, invitation_id)]
        selected_option_id = row["selected_option_id"]
        if selected_option_id is not None:
            selected_option_id = option_ids[
                (int(selected_option_id), old_question_id, invitation_id)
            ]
        snapshot_answers.append(
            {
                **row,
                "exam_question_id": new_question_id,
                "selected_option_id": selected_option_id,
            }
        )

    op.drop_table("candidate_answers")
    op.drop_table("attempt_question_orders")
    op.drop_table("exam_invitation_questions")
    op.drop_table("exam_question_options")
    op.drop_table("exam_questions")
    _create_snapshot_tables()

    question_table = sa.Table("exam_questions", sa.MetaData(), autoload_with=bind)
    option_table = sa.Table("exam_question_options", sa.MetaData(), autoload_with=bind)
    if snapshot_questions:
        bind.execute(sa.insert(question_table), snapshot_questions)
    if snapshot_options:
        bind.execute(sa.insert(option_table), snapshot_options)
    _create_order_and_answer_tables()
    order_table = sa.Table("attempt_question_orders", sa.MetaData(), autoload_with=bind)
    answer_table = sa.Table("candidate_answers", sa.MetaData(), autoload_with=bind)
    if snapshot_orders:
        bind.execute(sa.insert(order_table), snapshot_orders)
    if snapshot_answers:
        bind.execute(sa.insert(answer_table), snapshot_answers)

    for table_name in (
        "exam_questions",
        "exam_question_options",
        "attempt_question_orders",
        "candidate_answers",
    ):
        _reset_postgresql_sequence(table_name)


def downgrade() -> None:
    bind = op.get_bind()
    questions = _read_rows(bind, "exam_questions")
    options = _read_rows(bind, "exam_question_options")
    invitations = _read_rows(bind, "exam_invitations")
    attempts = _read_rows(bind, "assessment_attempts")
    orders = _read_rows(bind, "attempt_question_orders")
    answers = _read_rows(bind, "candidate_answers")
    exam_by_invitation = {
        int(row["id"]): int(row["exam_id"]) for row in invitations
    }

    legacy_questions = [
        {
            "id": row["id"],
            "exam_id": exam_by_invitation[int(row["exam_invitation_id"])],
            "text": row["text"],
            "score": row["score"],
            "image_reference": row["image_reference"],
        }
        for row in questions
    ]
    legacy_options = [
        {
            "id": row["id"],
            "exam_question_id": row["exam_question_id"],
            "text": row["text"],
            "is_correct": row["is_correct"],
            "position": row["position"],
        }
        for row in options
    ]
    invitation_by_attempt = {
        int(row["id"]): int(row["exam_invitation_id"]) for row in attempts
    }

    op.drop_table("candidate_answers")
    op.drop_table("attempt_question_orders")
    op.drop_table("exam_question_options")
    op.drop_table("exam_questions")

    op.create_table(
        "exam_questions",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("exam_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.Column("image_reference", sa.String(length=500), nullable=True),
        sa.CheckConstraint("score > 0", name="ck_exam_questions_score_positive"),
        sa.ForeignKeyConstraint(["exam_id"], ["exams.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "exam_id", name="uq_exam_questions_id_exam"),
    )
    op.create_table(
        "exam_question_options",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("exam_question_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("is_correct", sa.Boolean(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "position >= 1",
            name="ck_exam_question_options_position_positive",
        ),
        sa.ForeignKeyConstraint(["exam_question_id"], ["exam_questions.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "exam_question_id",
            "position",
            name="uq_exam_question_options_question_position",
        ),
        sa.UniqueConstraint(
            "id",
            "exam_question_id",
            name="uq_exam_question_options_id_question",
        ),
    )
    op.create_index(
        "uq_exam_question_options_one_correct",
        "exam_question_options",
        ["exam_question_id"],
        unique=True,
        postgresql_where=sa.text("is_correct = true"),
    )
    op.create_table(
        "exam_invitation_questions",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("exam_invitation_id", sa.BigInteger(), nullable=False),
        sa.Column("exam_question_id", sa.BigInteger(), nullable=False),
        sa.Column("exam_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["exam_invitation_id", "exam_id"],
            ["exam_invitations.id", "exam_invitations.exam_id"],
            name="fk_invitation_questions_invitation_exam",
        ),
        sa.ForeignKeyConstraint(
            ["exam_question_id", "exam_id"],
            ["exam_questions.id", "exam_questions.exam_id"],
            name="fk_invitation_questions_exam_question_exam",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "exam_invitation_id",
            "exam_question_id",
            name="uq_invitation_questions_invitation_question",
        ),
    )
    op.create_index(
        "ix_invitation_questions_exam_question_id",
        "exam_invitation_questions",
        ["exam_question_id"],
        unique=False,
    )
    _create_legacy_order_and_answer_tables()

    question_table = sa.Table("exam_questions", sa.MetaData(), autoload_with=bind)
    option_table = sa.Table("exam_question_options", sa.MetaData(), autoload_with=bind)
    if legacy_questions:
        bind.execute(sa.insert(question_table), legacy_questions)
    if legacy_options:
        bind.execute(sa.insert(option_table), legacy_options)
    invitation_table = sa.Table(
        "exam_invitation_questions",
        sa.MetaData(),
        autoload_with=bind,
    )
    legacy_selections = []
    for selection_id, question in enumerate(questions, start=1):
        invitation_id = int(question["exam_invitation_id"])
        legacy_selections.append(
            {
                "id": selection_id,
                "exam_invitation_id": invitation_id,
                "exam_question_id": question["id"],
                "exam_id": exam_by_invitation[invitation_id],
            }
        )
    if legacy_selections:
        bind.execute(sa.insert(invitation_table), legacy_selections)

    order_table = sa.Table("attempt_question_orders", sa.MetaData(), autoload_with=bind)
    answer_table = sa.Table("candidate_answers", sa.MetaData(), autoload_with=bind)
    if orders:
        bind.execute(
            sa.insert(order_table),
            [
                {
                    **row,
                    "exam_invitation_id": invitation_by_attempt[int(row["attempt_id"])],
                }
                for row in orders
            ],
        )
    if answers:
        bind.execute(sa.insert(answer_table), answers)

    for table_name in (
        "exam_questions",
        "exam_question_options",
        "exam_invitation_questions",
        "exam_invitation_questions",
        "attempt_question_orders",
        "candidate_answers",
    ):
        _reset_postgresql_sequence(table_name)
