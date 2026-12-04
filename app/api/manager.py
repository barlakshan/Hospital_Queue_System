"""JSON API for location managers (and admins, who pass ?branch_id=)."""
from flask import jsonify, request
from flask_login import current_user, login_required
from sqlalchemy import func

from app.api import manager_bp
from app.extensions import db
from app.models import (
    OPEN_STATUSES, Branch, Counter, Customer, QueueToken, SatisfactionRating,
    TokenStatus, User, UserRole,
)
from app.services import metrics
from app.services.audit_service import AuditService
from app.utils.decorators import audit_action, require_role
from app.utils.timeutil import local_today


def _branch_id_or_error():
    """Managers use their own location; admins must pass ?branch_id=."""
    if current_user.role != UserRole.ADMIN:
        return current_user.branch_id, None
    branch_id = request.args.get("branch_id", type=int)
    if not branch_id or not db.session.get(Branch, branch_id):
        return None, (jsonify({"error": "branch_id query parameter is required for admins"}), 400)
    return branch_id, None


@manager_bp.get("/dashboard")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def dashboard():
    today     = local_today()
    branch_id, error = _branch_id_or_error()
    if error:
        return error
    totals = metrics.day_totals(branch_id, today)
    avg_rating, _ = metrics.rating_stats(today, branch_id=branch_id)
    return jsonify({
        "total_today":     totals["total"],
        "completed":       totals["completed"],
        "waiting":         totals["waiting"],
        "avg_rating":      avg_rating or 0,
        "completion_pct":  totals["completion_pct"],
    })


@manager_bp.get("/analytics/today")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def analytics_today():
    today     = local_today()
    branch_id, error = _branch_id_or_error()
    if error:
        return error
    return jsonify({
        "by_service": [{"service": n, "code": c, "count": cnt}
                       for n, c, cnt in metrics.service_breakdown(branch_id, today)]
    })


@manager_bp.get("/analytics/range")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def analytics_range():
    days      = min(max(request.args.get("days", 7, type=int), 1), 90)
    branch_id, error = _branch_id_or_error()
    if error:
        return error
    return jsonify([{"date": day.isoformat(), "count": count}
                    for day, count in metrics.daily_counts(branch_id, local_today(), days)])


@manager_bp.get("/officers/performance")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def officer_performance():
    today     = local_today()
    branch_id, error = _branch_id_or_error()
    if error:
        return error
    rows = (db.session.query(User,
                func.count(QueueToken.id).label("served"),
                func.avg(SatisfactionRating.rating).label("avg_rating"))
            .join(QueueToken, QueueToken.served_by == User.id)
            .outerjoin(SatisfactionRating, SatisfactionRating.token_id == QueueToken.id)
            .filter(User.branch_id == branch_id,
                    QueueToken.queue_date == today,
                    QueueToken.status == TokenStatus.COMPLETED)
            .group_by(User.id).all())
    return jsonify([{
        "id": u.id, "name": u.full_name, "role": u.role.value,
        "served": s, "avg_rating": round(float(r or 0), 1),
    } for u, s, r in rows])


@manager_bp.post("/token/<int:token_id>/transfer")
@login_required
@require_role(UserRole.BRANCH_MANAGER)
@audit_action("transfer_token")
def transfer_token(token_id):
    data    = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("counter_id"), int):
        return jsonify({"error": "counter_id (int) is required"}), 400
    token   = db.get_or_404(QueueToken, token_id)
    counter = db.get_or_404(Counter, data["counter_id"])
    # A manager may only move tokens within their own branch.
    if token.branch_id != current_user.branch_id or counter.branch_id != current_user.branch_id:
        return jsonify({"error": "Access denied"}), 403
    if token.status not in OPEN_STATUSES:
        return jsonify({"error": f"Token is {token.status.value} and cannot be transferred"}), 409
    token.counter_id = counter.id
    db.session.commit()
    return jsonify({"message": f"Token {token.token_number} transferred to {counter.label}"})


@manager_bp.get("/customers")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def branch_customers():
    branch_id, error = _branch_id_or_error()
    if error:
        return error
    page  = request.args.get("page", 1, type=int)
    rows  = (db.session.query(Customer, func.count(QueueToken.id).label("visits"))
             .join(QueueToken, QueueToken.customer_id == Customer.id)
             .filter(QueueToken.branch_id == branch_id)
             .group_by(Customer.id)
             .order_by(func.count(QueueToken.id).desc())
             .paginate(page=page, per_page=30, error_out=False))
    AuditService.log(current_user.id, "view_patients",
                     {"branch_id": branch_id, "page": page, "count": len(rows.items)})
    return jsonify({
        "items": [{"name": c.full_name, "mobile": c.mobile, "visits": v}
                  for c, v in rows.items],
        "total": rows.total,
    })
