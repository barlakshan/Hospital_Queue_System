"""Head of Department: what the role can manage and what stays closed to it."""
import pytest

from app import create_app
from app.extensions import db
from app.models import (Branch, Counter, ServiceType, User, UserRole,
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
        other = Branch(name="Second", code="SEC")
        closed = Branch(name="Closed", code="OLD", is_active=False)
        dental = ServiceType(code="DENT", name="Dental", prefix="D",
                             allowed_roles=["dentist"])
        db.session.add_all([branch, other, closed, dental])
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
    response = client.post("/api/auth/login",
                           json={"email": email, "password": PASSWORD})
    assert response.status_code == 200
    return client


@pytest.fixture
def head(app):
    return _client(app, "head@test.lk")


def _doctor_form(**changes):
    form = {
        "employee_id": "D1", "full_name": "Dr Silva", "email": "doc@test.lk",
        "password": PASSWORD, "role": "DENTIST",
        "branch_id": str(Branch.query.filter_by(code="MAIN").one().id),
        "service_ids": [str(ServiceType.query.filter_by(code="DENT").one().id)],
        "is_active": "1",
    }
    form.update(changes)
    return form


def _doctor():
    db.session.expire_all()
    return User.query.filter_by(email="doc@test.lk").first()


def test_pages_render_and_home_is_doctors(head):
    assert head.get("/").headers["Location"].endswith("/hod/doctors")
    for path in ("/hod/doctors", "/hod/doctors/new", "/admin/services"):
        assert head.get(path).status_code == 200, path


def test_create_move_and_deactivate_doctor(head):
    head.post("/hod/doctors/new", data=_doctor_form())
    doctor = _doctor()
    assert (doctor.role, doctor.role_key) == (UserRole.DOCTOR, "dentist")
    assert doctor.must_change_password
    assert head.get(f"/hod/doctors/{doctor.id}/edit").status_code == 200

    second = Branch.query.filter_by(code="SEC").one().id
    head.post(f"/hod/doctors/{doctor.id}/edit",
              data=_doctor_form(password="", branch_id=str(second)))
    assert _doctor().branch_id == second

    head.post(f"/hod/doctors/{doctor.id}/deactivate")
    assert not _doctor().is_active


@pytest.mark.parametrize("changes", [
    {"role": "ADMIN"},
    {"role": "HEAD_OF_DEPARTMENT"},
    {"role": "OPD"},
    {"branch_id": ""},
    {"service_ids": []},
])
def test_invalid_doctor_is_rejected(head, changes):
    assert head.post("/hod/doctors/new",
                     data=_doctor_form(**changes)).status_code == 200
    assert _doctor() is None


def test_inactive_location_is_rejected(head):
    closed = Branch.query.filter_by(code="OLD").one().id
    head.post("/hod/doctors/new", data=_doctor_form(branch_id=str(closed)))
    assert _doctor() is None


def _held_counters():
    doctor = _doctor()
    return [(c.label, c.branch.code)
            for c in Counter.query.filter_by(user_id=doctor.id).all()]


def test_assign_change_and_release_counter(app, head):
    head.post("/hod/doctors/new", data=_doctor_form(counter="  Room   1 "))
    doctor = _doctor()
    assert _held_counters() == [("Room 1", "MAIN")]
    assert "Room 1" in head.get("/hod/doctors").get_data(as_text=True)
    assert "Room 1" in head.get(
        f"/hod/doctors/{doctor.id}/edit").get_data(as_text=True)

    edit = f"/hod/doctors/{doctor.id}/edit"
    head.post(edit, data=_doctor_form(password="", counter="Room 2"))
    assert _held_counters() == [("Room 2", "MAIN")]

    second = str(Branch.query.filter_by(code="SEC").one().id)
    head.post(edit, data=_doctor_form(password="", counter="Room 2",
                                      branch_id=second))
    assert _held_counters() == [("Room 2", "SEC")]

    # The doctor's console picks up the counter at their current location.
    doctor = _doctor()
    doctor.must_change_password = False
    db.session.commit()
    console = _client(app, "doc@test.lk")
    assert "Counter Room 2" in console.get(
        "/officer/dashboard").get_data(as_text=True)

    # Signing in again: the tests share one app context, so one user at a time.
    head = _client(app, "head@test.lk")
    head.post(f"/hod/doctors/{doctor.id}/deactivate")
    assert _held_counters() == []


def test_counter_in_use_cannot_be_taken(head):
    head.post("/hod/doctors/new", data=_doctor_form(counter="Room 1"))
    other = {"employee_id": "D2", "email": "doc2@test.lk"}
    page = head.post("/hod/doctors/new",
                     data=_doctor_form(counter="room 1", **other))
    assert "already assigned to Dr Silva" in page.get_data(as_text=True)
    assert User.query.filter_by(email="doc2@test.lk").first() is None

    # Once released it is reused rather than duplicated.
    head.post(f"/hod/doctors/{_doctor().id}/deactivate")
    head.post("/hod/doctors/new", data=_doctor_form(counter="room 1", **other))
    counter = Counter.query.one()
    assert counter.officer.email == "doc2@test.lk"


def test_counter_label_too_long_is_rejected(head):
    head.post("/hod/doctors/new", data=_doctor_form(counter="x" * 21))
    assert _doctor() is None


def test_only_doctor_accounts_are_reachable(head):
    for user in User.query.all():
        assert head.get(f"/hod/doctors/{user.id}/edit").status_code == 404
        assert head.post(f"/hod/doctors/{user.id}/edit",
                         data=_doctor_form()).status_code == 404
        assert head.post(f"/hod/doctors/{user.id}/deactivate").status_code == 404


def test_can_manage_services(head):
    head.post("/admin/services", data={"new_name": "Cardiology",
                                       "specialties": ["cardiologists"]})
    service = ServiceType.query.filter_by(name="Cardiology").one()
    assert service.allowed_roles == ["cardiologists"]
    head.post(f"/admin/services/{service.id}/delete")
    assert ServiceType.query.filter_by(name="Cardiology").first() is None


@pytest.mark.parametrize("path", [
    "/admin/dashboard", "/admin/users", "/admin/branches", "/admin/customers",
    "/admin/customers/export", "/admin/audit-logs", "/admin/branches/new",
    "/manager/dashboard", "/manager/customers", "/manager/officers",
    "/officer/dashboard", "/api/admin/users", "/api/admin/audit-logs",
])
def test_other_areas_are_closed(head, path):
    assert head.get(path).status_code == 403


def test_others_cannot_use_head_pages(app):
    for email in ("admin@test.lk", "opd@test.lk"):
        assert _client(app, email).get("/hod/doctors").status_code == 403
    assert _client(app, "opd@test.lk").get("/admin/services").status_code == 403


def test_admin_creates_head_without_location(app):
    admin = _client(app, "admin@test.lk")
    branch = Branch.query.filter_by(code="MAIN").one().id
    admin.post("/admin/users/new", data={
        "employee_id": "H2", "full_name": "Second Head", "email": "h2@test.lk",
        "password": PASSWORD, "role": "HEAD_OF_DEPARTMENT",
        "branch_id": str(branch),
    })
    created = User.query.filter_by(email="h2@test.lk").one()
    assert created.role == UserRole.HEAD_OF_DEPARTMENT
    assert created.branch_id is None
    assert admin.get("/admin/users").status_code == 200
    assert admin.get("/admin/dashboard").status_code == 200
