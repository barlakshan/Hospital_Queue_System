import pytest

from app import create_app
from app.extensions import db
from app.models import (Branch, Customer, QueueToken, SatisfactionRating,
                        ServiceType, TokenStatus, User, UserRole)


@pytest.fixture()
def client():
    app = create_app("testing")
    app.config.update(TESTING=True)
    with app.app_context():
        db.drop_all()
        db.create_all()
    with app.test_client() as client:
        yield client
    with app.app_context():
        db.drop_all()


def _user(employee_id, role, branch=None):
    user = User(employee_id=employee_id, full_name=f"Name {employee_id}",
                email=f"{employee_id.lower()}@example.com", role=role,
                branch_id=branch.id if branch else None)
    user.set_password("secret123")
    db.session.add(user)
    db.session.flush()
    return user


def _seed():
    """Two branches; one reviewed staff member in each."""
    ids = {}
    service = ServiceType(code="G", name="General", prefix="G")
    db.session.add(service)
    for code, comments in (("COL", ["Very kind <b>staff</b>", ""]),
                           ("KAN", ["Other branch comment"])):
        branch = Branch(code=code, name=code, is_active=True)
        db.session.add(branch)
        db.session.flush()
        officer = _user(f"OFF{code}", UserRole.OPD, branch)
        ids[code] = (branch.id, officer.id)
        for number, comment in enumerate(comments, 1):
            customer = Customer(full_name="Patient", mobile=f"07{branch.id}{number:07d}")
            db.session.add(customer)
            db.session.flush()
            token = QueueToken(branch_id=branch.id, customer_id=customer.id,
                               service_type_id=service.id, served_by=officer.id,
                               token_number=f"G{number:03d}",
                               status=TokenStatus.COMPLETED)
            db.session.add(token)
            db.session.flush()
            db.session.add(SatisfactionRating(token_id=token.id, comment=comment,
                                              rating=5 if number == 1 else 2))
    _user("ADM", UserRole.ADMIN)
    db.session.commit()
    return ids


def _login(client, email):
    client.post("/api/auth/login", data={"email": email, "password": "secret123"})


def test_admin_sees_summary_and_staff_reviews(client):
    with client.application.app_context():
        ids = _seed()
    _login(client, "adm@example.com")
    branch_id, officer_id = ids["COL"]

    dashboard = client.get(f"/manager/dashboard?branch_id={branch_id}").get_data(as_text=True)
    assert "2 total ratings" in dashboard
    assert "View (2)" in dashboard
    assert "Very kind &lt;b&gt;staff&lt;/b&gt;" in dashboard
    assert "Other branch comment" not in dashboard

    for period in ("today", "7d", "30d", "all", "bogus"):
        page = client.get(f"/manager/reviews?branch_id={branch_id}"
                          f"&officer_id={officer_id}&period={period}")
        assert page.status_code == 200
        text = page.get_data(as_text=True)
        assert "3.5★" in text
        assert "50% rated 4★ or 5★ · 1 with comments" in text

    everyone = client.get(f"/manager/reviews?branch_id={branch_id}").get_data(as_text=True)
    assert "Ratings by staff member" in everyone
    assert "Name OFFKAN" not in everyone


def test_manager_cannot_read_another_branch(client):
    with client.application.app_context():
        ids = _seed()
        _user("MGR", UserRole.BRANCH_MANAGER, db.session.get(Branch, ids["COL"][0]))
        db.session.commit()
    _login(client, "mgr@example.com")
    other_branch, other_officer = ids["KAN"]

    assert client.get(f"/manager/reviews?officer_id={other_officer}").status_code == 404
    page = client.get(f"/manager/reviews?branch_id={other_branch}").get_data(as_text=True)
    assert "Other branch comment" not in page


def test_empty_location_renders(client):
    with client.application.app_context():
        branch = Branch(code="EMP", name="Empty", is_active=True)
        db.session.add(branch)
        _user("ADM", UserRole.ADMIN)
        db.session.commit()
        branch_id = branch.id
    _login(client, "adm@example.com")

    page = client.get(f"/manager/reviews?branch_id={branch_id}")
    assert page.status_code == 200
    assert "No reviews yet." in page.get_data(as_text=True)
    assert client.get(f"/manager/dashboard?branch_id={branch_id}").status_code == 200
