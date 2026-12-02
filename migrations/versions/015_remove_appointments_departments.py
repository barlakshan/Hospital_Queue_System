"""Remove appointment requests and service departments.

Upgrading deletes every stored appointment request and department name.
Downgrading recreates both, empty.
"""
from alembic import op
import sqlalchemy as sa


revision = "015_drop_appts_departments"
down_revision = "014_head_of_department_role"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_table("appointment_requests")
    with op.batch_alter_table("service_types") as batch:
        batch.drop_column("department")


def downgrade():
    op.add_column("service_types", sa.Column("department", sa.String(80), nullable=True))
    op.create_table(
        "appointment_requests",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("branch_id", sa.Integer(), nullable=False),
        sa.Column("full_name", sa.String(120), nullable=False),
        sa.Column("mobile", sa.String(20), nullable=False),
        sa.Column("requested_role", sa.String(24), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("service_type_id", sa.Integer(), nullable=True),
        sa.Column("customer_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("handled_by", sa.Integer(), nullable=True),
        sa.Column("handled_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["branch_id"], ["branches.id"]),
        sa.ForeignKeyConstraint(["service_type_id"], ["service_types.id"],
                                name="fk_appointment_requests_service_type_id"),
        sa.ForeignKeyConstraint(["customer_id"], ["customers.id"],
                                name="fk_appointment_requests_customer_id"),
        sa.ForeignKeyConstraint(["handled_by"], ["users.id"],
                                name="fk_appointment_requests_handled_by"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_appointments_branch_status", "appointment_requests",
                    ["branch_id", "status"])
