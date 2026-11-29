"""Add user-scoped target companies and search-run company snapshots."""

from alembic import op
import sqlalchemy as sa


revision = "0003_target_companies"
down_revision = "0002_search_result_limit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    bigint = sa.BigInteger().with_variant(sa.Integer(), "sqlite")

    if "target_companies" not in tables:
        op.create_table(
            "target_companies",
            sa.Column("id", bigint, autoincrement=True, nullable=False),
            sa.Column("user_id", bigint, nullable=False),
            sa.Column("name", sa.String(length=255), nullable=False),
            sa.Column("normalized_name", sa.String(length=255), nullable=False),
            sa.Column(
                "source",
                sa.String(length=32),
                nullable=False,
                server_default="custom",
            ),
            sa.Column("website", sa.String(length=2048), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["user_id"], ["app_users.id"], ondelete="CASCADE"
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "user_id", "normalized_name", name="uq_user_target_company"
            ),
        )
        op.create_index(
            "idx_target_companies_user_name",
            "target_companies",
            ["user_id", "normalized_name"],
            unique=False,
        )

    columns = {
        column["name"]
        for column in sa.inspect(bind).get_columns("search_runs")
    }
    if "target_companies" not in columns:
        op.add_column(
            "search_runs",
            sa.Column("target_companies", sa.JSON(), nullable=True),
        )
        op.execute(
            sa.text(
                "UPDATE search_runs "
                "SET target_companies = :empty "
                "WHERE target_companies IS NULL"
            ).bindparams(empty="[]")
        )
        if bind.dialect.name == "sqlite":
            with op.batch_alter_table("search_runs") as batch_op:
                batch_op.alter_column(
                    "target_companies",
                    existing_type=sa.JSON(),
                    nullable=False,
                )
        else:
            op.alter_column(
                "search_runs",
                "target_companies",
                existing_type=sa.JSON(),
                nullable=False,
            )


def downgrade() -> None:
    # This local database contains user-curated companies and historical search
    # criteria. Keep those records intact rather than silently deleting them.
    pass
