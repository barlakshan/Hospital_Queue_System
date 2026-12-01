"""Let a service be deleted without deleting the records linked to it.

Queue tokens, appointment requests and user assignments keep pointing at the
service row, which is hidden from the application once marked as deleted.
"""
from alembic import op
import sqlalchemy as sa


revision = "012_service_soft_delete"
down_revision = "011_service_department"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("service_types", sa.Column(
        "is_deleted", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    with op.batch_alter_table("service_types") as batch:
        batch.drop_column("is_deleted")
