"""Admin pages: dashboard, locations, users, patients, analytics and audit.

Departments & Services live in service_admin.py on the same blueprint.
"""
import tempfile
from datetime import datetime, timedelta, timezone

from flask import current_app, flash, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (
    ASSIGNABLE_ROLES, AppointmentRequest, AppointmentStatus, AuditLog, Branch,
    Customer, QueueToken, SatisfactionRating, ServiceType, User, UserRole,
)
from app.services import metrics, user_service
from app.services.analytics_export import build_analytics_workbook
from app.services.audit_service import AuditService
from app.services.notification_service import build_display_state
from app.services.patients import latest_visit_notes
from app.services.user_service import UserInputError
from app.utils.decorators import audit_action, require_role
from app.utils.timeutil import local_today, to_local
from app.utils.validators import validate_branch_code, validate_branch_fields
from app.views import admin_view_bp


def _admin_demand_analytics(today):
    period_start = today - timedelta(days=29)
    previous_start = today - timedelta(days=59)
    previous_end = period_start - timedelta(days=1)

    daily_counts = dict(
        db.session.query(QueueToken.queue_date, func.count(QueueToken.id))
        .filter(QueueToken.queue_date.between(period_start, today))
        .group_by(QueueToken.queue_date)
        .all()
    )
    daily_stats = [
        {
            "date": (today - timedelta(days=days_ago)).isoformat(),
            "tokens": daily_counts.get(today - timedelta(days=days_ago), 0),
        }
        for days_ago in range(29, -1, -1)
    ]

    tokens_30d = sum(daily_counts.values())
    tokens_previous_30d = (
        QueueToken.query
        .filter(QueueToken.queue_date.between(previous_start, previous_end))
        .count()
    )
    growth_percent = (
        round((tokens_30d - tokens_previous_30d) * 100 / tokens_previous_30d)
        if tokens_previous_30d
        else None
    )

    branch_counts = dict(
        db.session.query(Branch.id, func.count(QueueToken.id))
        .join(QueueToken, QueueToken.branch_id == Branch.id)
        .filter(
            Branch.is_active.is_(True),
            QueueToken.queue_date.between(period_start, today),
        )
        .group_by(Branch.id)
        .all()
    )
    branches = Branch.query.filter_by(is_active=True).order_by(Branch.name).all()
    branch_stats = [
        {
            "label": branch.name,
            "city": branch.city,
            "tokens": branch_counts.get(branch.id, 0),
        }
        for branch in branches
    ]
    branch_stats.sort(key=lambda item: (-item["tokens"], item["label"].casefold()))

    service_counts = dict(
        db.session.query(ServiceType.id, func.count(QueueToken.id))
        .join(QueueToken, QueueToken.service_type_id == ServiceType.id)
        .filter(
            ServiceType.is_active.is_(True),
            QueueToken.queue_date.between(period_start, today),
        )
        .group_by(ServiceType.id)
        .all()
    )
    services = ServiceType.query.filter_by(is_active=True).order_by(ServiceType.name).all()
    service_stats = [
        {
            "label": service.name,
            "tokens": service_counts.get(service.id, 0),
        }
        for service in services
    ]
    service_stats.sort(key=lambda item: (-item["tokens"], item["label"].casefold()))

    return {
        "daily_stats": daily_stats,
        "branch_stats": branch_stats,
        "service_stats": service_stats,
        "metrics": {
            "tokens_30d": tokens_30d,
            "tokens_previous_30d": tokens_previous_30d,
            "growth_percent": growth_percent,
            "active_branches": len(branches),
            "active_services": len(services),
            "top_branch": next(
                (branch["label"] for branch in branch_stats if branch["tokens"]),
                None,
            ),
            "top_service": next(
                (service["label"] for service in service_stats if service["tokens"]),
                None,
            ),
        },
    }


