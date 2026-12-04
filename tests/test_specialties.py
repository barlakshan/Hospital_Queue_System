"""Medical specialties: adding, using and deleting them, and the migration."""
import pytest
from flask_migrate import downgrade, upgrade

from app import create_app
from app.extensions import db
from app.models import (Branch, ServiceType, Specialty, User, UserRole,
                        add_default_specialties)

PASSWORD = "Str0ng!Passw0rd"


@pytest.fixture
def app():
    app = create_app("testing")
    with app.app_context():
        db.drop_all()
        db.create_all()
        add_default_specialties()
        branch = Branch(name="Main", code="MAIN")
        db.session.add(branch)
        db.session.flush()
        for number, (email, role, home) in enumerate((
            ("admin@test.lk", UserRole.ADMIN, None),
            ("head@test.lk", UserRole.HEAD_OF_DEPARTMENT, None),
            ("opd@test.lk", UserRole.OPD, branch),
        )):
            user = User(employee_id=f"E{number}", full_name=email, email=email,
                        role=role, branch=home)
            user.set_password(PASSWORD)
            db.session.add(user)
        db.session.commit()
        yield app
        db.session.remove()
        db.drop_all()


def _client(app, email):
    client = app.test_client()
    assert client.post("/api/auth/login",
                       json={"email": email, "password": PASSWORD}).status_code == 200
    return client


def _add(client, name):
    return client.post("/admin/specialties", data={"specialty_name": name},
                       follow_redirects=True).get_data(as_text=True)


def _specialty(code):
    db.session.expire_all()
    return Specialty.query.filter_by(code=code).first()


@pytest.mark.parametrize("email", ["admin@test.lk", "head@test.lk"])
def test_new_specialty_works_for_services_and_doctors(app, email):
    client = _client(app, email)
    assert "Specialty Neurology added" in _add(client, "  Neurology ")
    assert _specialty("neurology").name == "Neurology"
    assert 'value="neurology"' in client.get("/admin/services").get_data(as_text=True)

    client.post("/admin/services", data={"new_name": "Nerve Clinic",
                                         "specialties": ["neurology"]})
    client.post("/admin/services", data={"new_name": "Dental",
                                         "specialties": ["dentist"]})
    nerve = ServiceType.query.filter_by(name="Nerve Clinic").one()
    dental = ServiceType.query.filter_by(name="Dental").one()
    branch = Branch.query.one()
    account = {"employee_id": "D1", "full_name": "Dr Perera", "email": "neuro@test.lk",
               "password": PASSWORD, "role": "NEUROLOGY",
               "branch_id": str(branch.id), "is_active": "1"}
    url = "/admin/users/new" if email.startswith("admin") else "/hod/doctors/new"
    assert 'value="NEUROLOGY"' in client.get(url).get_data(as_text=True)

    # A service of another specialty cannot be given to this doctor.
    client.post(url, data={**account, "service_ids": [str(dental.id)]})
    assert User.query.filter_by(email="neuro@test.lk").first() is None

    client.post(url, data={**account, "service_ids": [str(nerve.id)]})
    doctor = User.query.filter_by(email="neuro@test.lk").one()
    assert (doctor.role, doctor.role_label) == (UserRole.DOCTOR, "Neurology")
    assert doctor.allowed_service_codes == [nerve.code]

    doctor.must_change_password = False
    db.session.commit()
    console = _client(app, "neuro@test.lk")
    page = console.get("/officer/dashboard")
    assert page.status_code == 200
    assert "Neurology" in page.get_data(as_text=True)
    assert console.get("/api/auth/me").get_json()["role"] == "neurology"


@pytest.mark.parametrize("name", [
    "", "123", "dentist", "OPD", "Doctor", "x" * 81,
])
def test_unusable_names_are_rejected(app, name):
    _add(_client(app, "admin@test.lk"), name)
    assert Specialty.query.count() == 3


def test_codes_never_clash_with_role_names(app):
    admin = _client(app, "admin@test.lk")
    _add(admin, "O.P.D")
    _add(admin, "Lobby Officer")
    codes = {code for (code,) in db.session.query(Specialty.code)}
    assert {"o_p_d", "lobby_officer_2"} <= codes


def test_other_staff_cannot_manage_specialties(app):
    opd = _client(app, "opd@test.lk")
    assert opd.post("/admin/specialties",
                    data={"specialty_name": "Neurology"}).status_code == 403
    dentist = _specialty("dentist").id
    assert opd.post(f"/admin/specialties/{dentist}/delete").status_code == 403


def test_bare_doctor_role_is_rejected(app):
    response = _client(app, "admin@test.lk").post("/api/admin/users", json={
        "employee_id": "D9", "full_name": "No Specialty", "email": "d9@test.lk",
        "password": PASSWORD, "role": "DOCTOR", "branch_id": Branch.query.one().id,
    })
    assert response.status_code == 400


def test_delete_is_blocked_while_a_doctor_has_the_specialty(app):
    admin = _client(app, "admin@test.lk")
    doctor = User(employee_id="D1", full_name="Dr Silva", email="d@test.lk",
                  role=UserRole.DOCTOR, specialty=_specialty("dentist"),
                  branch=Branch.query.one(), is_active=False)
    doctor.set_password(PASSWORD)
    db.session.add(doctor)
    db.session.commit()
    admin.post(f"/admin/specialties/{_specialty('dentist').id}/delete")
    assert _specialty("dentist") is not None


def test_deleting_a_specialty_removes_it_from_services(app):
    admin = _client(app, "admin@test.lk")
    db.session.add(ServiceType(code="MIX", name="Mixed", prefix="M",
                               allowed_roles=["dentist", "opd"]))
    db.session.commit()
    admin.post(f"/admin/specialties/{_specialty('dentist').id}/delete")
    assert _specialty("dentist") is None
    assert ServiceType.query.filter_by(code="MIX").one().allowed_roles == ["opd"]


def test_migration_moves_existing_doctors_and_can_be_undone(tmp_path):
    app = create_app("testing", SKIP_CREATE_ALL=True,
                     SQLALCHEMY_DATABASE_URI=f"sqlite:///{tmp_path / 'm.sqlite3'}")
    query = db.text("SELECT role FROM users ORDER BY id")
    with app.app_context():
        upgrade(revision="015_drop_appts_departments")
        for number, role in enumerate(("DENTIST", "DERMATOLOGISTS", "OPD")):
            db.session.execute(db.text(
                "INSERT INTO users (employee_id, full_name, email, password_hash, role) "
                "VALUES (:id, 'Staff', :email, 'x', :role)"),
                {"id": f"E{number}", "email": f"{number}@test.lk", "role": role})
        db.session.commit()

        upgrade()
        users = User.query.order_by(User.id).all()
        assert [(u.role, u.role_key) for u in users] == [
            (UserRole.DOCTOR, "dentist"), (UserRole.DOCTOR, "dermatologists"),
            (UserRole.OPD, "opd")]
        db.session.remove()

        downgrade(revision="015_drop_appts_departments")
        assert [row[0] for row in db.session.execute(query)] == [
            "DENTIST", "DERMATOLOGISTS", "OPD"]
        db.session.remove()
