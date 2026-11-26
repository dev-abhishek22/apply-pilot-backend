"""Create local profile and workflow schema."""
from alembic import op
from local_api.database import Base
from local_api import models  # noqa: F401

revision = "0001_local_platform"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Base intentionally excludes LegacyJob/LegacyApplication. Their complete
    # schemas remain owned by tools.tracker, so existing saved records are never
    # recreated or altered by this migration.
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    # This is a local, data-bearing application. The initial migration is
    # deliberately non-destructive: a downgrade must never erase profiles,
    # resumes, job decisions, task history, or legacy tracker data.
    pass