@admin_view_bp.route("/dashboard")
@login_required
@require_role(UserRole.ADMIN)
def dashboard():
    today = local_today()
    demand_analytics = _admin_demand_analytics(today)
    yest  = today - timedelta(days=1)

    total_branches = Branch.query.filter_by(is_active=True).count()
    tokens_today   = QueueToken.query.filter_by(queue_date=today).count()
    tokens_yest    = QueueToken.query.filter_by(queue_date=yest).count()
    active_users   = User.query.filter_by(is_active=True).count()

    national_rating, rating_count = metrics.rating_stats(today)

    top_branches_raw = (db.session.query(Branch,
                            func.count(QueueToken.id).label("cnt"),
                            func.avg(SatisfactionRating.rating).label("avg_r"))
                        .outerjoin(QueueToken, (QueueToken.branch_id == Branch.id) &
                                               (QueueToken.queue_date == today))
                        .outerjoin(SatisfactionRating,
                                   SatisfactionRating.token_id == QueueToken.id)
                        .filter(Branch.is_active.is_(True))
                        .group_by(Branch.id)
                        .order_by(func.count(QueueToken.id).desc())
                        .limit(8).all())

    top_branches = [{
        "id": b.id,
        "code": b.code,
        "name": b.name,
        "city": b.city,
        "is_active": b.is_active,
        "tokens_today": cnt,
        "avg_rating": round(float(r or 0), 1) if r else None,
    } for b, cnt, r in top_branches_raw]

    recent_users    = User.query.filter_by(is_active=True).order_by(User.created_at.desc()).limit(8).all()
    audit_logs      = AuditLog.query.order_by(AuditLog.created_at.desc()).limit(10).all()
    appointment_requests = (
        AppointmentRequest.query
        .filter(AppointmentRequest.status.in_(AppointmentStatus.OPEN))
        .order_by(AppointmentRequest.created_at.desc())
        .limit(20)
        .all()
    )

    customers_raw = (db.session.query(Customer,
                         func.count(QueueToken.id).label("vc"))
                     .outerjoin(QueueToken, QueueToken.customer_id == Customer.id)
                     .group_by(Customer.id)
                     .order_by(func.count(QueueToken.id).desc())
                     .limit(10).all())

    # Each listed patient's latest visit, in one query instead of one each.
    customer_ids = [customer.id for customer, _ in customers_raw]
    latest_ids = (db.select(func.max(QueueToken.id))
                  .where(QueueToken.customer_id.in_(customer_ids))
                  .group_by(QueueToken.customer_id))
    last_visits = {token.customer_id: token for token in
                   QueueToken.query.filter(QueueToken.id.in_(latest_ids))} if customer_ids else {}

    recent_customers = []
    for c, vc in customers_raw:
        last = last_visits.get(c.id)
        recent_customers.append({
            "full_name": c.full_name, "mobile": c.mobile,
            "created_at": c.created_at, "visit_count": vc,
            "last_service": last.service_type.name if last else None,
            "last_branch": last.branch.name if last else None,
        })

    return render_template("admin/dashboard.html",
        stats={
            "total_branches": total_branches, "tokens_today": tokens_today,
            "today_delta": metrics.pct_change(tokens_today, tokens_yest),
            "national_rating": national_rating,
            "rating_count": rating_count, "active_users": active_users,
            "online_now": metrics.online_now(),
        },
        top_branches=top_branches, recent_users=recent_users,
        audit_logs=audit_logs, recent_customers=recent_customers,
        appointment_requests=appointment_requests,
        demand_analytics=demand_analytics,
    )


@admin_view_bp.route("/branches")
@login_required
@require_role(UserRole.ADMIN)
def branches():
    branches = Branch.query.order_by(Branch.name).all()
    return render_template("admin/branches.html", branches=branches)


@admin_view_bp.route("/displays")
@login_required
@require_role(UserRole.ADMIN)
def displays():
    base = (current_app.config.get("BASE_URL") or request.url_root).rstrip("/")
    screens = []
    for branch in Branch.query.order_by(Branch.is_active.desc(), Branch.name).all():
        # A deactivated location's screen is a 404, so it gets no link or counts.
        screens.append({
            "branch": branch,
            "url":    base + url_for("display.screen", branch_code=branch.code) if branch.is_active else None,
            "state":  build_display_state(branch) if branch.is_active else None,
        })
    return render_template("admin/displays.html", screens=screens,
                           live_count=sum(1 for s in screens if s["url"]))


def _user_form_service_ids(user):
    if not user or user.role == UserRole.ADMIN:
        return set()
    allowed_codes = set(user.allowed_service_codes)
    if user.assigned_services:
        return {
            service.id for service in user.assigned_services
            if service.code in allowed_codes
        }
    return {
        service.id for service in ServiceType.query.filter(
            ServiceType.code.in_(allowed_codes)
        ).all()
    }


