"""Turn the fixed doctor roles into medical specialties admins can manage.

The Dentist, Cardiologists and Dermatologists roles become one Doctor role
with a specialty. The specialty codes equal the old role values, so the
lists in service_types.allowed_roles keep working unchanged.
"""
from alembic import op
import sqlalchemy as sa


revision = "016_medical_specialties"
down_revision = "015_drop_appts_departments"
branch_labels = None
depends_on = None


SPECIALTIES = (
    ("dentist", "Dentist", "DENTIST"),
    ("cardiologists", "Cardiologists", "CARDIOLOGISTS"),
    ("dermatologists", "Dermatologists", "DERMATOLOGISTS"),
)
OLD_ROLES = (
    "ADMIN", "OPD", "PHARMACY", "DENTIST", "CARDIOLOGISTS", "DERMATOLOGISTS",
    "BRANCH_MANAGER", "LOBBY_OFFICER", "LOAN_OFFICER", "SPECIALIST_DOCTOR",
    "HEAD_OF_DEPARTMENT",
)
NEW_ROLES = (
    "ADMIN", "OPD", "PHARMACY", "DOCTOR", "BRANCH_MANAGER", "LOBBY_OFFICER",
    "LOAN_OFFICER", "SPECIALIST_DOCTOR", "HEAD_OF_DEPARTMENT",
)
# Both sets, while accounts are being moved between them.
ALL_ROLES = (*OLD_ROLES, "DOCTOR")


def _alter_role(old, new):
    with op.batch_alter_table("users") as batch:
        batch.alter_column(
            "role",
            existing_type=sa.Enum(*old, name="userrole"),
            type_=sa.Enum(*new, name="userrole"),
            existing_nullable=False,
        )


def _add_postgres_values(values):
    # A new enum value is only usable once committed. PostgreSQL cannot drop
    # values, so unused ones are left behind.
    with op.get_context().autocommit_block():
        for value in values:
            op.execute(f"ALTER TYPE userrole ADD VALUE IF NOT EXISTS '{value}'")


def upgrade():
    postgres = op.get_bind().dialect.name == "postgresql"
    specialties = op.create_table(
        "specialties",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(24), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("code"),
        sa.UniqueConstraint("name"),
    )
    op.bulk_insert(specialties, [
        {"code": code, "name": name} for code, name, _ in SPECIALTIES
    ])

    if postgres:
        _add_postgres_values(["DOCTOR"])
    else:
        _alter_role(OLD_ROLES, ALL_ROLES)
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("specialty_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_users_specialty_id", "specialties",
                                 ["specialty_id"], ["id"])

    for code, _, role in SPECIALTIES:
        op.execute(
            "UPDATE users SET specialty_id = "
            f"(SELECT id FROM specialties WHERE code = '{code}'), role = 'DOCTOR' "
            f"WHERE role = '{role}'"
        )
    if not postgres:
        _alter_role(ALL_ROLES, NEW_ROLES)


def downgrade():
    bind = op.get_bind()
    postgres = bind.dialect.name == "postgresql"
    codes = ", ".join(f"'{code}'" for code, _, _ in SPECIALTIES)
    # The old code has no way to represent any other specialty.
    stranded = bind.execute(sa.text(
        "SELECT COUNT(*) FROM users WHERE role = 'DOCTOR' AND (specialty_id IS NULL "
        f"OR specialty_id NOT IN (SELECT id FROM specialties WHERE code IN ({codes})))"
    )).scalar_one()
    if stranded:
        raise RuntimeError(
            "Cannot remove medical specialties while doctors use ones added later.")

    if postgres:
        _add_postgres_values([role for _, _, role in SPECIALTIES])
    else:
        _alter_role(NEW_ROLES, ALL_ROLES)
    for code, _, role in SPECIALTIES:
        op.execute(
            f"UPDATE users SET role = '{role}' WHERE role = 'DOCTOR' AND "
            f"specialty_id = (SELECT id FROM specialties WHERE code = '{code}')"
        )
    with op.batch_alter_table("users") as batch:
        batch.drop_constraint("fk_users_specialty_id", type_="foreignkey")
        batch.drop_column("specialty_id")
    if not postgres:
        _alter_role(ALL_ROLES, OLD_ROLES)
    op.drop_table("specialties")
