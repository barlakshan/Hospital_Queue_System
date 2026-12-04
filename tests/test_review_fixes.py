"""Regression tests for the issues fixed in the December 2026 code review."""
from app.extensions import db
from app.models import AppointmentRequest, Customer, QueueToken, ServiceType, User

from tests.test_audit_phase_fixes import app, client, login, register, seed  # noqa: F401


def _appointment(client, ids):
    r = client.post("/api/queue/appointments", json={
        "branch_id": ids["branch"], "service_type_id": ids["service"],
        "full_name": "Asha", "mobile": "0771234567"})
    assert r.status_code == 201
    return r.get_json()["request_id"]


def _set_status(client, request_id, status):
    return client.post(f"/api/queue/appointments/{request_id}/status",
                       json={"status": status})


def test_appointment_status_follows_its_lifecycle(app, client):
    ids = seed(app)
    request_id = _appointment(client, ids)
    login(client, "opd@x.com")

    # Cannot skip straight to done, or "change" to the same status.
    assert _set_status(client, request_id, "done").status_code == 409
    assert _set_status(client, request_id, "pending").status_code == 409
    assert _set_status(client, request_id, "scheduled").status_code == 200
    assert _set_status(client, request_id, "done").status_code == 200
    # A closed request is never reopened (e.g. from a stale page).
    for status in ("pending", "scheduled", "rejected"):
        assert _set_status(client, request_id, status).status_code == 409
    with app.app_context():
        assert db.session.get(AppointmentRequest, request_id).status == "done"


def test_token_status_reports_whether_the_visit_was_rated(app, client):
    ids = seed(app)
    ref = register(client, ids).get_json()["token_ref"]
    login(client, "opd@x.com")
    token_id = client.post("/api/queue/call-next", json={}).get_json()["token_id"]
    client.post(f"/api/queue/token/{token_id}/complete", json={})

    assert client.get(f"/api/queue/token/{ref}/status").get_json()["rated"] is False
    assert client.post(f"/api/queue/token/{ref}/rate", json={"rating": 5}).status_code == 200
    assert client.get(f"/api/queue/token/{ref}/status").get_json()["rated"] is True
    assert client.post(f"/api/queue/token/{ref}/rate", json={"rating": 4}).status_code == 409


def test_token_page_shows_no_queue_place_once_the_ticket_is_closed(app, client):
    ids = seed(app)
    register(client, ids, name="First Patient", mobile="0771111111")
    ref = register(client, ids, name="Second Patient", mobile="0772222222").get_json()["token_ref"]
    login(client, "opd@x.com")
    with app.app_context():
        token = QueueToken.query.filter_by(public_ref=ref).one()
        token_id = token.id
    client.post(f"/api/queue/token/{token_id}/no-show")

    page = client.get(f"/register/token/{ref}")
    assert page.status_code == 200
    assert b'id="position">0<' in page.data


def test_admin_can_save_a_patient_summary_from_the_operations_pages(app, client):
    ids = seed(app)
    register(client, ids)
    with app.app_context():
        customer_id = Customer.query.one().id
    login(client, "admin@x.com")
    # Choosing the location remembers it, as the Operations link does.
    assert client.get(f"/manager/customers?branch_id={ids['branch']}").status_code == 200

    r = client.post(f"/manager/customers/{customer_id}/summary",
                    data={"condition_summary": "Asthma"})
    assert r.status_code == 302
    with app.app_context():
        assert db.session.get(Customer, customer_id).condition_summary == "Asthma"

    # A patient never seen at the chosen location stays out of reach.
    client.get(f"/manager/customers?branch_id={ids['other']}")
    r = client.post(f"/manager/customers/{customer_id}/summary",
                    data={"condition_summary": "Changed"})
    assert r.status_code == 404


def test_admin_user_list_offers_deactivated_accounts_for_reactivation(app, client):
    ids = seed(app)
    login(client, "admin@x.com")
    client.post(f"/admin/users/{ids['opd2@x.com']}/deactivate")

    page = client.get("/admin/users")
    assert b"Deactivated Users" in page.data
    assert f'/admin/users/{ids["opd2@x.com"]}/edit'.encode() in page.data
    with app.app_context():
        assert db.session.get(User, ids["opd2@x.com"]).is_active is False


def test_manager_chart_colours_match_their_legend(app, client):
    ids = seed(app)
    with app.app_context():
        services = [ServiceType(code=f"X{i}", name=f"Service {i}", prefix=f"X{i}",
                                allowed_roles=["opd"]) for i in range(7)]
        db.session.add_all(services)
        db.session.commit()
        service_ids = [ids["service"], *(s.id for s in services)]
    for index, service_id in enumerate(service_ids):
        register(client, ids, name=f"Patient {'abcdefgh'[index]}",
                 mobile=f"07700000{index:02d}", service_type_id=service_id)
    login(client, "mgr@x.com")
    for path in ("/manager/dashboard", "/manager/analytics"):
        page = client.get(path).get_data(as_text=True)
        # The eighth colour exists only in the shared palette: every service
        # has one, and the legend shows the same colour as the chart.
        assert page.count("#8e44ad") == 2, path