@admin_view_bp.route("/branches/new", methods=["GET", "POST"])
@login_required
@require_role(UserRole.ADMIN)
@audit_action("create_branch")
def branch_new():
    if request.method == "POST":
        code = request.form.get("code", "").strip().upper()
        name = request.form.get("name", "").strip()
        address = request.form.get("address", "").strip() or None
        city = request.form.get("city", "").strip() or None
        phone = request.form.get("phone", "").strip() or None
        if not code or not name:
            flash("Branch code and name are required.", "danger")
            return render_template("admin/branch_form.html", branch=None)
        code_error = validate_branch_code(code) or validate_branch_fields(
            {"name": name, "address": address, "city": city, "phone": phone})
        if code_error:
            flash(code_error + ".", "danger")
            return render_template("admin/branch_form.html", branch=None)
        if Branch.query.filter_by(code=code).first():
            flash("Branch code already exists.", "danger")
            return render_template("admin/branch_form.html", branch=None)
        branch = Branch(name=name, code=code, address=address, city=city, phone=phone)
        db.session.add(branch)
        db.session.commit()
        flash("Branch created successfully.", "success")
        return redirect(url_for("admin_view.branches"))
    return render_template("admin/branch_form.html", branch=None)


@admin_view_bp.route("/branches/<int:branch_id>/edit", methods=["GET", "POST"])
@login_required
@require_role(UserRole.ADMIN)
@audit_action("update_branch")
def branch_edit(branch_id):
    branch = db.get_or_404(Branch, branch_id)
    if request.method == "POST":
        error = validate_branch_fields({
            field: request.form.get(field, "").strip()
            for field in ("name", "address", "city", "phone")})
        if error:
            flash(error + ".", "danger")
            return render_template("admin/branch_form.html", branch=branch)
        branch.name = request.form.get("name", branch.name).strip() or branch.name
        branch.address = request.form.get("address", "").strip() or None
        branch.city = request.form.get("city", "").strip() or None
        branch.phone = request.form.get("phone", "").strip() or None
        branch.is_active = bool(request.form.get("is_active"))
        db.session.commit()
        flash("Branch updated successfully.", "success")
        return redirect(url_for("admin_view.branches"))
    return render_template("admin/branch_form.html", branch=branch)


@admin_view_bp.route("/branches/<int:branch_id>/deactivate", methods=["POST"])
@login_required
@require_role(UserRole.ADMIN)
@audit_action("deactivate_branch")
def branch_deactivate(branch_id):
    branch = db.get_or_404(Branch, branch_id)
    branch.is_active = False
    db.session.commit()
    flash(f"Branch {branch.name} has been deactivated.", "success")
    return redirect(url_for("admin_view.branches"))


@admin_view_bp.route("/users")
@login_required
@require_role(UserRole.ADMIN)
def users():
    users = User.query.filter_by(is_active=True).order_by(User.full_name).all()
    # Listed separately so a deactivated account can be found and reactivated.
    inactive_users = (User.query.filter(User.is_active.is_not(True))
                      .order_by(User.full_name).all())
    return render_template("admin/users.html", users=users, inactive_users=inactive_users)


@admin_view_bp.route("/users/new", methods=["GET", "POST"])
@login_required
@require_role(UserRole.ADMIN)
@audit_action("create_user")
def user_new():
    branches = Branch.query.order_by(Branch.name).all()
    roles = list(ASSIGNABLE_ROLES)
    services = ServiceType.query.filter_by(is_active=True).order_by(ServiceType.name).all()

    def form():
        return render_template(
            "admin/user_form.html", user=None, branches=branches, roles=roles,
            services=services, selected_service_ids=set(),
        )

    if request.method == "POST":
        employee_id = request.form.get("employee_id", "").strip()
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        try:
            if not (employee_id and full_name and email and password
                    and request.form.get("role")):
                raise UserInputError("Employee ID, name, email, password and role are required.")
            user_service.check_profile(employee_id, full_name, email)
            user_service.check_password(password)
            user_service.check_unique(email, employee_id)
            role = user_service.resolve_role(request.form.get("role"), roles)
            branch_id = user_service.resolve_branch_id(request.form.get("branch_id"), role)
            selected_services = user_service.resolve_services(
                request.form.getlist("service_ids"), role)
        except UserInputError as error:
            flash(str(error), "danger")
            return form()
        user = User(
            employee_id=employee_id,
            full_name=full_name,
            email=email,
            role=role,
            branch_id=branch_id,
            assigned_services=selected_services,
            must_change_password=bool(request.form.get("must_change_password")),
        )
        user.set_password(password)
        db.session.add(user)
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Email or employee ID already registered.", "danger")
            return form()
        AuditService.log(current_user.id, "user_created_detail",
                         {"user_id": user.id, "after": user_service.snapshot(user)})
        flash("User created successfully.", "success")
        return redirect(url_for("admin_view.users"))
    return form()


