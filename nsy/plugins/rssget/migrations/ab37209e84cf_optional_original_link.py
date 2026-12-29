"""Make the RSS original link opt-in for each group."""

import sqlalchemy as sa
from alembic import op

revision = "ab37209e84cf"
down_revision = "f61c5ea109be"
branch_labels = None
depends_on = None


def upgrade(name: str = "") -> None:
    if not name:
        op.add_column("Group_config", sa.Column("show_original_link", sa.Boolean(), nullable=False, server_default="0"))


def downgrade(name: str = "") -> None:
    if not name:
        with op.batch_alter_table("Group_config") as batch:
            batch.drop_column("show_original_link")
