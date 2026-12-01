"""Add the Head of Department staff role."""

from alembic import op
import sqlalchemy as sa


revision = "014_head_of_department_role"
down_revision = "013_token_referral"
branch_labels = None
depends_on = None


OLD_ROLES = (
    "ADMIN", "OPD", "PHARMACY", "DENTIST", "CARDIOLOGISTS", "DERMATOLOGISTS",
    "BRANCH_MANAGER", "LOBBY_OFFICER", "LOAN_OFFICER", "SPECIALIST_DOCTOR",
)
NEW_ROLE = "HEAD_OF_DEPARTMENT"


def _alter_role(old, new):
    with op.batch_alter_table("users") as batch:
        batch.alter_column(
            "role",
            existing_type=sa.Enum(*old, name="userrole"),
            type_=sa.Enum(*new, name="userrole"),
            existing_nullable=False,
        )


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute(f"ALTER TYPE userrole ADD VALUE IF NOT EXISTS '{NEW_ROLE}'")
        return
    _alter_role(OLD_ROLES, (*OLD_ROLES, NEW_ROLE))


def downgrade():
    bind = op.get_bind()
    count = bind.execute(
        sa.text("SELECT COUNT(*) FROM users WHERE role = :role"), {"role": NEW_ROLE}
    ).scalar_one()
    if count:
        raise RuntimeError(
            "Cannot remove the Head of Department role while accounts use it."
        )
    # PostgreSQL cannot drop an enum value; the unused one is harmless.
    if bind.dialect.name != "postgresql":
        _alter_role((*OLD_ROLES, NEW_ROLE), OLD_ROLES)