@admin_view_bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@require_role(UserRole.ADMIN)
@audit_action("update_user")
def user_edit(user_id):
    user = db.get_or_404(User, user_id)
    branches = Branch.query.order_by(Branch.name).all()
    roles = list(ASSIGNABLE_ROLES)
    services = ServiceType.query.filter_by(is_active=True).order_by(ServiceType.name).all()
    if request.method == "POST":
        def _form_error(message):
            db.session.rollback()
            flash(message, "danger")
            return render_template(
                "admin/user_form.html", user=user, branches=branches, roles=roles,
                services=services, selected_service_ids=_user_form_service_ids(user),
            )

        before = user_service.snapshot(user)
        employee_id = request.form.get("employee_id", user.employee_id).strip()
        email = request.form.get("email", user.email).strip().lower()
        is_active = bool(request.form.get("is_active"))
        password = request.form.get("password", "")
        try:
            if not employee_id or not email:
                raise UserInputError("Employee ID and email are required.")
            user_service.check_profile(
                employee_id, request.form.get("full_name", "").strip(), email)
            user_service.check_unique(email, employee_id, exclude_id=user.id)
            if user.id == current_user.id and not is_active:
                raise UserInputError("You cannot deactivate your own account.")
            role = (user_service.resolve_role(request.form.get("role"), roles)
                    if request.form.get("role") else user.role)
            if user.id == current_user.id and role != user.role:
                raise UserInputError("You cannot change your own role.")
            branch_id = user_service.resolve_branch_id(request.form.get("branch_id"), role)
            selected_services = user_service.resolve_services(
                request.form.getlist("service_ids"), role)
            if password:
                user_service.check_password(password)
        except UserInputError as error:
            return _form_error(str(error))

        user.employee_id = employee_id
        user.full_name = request.form.get("full_name", user.full_name).strip() or user.full_name
        user.email = email
        user.branch_id = branch_id
        user.is_active = is_active
        user.role = role
        user.assigned_services = selected_services
        if password:
            user.set_password(password)
            user.must_change_password = (
                user.id != current_user.id
                and bool(request.form.get("must_change_password")))
        db.session.commit()
        if password and user.id == current_user.id:
            from app.api.auth import refresh_login
            refresh_login(user)
        changes = AuditService.diff(before, user_service.snapshot(user))
        if password:
            changes["password"] = "reset"
        AuditService.log(current_user.id, "user_updated_detail",
                         {"user_id": user.id, "changes": changes})
        flash("User updated successfully.", "success")
        return redirect(url_for("admin_view.users"))
    return render_template(
        "admin/user_form.html", user=user, branches=branches, roles=roles,
        services=services, selected_service_ids=_user_form_service_ids(user),
    )


@admin_view_bp.route("/users/<int:user_id>/deactivate", methods=["POST"])
@login_required
@require_role(UserRole.ADMIN)
@audit_action("deactivate_user")
def user_deactivate(user_id):
    user = db.get_or_404(User, user_id)
    if user.id == current_user.id:
        flash("You cannot deactivate your own account.", "danger")
        return redirect(url_for("admin_view.users"))
    user.is_active = False
    db.session.commit()
    flash(f"User {user.full_name} has been deactivated.", "success")
    return redirect(url_for("admin_view.users"))


@admin_view_bp.route("/customers")
@login_required
@require_role(UserRole.ADMIN)
def customers():
    page = request.args.get("page", 1, type=int)
    search = request.args.get("q", "").strip()[:80]
    query = Customer.query
    if search:
        like = f"%{search}%"
        query = query.filter(or_(Customer.full_name.ilike(like), Customer.mobile.like(like)))
    pagination = (query.order_by(Customer.created_at.desc())
                  .paginate(page=page, per_page=50, error_out=False))
    AuditService.log(current_user.id, "view_patients",
                     {"page": page, "search": bool(search), "count": len(pagination.items)})
    return render_template(
        "admin/customers.html",
        customers=pagination.items,
        pagination=pagination,
        search=search,
        latest_notes=latest_visit_notes([c.id for c in pagination.items]),
    )


