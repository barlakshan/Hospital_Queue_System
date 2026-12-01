"""Staff referring patients to other queues and giving priority by hand."""
import pytest

from app import create_app
from app.extensions import db
from app.models import (Branch, PriorityReason, QueueToken, ServiceType,
                        TokenStatus, User, UserRole)


@pytest.fixture()
def app():
    app = create_app("testing")
    app.config.update(TESTING=True, SMS_PROVIDER="mock", SMS_SEND_INLINE=True,
                      MAX_TOKENS_PER_MOBILE_PER_DAY=2)
    with app.app_context():
        db.drop_all()
        db.create_all()
        branch = Branch(code="COL", name="Colombo", is_active=True)
        opd = ServiceType(code="G", name="General OPD", prefix="G", allowed_roles=["opd"])
        lab = ServiceType(code="L", name="Laboratory", prefix="L",
                          allowed_roles=["pharmacy"])
        xray = ServiceType(code="R", name="Radiology", prefix="R",
                           allowed_roles=["pharmacy"])
        db.session.add_all([branch, opd, lab, xray])
        db.session.commit()
        for number, role in (("1", UserRole.OPD), ("2", UserRole.OPD),
                             ("3", UserRole.PHARMACY)):
            user = User(employee_id=f"E{number}", full_name=f"Staff {number}",
                        email=f"s{number}@example.com", role=role, branch_id=branch.id)
            user.set_password("secret123")
            db.session.add(user)
        db.session.commit()
    yield app
    with app.app_context():
        db.drop_all()


def _login(app, number):
    client = app.test_client()
    assert client.post("/api/auth/login", json={
        "email": f"s{number}@example.com", "password": "secret123"}).status_code == 200
    return client


def _service_id(app, code):
    with app.app_context():
        return ServiceType.query.filter_by(code=code).one().id


def _register(app, name, mobile, code="G", priority="NONE"):
    with app.app_context():
        branch_id = Branch.query.one().id
    response = app.test_client().post("/api/queue/register", json={
        "branch_id": branch_id, "full_name": name, "mobile": mobile,
        "service_type_id": _service_id(app, code), "priority_reason": priority})
    return response


def _transfer(client, token_id, service_id, **extra):
    return client.post(f"/api/queue/token/{token_id}/transfer",
                       json={"service_type_id": service_id, **extra})


def test_referring_the_current_patient_issues_and_sends_a_new_number(app, _no_real_sms):
    first = _register(app, "Kamal Perera", "0771111111").get_json()
    staff = _login(app, 1)
    assert staff.post("/api/queue/call-next", json={}).status_code == 200
    _no_real_sms.clear()

    response = _transfer(staff, first["token_id"], _service_id(app, "L"),
                         note="Needs a blood test")
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["new_token"] == "L001"

    with app.app_context():
        old = db.session.get(QueueToken, first["token_id"])
        new = old.transferred_to
        assert old.status == TokenStatus.COMPLETED
        assert old.condition_summary == "Needs a blood test"
        assert (new.status, new.token_number) == (TokenStatus.WAITING, "L001")
        new_ref = new.public_ref

    assert len(_no_real_sms) == 1
    assert "New Queue No: L001" in _no_real_sms[0][1]
    assert "Previous No: G001" in _no_real_sms[0][1]

    # The staff member is free to call the next patient.
    assert staff.get("/api/queue/current").get_json() is None

    public = app.test_client()
    status = public.get(f"/api/queue/token/{first['token_ref']}/status").get_json()
    assert status["transferred_to"] == new_ref
    old_link = public.get(f"/register/token/{first['token_ref']}")
    assert old_link.status_code == 302 and old_link.location.endswith(new_ref)
    assert b"referred from" in public.get(f"/register/token/{new_ref}").data

    receiving = _login(app, 3)
    waiting = receiving.get("/api/queue/waiting").get_json()
    assert waiting[0]["referred_from"] == {
        "token_number": "G001", "service": "General OPD", "note": "Needs a blood test"}

    # Referring the same ticket again is refused.
    assert _transfer(staff, first["token_id"], _service_id(app, "R")).status_code == 409


def test_referring_a_waiting_patient_skips_the_old_ticket_and_keeps_priority(app):
    first = _register(app, "Kamal Perera", "0771111111").get_json()
    staff = _login(app, 1)
    assert staff.post(f"/api/queue/token/{first['token_id']}/priority",
                      json={"priority_reason": "ELDERLY"}).status_code == 200

    assert _transfer(staff, first["token_id"], _service_id(app, "L")).status_code == 200
    with app.app_context():
        old = db.session.get(QueueToken, first["token_id"])
        assert old.status == TokenStatus.SKIPPED and old.served_by is None
        assert old.transferred_to.is_priority
        assert old.transferred_to.priority_reason == PriorityReason.ELDERLY

    # Referrals do not use up the patient's own daily limit of two.
    assert _register(app, "Kamal Perera", "0771111111", "R").status_code == 201


def test_priority_given_during_referral_moves_patient_ahead(app):
    _register(app, "Waiting Already", "0772222222", "L")
    second = _register(app, "Kamal Perera", "0771111111").get_json()
    assert _transfer(_login(app, 1), second["token_id"], _service_id(app, "L"),
                     priority_reason="EMERGENCY").status_code == 200

    called = _login(app, 3).post("/api/queue/call-next", json={}).get_json()
    assert called["customer_name"] == "Kamal Perera"


def test_referral_rules(app):
    first = _register(app, "Kamal Perera", "0771111111").get_json()
    _register(app, "Kamal Perera", "0771111111", "L")
    staff, other, outsider = _login(app, 1), _login(app, 2), _login(app, 3)
    lab, opd = _service_id(app, "L"), _service_id(app, "G")

    assert _transfer(staff, first["token_id"], opd).status_code == 400
    assert _transfer(staff, first["token_id"], 9999).status_code == 400
    assert _transfer(staff, first["token_id"], "x").status_code == 400
    assert _transfer(staff, first["token_id"], lab).status_code == 409  # already queued
    assert _transfer(outsider, first["token_id"], lab).status_code == 403
    assert app.test_client().post(
        f"/api/queue/token/{first['token_id']}/transfer", json={}).status_code == 302

    assert other.post("/api/queue/call-next", json={}).status_code == 200
    assert _transfer(staff, first["token_id"], _service_id(app, "R")).status_code == 409
    with app.app_context():
        assert QueueToken.query.count() == 2


def test_declining_priority_clears_the_request_and_dashboard_offers_actions(app):
    first = _register(app, "Kamal Perera", "0771111111", priority="ELDERLY").get_json()
    staff = _login(app, 1)
    assert staff.post(f"/api/queue/token/{first['token_id']}/priority",
                      json={"priority_reason": "NONE"}).status_code == 200
    assert staff.get("/api/queue/waiting").get_json()[0]["priority_requested"] is None

    page = staff.get("/officer/dashboard").data
    assert b'id="priority-dialog"' in page and b'id="transfer-dialog"' in page
    assert b"Laboratory" in page
