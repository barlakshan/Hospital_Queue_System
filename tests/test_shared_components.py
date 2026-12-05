"""Shared helpers and page components introduced by the code-quality pass."""
from datetime import timedelta

from app.extensions import db
from app.models import QueueToken, ServiceType, TokenStatus, User
from app.services import metrics
from app.services.queue_service import QueueService
from app.utils.timeutil import local_today

from tests.test_audit_phase_fixes import app, client, login, register, seed  # noqa: F401


def _queue_mixed_patients(app, client, ids):
    """Two services, regular and priority patients, one already called."""
    with app.app_context():
        lab = ServiceType(code="L", name="Laboratory", prefix="L", avg_service_min=7,
                          allowed_roles=["opd"])
        db.session.add(lab)
        db.session.commit()
        lab_id = lab.id
        opd = db.session.get(User, ids["opd@x.com"])
        opd.assigned_services = [db.session.get(ServiceType, ids["service"]), lab]
        db.session.commit()
    for index, (service_id, priority) in enumerate([
        (ids["service"], "NONE"), (lab_id, "NONE"), (ids["service"], "NONE"),
        (ids["service"], "ELDERLY"), (lab_id, "NONE"), (ids["service"], "NONE"),
    ]):
        register(client, ids, name=f"Patient {'abcdef'[index]}", mobile=f"07711100{index:02d}",
                 service_type_id=service_id, priority_reason=priority)
    with app.app_context():
        # Staff confirm the elderly patient's request, so it jumps the queue.
        token = QueueToken.query.filter(QueueToken.priority_requested.isnot(None)).one()
        token.is_priority = True
        token.priority_reason = token.priority_requested
        db.session.commit()
    login(client, "opd@x.com")
    assert client.post("/api/queue/call-next", json={}).status_code == 200


def test_batched_wait_estimates_match_the_per_patient_estimate(app, client):
    ids = seed(app)
    _queue_mixed_patients(app, client, ids)

    listed = client.get("/api/queue/waiting").get_json()
    assert len(listed) == 5
    with app.app_context():
        for row in listed:
            token = db.session.get(QueueToken, row["id"])
            assert row["estimated_wait"] == QueueService.estimate_wait(token), row


def test_waiting_for_lists_only_the_staff_members_queue_in_calling_order(app, client):
    ids = seed(app)
    _queue_mixed_patients(app, client, ids)
    with app.app_context():
        opd = db.session.get(User, ids["opd@x.com"])
        waiting = QueueService.waiting_for(opd)
        assert all(t.status == TokenStatus.WAITING for t in waiting)
        order = [(not t.is_priority, t.id) for t in waiting]
        assert order == sorted(order)


def test_day_totals_and_daily_counts_match_direct_counts(app, client):
    ids = seed(app)
    _queue_mixed_patients(app, client, ids)
    with app.app_context():
        today = local_today()
        yesterday_token = QueueToken.query.first()
        yesterday_token.queue_date = today - timedelta(days=1)
        db.session.commit()

        totals = metrics.day_totals(ids["branch"], today)
        tokens = QueueToken.query.filter_by(branch_id=ids["branch"], queue_date=today).all()
        assert totals["total"] == len(tokens)
        assert totals["waiting"] == sum(t.status == TokenStatus.WAITING for t in tokens)
        assert totals["priority_waiting"] == sum(
            t.status == TokenStatus.WAITING and t.is_priority for t in tokens)

        days = metrics.daily_counts(ids["branch"], today, days=3)
        assert [day for day, _ in days] == [today - timedelta(days=n) for n in (2, 1, 0)]
        assert [count for _, count in days] == [0, 1, len(tokens)]


def test_manager_api_range_uses_one_row_per_day(app, client):
    seed(app)
    login(client, "mgr@x.com")
    rows = client.get("/api/manager/analytics/range?days=10").get_json()
    assert len(rows) == 10 and rows[-1]["date"] == local_today().isoformat()


def test_live_scripts_load_only_on_live_pages(app, client):
    seed(app)
    login(client, "admin@x.com")
    assert b"socket.io.min.js" in client.get("/admin/dashboard").data
    users_page = client.get("/admin/users").data
    assert b"socket.io.min.js" not in users_page
    assert b"bootstrap.bundle" not in users_page
    # Static files carry a version so browsers pick up each deploy.
    assert b"/static/js/app.js?v=" in users_page


def test_sidebar_marks_the_current_page(app, client):
    ids = seed(app)
    login(client, "admin@x.com")
    page = client.get(f"/admin/users/{ids['opd@x.com']}/edit").get_data(as_text=True)
    assert page.count('class="pb-sidebar-link active"') == 1
    assert 'aria-current="page"' in page


def test_destructive_actions_ask_for_confirmation(app, client):
    seed(app)
    login(client, "admin@x.com")
    for path in ("/admin/users", "/admin/branches", "/admin/services"):
        assert b"data-confirm=" in client.get(path).data, path
    assert b'id="confirm-dialog"' in client.get("/admin/users").data


def test_services_page_shares_one_edit_dialog_and_warns_about_uncallable_services(app, client):
    ids = seed(app)
    login(client, "admin@x.com")
    page = client.get("/admin/services").get_data(as_text=True)
    # Rows carry their values for the single edit dialog instead of a form each.
    assert page.count('id="service-edit-dialog"') == 1
    assert f'data-action="/admin/services/{ids["service"]}/edit"' in page
    assert 'id="service-search"' in page

    page = client.post("/admin/services", data={"new_name": "Wound Care"},
                       follow_redirects=True).get_data(as_text=True)
    assert "Service Wound Care added. No one can call it yet" in page
    assert "No one can call this service yet" in page
