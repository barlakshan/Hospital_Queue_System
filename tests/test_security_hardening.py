"""Regression tests for the second security pass."""
import re
from datetime import timedelta
from pathlib import Path

import pytest

from app import create_app
from app.extensions import db
from app.models import (
    AppointmentRequest, Branch, Customer, ServiceType, User, UserRole,
)
from app.services.sms_service import SmsService
from app.utils.timeutil import utcnow
from app.utils.validators import clean_person_name

PASSWORD = "secret123"
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def app(tmp_path):
    application = create_app(
        "testing", SQLALCHEMY_DATABASE_URI=f"sqlite:///{tmp_path / 'h.sqlite3'}", BASE_URL="")
    with application.app_context():
        branch = Branch(name="Colombo", code="COL")
        service = ServiceType(code="G", name="General OPD", prefix="G", allowed_roles=["opd"])
        db.session.add_all([branch, service])
        db.session.flush()
        for role, email in ((UserRole.ADMIN, "admin@x.com"), (UserRole.OPD, "opd@x.com")):
            user = User(employee_id=email[:5], full_name="Staff", email=email, role=role,
                        branch_id=None if role == UserRole.ADMIN else branch.id,
                        assigned_services=[] if role == UserRole.ADMIN else [service])
            user.set_password(PASSWORD)
            db.session.add(user)
        db.session.commit()
        application.ids = {"branch": branch.id, "service": service.id}
    return application


def login(client, email="opd@x.com", password=PASSWORD, **extra):
    return client.post("/api/auth/login", json={"email": email, "password": password, **extra})


def register(client, app, name="Nimal Perera", mobile="0771234567", **kwargs):
    return client.post("/api/queue/register", json={
        "branch_id": app.ids["branch"], "service_type_id": app.ids["service"],
        "full_name": name, "mobile": mobile}, **kwargs)


# ── sessions ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("remember", [False, True])
def test_password_change_signs_out_every_other_session(app, remember):
    mine, other = app.test_client(), app.test_client()
    login(mine, remember=remember)
    login(other, remember=remember)
    r = mine.post("/api/auth/change-password",
                  json={"current_password": PASSWORD, "new_password": "n3w-secret!"})
    assert r.status_code == 200
    assert mine.get("/api/auth/me").status_code == 200
    assert other.get("/api/auth/me").status_code != 200


def test_admin_password_reset_signs_the_user_out(app):
    staff, admin = app.test_client(), app.test_client()
    login(staff)
    login(admin, "admin@x.com")
    with app.app_context():
        staff_id = User.query.filter_by(email="opd@x.com").one().id
    r = admin.put(f"/api/admin/users/{staff_id}", json={"password": "reset-by-admin"})
    assert r.status_code == 200
    assert staff.get("/api/auth/me").status_code != 200
    assert admin.get("/api/auth/me").status_code == 200


def test_admin_resetting_own_password_stays_signed_in(app):
    admin = app.test_client()
    login(admin, "admin@x.com")
    admin_id = admin.get("/api/auth/me").get_json()["id"]
    assert admin.put(f"/api/admin/users/{admin_id}",
                     json={"password": "my-new-password"}).status_code == 200
    me = admin.get("/api/auth/me")
    assert me.status_code == 200 and me.get_json()["must_change_password"] is False


def test_forced_password_change_also_blocks_the_api(app):
    with app.app_context():
        User.query.filter_by(email="opd@x.com").one().must_change_password = True
        db.session.commit()
    client = app.test_client()
    login(client)
    assert client.get("/api/queue/waiting").status_code == 403
    assert client.post("/api/queue/call-next", json={}).status_code == 403
    r = client.post("/api/auth/change-password",
                    json={"current_password": PASSWORD, "new_password": "n3w-secret!"})
    assert r.status_code == 200
    assert client.get("/api/queue/waiting").status_code == 200


def test_successful_login_does_not_reset_the_ip_failure_count(app):
    app.config["LOGIN_IP_MAX_FAILURES"] = 4
    client = app.test_client()
    for _ in range(2):
        login(client, "admin@x.com", "wrong")
        login(client, "admin@x.com", "wrong")
        login(client)  # attacker's own valid account
    assert login(client, "admin@x.com", "wrong").status_code == 429


def test_wrong_current_password_is_throttled(app):
    app.config["LOGIN_IP_MAX_FAILURES"] = 3
    client = app.test_client()
    login(client)
    body = {"current_password": "wrong", "new_password": "n3w-secret!"}
    for _ in range(3):
        client.post("/api/auth/change-password", json=body)
    body["current_password"] = PASSWORD
    r = client.post("/api/auth/change-password", json=body)
    assert r.status_code == 400 and "Too many" in r.get_json()["error"]


# ── public input ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", [
    "Visit http://evil.example/pay", "Call 0771234567 now", "<img src=x>",
    "Pay@evil", "Line\u0007bell", "x" * 121,
])
def test_names_that_could_carry_links_or_numbers_are_rejected(app, name):
    assert register(app.test_client(), app, name=name).status_code == 400
    r = app.test_client().post("/api/queue/appointments", json={
        "branch_id": app.ids["branch"], "service_type_id": app.ids["service"],
        "full_name": name, "mobile": "0771234567"})
    assert r.status_code == 400


