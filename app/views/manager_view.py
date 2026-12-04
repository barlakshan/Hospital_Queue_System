from flask import abort, render_template, request, redirect, session, url_for, flash
from flask_login import login_required, current_user
from app.views import manager_view_bp
from app.models import (Branch, Customer, QueueToken, SatisfactionRating, TokenStatus,
                        User, UserRole)
from app.services import metrics, reviews as review_service, user_service
from app.services.patients import latest_visit_notes
from app.services.audit_service import AuditService
from app.services.user_service import UserInputError
from app.utils.decorators import audit_action, require_role
from app.utils.qr_generator import hospital_qr_data_uri, hospital_qr_payload
from app.utils.timeutil import local_today
from app.extensions import db
from sqlalchemy import func
from datetime import timedelta
from sqlalchemy.exc import IntegrityError

_MANAGER_STAFF_ROLES = (UserRole.OPD, UserRole.PHARMACY)


def _scoped_branch():
    """The location these pages operate on.

    Managers always see their own location. Admins (who have none) pick one
    with ?branch_id=, which is remembered for the rest of their session.
    """
    if current_user.role != UserRole.ADMIN:
        return current_user.branch
    branch_id = request.args.get("branch_id", type=int) or session.get("manager_branch_id")
    branch = db.session.get(Branch, branch_id) if branch_id else None
    if branch:
        session["manager_branch_id"] = branch.id
    return branch


def _choose_branch():
    flash("Choose a hospital location to open its operations pages.", "warning")
    return redirect(url_for("admin_view.branches"))


# Chart slice colours, reused in order. The chart and its legend both read
# the colour from the same row, so they always match.
_SERVICE_PALETTE = ("#c80000", "#99c630", "#FFCB47", "#4c4e54", "#087f8c",
                    "#21a5a8", "#d1d2d5", "#8e44ad")


def _with_colours(rows):
    """(name, code, count) rows as dicts, each with its chart colour."""
    return [{"name": name, "code": code, "count": count,
             "colour": _SERVICE_PALETTE[index % len(_SERVICE_PALETTE)]}
            for index, (name, code, count) in enumerate(rows)]


@manager_view_bp.route("/dashboard")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def dashboard():
    branch = _scoped_branch()
    if branch is None:
        return _choose_branch()
    today     = local_today()
    branch_id = branch.id

    totals = metrics.day_totals(branch_id, today)
    avg_rating, rating_count = metrics.rating_stats(today, branch_id=branch_id)

    priority_tokens = (QueueToken.query
                       .filter_by(branch_id=branch_id, queue_date=today, is_priority=True)
                       .order_by(QueueToken.issued_at.desc()).limit(20).all())

    officers_raw = (db.session.query(User,
                        func.count(QueueToken.id).label("served"),
                        func.avg(SatisfactionRating.rating).label("avg_rating"),
                        func.count(SatisfactionRating.id).label("rating_count"))
                    .join(QueueToken, QueueToken.served_by == User.id)
                    .outerjoin(SatisfactionRating, SatisfactionRating.token_id == QueueToken.id)
                    .filter(User.branch_id == branch_id,
                            QueueToken.queue_date == today,
                            QueueToken.status == TokenStatus.COMPLETED)
                    .group_by(User.id).all())

    officers = [{"user": u, "served": s, "rating_count": n,
                 "avg_rating": round(float(r), 1) if r is not None else None,
                 "avg_time": metrics.officer_avg_minutes(u.id, today),
                 "is_active": metrics.is_recently_active(u)}
                for u, s, r, n in officers_raw]

    service_stats = _with_colours(metrics.service_breakdown(branch_id, today))

    return render_template("manager/dashboard.html",
        branch=branch, today=today,
        stats={
            **totals,
            "avg_wait": metrics.avg_wait_minutes(branch_id, today),
            "avg_rating": avg_rating,
            "rating_count": rating_count,
            "delta_pct": metrics.branch_day_comparison(branch_id, today),
        },
        priority_tokens=priority_tokens,
        officers=officers, service_stats=service_stats,
        review_summary=review_service.summary(branch_id),
        recent_reviews=review_service.listing(branch_id, comments_only=True).limit(5).all(),
    )


# period key -> (label, number of days including today; None = no limit)
_REVIEW_PERIODS = {
    "today": ("Today", 1),
    "7d": ("Last 7 days", 7),
    "30d": ("Last 30 days", 30),
    "all": ("All time", None),
}


@manager_view_bp.route("/reviews")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def reviews():
    branch = _scoped_branch()
    if branch is None:
        return _choose_branch()

    period = request.args.get("period")
    if period not in _REVIEW_PERIODS:
        period = "all"
    days = _REVIEW_PERIODS[period][1]
    since = local_today() - timedelta(days=days - 1) if days else None

    officer = None
    officer_id = request.args.get("officer_id", type=int)
    if officer_id is not None:
        officer = db.get_or_404(User, officer_id)
        # Only staff of this location, or who have served patients here.
        if officer.branch_id != branch.id and not QueueToken.query.filter_by(
                served_by=officer.id, branch_id=branch.id).first():
            abort(404)

    return render_template("manager/reviews.html",
        branch=branch,
        period=period,
        periods=_REVIEW_PERIODS,
        officer=officer,
        review_summary=review_service.summary(branch.id, since, officer_id),
        staff_rows=[] if officer else review_service.by_officer(branch.id, since),
        page=review_service.listing(branch.id, since, officer_id).paginate(
            page=request.args.get("page", 1, type=int), per_page=25, error_out=False),
    )


