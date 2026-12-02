from app.extensions import db

# Created by the migration (and by `flask seed-db`); admins can add more.
DEFAULT_SPECIALTIES = (
    ("dentist", "Dentist"),
    ("cardiologists", "Cardiologists"),
    ("dermatologists", "Dermatologists"),
)


class Specialty(db.Model):
    """A medical specialty that doctors belong to and services are assigned to."""

    __tablename__ = "specialties"
    id   = db.Column(db.Integer, primary_key=True)
    # Stable identifier stored in ServiceType.allowed_roles.
    code = db.Column(db.String(24), unique=True, nullable=False)
    name = db.Column(db.String(80), unique=True, nullable=False)


def add_default_specialties():
    """Add any missing default specialty to the session (caller commits)."""
    existing = {code for (code,) in db.session.query(Specialty.code)}
    db.session.add_all(
        Specialty(code=code, name=name)
        for code, name in DEFAULT_SPECIALTIES if code not in existing
    )
