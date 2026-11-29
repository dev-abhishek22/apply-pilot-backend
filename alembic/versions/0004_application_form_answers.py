"""Store non-sensitive application form question and answer history."""

from alembic import op
import sqlalchemy as sa


revision = "0004_application_form_answers"
down_revision = "0003_target_companies"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "application_form_answers" in set(sa.inspect(bind).get_table_names()):
        return

    bigint = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
    op.create_table(
        "application_form_answers",
        sa.Column("id", bigint, autoincrement=True, nullable=False),
        sa.Column("user_id", bigint, nullable=False),
        sa.Column("batch_id", bigint, nullable=False),
        sa.Column("batch_item_id", bigint, nullable=False),
        sa.Column("job_match_id", bigint, nullable=False),
        sa.Column("platform", sa.String(length=64), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("normalized_question", sa.String(length=512), nullable=False),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column(
            "answer_status",
            sa.String(length=32),
            nullable=False,
            server_default="answered",
        ),
        sa.Column(
            "field_type",
            sa.String(length=32),
            nullable=False,
            server_default="unknown",
        ),
        sa.Column(
            "answer_source",
            sa.String(length=64),
            nullable=False,
            server_default="automation",
        ),
        sa.Column("confidence", sa.Numeric(precision=5, scale=4), nullable=True),
        sa.Column("application_outcome", sa.String(length=32), nullable=False),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("sequence_number", sa.Integer(), nullable=False),
        sa.Column(
            "review_status",
            sa.String(length=32),
            nullable=False,
            server_default="unreviewed",
        ),
        sa.Column("corrected_answer", sa.Text(), nullable=True),
        sa.Column("review_notes", sa.Text(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_users.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"], ["application_batches.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["batch_item_id"],
            ["application_batch_items.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["job_match_id"], ["job_matches.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_form_answers_user_created",
        "application_form_answers",
        ["user_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "idx_form_answers_user_question",
        "application_form_answers",
        ["user_id", "normalized_question"],
        unique=False,
    )
    op.create_index(
        "idx_form_answers_batch_item",
        "application_form_answers",
        ["batch_item_id"],
        unique=False,
    )


def downgrade() -> None:
    # Answer history is user training data. Never discard it automatically.
    pass
