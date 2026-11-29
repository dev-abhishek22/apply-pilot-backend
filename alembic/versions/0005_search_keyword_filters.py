"""Store preferred and excluded technology filters for search runs."""

from alembic import op
import sqlalchemy as sa


revision = "0005_search_keyword_filters"
down_revision = "0004_application_form_answers"
branch_labels = None
depends_on = None


def _add_json_list_column(name: str) -> None:
    bind = op.get_bind()
    columns = {
        column["name"]
        for column in sa.inspect(bind).get_columns("search_runs")
    }
    if name in columns:
        return
    op.add_column(
        "search_runs",
        sa.Column(name, sa.JSON(), nullable=True),
    )
    op.execute(
        sa.text(
            f"UPDATE search_runs SET {name} = :empty WHERE {name} IS NULL"
        ).bindparams(empty="[]")
    )
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("search_runs") as batch_op:
            batch_op.alter_column(
                name,
                existing_type=sa.JSON(),
                nullable=False,
            )
    else:
        op.alter_column(
            "search_runs",
            name,
            existing_type=sa.JSON(),
            nullable=False,
        )


def upgrade() -> None:
    _add_json_list_column("preferred_keywords")
    _add_json_list_column("excluded_keywords")


def downgrade() -> None:
    # Search history records why a run included or excluded a job. Preserve the
    # filters instead of silently making historical results irreproducible.
    pass
