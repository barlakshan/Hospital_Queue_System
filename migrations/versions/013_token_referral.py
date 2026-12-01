"""Link a referred queue token to the one it replaced."""
from alembic import op
import sqlalchemy as sa


revision = "013_token_referral"
down_revision = "012_service_soft_delete"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("queue_tokens") as batch:
        batch.add_column(sa.Column("transferred_from_id", sa.Integer(), nullable=True))
        batch.create_unique_constraint(
            "uq_queue_tokens_transferred_from_id", ["transferred_from_id"])
        batch.create_foreign_key(
            "fk_queue_tokens_transferred_from_id", "queue_tokens",
            ["transferred_from_id"], ["id"], ondelete="SET NULL")


def downgrade():
    with op.batch_alter_table("queue_tokens") as batch:
        batch.drop_constraint("fk_queue_tokens_transferred_from_id", type_="foreignkey")
        batch.drop_constraint("uq_queue_tokens_transferred_from_id", type_="unique")
        batch.drop_column("transferred_from_id")