@manager_view_bp.route("/officers", methods=["GET", "POST"])
@manager_view_bp.route("/officers/", methods=["GET", "POST"])
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
@audit_action("manager_create_staff")
def officers():
    branch = _scoped_branch()
    if branch is None and current_user.role == UserRole.ADMIN:
        return _choose_branch()

    if request.method == "POST":
        employee_id = request.form.get("employee_id", "").strip()
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        role_value = request.form.get("role", "")

        try:
            if not all([employee_id, full_name, email, password, role_value]):
                raise UserInputError("Employee ID, name, email, password and role are required.")
            user_service.check_profile(employee_id, full_name, email)
            user_service.check_password(password)
            if not branch:
                raise UserInputError("No hospital location is selected for this account.")
            user_service.check_unique(email, employee_id)
            role = user_service.resolve_role(role_value, allowed=_MANAGER_STAFF_ROLES)
        except UserInputError as error:
            message = str(error)
            if message == "Select a valid role.":
                message = "Managers can only add OPD or Pharmacy staff."
            flash(message, "danger")
            return redirect(url_for("manager_view.officers"))

        user = User(
            employee_id=employee_id,
            full_name=full_name,
            email=email,
            role=role,
            branch_id=branch.id,
            # The manager chose this password; the staff member must replace it.
            must_change_password=True,
        )
        user.set_password(password)
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Email or employee ID already registered.", "danger")
            return redirect(url_for("manager_view.officers"))
        AuditService.log(current_user.id, "user_created_detail",
                         {"user_id": user.id, "after": user_service.snapshot(user)})
        flash("Staff account created. They will be asked to choose their own password.", "success")
        return redirect(url_for("manager_view.officers"))

    officers = []
    if branch:
        officers = (
            User.query.filter_by(branch_id=branch.id, is_active=True)
            .filter(User.role.in_(_MANAGER_STAFF_ROLES))
            .order_by(User.full_name)
            .all()
        )

    return render_template(
        "manager/officers.html",
        branch=branch,
        officers=officers,
        allowed_roles=list(_MANAGER_STAFF_ROLES),
    )


@manager_view_bp.route("/analytics")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def analytics():
    branch = _scoped_branch()
    if branch is None:
        return _choose_branch()
    today     = local_today()
    branch_id = branch.id

    totals = metrics.day_totals(branch_id, today)
    avg_rating, _ = metrics.rating_stats(today, branch_id=branch_id)
    daily = metrics.daily_counts(branch_id, today, days=7)

    return render_template("manager/analytics.html",
        branch=branch,
        stats={**totals, "avg_rating": avg_rating or 0},
        service_stats=_with_colours(metrics.service_breakdown(branch_id, today)),
        priority_waiting=totals["priority_waiting"],
        daily_counts=[{"label": day.strftime("%a"), "count": count} for day, count in daily],
    )


@manager_view_bp.route("/customers")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def customers():
    branch = _scoped_branch()
    if branch is None:
        return _choose_branch()
    page = request.args.get("page", 1, type=int)

    rows = (db.session.query(Customer, func.count(QueueToken.id).label("visits"))
            .join(QueueToken, QueueToken.customer_id == Customer.id)
            .filter(QueueToken.branch_id == branch.id)
            .group_by(Customer.id)
            .order_by(func.count(QueueToken.id).desc())
            .paginate(page=page, per_page=25, error_out=False))

    AuditService.log(current_user.id, "view_patients",
                     {"branch_id": branch.id, "page": page, "count": len(rows.items)})
    return render_template("manager/customers.html",
        branch=branch,
        customers=rows.items,
        latest_notes=latest_visit_notes([c.id for c, _ in rows.items], branch.id),
        total=rows.total,
        page=page,
        pages=rows.pages,
    )


@manager_view_bp.route("/customers/<int:customer_id>/summary", methods=["POST"])
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
@audit_action("update_customer_summary")
def update_customer_summary(customer_id):
    # Admins use this page for the location chosen in their session, the
    # same one the Patients list shows them.
    branch = _scoped_branch()
    if branch is None:
        return _choose_branch()
    customer = db.get_or_404(Customer, customer_id)
    if not QueueToken.query.filter_by(
        customer_id=customer.id, branch_id=branch.id
    ).first():
        abort(404)

    condition_summary = request.form.get("condition_summary", "").strip()
    if len(condition_summary) > 500:
        flash("Condition summary must be 500 characters or fewer.", "danger")
        return redirect(url_for("manager_view.customers"))

    customer.condition_summary = condition_summary or None
    db.session.commit()
    flash("Patient condition summary updated.", "success")
    return redirect(url_for("manager_view.customers"))


@manager_view_bp.route("/queue/other")
@manager_view_bp.route("/queue/departments")
@login_required
@require_role(UserRole.BRANCH_MANAGER, UserRole.ADMIN)
def other_queue():
    branch = _scoped_branch()
    if branch is None:
        return _choose_branch()

    waiting_tokens = (QueueToken.query
                      .filter_by(branch_id=branch.id, queue_date=local_today(),
                                 status=TokenStatus.WAITING)
                      .order_by(QueueToken.is_priority.desc(), QueueToken.id.asc()).all())

    return render_template("manager/other_queue.html",
        branch=branch,
        other_tokens=waiting_tokens,
    )


@manager_view_bp.route("/qr")
@manager_view_bp.route("/qr/")
@login_required
def hospital_qr():
    return render_template(
        "hospital_qr.html",
        qr_image_url=hospital_qr_data_uri(),
        qr_target_url=hospital_qr_payload(),
    )