@admin_view_bp.route("/customers/<int:customer_id>/summary", methods=["POST"])
@login_required
@require_role(UserRole.ADMIN)
@audit_action("update_customer_summary")
def update_customer_summary(customer_id):
    customer = db.get_or_404(Customer, customer_id)
    # Return to the same page and search the admin saved from.
    back = url_for("admin_view.customers",
                   page=request.form.get("page", type=int),
                   q=request.form.get("q", "").strip()[:80] or None)
    review_comments = request.form.get("review_comments")
    if review_comments is not None:
        review_comments = review_comments.strip()
    if review_comments is not None and len(review_comments) > 2000:
        flash("Review comments must be 2,000 characters or fewer.", "danger")
        return redirect(back)

    condition_summary = request.form.get("condition_summary")
    if condition_summary is not None:
        condition_summary = condition_summary.strip()
    if condition_summary is not None and len(condition_summary) > 500:
        flash("Condition summary must be 500 characters or fewer.", "danger")
        return redirect(back)

    if review_comments is not None:
        customer.review_comments = review_comments or None
    if condition_summary is not None:
        customer.condition_summary = condition_summary or None
    db.session.commit()
    flash("Patient summary updated.", "success")
    return redirect(back)


def _xlsx_response(workbook, filename):
    # Spool to a temporary file so a large export isn't held in memory twice.
    output = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    workbook.save(output)
    output.seek(0)
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename,
    )


@admin_view_bp.route("/customers/export")
@login_required
@require_role(UserRole.ADMIN)
def export_customers():
    AuditService.log(current_user.id, "export_customers", {"url": request.path})
    workbook = Workbook(write_only=True)
    worksheet = workbook.create_sheet("Customers")
    worksheet.column_dimensions["A"].width = 14
    worksheet.column_dimensions["B"].width = 32
    worksheet.column_dimensions["C"].width = 20
    worksheet.column_dimensions["D"].width = 28
    worksheet.freeze_panes = "A2"

    def cell(value, bold=False, as_text=False):
        c = WriteOnlyCell(worksheet, value=value)
        if bold:
            c.font = Font(bold=True)
        if as_text:
            c.data_type = "s"
        return c

    worksheet.append([cell(h, bold=True)
                      for h in ("Customer ID", "Full Name", "Mobile", "Registered")])
    # Stream plain rows in batches instead of loading every patient at once.
    rows = (db.session.query(Customer.id, Customer.full_name, Customer.mobile,
                             Customer.created_at)
            .order_by(Customer.created_at.desc())
            .yield_per(1000))
    for customer_id, full_name, mobile, created_at in rows:
        local = to_local(created_at)
        worksheet.append([
            customer_id,
            cell(full_name, as_text=True),
            cell(mobile, as_text=True),
            local.strftime("%Y-%m-%d %H:%M") if local else "",
        ])
    return _xlsx_response(workbook, "hospital_customers.xlsx")


@admin_view_bp.route("/analytics/export")
@login_required
@require_role(UserRole.ADMIN)
def export_analytics():
    AuditService.log(current_user.id, "export_analytics", {"url": request.path})
    today = local_today()
    workbook = build_analytics_workbook(
        _admin_demand_analytics(today), to_local(datetime.now(timezone.utc)))
    return _xlsx_response(workbook, f"hospital_analytics_{today.isoformat()}.xlsx")


@admin_view_bp.route("/audit-logs")
@login_required
@require_role(UserRole.ADMIN)
def audit_logs_view():
    page = request.args.get("page", 1, type=int)
    logs = (AuditLog.query.order_by(AuditLog.created_at.desc())
            .paginate(page=page, per_page=50, error_out=False))
    return render_template("admin/audit_logs.html", logs=logs)


@admin_view_bp.route("/analytics")
@login_required
@require_role(UserRole.ADMIN)
def analytics():
    today = local_today()
    demand_analytics = _admin_demand_analytics(today)
    return render_template(
        "admin/analytics.html",
        demand_analytics=demand_analytics,
    )