@pytest.mark.parametrize("raw,expected", [
    ("K.D.Perera", "K. D. Perera"),
    ("  Mary-Anne   O'Neil ", "Mary-Anne O'Neil"),
    ("\u0DC3\u0DB8\u0DB1\u0DCA \u0DB4\u0DD9\u0DBB\u0DDA\u0DBB\u0DCF",
     "\u0DC3\u0DB8\u0DB1\u0DCA \u0DB4\u0DD9\u0DBB\u0DDA\u0DBB\u0DCF"),
    ("\u0B95\u0BC1\u0BAE\u0BBE\u0BB0\u0BCD", "\u0B95\u0BC1\u0BAE\u0BBE\u0BB0\u0BCD"),
    ("evil.com", "evil. com"),
])
def test_real_names_are_accepted_and_domains_defused(raw, expected):
    assert clean_person_name(raw) == expected


def test_phone_number_alone_does_not_reveal_a_token(app):
    client = app.test_client()
    first = register(client, app).get_json()
    same = register(client, app, name="nimal  perera")
    assert same.status_code == 200 and same.get_json()["token_ref"] == first["token_ref"]
    stranger = register(client, app, name="Someone Else")
    assert stranger.status_code == 201
    assert stranger.get_json()["token_ref"] != first["token_ref"]


def test_oversized_numbers_are_a_client_error(app):
    r = app.test_client().post(
        "/api/queue/register", content_type="application/json",
        data='{"branch_id": Infinity, "service_type_id": 1, '
             '"full_name": "Nimal", "mobile": "0771234567"}')
    assert r.status_code == 400


def test_production_sms_link_ignores_the_request_host(app):
    class Token:
        public_ref = "abc123"
    with app.test_request_context("/", headers={"Host": "evil.example"}):
        app.config["CONFIG_NAME"] = "production"
        assert SmsService._token_url(Token()) == ""
        app.config["BASE_URL"] = "https://queue.example.com"
        assert SmsService._token_url(Token()).startswith("https://queue.example.com/")


def test_staff_fields_longer_than_their_columns_are_rejected(app):
    admin = app.test_client()
    login(admin, "admin@x.com")
    assert admin.post("/api/admin/branches", json={
        "name": "N" * 121, "code": "LONG"}).status_code == 400
    assert admin.post("/api/admin/branches", json={
        "name": "Kandy", "code": "KAN", "phone": "call evil.example"}).status_code == 400
    assert admin.post("/api/admin/users", json={
        "employee_id": "E" * 21, "full_name": "A B", "email": "a@x.com",
        "password": "longenough1", "role": "ADMIN"}).status_code == 400


# ── headers and policy ────────────────────────────────────────────────────
def test_script_policy_uses_a_fresh_nonce_and_no_unsafe_inline(app):
    client = app.test_client()
    seen = []
    for _ in range(2):
        r = client.get("/register/COL")
        policy = r.headers["Content-Security-Policy"]
        script_src = next(p for p in policy.split("; ") if p.startswith("script-src"))
        assert "unsafe-inline" not in script_src
        nonce = re.search(r"'nonce-([^']+)'", script_src).group(1)
        tags = re.findall(r"<script[^>]*>", r.data.decode())
        assert tags and all(f'nonce="{nonce}"' in tag for tag in tags)
        seen.append(nonce)
    assert seen[0] != seen[1]


def test_no_inline_event_handlers_remain():
    """The policy silently ignores them, so any left over is a dead button."""
    files = [*(ROOT / "app/templates").rglob("*.html"), *(ROOT / "static/js").glob("*.js")]
    handler = re.compile(r"<[a-zA-Z][^>]*\son[a-z]+\s*=")
    assert [str(f) for f in files if handler.search(f.read_text())] == []


def test_https_responses_send_hsts_and_token_pages_are_not_cached(app):
    client = app.test_client()
    ref = register(client, app).get_json()["token_ref"]
    page = client.get(f"/register/token/{ref}", base_url="https://localhost")
    assert "max-age" in page.headers["Strict-Transport-Security"]
    assert page.headers["Cache-Control"] == "no-store"
    assert "Strict-Transport-Security" not in client.get("/auth/login").headers


# ── retention ─────────────────────────────────────────────────────────────
def test_purge_removes_the_patients_appointment_requests(app):
    long_ago = utcnow() - timedelta(days=400)
    with app.app_context():
        patient = Customer(full_name="Old Patient", mobile="+94771111111", created_at=long_ago)
        db.session.add(patient)
        db.session.flush()
        for mobile, customer_id, status in (
            ("+94771111111", patient.id, "done"),
            ("+94772222222", None, "rejected"),
            ("+94773333333", None, "pending"),
        ):
            db.session.add(AppointmentRequest(
                branch_id=app.ids["branch"], full_name="P", mobile=mobile,
                customer_id=customer_id, status=status, created_at=long_ago))
        db.session.commit()
    result = app.test_cli_runner().invoke(
        args=["purge-patients", "--older-than", "365", "--confirm"])
    assert result.exit_code == 0, result.output
    with app.app_context():
        assert [a.mobile for a in AppointmentRequest.query.all()] == ["+94773333333"]
        assert Customer.query.count() == 0
