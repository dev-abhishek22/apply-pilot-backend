"""Add the user-selected search result limit."""

from alembic import op
import sqlalchemy as sa


revision = "0002_search_result_limit"
down_revision = "0001_local_platform"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("search_runs")
    }
    if "max_results" not in columns:
        op.add_column(
            "search_runs",
            sa.Column(
                "max_results",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("100"),
            ),
        )


def downgrade() -> None:
    columns = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("search_runs")
    }
    if "max_results" in columns:
        op.drop_column("search_runs", "max_results")
